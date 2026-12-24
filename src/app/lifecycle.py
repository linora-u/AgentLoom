"""Single owner for one Application Run's terminal lifecycle.

The runner allocates resources and the Supervisor performs model work, but
neither owns terminal checkpoint state independently.  Both report into this
module so checkpoint state, Goal projection, and the final Run outcome are
settled by one lifecycle object.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from typing import Any, Literal

from agentloom.app.run import RunPhase
from agentloom.execution.agent_runtime import (
    AgentRuntimeResult,
    JSONValue,
    RuntimeEvent,
    copy_json_value,
)
from agentloom.execution.checkpoint import CheckpointManager

_RUN_ARTIFACT_COPY_CHUNK_BYTES = 1024 * 1024

ApplicationRunOutcome = Literal[
    "completed",
    "interrupted",
    "failed",
]


@dataclass(slots=True)
class _AgentInvocation:
    coordinator: Any | None
    runtime_result: AgentRuntimeResult | None
    result: JSONValue
    answer_present: bool
    error: BaseException | None


@dataclass(slots=True)
class ApplicationRunFinalization:
    """Durable collaborators for one ordered terminal transaction."""

    runtime_context: Any
    checkpoint_manager: CheckpointManager | None
    task_id: str
    event_start_offset: int | None
    manifest_updates: dict[str, Any]
    cleanup_on_success: bool
    log: Any
    task_tree_cleanup_max_bytes: int = 1024 * 1024
    record_final_answer: Callable[[JSONValue], None] | None = None


@dataclass(slots=True)
class ApplicationRunResources:
    """Resources whose lifetimes end after terminal persistence."""

    supervisor: Any | None
    heartbeat: Any | None
    file_history: Any | None
    log: Any
    task_lease: Any | None
    checkpoint_manager: CheckpointManager | None
    coordinator: Any | None = None


@dataclass(frozen=True, slots=True)
class ApplicationRunSecondaryError:
    phase: str
    error: BaseException


class ApplicationRunLifecycle:
    """Own terminal state for exactly one top-level Application Run.

    Agent code reports the runtime snapshot here but does not persist a
    terminal checkpoint itself.  The runner later commits the same outcome to
    checkpoint evidence, Run artifacts, and the Run manifest. Public API events
    remain an adapter concern after this object has settled the outcome.
    """

    def __init__(self) -> None:
        self._invocation: _AgentInvocation | None = None
        self._goal: dict[str, object] | None = None
        self._checkpoint_outcome: ApplicationRunOutcome | None = None
        self._phase: RunPhase = "initialization"
        self._outcome: ApplicationRunOutcome | None = None
        self._result: JSONValue = None
        self._error: BaseException | None = None
        self._checkpoint_deletion_started = False
        self._resumable = False
        self._runtime_events: list[RuntimeEvent] = []
        self._runtime_events_lock = RLock()
        self._trace_enabled = True
        self._batch_records_lock = RLock()

    def initialize_run(self, runtime_context: Any, **manifest: Any) -> Any:
        """Allocate the canonical Run and lease for either public entrypoint."""
        runtime_context.prepare_run()
        lease = runtime_context.run_lease()
        lease.acquire()
        try:
            runtime_context.write_manifest(**manifest)
        except BaseException as exc:
            self.release_run_lease(lease, original_error=exc)
            raise
        return lease

    def start_task(self, checkpoint_manager: Any, task_id: str, **metadata: Any) -> None:
        """Create one root Task and its first attempt without requiring an Agent."""
        checkpoint_manager.record_task_created(task_id, created_at=datetime.now().astimezone().isoformat(), **metadata)
        checkpoint_manager.record_run_started(task_id)

    @staticmethod
    @contextmanager
    def isolate_root_services(execution_context: Any):
        """Reset inherited root services for both Application entrypoints."""
        from agentloom.execution.checkpoint.coordinator import isolated_checkpoint_context
        from agentloom.execution.context_engine.runtime import bind_task_context_engine
        from agentloom.execution.goal import bind_goal_state_provider
        from agentloom.execution.trace import bind_explicit_execution_context

        with (
            isolated_checkpoint_context(),
            bind_task_context_engine(None),
            bind_goal_state_provider(None),
            bind_explicit_execution_context(execution_context),
        ):
            yield

    def finish_root_run(
        self,
        finalization: ApplicationRunFinalization,
        resources: ApplicationRunResources,
        *,
        drain: Callable[[], None],
        close_engine: Callable[[], None],
    ) -> None:
        """Drain, persist and close every owner while preserving control signals."""
        original = self.error
        errors: list[ApplicationRunSecondaryError] = []
        for phase, callback in (
            ("drain", drain),
            ("finalization", lambda: self.finalize_run(finalization)),
            ("resources", lambda: self.close_resources(resources)),
            ("context_engine", close_engine),
        ):
            try:
                callback()
            except BaseException as exc:
                errors.append(ApplicationRunSecondaryError(phase, exc))
                if phase == "drain":
                    if self.phase == "finalization":
                        self.fail_finalization(exc)
                    else:
                        self.fail_execution(exc)
                elif phase == "context_engine":
                    self.fail_cleanup(exc)
        controls = [original, *(entry.error for entry in errors)]
        control = next((error for error in controls if error is not None and not isinstance(error, Exception)), None)
        if control is not None:
            self.retain_secondary_errors(control, errors)
            raise control
        if errors:
            primary = errors[-1].error
            self.retain_secondary_errors(primary, errors[:-1])
            raise primary

    @staticmethod
    def retain_secondary_errors(original: BaseException, errors: list[ApplicationRunSecondaryError]) -> None:
        """Keep typed causes on the propagated object instead of replacing it."""
        secondary = tuple(entry for entry in errors if entry.error is not original)
        if secondary:
            original.run_secondary_errors = (*getattr(original, "run_secondary_errors", ()), *secondary)
            for entry in secondary:
                original.add_note(f"Run {entry.phase} also failed: {type(entry.error).__name__}: {entry.error}")

    @contextmanager
    def bind_services(self, runtime_context: Any, effective_config: dict, *,
                      file_logging: bool | None = None, trace_exporter: Any = None):
        """Own the shared Run context, trace, logger and redaction bindings."""
        from contextlib import ExitStack
        from types import SimpleNamespace

        from agentloom.config.redaction import bind_redaction_policy
        from agentloom.execution import bind_run_context
        from agentloom.execution.logging import (
            LoggingConfigBuilder,
            bind_logger_backend,
            get_logger,
            initialize_run_logger,
        )
        from agentloom.execution.observability import RunTrace, TraceRecorder, bind_trace_recorder
        from agentloom.execution.presentation import StepPresenter
        builder = LoggingConfigBuilder().apply_mapping(effective_config.get('logging', {}), source='effective logging config')
        from agentloom.app.invocation import bind_runtime_event_sink
        from agentloom.config.config import get_config
        from agentloom.execution.workspace import bind_workspace_project
        trace = effective_config.get("runtime", {}).get("trace", {})
        trace_mode = str(trace.get("mode", "full"))
        self._trace_enabled = trace_mode == "full"
        with ExitStack() as stack:
            trace_context = runtime_context if trace_mode == "full" else None
            stack.enter_context(bind_workspace_project(get_config().agent_root))
            stack.enter_context(bind_redaction_policy(effective_config))
            stack.enter_context(bind_run_context(runtime_context))
            factory = TraceRecorder
            if trace_context is not None and trace.get("target") is not None:
                from agentloom.app.imports import load_function

                factory = load_function(**trace["target"])
            recorder = stack.enter_context(
                bind_trace_recorder(trace_context, exporter=trace_exporter, factory=factory)
            )
            stack.enter_context(bind_runtime_event_sink(self.observe_runtime_event))
            backend = initialize_run_logger(
                runtime_context, logging_builder=builder, file_logging=file_logging
            )
            if recorder is not None:
                recorder.attach_presenter(
                    StepPresenter(backend, RunTrace(recorder.storage, runtime_context.run_id))
                )
            stack.enter_context(bind_logger_backend(backend, context=runtime_context))
            yield SimpleNamespace(
                run_id=runtime_context.run_id,
                recorder=recorder,
                logger_backend=backend,
                log=get_logger(backend, __name__),
                trace_mode=trace_mode,
                trace_dir=trace_context.trace_dir if trace_context is not None else None,
            )

    @property
    def phase(self) -> RunPhase:
        return self._phase

    @property
    def outcome(self) -> ApplicationRunOutcome:
        if self._outcome is None:
            raise RuntimeError("Application Run has no terminal outcome")
        return self._outcome

    @property
    def result(self) -> JSONValue:
        return copy_json_value(self._result, field_name="application result")

    @property
    def answer_present(self) -> bool:
        if self._invocation is not None:
            return self._invocation.answer_present
        return self._result is not None

    @property
    def error(self) -> BaseException | None:
        return self._error

    @property
    def error_message(self) -> str | None:
        if self._error is None:
            return None
        message = str(self._error)
        if message:
            return message
        if isinstance(self._error, KeyboardInterrupt):
            return "run interrupted"
        return type(self._error).__name__

    @property
    def resumable(self) -> bool:
        return self._resumable

    @property
    def goal(self) -> dict[str, object] | None:
        return None if self._goal is None else dict(self._goal)

    def observe_runtime_event(self, event: RuntimeEvent) -> None:
        """Retain one ordered runtime-neutral event for durable Run evidence."""

        if not isinstance(event, RuntimeEvent):
            raise TypeError("runtime event must be a RuntimeEvent")
        with self._runtime_events_lock:
            self._runtime_events.append(event)

    def runtime_events_snapshot(self) -> tuple[RuntimeEvent, ...]:
        """Return the runtime event stream observed so far."""

        with self._runtime_events_lock:
            return tuple(self._runtime_events)

    def register_batch_record(self, runtime_context: Any, batch_id: str) -> None:
        """Aggregate persisted batch references under the Application owner.

        Invocation threads persist their own records. Only this lifecycle
        performs the shared reference read/modify/write operation.
        """
        with self._batch_records_lock:
            runtime_context.read_batch_record(batch_id)
            manifest = json.loads(runtime_context.read_run_file(runtime_context.manifest_path))
            if not isinstance(manifest, dict):
                raise ValueError("Run manifest must contain a JSON object")
            references = manifest.get("worker_batches", [])
            if not isinstance(references, list):
                raise ValueError("Run worker_batches must be a list")
            reference = {
                "batch_id": batch_id,
                "record": runtime_context.batch_record_path(batch_id).relative_to(runtime_context.run_dir).as_posix(),
            }
            for existing in references:
                if not isinstance(existing, dict):
                    raise ValueError("Run worker_batches entries must be objects")
                if existing.get("batch_id") == batch_id:
                    if existing != reference:
                        raise ValueError("Batch reference conflicts with its canonical identity")
                    return
            runtime_context.update_manifest(worker_batches=[*references, reference])

    def report_agent_invocation(
        self,
        *,
        coordinator: Any | None,
        runtime_result: AgentRuntimeResult | None,
        result: object | None,
        answer_present: bool,
        error: BaseException | None,
        goal: Mapping[str, object] | None,
    ) -> None:
        """Capture the root Agent's final in-memory state without committing it."""

        if self._invocation is not None:
            raise RuntimeError("Application Run Agent invocation was already reported")
        self._invocation = _AgentInvocation(
            coordinator=coordinator,
            runtime_result=runtime_result,
            result=copy_json_value(result, field_name="application result"),
            answer_present=answer_present,
            error=error,
        )
        if runtime_result is not None:
            with self._runtime_events_lock:
                for event in runtime_result.events:
                    if event not in self._runtime_events:
                        self._runtime_events.append(event)
        if goal is not None:
            self._goal = dict(goal)

    def settle_reported_agent_invocation(self) -> None:
        """Settle a standalone Agent invocation from its captured return state."""

        invocation = self._invocation
        if invocation is None:
            raise RuntimeError("Application Run Agent invocation was not reported")
        if invocation.error is None:
            self.complete_execution(invocation.result)
        else:
            self.fail_execution(invocation.error)

    def enter_execution(self) -> None:
        if self._phase != "initialization":
            raise RuntimeError(f"Application Run cannot enter execution from {self._phase}")
        self._phase = "execution"

    def complete_execution(self, result: object | None) -> None:
        if self._phase != "execution":
            raise RuntimeError(f"Application Run cannot complete execution from {self._phase}")
        self._result = copy_json_value(result, field_name="application result")
        self._error = None
        self._outcome = "completed"
        self._phase = "finalization"

    def fail_execution(self, error: BaseException) -> None:
        if self._phase not in {"initialization", "execution"}:
            raise RuntimeError(f"Application Run cannot fail execution from {self._phase}")
        self._error = error
        self._outcome = self.outcome_for(error)

    def fail_finalization(self, error: BaseException) -> None:
        if self._phase not in {"execution", "finalization"}:
            raise RuntimeError(f"Application Run cannot fail finalization from {self._phase}")
        self._phase = "finalization"
        self._error = error
        self._outcome = self.outcome_for(error)

    def enter_cleanup(self) -> None:
        self._phase = "cleanup"

    def fail_cleanup(self, error: BaseException) -> None:
        self._phase = "cleanup"
        self._error = error
        self._outcome = self.outcome_for(error)

    @staticmethod
    def outcome_for(error: BaseException | None) -> ApplicationRunOutcome:
        if error is None:
            return "completed"
        if isinstance(error, KeyboardInterrupt):
            return "interrupted"
        return "failed"

    def commit_checkpoint(
        self,
        *,
        checkpoint_manager: CheckpointManager | None,
        task_id: str,
    ) -> None:
        """Commit a terminal Agent checkpoint once for each settled outcome.

        A real RoleDrivenAgent reports its coordinator and runtime memory.  A
        different Supervisor implementation may only return or raise; in that
        case the Run still owns and records the task-tree terminal state.
        """

        outcome = self.outcome
        error_message = self.error_message
        result = self.result if outcome == "completed" else None
        if self._checkpoint_outcome == outcome or checkpoint_manager is None:
            return

        invocation = self._invocation
        if (
            invocation is not None
            and invocation.coordinator is not None
            and invocation.runtime_result is not None
            and invocation.runtime_result.checkpoint is not None
        ):
            invocation.coordinator.save_runtime_checkpoint(
                invocation.runtime_result.checkpoint,
                outcome,
                result=result if outcome == "completed" else None,
                error=error_message,
            )
        else:
            checkpoint_manager.record_task_status_changed(
                task_id,
                outcome,
                result=result if outcome == "completed" else None,
                error=error_message,
            )
        self._checkpoint_outcome = outcome

    def finalize_run(self, finalization: ApplicationRunFinalization) -> None:
        """Commit checkpoint, evidence, manifest, and optional success cleanup."""

        try:
            goal_snapshot = self.goal
            if goal_snapshot is not None:
                finalization.manifest_updates["goal"] = goal_snapshot
            self.commit_checkpoint(
                checkpoint_manager=finalization.checkpoint_manager,
                task_id=finalization.task_id,
            )
            if self.outcome == "interrupted":
                self._validate_resumable_checkpoint(finalization)

            if self.outcome == "completed":
                _persist_run_observability(
                    finalization.runtime_context,
                    finalization.checkpoint_manager,
                    finalization.task_id,
                    result=self.result,
                    has_result=True,
                    event_start_offset=finalization.event_start_offset,
                    runtime_events=self.runtime_events_snapshot(),
                    trace_enabled=self._trace_enabled,
                    manifest_updates=finalization.manifest_updates,
                )
            else:
                try:
                    _persist_run_observability(
                        finalization.runtime_context,
                        finalization.checkpoint_manager,
                        finalization.task_id,
                        result=None,
                        has_result=False,
                        event_start_offset=finalization.event_start_offset,
                        runtime_events=self.runtime_events_snapshot(),
                        trace_enabled=self._trace_enabled,
                        manifest_updates=finalization.manifest_updates,
                    )
                except Exception as exc:
                    if self.error is not None:
                        self.retain_secondary_errors(self.error, [ApplicationRunSecondaryError("observability", exc)])
                    finalization.log.warning(
                        "Failed to persist Run observability: %s",
                        exc,
                    )

            manifest_updates = {
                "status": self.outcome,
                "ended_at": datetime.now().astimezone().isoformat(),
                **finalization.manifest_updates,
            }
            if self.error_message:
                manifest_updates["error"] = self.error_message
            try:
                finalization.runtime_context.update_manifest(**manifest_updates)
            except Exception as exc:
                if self.outcome == "completed":
                    raise
                if self.error is not None:
                    self.retain_secondary_errors(self.error, [ApplicationRunSecondaryError("manifest", exc)])
                finalization.log.warning(
                    "Failed to persist terminal manifest: %s",
                    exc,
                )

            if self.outcome == "completed" and self.answer_present and finalization.record_final_answer is not None:
                finalization.record_final_answer(self.result)

            if (
                self.outcome == "completed"
                and finalization.cleanup_on_success
                and finalization.checkpoint_manager is not None
            ):
                try:
                    tree = finalization.checkpoint_manager.load_task_tree_projection(
                        finalization.task_id,
                        max_bytes=finalization.task_tree_cleanup_max_bytes,
                    )
                    if tree and tree.get("status") == "completed":
                        self._checkpoint_deletion_started = True
                        if finalization.checkpoint_manager.delete_task(
                            finalization.task_id
                        ):
                            finalization.log.info(
                                "Cleaned up checkpoint for completed task %s",
                                finalization.task_id,
                            )
                except Exception:
                    pass
        except BaseException as exc:
            self.fail_finalization(exc)
            if (
                finalization.checkpoint_manager is not None
                and not self._checkpoint_deletion_started
            ):
                if isinstance(exc, KeyboardInterrupt):
                    try:
                        finalization.runtime_context.validate_checkpoint_path(
                            require_exists=True,
                        )
                        self.commit_checkpoint(
                            checkpoint_manager=finalization.checkpoint_manager,
                            task_id=finalization.task_id,
                        )
                        self._resumable = True
                    except Exception as checkpoint_exc:
                        finalization.log.warning(
                            "Failed to reopen checkpoint after finalization interruption: %s",
                            checkpoint_exc,
                        )
                else:
                    self.commit_checkpoint(
                        checkpoint_manager=finalization.checkpoint_manager,
                        task_id=finalization.task_id,
                    )
            raise

    def persist_uncaught_failure(
        self,
        *,
        runtime_context: Any,
        manifest_initialized: bool,
        manifest_updates: Mapping[str, Any],
        error: BaseException,
    ) -> BaseException:
        """Persist terminal evidence and preserve the first control signal."""

        if self._phase == "cleanup":
            self.fail_cleanup(error)
        elif self._phase == "finalization":
            if self._error is not error:
                self.fail_finalization(error)
        else:
            self.fail_execution(error)
        if not manifest_initialized:
            return error
        try:
            runtime_context.update_manifest(
                **manifest_updates,
                status=self.outcome,
                ended_at=datetime.now().astimezone().isoformat(),
                error=self.error_message,
            )
        except BaseException as exc:
            if isinstance(error, Exception) and not isinstance(exc, Exception):
                # This is the first control signal, so it remains observable
                # while retaining the ordinary failure that preceded it.
                self.retain_secondary_errors(exc, [ApplicationRunSecondaryError(self.phase, error)])
                self._error = exc
                self._outcome = self.outcome_for(exc)
                return exc
            self.retain_secondary_errors(error, [ApplicationRunSecondaryError("manifest", exc)])
        return error

    def _validate_resumable_checkpoint(
        self,
        finalization: ApplicationRunFinalization,
    ) -> None:
        if finalization.checkpoint_manager is None:
            return
        try:
            finalization.runtime_context.validate_checkpoint_path(
                require_exists=True,
            )
            self._resumable = True
        except Exception as checkpoint_exc:
            finalization.log.warning(
                "Failed to persist resumable checkpoint: %s",
                checkpoint_exc,
            )

    def close_execution_resources(
        self,
        *,
        supervisor: Any | None,
        heartbeat: Any | None,
        file_history: Any | None,
        log: Any,
        coordinator: Any | None = None,
    ) -> None:
        """Close all resources scoped to active Agent execution; preserve failures."""

        errors: list[BaseException] = []
        def close(callback):
            try:
                callback()
            except BaseException as exc:
                errors.append(exc)
        from agentloom.execution.resources import close_run_resources
        close(close_run_resources)
        if heartbeat is not None:
            close(heartbeat.stop)
            close(heartbeat.close)
        mcp_manager = getattr(supervisor, '_mcp_manager', None)
        if mcp_manager is not None:
            close(mcp_manager.disconnect_all)
        if file_history is not None:
            close(file_history.close)
        target = coordinator
        if target is None and self._invocation is not None:
            target = self._invocation.coordinator
        if target is not None:
            close(lambda: self.close_agent_coordinator(target))
        if errors:
            primary = errors[0]
            for extra in errors[1:]:
                primary.add_note(f'Additional execution cleanup failure: {type(extra).__name__}: {extra}')
            self.fail_cleanup(primary)
            raise primary

    def close_agent_coordinator(self, coordinator: Any | None = None) -> None:
        """Deactivate the reported coordinator through one teardown path."""

        target = coordinator
        if target is None and self._invocation is not None:
            target = self._invocation.coordinator
        if target is None:
            return
        from agentloom.execution.checkpoint.coordinator import CheckpointCoordinator

        try:
            CheckpointCoordinator.deactivate(target)
        except BaseException as exc:
            self.fail_cleanup(exc)
            raise

    def close_resources(self, resources: ApplicationRunResources) -> None:
        """Close execution and checkpoint resources without leaking either side."""

        execution_cleanup_error: BaseException | None = None
        try:
            self.close_execution_resources(
                supervisor=resources.supervisor,
                heartbeat=resources.heartbeat,
                file_history=resources.file_history,
                log=resources.log,
                coordinator=resources.coordinator,
            )
        except BaseException as exc:
            execution_cleanup_error = exc
        try:
            self.close_checkpoint_resources(
                task_lease=resources.task_lease,
                checkpoint_manager=resources.checkpoint_manager,
            )
        except BaseException as exc:
            if execution_cleanup_error is None:
                raise
            execution_cleanup_error.add_note(
                f"Checkpoint resource cleanup also failed: {exc}"
            )
        if execution_cleanup_error is not None:
            raise execution_cleanup_error

    def close_checkpoint_resources(
        self,
        *,
        task_lease: Any | None,
        checkpoint_manager: CheckpointManager | None,
    ) -> None:
        """Release checkpoint resources while preserving the primary error."""

        task_lease_error: BaseException | None = None
        if task_lease is not None:
            try:
                task_lease.release()
            except BaseException as exc:
                self.enter_cleanup()
                task_lease_error = exc
        if checkpoint_manager is not None:
            try:
                checkpoint_manager.close()
            except BaseException as exc:
                self.enter_cleanup()
                if task_lease_error is None:
                    raise
                task_lease_error.add_note(f"Checkpoint manager close also failed: {exc}")
        if task_lease_error is not None:
            raise task_lease_error

    def release_run_lease(self, run_lease: Any | None, *, original_error: BaseException | None = None) -> None:
        if run_lease is None:
            return
        try:
            run_lease.release()
        except BaseException as exc:
            self.enter_cleanup()
            if original_error is not None and not isinstance(original_error, Exception):
                self.retain_secondary_errors(original_error, [ApplicationRunSecondaryError("run_lease", exc)])
                raise original_error from None
            raise


