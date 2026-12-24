"""
One-liner Application Runner.

Provides ``run_app`` – a single-call entry point that boots a
:class:`YamlConfiguredSupervisorAgent` from a YAML path and executes it.

Usage (Python API)::

    from agentloom.app.runner import run_app

    result = run_app("applications/<app>/workflows/<agent>.yaml")

Usage (CLI)::

    loom run applications/<app>/workflows/<agent>.yaml
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentloom.app.application import Application, _system_settings
from agentloom.app.definition import (
    inspect_supervisor_definition,
    prepare_application_definition,
)
from agentloom.app.factory import (
    YamlAgentFactory,
    YamlConfiguredSupervisorAgent,
)
from agentloom.app.lifecycle import (
    ApplicationRunFinalization,
    ApplicationRunLifecycle,
    ApplicationRunResources,
    _run_event_chunks,  # noqa: F401 - public compatibility re-export
    _task_events_size,
)
from agentloom.app.readiness import (
    validate_required_yaml_fields,  # noqa: F401 - public compatibility re-export
    validate_runtime_agent_config,  # noqa: F401 - public compatibility re-export
)
from agentloom.app.revision import agent_definition_revision, application_revision
from agentloom.app.run import (
    ApplicationRunError,
    ApplicationRunInterrupted,
    ApplicationRunResult,
    RunEvent,
    RunEventSink,
    RunInfo,
    RunLifecycleEvent,
    RunRejectedEvent,
    RunRejection,
)
from agentloom.config import C, build_effective_agent_config, get_config
from agentloom.config.config import bind_config, fresh_invocation_config
from agentloom.config.paths import configuration_root
from agentloom.execution import (
    generate_runtime_id,
    resolve_application_id,
    resolve_runtime_home,
)
from agentloom.execution.agent_runtime import JSONValue
from agentloom.execution.checkpoint import CheckpointManager
from agentloom.execution.checkpoint.file_history import FileHistoryManager
from agentloom.execution.goal import normalize_goal_config
from agentloom.execution.heartbeat import SupervisorHeartbeat
from agentloom.execution.logging import (
    AgentLoomLogLevel,
    LoggingConfigBuilder,
    get_logger,
)
from agentloom.execution.trace_export import TraceExporter

_TASK_TREE_CLEANUP_MAX_BYTES = 1024 * 1024


def _run_info(runtime_context: Any, log_path: Path | None, *, trace_mode: str = "full") -> RunInfo:
    """Build the immutable public view of an internal RuntimeContext."""

    return RunInfo(
        application_id=runtime_context.application_id,
        task_id=runtime_context.task_id,
        run_id=runtime_context.run_id,
        run_dir=runtime_context.run_dir.absolute(),
        manifest_path=runtime_context.manifest_path.absolute(),
        log_path=log_path.absolute() if log_path is not None else None,
        trace_dir=runtime_context.trace_dir.absolute() if trace_mode == "full" else None,
    )


def _configured_run_log_path(runtime_context: Any, logger_backend: Any) -> Path | None:
    """Return only the canonical file path configured on this run's backend."""

    console = getattr(logger_backend, "console", None)
    raw_path = getattr(console, "log_file_path", None)
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    configured_path = Path(raw_path).expanduser().absolute()
    canonical_path = runtime_context.log_path.absolute()
    return canonical_path if configured_path == canonical_path else None


