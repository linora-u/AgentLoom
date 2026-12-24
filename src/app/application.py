"""Application-owned finite Worker execution, independent of any Supervisor."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from copy import deepcopy
from pathlib import Path
from threading import Condition, Event
from time import monotonic
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentloom.execution.durable import DurableApplication

from agentloom.app.definition import (
    _prepare_inspected_definition,
    inspect_application_definition,
    load_prepared_agent_definition,
)
from agentloom.app.harnessing.policy import HarnessingPolicy, resolve_harnessing_policy
from agentloom.app.invocation import InvocationEvidence
from agentloom.app.lifecycle import ApplicationRunFinalization, ApplicationRunLifecycle, ApplicationRunResources
from agentloom.app.run import RunInfo
from agentloom.app.validation import AgentConfigNormalizer
from agentloom.config.config import (
    UnifiedConfig,
    _reject_application_global_only_keys,
    bind_config,
    fresh_invocation_config,
    get_config,
    load_project_config,
)
from agentloom.config.config_validation import ApplicationWorkers, validate_system_snapshot
from agentloom.config.layered_builder import LayeredConfigBuilder
from agentloom.config.paths import normalize_config_paths
from agentloom.config.system_loader import filter_llm_only_top_level_keys, load_config_mapping, public_catalog
from agentloom.execution import generate_runtime_id, resolve_runtime_home
from agentloom.execution.concurrency import (
    BatchEvent,
    BatchOutcome,
    CleanupDiagnostic,
    ResolvedWorkerExecution,
    WorkerBatchError,
    WorkerError,
    WorkerOutcome,
    WorkItem,
    WorkPlan,
    resolve_worker_execution,
    validate_worker_execution,
)
from agentloom.execution.concurrency.batch_runner import BatchControl, InvocationControlError, run_batch
from agentloom.execution.trace import (
    ExplicitExecutionContext,
    capture_explicit_execution_context,
)

_CURRENT_APPLICATION: ContextVar[Application | None] = ContextVar("agentloom_application", default=None)
_ACTIVE_BATCH_OWNER: ContextVar[Application | None] = ContextVar("agentloom_batch_owner", default=None)


def current_run_app() -> Application:
    """Return the facade owned by the active Application Run, never allocate a Run."""
    app = _CURRENT_APPLICATION.get()
    if app is None:
        raise RuntimeError("no Application owner is bound; use Application.open(...) or execute_app(...)")
    app._require_open()
    app._capture_owner_context()
    return app


def _revision(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _worker_identity(value: str | Path) -> str:
    raw = str(value)
    path = Path(raw)
    if not raw.strip() or path.is_absolute() or ".." in path.parts:
        raise ValueError("Worker identity must be an Application-relative YAML path without traversal")
    if path.suffix.lower() not in {".yaml", ".yml"}:
        raise ValueError("Worker identity must target a YAML definition")
    return path.as_posix()


def _worker_path(application_root: Path, value: str | Path) -> tuple[str, Path]:
    path = Path(_worker_identity(value))
    target = application_root / path
    current = application_root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Worker path contains a symlink: {current}")
    target = target.resolve(strict=True)
    if (
        not target.is_relative_to(application_root)
        or not target.is_file()
        or target.suffix.lower() not in {".yaml", ".yml"}
    ):
        raise ValueError("Worker identity must target a real YAML definition inside its Application")
    return target.relative_to(application_root).as_posix(), target


def _system_settings(base: UnifiedConfig, application_root: Path, captured: Mapping | None = None) -> tuple[dict, dict]:
    path = application_root / "config/system.yaml"
    raw = load_config_mapping(path) if captured is None else deepcopy(dict(captured))
    application = _reject_application_global_only_keys(
        filter_llm_only_top_level_keys(raw, source_name=str(path)), source_name=str(path)
    )
    catalog = public_catalog(raw)
    harnessing = resolve_harnessing_policy(
        base.raw, application, project_source=str(base.agent_root / "config/system.yaml"), application_source=str(path)
    )
    for _role, identity in harnessing.roles.overrides():
        _, target = _worker_path(application_root, identity)
        inspection = inspect_application_definition(
            base.agent_root, str(target), load_prepared_agent_definition(target, project_root=base.agent_root),
            base_config=base, application_config={**application, **catalog},
        )
        if inspection.errors:
            raise ValueError("\n".join(inspection.errors))
    validate_worker_execution(base.raw.get("worker_execution"), scope="project")
    settings = ApplicationWorkers.model_validate(application).execution_policy()
    canonical = {}
    for identity, policy in settings.workers.items():
        key, target = _worker_path(application_root, identity)
        if key in canonical:
            raise ValueError(f"duplicate canonical Worker policy identity: {key}")
        canonical[key] = policy.model_dump(exclude_unset=True)
        inspection = inspect_application_definition(
            base.agent_root,
            str(target),
            load_prepared_agent_definition(target, project_root=base.agent_root),
            root_is_worker=True,
            base_config=base,
            application_config={**application, **catalog},
        )
        if inspection.errors:
            raise ValueError("\n".join(inspection.errors))
    if "worker_execution" in application and "agents" not in application:
        application["worker_execution"] = settings.model_dump(exclude_unset=True)
        if "workers" in application["worker_execution"]:
            application["worker_execution"]["workers"] = canonical
    builder = LayeredConfigBuilder(
        validate_hook=lambda snapshot, overlay: validate_system_snapshot(snapshot, overlay.name)
    )
    builder.apply_mapping("project system", normalize_config_paths(base.raw, base.agent_root))
    builder.apply_mapping(str(path), normalize_config_paths(application, application_root))
    return {**application, **catalog}, builder.build()


class Application:
    """One Run owner; bindings and registered batches end with this scope."""

    def __init__(
        self,
        *,
        project_config: UnifiedConfig,
        application_root: Path,
        application_config: Mapping,
        runtime_context: Any,
        lifecycle: ApplicationRunLifecycle,
        trace_mode: str,
        logger: Any = None,
    ):
        self.project_config = deepcopy(project_config)
        self.project_root = Path(project_config.agent_root).resolve()
        self.application_root = application_root
        self.application_config = deepcopy(dict(application_config))
        self.worker_execution = ApplicationWorkers.model_validate(self.application_config).execution_policy()
        self._harnessing_policy = resolve_harnessing_policy(
            project_config.raw, self.application_config,
            project_source=str(self.project_root / "config/system.yaml"),
            application_source=str(application_root / "config/system.yaml"),
        )
        self.runtime_context = runtime_context
        self.lifecycle = lifecycle
        self.trace_mode = trace_mode
        self.logger = logger
        self._condition = Condition()
        self._state = "open"
        self._batches: set[BatchControl] = set()
        self._bindings: dict[str, BoundWorker] = {}
        self._baseline = None
        self._baseline_ready = False
        self._engine_scope = ExitStack()

    def _capture_owner_context(self, *, refresh: bool = False) -> None:
        from agentloom.execution import get_current_run_context

        explicit = capture_explicit_execution_context()
        if get_current_run_context() is self.runtime_context:
            with self._condition:
                if (
                    refresh
                    or self._baseline is None
                    or (not self._baseline_ready and explicit.root_run_id == self.runtime_context.run_id)
                ):
                    self._baseline = copy_context()
                    self._baseline_ready = explicit.root_run_id == self.runtime_context.run_id

    def _ensure_root_engine(self, effective_config: dict) -> None:
        from agentloom.execution.context_engine.runtime import ensure_task_context_engine

        self._engine_scope.enter_context(ensure_task_context_engine(effective_config))
        self._capture_owner_context(refresh=True)

    def _close_root_engine(self) -> None:
        self._engine_scope.close()

    @property
    def harnessing_policy(self) -> HarnessingPolicy:
        """Frozen effective Application policy; opening a Run never starts improvement."""
        return self._harnessing_policy

    @property
    def run(self) -> RunInfo:
        context = self.runtime_context
        return RunInfo(
            application_id=context.application_id,
            task_id=context.task_id,
            run_id=context.run_id,
            run_dir=context.run_dir.absolute(),
            manifest_path=context.manifest_path.absolute(),
            log_path=context.log_path.absolute() if context.log_path.exists() else None,
            trace_dir=context.trace_dir.absolute() if self.trace_mode == "full" else None,
        )

    def _require_open(self) -> None:
        with self._condition:
            if self._state != "open":
                raise RuntimeError("Application scope is closing or closed; open a new scope")

    @contextmanager
    def bind(self) -> Iterator[Application]:
        token = _CURRENT_APPLICATION.set(self)
        try:
            self._capture_owner_context()
            yield self
        finally:
            _CURRENT_APPLICATION.reset(token)

    def close(self) -> None:
        """Reject new batches, stop admissions and drain before root teardown."""
        if _ACTIVE_BATCH_OWNER.get() is self:
            raise RuntimeError("a batch invocation/controller cannot synchronously close its own Application owner")
        with self._condition:
            if self._state == "closed":
                return
            self._state = "closing"
            for control in self._batches:
                control.reason = "Application scope closed"
                control.stop.set()
            interruption = None
            while self._batches:
                try:
                    self._condition.wait()
                except BaseException as exc:
                    interruption = interruption or exc
            self._state = "closed"
            self._condition.notify_all()
            if interruption is not None:
                raise interruption

    def worker(
        self,
        path: str | Path,
        *,
        definition_loader: Callable[[Path], dict[str, object]] | None = None,
    ) -> BoundWorker:
        """Bind one Worker after an optional trusted pre-freeze definition choice.

        The loader runs only for a new binding and must return the complete
        prepared definition for the requested canonical source path. Framework
        inspection, snapshots, validation and revision identities still apply.
        """
        with self._condition:
            self._require_open()
            identity = _worker_identity(path)
            if identity not in self._bindings:
                identity, target = _worker_path(self.application_root, identity)
                with bind_config(self.project_config):
                    parsed = (
                        definition_loader(target)
                        if definition_loader is not None
                        else load_prepared_agent_definition(
                            target, project_root=self.project_root
                        )
                    )
                    if not isinstance(parsed, dict):
                        raise TypeError(
                            "Worker definition loader must return a prepared mapping"
                        )
                    inspection = inspect_application_definition(
                        self.project_root,
                        str(target),
                        parsed,
                        root_is_worker=True,
                        base_config=self.project_config,
                        application_config=self.application_config,
                    )
                    if inspection.errors:
                        raise ValueError("\n".join(inspection.errors))
                    prepared = _prepare_inspected_definition(self.project_root, target, inspection)
                    normalized = AgentConfigNormalizer.build_worker_normalized_config(
                        prepared, agent_root=self.project_root, source_name=identity
                    )
                    self._bindings[identity] = BoundWorker(self, identity, prepared, normalized.input_validator)
            return self._bindings[identity]

    def durable(self, *, root: str | Path | None = None, database_url: str | None = None) -> DurableApplication:
        """Open a DBOS-backed persistent execution namespace for this Application.

        The returned service is a context manager. It snapshots submissions,
        keeps task identity independent of this Run and uses Worker system
        policy. Finite ``map`` continues to own its per-call concurrency.
        """
        from agentloom.execution.durable import DurableApplication

        self._require_open()
        return DurableApplication(self, root=root, database_url=database_url)

    @classmethod
    @contextmanager
    def open(
        cls, application_path: str | Path, *, project_root: str | Path | None = None, file_logging: bool | None = None
    ) -> Iterator[Application]:
        """Allocate a standalone Run through the same lifecycle used by execute_app."""
        current = get_config()
        root = Path(project_root or current.agent_root).expanduser().resolve()
        base = fresh_invocation_config(current) if root == current.agent_root else load_project_config(root)
        candidate = Path(application_path)
        candidate = candidate if candidate.is_absolute() else root / candidate
        if candidate.is_symlink():
            raise ValueError("Application root must not be a symlink")
        application = candidate.resolve(strict=True)
        if not application.is_dir() or not application.is_relative_to(root / "applications"):
            raise ValueError("Application.open requires a directory inside project applications/")
        application_id = application.relative_to(root / "applications").as_posix()
        with cls._open_scope(
            application, application_id=application_id, project_config=base, file_logging=file_logging
        ) as app:
            yield app

    @classmethod
    @contextmanager
    def _open_scope(
        cls,
        application_root: Path,
        *,
        application_id: str,
        project_config: UnifiedConfig | None = None,
        application_config: Mapping | None = None,
        file_logging: bool | None = None,
    ) -> Iterator[Application]:
        """Shared standalone lifecycle; legacy adapters supply their captured owner identity."""
        from agentloom.app.harnessing.binding import trial_config

        base = project_config or fresh_invocation_config(get_config())
        base = trial_config(base)
        root = Path(base.agent_root).resolve()
        application = Path(application_root).resolve()
        app_config, effective = _system_settings(base, application, application_config)
        runtime_home = resolve_runtime_home(effective, agent_root=root)
        trace_mode = str(effective.get("runtime", {}).get("trace", {}).get("mode", "full"))
        context = runtime_home.context(
            application_id=application_id, task_id=generate_runtime_id("task"), run_id=generate_runtime_id("run")
        )
        lifecycle = ApplicationRunLifecycle()
        lease = lifecycle.initialize_run(
            context,
            agent_name=application_id,
            mode="new",
            application_revision=_revision(app_config),
            trace={"mode": trace_mode, "persisted": trace_mode == "full"},
            task_tree_observation={
                "enabled": bool(effective.get("checkpoint", {}).get("enabled", True)),
                "worker_agents_configured": False,
            },
        )
        checkpoint_manager = None
        task_lease = None
        file_history = None
        coordinator = None
        app = None
        try:
            with bind_config(base), lifecycle.bind_services(context, effective, file_logging=file_logging) as services:
                with lifecycle.isolate_root_services(
                    ExplicitExecutionContext(
                        task_id=context.task_id,
                        sub_task_id=None,
                        agent_id=None,
                        agent_name=None,
                        agent_config=None,
                        skill_catalog=None,
                        hook_run=None,
                        runtime_agent_path=None,
                        root_run_id=context.run_id,
                        local_run_id=None,
                        root_run_state=None,
                    )
                ):
                    from agentloom.execution.context_engine.runtime import ensure_task_context_engine

                    lifecycle.enter_execution()
                    engine_scope = ExitStack()
                    try:
                        if effective.get("checkpoint", {}).get("enabled", True):
                            from agentloom.execution.checkpoint import CheckpointManager
                            from agentloom.execution.checkpoint.coordinator import CheckpointCoordinator
                            from agentloom.execution.checkpoint.file_history import FileHistoryManager

                            context.prepare_checkpoint()
                            checkpoint_manager = CheckpointManager(
                                application_id, checkpoint_dir=context.checkpoint_dir, run_id=context.run_id
                            )
                            task_lease = checkpoint_manager.task_lease(require_exists=False)
                            task_lease.acquire()
                            lifecycle.start_task(
                                checkpoint_manager,
                                context.task_id,
                                yaml_path=str(application),
                                agent_name=application_id,
                                task_text="",
                                definition_revision=_revision(app_config),
                            )
                            file_history = FileHistoryManager(
                                context.file_history_dir,
                                storage=checkpoint_manager.directory_storage(context.task_id, context.file_history_dir),
                            )
                            CheckpointCoordinator.set_pending_file_history(file_history)
                            coordinator = CheckpointCoordinator.activate(
                                checkpoint_manager, context.task_id, "", effective_config=effective
                            )
                        app = cls(
                            project_config=base,
                            application_root=application,
                            application_config=app_config,
                            runtime_context=context,
                            lifecycle=lifecycle,
                            trace_mode=services.trace_mode,
                            logger=services.logger_backend,
                        )
                        engine_scope.enter_context(ensure_task_context_engine(effective))
                        with app.bind():
                            yield app
                        lifecycle.complete_execution(None)
                    except BaseException as exc:
                        lifecycle.fail_execution(exc)
                        raise
                    finally:
                        lifecycle.finish_root_run(
                            ApplicationRunFinalization(
                                context,
                                checkpoint_manager,
                                context.task_id,
                                None,
                                {},
                                bool(effective.get("checkpoint", {}).get("cleanup_on_success", True)),
                                services.log,
                                record_final_answer=(services.recorder.record_final_answer
                                                     if services.recorder is not None else None),
                            ),
                            ApplicationRunResources(
                                None,
                                None,
                                file_history,
                                services.log,
                                task_lease,
                                checkpoint_manager,
                                coordinator,
                            ),
                            drain=app.close if app is not None else lambda: None,
                            close_engine=engine_scope.close,
                        )
        except BaseException as exc:
            terminal_error = lifecycle.persist_uncaught_failure(
                runtime_context=context,
                manifest_initialized=context.manifest_path.is_file(),
                manifest_updates={},
                error=exc,
            )
            if terminal_error is not exc:
                raise terminal_error from exc
            raise
        finally:
            lifecycle.release_run_lease(lease, original_error=sys.exception())

    def _invoke_definition(
        self, definition: dict, item: WorkItem, index: int, *, agent_factory: Callable[[], Any] | None = None
    ) -> WorkerOutcome:
        from agentloom.app.factory import YamlConfiguredAgent

        started = monotonic()
        evidence = InvocationEvidence()
        output = None
        error = None
        agent = None
        with bind_config(self.project_config):
            try:
                from agentloom.execution.managed_process import managed_attempt_scope
                from agentloom.runtimes.pi.batch import invocation_transport_scope

                with managed_attempt_scope(independent=True), invocation_transport_scope():
                    agent = (
                        agent_factory()
                        if agent_factory is not None
                        else YamlConfiguredAgent(config=deepcopy(definition), logger=self.logger)
                    )
                    output = agent.run(additional_args=item.mutable_input(), invocation_evidence=evidence)
            except BaseException as exc:
                error = exc
        report = evidence.report
        if report is not None:
            output = report.output
        cleanup = (
            ()
            if report is None
            else tuple(
                CleanupDiagnostic(entry.phase, type(entry.error).__name__, str(entry.error))
                for entry in report.cleanup_errors
            )
        )
        if error is not None:
            cleanup += tuple(CleanupDiagnostic("native_scope", type(entry).__name__, str(entry))
                             for entry in getattr(error, "managed_cleanup_errors", ()))
        primary_error = report.primary_error if report is not None else None
        if primary_error is None:
            primary_error = error
        category = getattr(primary_error, "category", None) or (report.error_phase if report else None)
        result = WorkerOutcome(
            item.id,
            index,
            "success" if error is None else "failed",
            invocation_id=report.agent_id if report else agent.get_agent_id() if agent else None,
            output=output,
            error=WorkerError.from_exception(primary_error, category=category) if error is not None else None,
            usage={}
            if report is None
            else {
                name: getattr(report.usage, name)
                for name in ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "reasoning_tokens")
            },
            cleanup_errors=cleanup,
            local_run_id=report.local_run_id if report else None,
            root_run_id=report.root_run_id if report else None,
            task_id=report.task_id if report else self.runtime_context.task_id,
            duration_seconds=monotonic() - started,
        )
        from agentloom.execution.observability import TraceStorageError

        infrastructure_error = None
        if cleanup:
            infrastructure_error = WorkerBatchError(
                "Worker cleanup did not complete",
                phase="cleanup",
                original_error=error if error is not None else report.cleanup_errors[0].error,
                outcomes=(result,),
                cleanup_errors=cleanup,
            )
        elif isinstance(error, TraceStorageError) or getattr(error, "category", None) in {
            "infrastructure",
            "consistency",
            "storage",
        }:
            infrastructure_error = WorkerBatchError(
                "required invocation infrastructure failed",
                phase="trace" if isinstance(error, TraceStorageError) else "infrastructure",
                original_error=primary_error,
                outcomes=(result,),
            )
        controls = [primary_error, error]
        if report is not None:
            controls.extend(entry.error for entry in report.cleanup_errors)
        control_error = next(
            (cause for cause in controls if cause is not None and not isinstance(cause, Exception)), None
        )
        if control_error is not None:
            raise InvocationControlError(control_error, result, infrastructure_error)
        if infrastructure_error is not None:
            raise infrastructure_error
        return result

    def _map_callback(
        self,
        items: Sequence[WorkItem] | WorkPlan,
        *,
        worker_identity: str,
        execution: ResolvedWorkerExecution,
        invoke: Callable[[WorkItem, int], WorkerOutcome],
        input_validator: Callable[[Any], None] | None = None,
        definition_revision: str | None = None,
        config_revision: str | None = None,
        runtime_id: str | None = None,
        failure_mode: str = "collect",
        stop_token: Any = None,
        event_sink: Callable[[BatchEvent], None] | None = None,
    ) -> BatchOutcome:
        """Internal callback seam shared by typed Workers and legacy adapters."""
        self._require_open()
        from agentloom.execution import get_current_run_context

        if get_current_run_context() is not self.runtime_context or _CURRENT_APPLICATION.get() is not self:
            if self._baseline is None:
                raise RuntimeError("Application owner execution context is unavailable")
            return self._baseline.copy().run(
                self._map_callback,
                items,
                worker_identity=worker_identity,
                execution=execution,
                invoke=invoke,
                input_validator=input_validator,
                definition_revision=definition_revision,
                config_revision=config_revision,
                runtime_id=runtime_id,
                failure_mode=failure_mode,
                stop_token=stop_token,
                event_sink=event_sink,
            )
        self._capture_owner_context()
        plan = items if isinstance(items, WorkPlan) else WorkPlan(items)
        if failure_mode not in {"collect", "fail_fast"}:
            raise ValueError("failure_mode must be collect or fail_fast")
        if stop_token is not None and not callable(getattr(stop_token, "is_set", None)):
            raise ValueError("stop_token must expose is_set(), such as threading.Event")
        for item in plan.items:
            if input_validator is not None:
                input_validator(item.mutable_input())
        batch_id = generate_runtime_id("batch")
        control = BatchControl(Event())
        with self._condition:
            self._require_open()
            self._batches.add(control)
        active = _ACTIVE_BATCH_OWNER.set(self)
        initial = True

        def persist(record):
            nonlocal initial
            self.runtime_context.write_batch_record(batch_id, record)
            if initial:
                self.lifecycle.register_batch_record(self.runtime_context, batch_id)
                initial = False

        from agentloom.runtimes.pi.batch import batch_transport_scope

        try:
            with (batch_transport_scope(execution.concurrency) if runtime_id == "pi" else nullcontext()):
                return run_batch(
                    plan=plan,
                    batch_id=batch_id,
                    run_id=self.runtime_context.run_id,
                    worker_identity=worker_identity,
                    execution=execution,
                    control=control,
                    invoke=invoke,
                    persist=persist,
                    failure_mode=failure_mode,
                    stop_token=stop_token,
                    event_sink=event_sink,
                    definition_revision=definition_revision,
                    config_revision=config_revision,
                )
        finally:
            _ACTIVE_BATCH_OWNER.reset(active)
            with self._condition:
                self._batches.remove(control)
                self._condition.notify_all()


class BoundWorker:
    """Definition snapshot bound to exactly one Application execution scope."""

    def __init__(self, owner: Application, identity: str, definition: dict, input_validator: Callable | None):
        self.owner = owner
        self.identity = identity
        self._definition = deepcopy(definition)
        self._input_validator = input_validator
        from agentloom.app.revision import agent_definition_revision

        self.definition_revision = agent_definition_revision(definition)
        snapshot = definition["_effective_agent_config_snapshot"]
        self.config_revision = _revision(
            {
                "layers": [
                    {"name": layer.name, "data": layer.data, "root": str(layer.root)} for layer in snapshot.layers
                ],
                "models": snapshot.llm.model_dump(mode="json") if snapshot.llm else {},
            }
        )

    def preflight_runtime(self) -> None:
        """Check this trusted Worker's dependencies without creating its Runtime."""
        from agentloom.app.validation import build_builtin_runtime_registry

        self.owner._require_open()
        build_builtin_runtime_registry().preflight(self._definition["agent_runtime"])

    def _invoke(self, item: WorkItem, index: int) -> WorkerOutcome:
        try:
            return self.invoke(item, index=index)
        except BaseException as error:
            outcome = getattr(error, "worker_outcome", None)
            if not isinstance(error, Exception) and isinstance(outcome, WorkerOutcome):
                raise InvocationControlError(error, outcome, getattr(error, "worker_infrastructure_error", None)) from error
            raise

    def invoke(
        self,
        item: WorkItem,
        *,
        agent_factory: Callable[[dict, Any], Any] | None = None,
        index: int = 0,
    ) -> WorkerOutcome:
        """Execute one Worker synchronously without allocating a task pool.

        The caller owns admission and retry. ``agent_factory`` is trusted host
        code, receiving a copy of the prepared definition and the Run logger;
        it is never loaded from task input or serialized to another process.
        Process controls retain their original exception and attach the actual
        ``worker_outcome`` and optional ``worker_infrastructure_error``.
        Application closure waits for this invocation before root teardown.
        """
        from agentloom.app.tool_factory import bind_tool_factory_work_item
        from agentloom.execution import get_current_run_context

        owner = self.owner
        owner._require_open()
        if get_current_run_context() is not owner.runtime_context or _CURRENT_APPLICATION.get() is not owner:
            if owner._baseline is None:
                raise RuntimeError("Application owner execution context is unavailable")
            return owner._baseline.copy().run(self.invoke, item, agent_factory=agent_factory, index=index)
        if not isinstance(item, WorkItem):
            raise TypeError("invoke requires a WorkItem")
        if type(index) is not int or index < 0:
            raise ValueError("index must be a non-negative integer")
        if self._input_validator is not None:
            self._input_validator(item.mutable_input())
        control = BatchControl(Event())
        previous_owner = _ACTIVE_BATCH_OWNER.get()
        outcome = None
        try:
            # Guard before either mutation. A signal can arrive after add/set
            # has changed state but before its return value is assigned.
            with owner._condition:
                owner._require_open()
                owner._batches.add(control)
            _ACTIVE_BATCH_OWNER.set(owner)
            with bind_tool_factory_work_item(item.id):
                outcome = owner._invoke_definition(
                    self._definition,
                    item,
                    index,
                    agent_factory=(lambda: agent_factory(deepcopy(self._definition), owner.logger))
                    if agent_factory is not None else None,
                )
            return outcome
        except InvocationControlError as interrupted:
            error = interrupted.error
            error.worker_outcome = interrupted.outcome
            error.worker_infrastructure_error = interrupted.infrastructure_error
            raise error
        finally:
            original_error = sys.exception()
            cleanup_control = None
            # Both operations are idempotent. Finish bookkeeping even when a
            # control signal interrupts cleanup, then preserve the first one.
            while True:
                try:
                    with owner._condition:
                        owner._batches.discard(control)
                        owner._condition.notify_all()
                    break
                except Exception:
                    raise
                except BaseException as error:
                    if cleanup_control is None:
                        cleanup_control = error
            while True:
                try:
                    _ACTIVE_BATCH_OWNER.set(previous_owner)
                    break
                except Exception:
                    raise
                except BaseException as error:
                    if cleanup_control is None:
                        cleanup_control = error
            if cleanup_control is not None:
                if original_error is not None and not isinstance(original_error, Exception):
                    original_error.worker_cleanup_interruption = cleanup_control
                else:
                    if outcome is not None:
                        cleanup_control.worker_outcome = outcome
                        cleanup_control.worker_infrastructure_error = None
                    raise cleanup_control

    def map(
        self,
        items: Sequence[WorkItem] | WorkPlan,
        *,
        concurrency: int | None = None,
        failure_mode: str = "collect",
        stop_token: Any = None,
        event_sink: Callable[[BatchEvent], None] | None = None,
    ) -> BatchOutcome:
        self.owner._require_open()
        execution = resolve_worker_execution(
            self.identity,
            project=self.owner.project_config.raw.get("worker_execution"),
            application=self.owner.worker_execution,
            concurrency=concurrency,
        )
        return self.owner._map_callback(
            items,
            worker_identity=self.identity,
            execution=execution,
            runtime_id=self._definition.get("agent_runtime"),
            invoke=self._invoke,
            input_validator=self._input_validator,
            definition_revision=self.definition_revision,
            config_revision=self.config_revision,
            failure_mode=failure_mode,
            stop_token=stop_token,
            event_sink=event_sink,
        )