def _persist_run_observability(
    runtime_context: Any,
    checkpoint_manager: CheckpointManager | None,
    task_id: str,
    *,
    result: JSONValue,
    has_result: bool,
    event_start_offset: int | None,
    runtime_events: tuple[RuntimeEvent, ...] = (),
    trace_enabled: bool = True,
    manifest_updates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Copy terminal task evidence into the immutable Run directory."""

    if manifest_updates is None:
        manifest_updates = {}
    if has_result:
        rendered_result = (
            result
            if isinstance(result, str)
            else json.dumps(result, ensure_ascii=False, indent=2)
        )
        result_artifact = runtime_context.artifacts_dir / "result.txt"
        runtime_context.atomic_write_run_file(result_artifact, rendered_result)
        manifest_updates.update(
            result_artifact="artifacts/result.txt",
            result_size=len(rendered_result.encode("utf-8")),
        )
        # Recovery must distinguish a JSON null from absent output, and a
        # string containing JSON from an object. The human-readable artifact
        # remains available to existing consumers.
        runtime_context.atomic_write_run_file(
            runtime_context.artifacts_dir / "result.json",
            json.dumps(result, ensure_ascii=False, allow_nan=False),
        )
        manifest_updates["result_json_artifact"] = "artifacts/result.json"

    if runtime_events:
        runtime_event_size = runtime_context.atomic_write_run_file_chunks(
            runtime_context.audit_dir / "runtime_events.jsonl",
            _runtime_event_chunks(runtime_events, trace_enabled=trace_enabled),
        )
        manifest_updates.update(
            runtime_events_artifact="audit/runtime_events.jsonl",
            runtime_events_count=len(runtime_events),
            runtime_events_size=runtime_event_size,
        )

    if checkpoint_manager is None:
        return manifest_updates

    goal = checkpoint_manager.load_goal(task_id)
    if goal is not None:
        runtime_context.atomic_write_run_file(
            runtime_context.audit_dir / "goal.json",
            json.dumps(
                goal,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        manifest_updates.update(
            goal=goal,
            goal_artifact="audit/goal.json",
        )

    if not trace_enabled:
        return manifest_updates

    try:
        runtime_context.atomic_write_run_file_chunks(
            runtime_context.audit_dir / "task_tree.json",
            _checkpoint_file_chunks(
                checkpoint_manager,
                task_id,
                relative_path="task_tree.json",
            ),
        )
    except FileNotFoundError:
        pass
    else:
        manifest_updates["task_tree_artifact"] = "audit/task_tree.json"

    if event_start_offset is not None:
        event_stats = {"count": 0, "complete": True}
        event_size = runtime_context.atomic_write_run_file_chunks(
            runtime_context.audit_dir / "task_events.jsonl",
            _run_event_chunks(
                checkpoint_manager,
                task_id,
                start_offset=event_start_offset,
                stats=event_stats,
            ),
        )
        manifest_updates.update(
            task_events_artifact="audit/task_events.jsonl",
            task_events_run_id=runtime_context.run_id,
            task_events_count=event_stats["count"],
            task_events_size=event_size,
            task_events_complete=event_stats["complete"],
        )
    return manifest_updates


def _runtime_event_details(event: RuntimeEvent) -> dict[str, Any]:
    """Keep execution metadata, without another copy of Model or Tool bodies."""
    common = {"instance_id", "hook_run_id", "local_run_id", "root_run_id", "attempt_id", "sequence", "root_agent"}
    by_kind = {
        "run": {"phase", "state", "status"},
        "model": {"phase", "item_count", "response_id", "attempt", "steps", "max_steps"},
        "tool": {"call_id", "name", "tool_name", "status", "owner", "provider"},
        "checkpoint": {"progress"},
        "usage": {"input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "reasoning_tokens", "usage_complete"},
        "terminal": {"state", "category", "retryable", "steps", "max_steps"},
    }
    details = {key: value for key, value in event.details.items()
               if key in common | by_kind.get(event.kind, set())
               and (value is None or isinstance(value, (str, bool, int, float)))}
    record = event.details.get("record")
    if event.kind == "tool" and isinstance(record, Mapping):
        fields = {"call_id", "tool_name", "status", "started_at", "ended_at"}
        safe_record = {key: value for key, value in record.items() if key in fields
                       and (value is None or isinstance(value, (str, bool, int, float)))}
        error = record.get("error")
        if isinstance(error, Mapping):
            safe_record["error"] = {key: value for key, value in error.items()
                                    if key in {"kind", "stage", "category", "retryable"}
                                    and (value is None or isinstance(value, (str, bool, int, float)))}
        details["record"] = safe_record
    return details


def _runtime_event_chunks(events: tuple[RuntimeEvent, ...], *, trace_enabled: bool = True):
    for event in events:
        yield (
            json.dumps(
                {
                    "kind": event.kind,
                    "timestamp": event.timestamp,
                    "application_id": event.application_id,
                    "task_id": event.task_id,
                    "run_id": event.run_id,
                    "details": dict(event.details) if trace_enabled else _runtime_event_details(event),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        )


def _task_events_size(
    checkpoint_manager: CheckpointManager,
    task_id: str,
) -> int:
    try:
        with checkpoint_manager.task_storage(task_id) as storage:
            return storage.stat_file("task_events.jsonl").st_size
    except (FileNotFoundError, OSError, RuntimeError):
        return 0


def _run_event_chunks(
    checkpoint_manager: CheckpointManager,
    task_id: str,
    *,
    start_offset: int,
    stats: dict[str, Any],
):
    with checkpoint_manager.task_storage(task_id) as storage:
        try:
            with storage.open_binary_reader("task_events.jsonl") as stream:
                size = os.fstat(stream.fileno()).st_size
                if start_offset > size:
                    stats["complete"] = False
                    return
                stream.seek(start_offset)
                line_has_content = False
                while True:
                    chunk = stream.read(_RUN_ARTIFACT_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    segments = chunk.split(b"\n")
                    for segment in segments[:-1]:
                        if line_has_content or segment.strip():
                            stats["count"] += 1
                        line_has_content = False
                    if segments[-1].strip():
                        line_has_content = True
                    yield chunk
                if line_has_content:
                    stats["count"] += 1
        except FileNotFoundError:
            stats["complete"] = False


def _checkpoint_file_chunks(
    checkpoint_manager: CheckpointManager,
    task_id: str,
    *,
    relative_path: str,
):
    """Stream one maintained checkpoint projection without replaying events."""

    with checkpoint_manager.task_storage(task_id) as storage:
        with storage.open_binary_reader(relative_path) as stream:
            while True:
                chunk = stream.read(_RUN_ARTIFACT_COPY_CHUNK_BYTES)
                if not chunk:
                    return
                yield chunk