def _verify_resume_context_refs(runtime_context: Any, tree: dict, recorder: Any) -> None:
    """Verify retained references without creating a Trace for an off attempt."""
    from dataclasses import replace

    from agentloom.execution.observability import RunTrace
    from agentloom.execution.storage import SecureDirectory

    if recorder is not None:
        RunTrace(recorder.storage, runtime_context.run_id).verify_committed_context_refs()
        return
    attempts = tree.get("runs")
    if not isinstance(attempts, list) or not attempts:
        raise ValueError("Cannot resume with Trace disabled: prior Run metadata is unavailable")
    traced = []
    for attempt in attempts:
        if not isinstance(attempt, dict) or not isinstance(attempt.get("run_id"), str):
            raise ValueError("Cannot resume with Trace disabled: invalid prior Run identity")
        previous = replace(runtime_context, run_id=attempt["run_id"])
        try:
            with SecureDirectory(previous.run_dir, create=False) as storage:
                manifest = storage.read_json("manifest.json")
        except (OSError, ValueError) as exc:
            raise ValueError("Cannot resume with Trace disabled: prior Run manifest is unavailable") from exc
        if (manifest.get("application_id"), manifest.get("task_id"), manifest.get("run_id")) != (
                previous.application_id, previous.task_id, previous.run_id):
            raise ValueError("Cannot resume with Trace disabled: prior Run manifest identity changed")
        if manifest.get("trace") == {"mode": "full", "persisted": True}:
            traced.append(previous.run_id)
        elif manifest.get("trace") != {"mode": "off", "persisted": False}:
            raise ValueError("Cannot resume with Trace disabled: prior Trace metadata is unavailable")
    if traced:
        try:
            storage = SecureDirectory(runtime_context.trace_dir, create=False)
        except OSError as exc:
            raise ValueError("Cannot resume with Trace disabled: prior Trace is unavailable") from exc
        with RunTrace(storage, runtime_context.run_id) as trace:
            for prior_run_id in traced:
                if not RunTrace(storage, prior_run_id).events():
                    raise ValueError("Cannot resume with Trace disabled: prior Trace events are unavailable")
            trace.verify_committed_context_refs()


def _emit_lifecycle_event(
    event_sink: RunEventSink | None,
    event: RunEvent,
) -> None:
    """Ignore ordinary observer failures while preserving process-control signals."""

    if event_sink is None:
        return
    try:
        event_sink(event)
    except Exception:
        return


def _emit_preflight_rejection(
    event_sink: RunEventSink | None,
    error: BaseException,
) -> None:
    _emit_lifecycle_event(
        event_sink,
        RunRejectedEvent(
            occurred_at=datetime.now().astimezone(),
            error=RunRejection(
                kind=type(error).__name__,
                message=str(error),
            ),
        ),
    )


def _events_for_run(events: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
    """Project a cumulative checkpoint log onto one concrete Run attempt."""

    projected: list[dict[str, Any]] = []
    preamble: list[dict[str, Any]] = []
    current_run_id: str | None = None
    saw_run_marker = False
    selected_started = False
    for event in events:
        event_type = event.get("type")
        if event_type in {"run_started", "run_resumed"}:
            marker = event.get("run_id")
            marker_run_id = marker if isinstance(marker, str) else None
            if selected_started and marker_run_id != run_id:
                break
            if marker_run_id == run_id:
                if not saw_run_marker and event_type == "run_started":
                    projected.extend(preamble)
                projected.append(event)
                selected_started = True
            current_run_id = marker_run_id
            saw_run_marker = True
            continue

        explicit = event.get("run_id")
        explicit_run_id = explicit if isinstance(explicit, str) else None
        tree = event.get("tree")
        if (
            explicit_run_id is None
            and isinstance(tree, dict)
            and isinstance(tree.get("run_id"), str)
        ):
            explicit_run_id = tree["run_id"]
        if selected_started:
            if current_run_id == run_id and explicit_run_id in {None, run_id}:
                projected.append(event)
            continue
        if not saw_run_marker:
            if explicit_run_id == run_id:
                projected.append(event)
            elif explicit_run_id is None:
                preamble.append(event)
    return projected


def _checkpoint_age_seconds(created_at: Any) -> float:
    """Return checkpoint age in UTC, rejecting ambiguous lifecycle anchors."""

    if not isinstance(created_at, str) or not created_at.strip():
        raise ValueError("checkpoint created_at is missing")
    try:
        parsed = datetime.fromisoformat(created_at.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("checkpoint created_at is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("checkpoint created_at must include a timezone offset")
    return (datetime.now(UTC) - parsed.astimezone(UTC)).total_seconds()


def _resolve_yaml_path(yaml_path: str | Path) -> Path:
    """Resolve a YAML path to an absolute path.

    Accepts either:
    - An absolute path (returned as-is after validation).
    - A relative path such as ``applications/ai_quality_analysis/workflows/code_review_agent.yaml``
      which is resolved against the project root (``C.agent_root``).

    Raises:
        FileNotFoundError: When the resolved path does not exist.
    """
    path = Path(yaml_path)
    if not path.is_absolute():
        path = Path(C.agent_root) / path

    path = path.resolve()
    if not path.exists():
        raise FileNotFoundError(f"YAML configuration file not found: {path}")
    return path


def execute_app(
    yaml_path: str | Path,
    resume_task_id: str | None = None,
    file_logging: bool | None = None,
    *,
    event_sink: RunEventSink | None = None,
    trace_exporter: TraceExporter | None = None,
    require_valid_supervisor_target: bool = False,
    harness_resume_id: str | None = None,
    stop_token: Any = None,
) -> ApplicationRunResult:
    """Execute against current configuration, pinned for the lifetime of the Run."""
    return _execute_invocation(yaml_path, resume_task_id, file_logging,
        event_sink=event_sink, trace_exporter=trace_exporter,
        require_valid_supervisor_target=require_valid_supervisor_target,
        harness_resume_id=harness_resume_id, stop_token=stop_token)


def _execute_app_once(yaml_path, resume_task_id=None, file_logging=None, *,
                      event_sink=None, trace_exporter=None,
                      require_valid_supervisor_target=False):
    """Use the existing complete lifecycle without starting another experiment."""
    return _execute_invocation(yaml_path, resume_task_id, file_logging,
        event_sink=event_sink, trace_exporter=trace_exporter,
        require_valid_supervisor_target=require_valid_supervisor_target,
        dispatch_harnessing=False)


def _execute_invocation(yaml_path, resume_task_id=None, file_logging=None, *,
                        event_sink=None, trace_exporter=None,
                        require_valid_supervisor_target=False,
                        harness_resume_id=None, stop_token=None,
                        dispatch_harnessing=True):
    try:
        from agentloom.app.harnessing.binding import trial_config

        invocation_config = fresh_invocation_config(get_config())
        invocation_config = trial_config(invocation_config)
    except BaseException as exc:
        _emit_preflight_rejection(event_sink, exc)
        raise
    from agentloom.execution.trace import ExplicitExecutionContext
    root_context = ExplicitExecutionContext(None, None, None, None, None, None, None, None, None, None)
    with bind_config(invocation_config), ApplicationRunLifecycle.isolate_root_services(root_context):
        from agentloom.app.harnessing.models import current_trial_context
        if dispatch_harnessing and current_trial_context() is None:
            from agentloom.app.harnessing.supervisor import dispatch_supervisor
            from agentloom.app.harnessing.supervisor import HarnessingApplicationError
            try:
                dispatched = dispatch_supervisor(
                    yaml_path, resume_task_id=resume_task_id,
                    file_logging=file_logging, event_sink=event_sink,
                    trace_exporter=trace_exporter,
                    harness_resume_id=harness_resume_id, stop_token=stop_token,
                )
            except HarnessingApplicationError:
                raise
            except BaseException as exc:
                _emit_preflight_rejection(event_sink, exc)
                raise
            if dispatched is not None:
                return dispatched
        return _execute_app(
            yaml_path,
            resume_task_id,
            file_logging,
            event_sink=event_sink,
            trace_exporter=trace_exporter,
            require_valid_supervisor_target=require_valid_supervisor_target,
        )


def _execute_app(
    yaml_path: str | Path,
    resume_task_id: str | None = None,
    file_logging: bool | None = None,
    *,
    event_sink: RunEventSink | None = None,
    trace_exporter: TraceExporter | None = None,
    require_valid_supervisor_target: bool = False,
) -> ApplicationRunResult:
    """Execute one Application and return its output plus canonical run receipt.

    Configuration errors are rejected before a run is allocated. Once a run
    exists, failures carry the same immutable RunInfo as lifecycle events.
    """

    try:
        validated_application_id: str | None = None
        definition_snapshot_revision: str | None = None
        if require_valid_supervisor_target:
            inspection = inspect_supervisor_definition(
                Path(C.agent_root),
                str(yaml_path),
                base_config=get_config(),
            )
            if inspection.errors:
                raise ValueError("\n".join(inspection.errors))
            resolved_path = inspection.path
            if inspection.prepared_definition is None:
                raise ValueError(
                    "Supervisor target did not produce a prepared definition"
                )
            config = inspection.prepared_definition
            validated_application_id = inspection.application_id
            definition_snapshot_revision = inspection.definition_snapshot_revision
        else:
            resolved_path = _resolve_yaml_path(yaml_path)
            config = YamlAgentFactory._load_config_from_file(resolved_path)
            config = prepare_application_definition(
                Path(C.agent_root),
                resolved_path,
                config,
                base_config=get_config(),
            )
        effective_config = build_effective_agent_config(
            config,
            source_name=str(config.get("_yaml_file_path") or resolved_path),
        )

        application_root = configuration_root(resolved_path, C.agent_root)
        snapshot = config.get('_effective_agent_config_snapshot')
        captured_application = next(
            ({**layer.data, **layer.catalog} for layer in snapshot.layers if layer.name == "application_system"), {}
        ) if snapshot else {}
        application_config, _ = _system_settings(get_config(), application_root, captured_application)

        checkpoint_config = effective_config.get("checkpoint", {})
        from agentloom.config.redaction import redaction_enabled

        effective_redaction = redaction_enabled(effective_config)
        if not isinstance(checkpoint_config, dict):
            checkpoint_config = {}
        ckpt_enabled = checkpoint_config.get("enabled", True)
        heartbeat_interval = checkpoint_config.get("heartbeat_interval", 5.0)
        cleanup_on_success = checkpoint_config.get("cleanup_on_success", True)
        max_resume_age = checkpoint_config.get("max_resume_age", 604800)
        LoggingConfigBuilder().apply_mapping(
            effective_config.get("logging", {}),
            source="effective logging config",
        )

        agent_name = config["name"]
        configured_task = config["task"]
        effective_task = configured_task if isinstance(configured_task, str) else configured_task[0]
        task_text = (
            configured_task
            if isinstance(configured_task, str)
            else json.dumps(configured_task, ensure_ascii=False, separators=(",", ":"))
        )
        application_id = validated_application_id or resolve_application_id(
            config,
            resolved_path,
            agent_root=C.agent_root,
        )
        running_revision = application_revision(
            Path(C.agent_root) / "applications" / Path(*application_id.split("/"))
        )
        task_definition_revision = definition_snapshot_revision or agent_definition_revision(config)
        runtime_home = resolve_runtime_home(effective_config, agent_root=C.agent_root)
        is_resume = resume_task_id is not None
        task_id = resume_task_id or generate_runtime_id("task")
        run_id = generate_runtime_id("run")
        started_at = datetime.now().astimezone()
        runtime_context = runtime_home.context(
            application_id=application_id,
            task_id=task_id,
            run_id=run_id,
        )
        trace_mode = str(effective_config.get("runtime", {}).get("trace", {}).get("mode", "full"))
        public_run = _run_info(runtime_context, None, trace_mode=trace_mode)
    except BaseException as exc:
        _emit_preflight_rejection(event_sink, exc)
        raise
    started_emitted = False
    manifest_initialized = False
    lifecycle = ApplicationRunLifecycle()
    log = None
    durable_manifest_updates: dict[str, Any] = {}

    def emit_started() -> None:
        nonlocal started_emitted
        if started_emitted:
            return
        started_emitted = True
        _emit_lifecycle_event(
            event_sink,
            RunLifecycleEvent(
                event="run.started",
                run=public_run,
                occurred_at=datetime.now().astimezone(),
            ),
        )

    run_attempt_lease = None
    checkpoint_mgr: CheckpointManager | None = None
    task_lease: Any | None = None
    heartbeat: SupervisorHeartbeat | None = None
    file_history: FileHistoryManager | None = None
    supervisor: YamlConfiguredSupervisorAgent | None = None
    event_start_offset: int | None = None
    final_answer_presented = False

    try:
        try:
            manifest_metadata = {
                "application_revision": running_revision,
                "redaction": {"enabled": effective_redaction},
                "trace": {"mode": trace_mode, "persisted": trace_mode == "full"},
            }
            if definition_snapshot_revision is not None:
                manifest_metadata["definition_snapshot_revision"] = definition_snapshot_revision
            run_attempt_lease = lifecycle.initialize_run(runtime_context,
                yaml_path=str(resolved_path), agent_name=agent_name, mode="resume" if is_resume else "new",
                task_tree_observation={"enabled": bool(ckpt_enabled), "worker_agents_configured": bool(config.get("worker_agents"))},
                **manifest_metadata)
        finally:
            manifest_initialized = runtime_context.manifest_path.is_file()

        with lifecycle.bind_services(runtime_context, effective_config, file_logging=file_logging, trace_exporter=trace_exporter) as services:
            recorder, logger_backend = services.recorder, services.logger_backend
            console = getattr(logger_backend, "console", None)
            final_answer_presented = recorder is not None and console is not None and bool(
                getattr(console, "console_enabled", True)
            ) and isinstance(getattr(logger_backend, "level", None), AgentLoomLogLevel) and (
                logger_backend.level <= AgentLoomLogLevel.INFO
            )
            public_run = _run_info(
                runtime_context,
                _configured_run_log_path(runtime_context, logger_backend),
                trace_mode=services.trace_mode,
            )
            emit_started()

            app = Application(
                project_config=get_config(),
                application_root=application_root,
                application_config=application_config,
                runtime_context=runtime_context,
                lifecycle=lifecycle,
                trace_mode=services.trace_mode,
                logger=logger_backend,
            )
            with app.bind():
                log = get_logger(logger_backend, __name__)
                try:
                    lifecycle.enter_execution()
                    log.info("Loading supervisor config: %s", resolved_path)

                    try:
                        from agentloom.execution.retention import prune_runtime_if_due

                        prune_runtime_if_due(
                            runtime_home.root_dir,
                            effective_config.get("runtime", {}),
                        )
                    except Exception as exc:
                        log.debug("Runtime cleanup skipped: %s", exc)

                    if is_resume and not ckpt_enabled:
                        raise RuntimeError(
                            "Cannot resume: checkpoint is disabled in system.yaml"
                        )
                    if ckpt_enabled:
                        if is_resume:
                            try:
                                runtime_context.validate_checkpoint_path(
                                    require_exists=True,
                                )
                            except FileNotFoundError as exc:
                                raise FileNotFoundError(
                                    "No checkpoint found for "
                                    f"application={application_id}, task_id={task_id}"
                                ) from exc
                        else:
                            runtime_context.prepare_checkpoint()
                        checkpoint_mgr = CheckpointManager(
                            agent_name,
                            checkpoint_dir=runtime_context.checkpoint_dir,
                            run_id=run_id,
                        )
                        task_lease = checkpoint_mgr.task_lease(
                            require_exists=is_resume,
                        )
                        task_lease.acquire()
                        if is_resume:
                            runtime_context.validate_checkpoint_path(
                                require_exists=True,
                            )

                    if checkpoint_mgr is not None:
                        event_start_offset = _task_events_size(checkpoint_mgr, task_id)

                    if is_resume and checkpoint_mgr is not None:
                        tree = checkpoint_mgr.load_task_tree(task_id)
                        if tree is None:
                            raise FileNotFoundError(
                                "No checkpoint found for "
                                f"application={application_id}, task_id={task_id}"
                            )
                        if max_resume_age > 0:
                            try:
                                age = _checkpoint_age_seconds(tree.get("created_at"))
                            except (ValueError, TypeError) as exc:
                                raise FileNotFoundError(
                                    f"Checkpoint {task_id} has invalid created_at"
                                ) from exc
                            if age > max_resume_age:
                                raise FileNotFoundError(
                                    f"Checkpoint {task_id} expired "
                                    f"({age:.0f}s > {max_resume_age}s)"
                                )
                        tree_status = tree.get("status", "unknown")
                        if tree_status == "running":
                            from agentloom.execution.heartbeat.status import detect_crashed_status

                            heartbeat_payload = checkpoint_mgr._read_json(
                                runtime_context.heartbeat_path
                            )
                            if detect_crashed_status(heartbeat_payload) == "crashed":
                                tree_status = "crashed"
                                log.info(
                                    "Detected crashed task "
                                    "(process dead, heartbeat stale)"
                                )
                        resumable_statuses = {
                            "interrupted",
                            "failed",
                            "crashed",
                            "budget_limited",
                        }
                        if tree_status not in resumable_statuses:
                            raise ValueError(
                                f"Checkpoint {task_id} is not resumable "
                                f"(status={tree_status}); start a new task instead"
                            )
                        _verify_resume_context_refs(runtime_context, tree, recorder)
                        persisted_goal = checkpoint_mgr.load_goal(task_id)
                        current_goal = normalize_goal_config(
                            config,
                            source=str(resolved_path),
                        )
                        if persisted_goal is not None and not current_goal.enabled:
                            raise ValueError(
                                "Cannot resume: checkpoint contains an active Goal but "
                                "Goal mode is disabled in YAML"
                            )
                        persisted_task = tree.get("task_text")
                        if persisted_task != task_text:
                            raise ValueError("Cannot resume: YAML task changed since the checkpoint")
                        if tree.get("definition_revision") != task_definition_revision:
                            raise ValueError("Cannot resume: Agent definition or referenced prompt changed")
                        checkpoint_mgr.record_run_resumed(task_id)
                        log.info(
                            "Resuming task %s (status=%s)",
                            task_id,
                            tree_status,
                        )
                    elif checkpoint_mgr is not None:
                        lifecycle.start_task(checkpoint_mgr, task_id, yaml_path=str(resolved_path),
                            agent_name=agent_name, task_text=task_text, definition_revision=task_definition_revision)

                    if checkpoint_mgr is not None:
                        file_history = FileHistoryManager(
                            runtime_context.file_history_dir,
                            storage=checkpoint_mgr.directory_storage(
                                task_id,
                                runtime_context.file_history_dir,
                            ),
                        )
                        if is_resume:
                            try:
                                if file_history.restore_persisted_index():
                                    log.info(
                                        "Restored file history: %d snapshots, "
                                        "%d tracked files",
                                        file_history.snapshot_count,
                                        file_history.tracked_file_count,
                                    )
                            except Exception as exc:
                                log.warning(
                                    "Failed to restore file history: %s",
                                    exc,
                                )

                        heartbeat = SupervisorHeartbeat(
                            path=runtime_context.heartbeat_path,
                            agent_name=agent_name,
                            run_id=run_id,
                            interval=heartbeat_interval,
                            storage=checkpoint_mgr.task_storage(task_id),
                        )
                        heartbeat.start()

                        from agentloom.execution.checkpoint.coordinator import (
                            CheckpointCoordinator as _CC,
                        )

                        _CC.set_pending_heartbeat(heartbeat)
                        _CC.set_pending_file_history(file_history)
                        log.info(
                            "File history manager prepared for pre-edit backups"
                        )

                    supervisor = YamlConfiguredSupervisorAgent(
                        config=config,
                        logger=logger_backend,
                    )

                    log.info("=" * 70)
                    log.info("Application: %s", application_id)
                    log.info("Task ID:     %s", task_id)
                    log.info("Run ID:      %s", run_id)
                    log.info("Mode:        %s", "RESUME" if is_resume else "NEW")
                    log.info("Task: %s", (effective_task or "<none>")[:200])
                    log.info("=" * 70)

                    agent_result = supervisor.run(
                        task_id=task_id,
                        run_id=run_id,
                        checkpoint_manager=checkpoint_mgr,
                        application_lifecycle=lifecycle,
                        resume=is_resume,
                    )
                    log.info("=" * 70)
                    log.info("Execution completed successfully.")
                    log.info("=" * 70)
                    lifecycle.complete_execution(agent_result)
                except KeyboardInterrupt as exc:
                    lifecycle.fail_execution(exc)
                    raise
                except BaseException as exc:
                    lifecycle.fail_execution(exc)
                    if isinstance(exc, Exception):
                        log.error("Execution failed: %s", exc)
                    raise
                finally:
                    lifecycle.finish_root_run(
                        ApplicationRunFinalization(
                            runtime_context=runtime_context,
                            checkpoint_manager=checkpoint_mgr,
                            task_id=task_id,
                            event_start_offset=event_start_offset,
                            manifest_updates=durable_manifest_updates,
                            cleanup_on_success=cleanup_on_success,
                            log=log,
                            task_tree_cleanup_max_bytes=_TASK_TREE_CLEANUP_MAX_BYTES,
                            record_final_answer=recorder.record_final_answer if recorder is not None else None,
                        ),
                        ApplicationRunResources(
                            supervisor=supervisor,
                            heartbeat=heartbeat,
                            file_history=file_history,
                            log=log,
                            task_lease=task_lease,
                            checkpoint_manager=checkpoint_mgr,
                        ),
                        drain=app.close,
                        close_engine=app._close_root_engine,
                    )
        if run_attempt_lease is not None:
            lifecycle.release_run_lease(run_attempt_lease)
            run_attempt_lease = None
        runtime_context.update_manifest(
            cleanup_complete=True, answer_present=lifecycle.answer_present,
        )
    except BaseException as caught:
        terminal_error = caught
        if run_attempt_lease is not None:
            try:
                lifecycle.release_run_lease(run_attempt_lease, original_error=terminal_error)
            except BaseException as cleanup_exc:
                terminal_error = cleanup_exc
            run_attempt_lease = None
        emit_started()
        terminal_error = lifecycle.persist_uncaught_failure(
            runtime_context=runtime_context,
            manifest_initialized=manifest_initialized,
            manifest_updates=durable_manifest_updates,
            error=terminal_error,
        )
        ended_at = datetime.now().astimezone()
        if isinstance(terminal_error, KeyboardInterrupt):
            if log is not None:
                if lifecycle.resumable:
                    log.warning(
                        "Interrupted by user. Checkpoint saved for task_id=%s",
                        task_id,
                    )
                    log.warning(
                        "Resume with: loom run %s --resume %s",
                        yaml_path,
                        task_id,
                    )
                else:
                    log.warning("Interrupted by user; no resumable checkpoint is available")
            interrupted = ApplicationRunInterrupted(
                "Application run interrupted",
                run=public_run,
                phase=lifecycle.phase,
                original_error=terminal_error,
                resumable=lifecycle.resumable,
            )
            _emit_lifecycle_event(
                event_sink,
                RunLifecycleEvent(
                    event="run.interrupted",
                    run=public_run,
                    occurred_at=ended_at,
                    error=str(interrupted),
                    phase=lifecycle.phase,
                    goal=durable_manifest_updates.get("goal"),
                ),
            )
            raise interrupted from terminal_error

        if not isinstance(terminal_error, Exception):
            detail = str(terminal_error)
            message = type(terminal_error).__name__
            if detail:
                message = f"{message}: {detail}"
        elif lifecycle.phase != "execution" or isinstance(
            terminal_error,
            (FileNotFoundError, ValueError),
        ):
            message = str(terminal_error)
        else:
            message = f"Agent execution failed: {terminal_error}"
        failure = ApplicationRunError(
            message,
            run=public_run,
            phase=lifecycle.phase,
            original_error=terminal_error,
        )
        _emit_lifecycle_event(
            event_sink,
            RunLifecycleEvent(
                event="run.failed",
                run=public_run,
                occurred_at=ended_at,
                error=message,
                phase=lifecycle.phase,
                goal=durable_manifest_updates.get("goal"),
            ),
        )
        raise failure from terminal_error
    ended_at = datetime.now().astimezone()
    application_result = ApplicationRunResult(
        output=lifecycle.result,
        run=public_run,
        started_at=started_at,
        ended_at=ended_at,
        goal=durable_manifest_updates.get("goal"),
        final_answer_presented=final_answer_presented,
        answer_present=lifecycle.answer_present,
    )
    _emit_lifecycle_event(
        event_sink,
        RunLifecycleEvent(
            event="run.completed",
            run=public_run,
            occurred_at=ended_at,
            output=lifecycle.result,
            answer_present=lifecycle.answer_present,
            goal=durable_manifest_updates.get("goal"),
        ),
    )
    return application_result


def run_app(
    yaml_path: str | Path,
    resume_task_id: str | None = None,
    file_logging: bool | None = None,
) -> JSONValue:
    """Run one Application and return only its final JSON-compatible output.

    This compatibility entry point intentionally hides the structured receipt.
    Call :func:`execute_app` when the run identity or canonical paths are needed.
    """

    try:
        return execute_app(
            yaml_path,
            resume_task_id=resume_task_id,
            file_logging=file_logging,
        ).output
    except ApplicationRunInterrupted as exc:
        raise exc.original_error from exc
    except ApplicationRunError as exc:
        if exc.phase != "execution" or isinstance(
            exc.original_error,
            (FileNotFoundError, ValueError),
        ) or not isinstance(exc.original_error, Exception):
            raise exc.original_error from exc
        raise RuntimeError(str(exc)) from exc.original_error
