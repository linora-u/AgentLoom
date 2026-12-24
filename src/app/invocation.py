"""One Application Agent invocation and its owned runtime resources."""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from agentloom.config import C
from agentloom.execution import get_current_run_context
from agentloom.execution.agent_runtime import (
    AgentRuntimeRequest,
    AgentRuntimeResult,
    JSONValue,
    RuntimeEvent,
    RuntimeEventSink,
    RuntimeUsage,
    copy_json_value,
    require_runtime_state,
)
from agentloom.execution.goal import goal_continuation_prompt as _goal_continuation_prompt
from agentloom.execution.goal import goal_objective_fingerprint as _goal_objective_fingerprint
from agentloom.execution.hooks import HookEvent, HookRun
from agentloom.execution.trace import (
    bind_explicit_execution_context,
    capture_explicit_execution_context,
    generate_id,
    require_root_run_id,
)
from agentloom.execution.workspace import ensure_workspace_mounted_once

if TYPE_CHECKING:
    from agentloom.app.lifecycle import ApplicationRunLifecycle


_RUNTIME_EVENT_SINK: ContextVar[RuntimeEventSink | None] = ContextVar(
    "agentloom_runtime_event_sink",
    default=None,
)


@contextmanager
def bind_runtime_event_sink(sink: RuntimeEventSink):
    """Bind root event observation without manufacturing a root Agent invocation."""
    token = _RUNTIME_EVENT_SINK.set(sink)
    try:
        yield
    finally:
        _RUNTIME_EVENT_SINK.reset(token)


def task_with_call_data(task: str, call_data: dict[str, Any] | None) -> str:
    """Project schema-declared Worker data into its first configured user turn."""
    if not call_data:
        return task
    data = json.dumps(call_data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{task}\n\nInput data (JSON):\n{data}"


def _merge_runtime_events(
    observed: list[RuntimeEvent],
    result: AgentRuntimeResult,
    *,
    segment_start: int,
    lifecycle: ApplicationRunLifecycle | None,
) -> AgentRuntimeResult:
    """Retain one ordered invocation event history across runtime segments."""

    segment_events = observed[segment_start:]
    for event in result.events:
        if event not in segment_events:
            observed.append(event)
            segment_events.append(event)
            if lifecycle is not None:
                lifecycle.observe_runtime_event(event)
    return replace(result, events=tuple(observed))


@dataclass(frozen=True, slots=True)
class InvocationCleanupError:
    """Original cleanup failure and the phase that failed."""

    phase: str
    error: BaseException


@dataclass(frozen=True, slots=True)
class InvocationReport:
    """Evidence from the existing invocation path, after cleanup was attempted."""

    agent_id: str
    local_run_id: str | None
    root_run_id: str | None
    task_id: str | None
    answer_present: bool
    primary_error: BaseException | None
    error_phase: str | None
    cleanup_errors: tuple[InvocationCleanupError, ...]
    _output: JSONValue = field(repr=False)
    _runtime_results: tuple[AgentRuntimeResult, ...] = field(repr=False)
    runtime_events: tuple[RuntimeEvent, ...] = field(repr=False)
    _failed_runtime_usage: tuple[RuntimeUsage, ...] = field(repr=False)

    @property
    def output(self) -> JSONValue:
        return copy_json_value(self._output)

    @property
    def runtime_results(self) -> tuple[AgentRuntimeResult, ...]:
        return tuple(replace(result) for result in self._runtime_results)

    @property
    def usage(self) -> RuntimeUsage:
        usages = [result.usage for result in self._runtime_results]
        usages.extend(self._failed_runtime_usage)
        return RuntimeUsage(**{
            name: sum(getattr(usage, name) for usage in usages)
            for name in (
                "input_tokens", "output_tokens", "total_tokens",
                "cached_input_tokens", "reasoning_tokens",
            )
        })

    @property
    def cleanup_complete(self) -> bool:
        return not self.cleanup_errors


@dataclass(slots=True)
class InvocationEvidence:
    """Per-call report holder; the normal Agent JSON/exception API is unchanged."""

    report: InvocationReport | None = None


@dataclass(slots=True)
class AgentInvocation:
    """Execute exactly one Agent invocation and release everything it owns."""

    owner: Any
    task: str | None
    task_id: str | None = None
    checkpoint_manager: Any | None = None
    application_lifecycle: ApplicationRunLifecycle | None = None
    resume: bool = False
    additional_args: dict[str, Any] | None = None
    owns_root_run: bool = False
    answer_present: bool = False
    invocation_evidence: InvocationEvidence | None = None
    _runtime_results: list[AgentRuntimeResult] = field(default_factory=list, init=False)
    _runtime_events: list[RuntimeEvent] = field(default_factory=list, init=False)
    _failed_runtime_usage: list[RuntimeUsage] = field(default_factory=list, init=False)
    _cleanup_errors: list[InvocationCleanupError] = field(default_factory=list, init=False)
    _output: JSONValue = field(default=None, init=False)
    _phase: str = field(default="preparation", init=False)
    _primary_error: BaseException | None = field(default=None, init=False)
    _error_phase: str | None = field(default=None, init=False)

    def _record_cleanup_error(self, phase: str, error: BaseException) -> None:
        if isinstance(error, BaseExceptionGroup):
            for child in error.exceptions:
                self._record_cleanup_error(phase, child)
        else:
            self._cleanup_errors.append(InvocationCleanupError(phase, error))

    def run(self) -> JSONValue:
        from agentloom.config.config import bind_model_config
        from agentloom.config.redaction import bind_redaction_policy
        from agentloom.execution.managed_process import managed_attempt_scope

        identity = capture_explicit_execution_context()
        try:
            effective = self.owner._effective_agent_config or self.owner._config
            snapshot = getattr(self.owner, "_effective_agent_config_snapshot", None)
            with (bind_model_config(snapshot.llm if snapshot is not None else None),
                  bind_redaction_policy(effective, inherit=True) as enabled,
                  managed_attempt_scope()):
                context = get_current_run_context()
                # The Application lifecycle owns manifest initialization.
                if context is not None and self.owns_root_run and context.manifest_path.is_file():
                    context.update_manifest(redaction={"enabled": enabled})
                result = self._run_bound()
                self._output = copy_json_value(result)
                return result
        except BaseException as exc:
            for cleanup in getattr(exc, "managed_cleanup_errors", ()):
                self._record_cleanup_error("native_scope", cleanup)
            if self._primary_error is None and not self._cleanup_errors:
                self._primary_error = exc
                self._error_phase = self._phase
            raise
        finally:
            if self.invocation_evidence is not None:
                self.invocation_evidence.report = InvocationReport(
                    agent_id=self.owner.get_agent_id(),
                    local_run_id=identity.local_run_id,
                    root_run_id=identity.root_run_id,
                    task_id=getattr(self.owner, "_task_id", None) or self.task_id or identity.task_id,
                    answer_present=self.answer_present,
                    primary_error=self._primary_error,
                    error_phase=self._error_phase,
                    cleanup_errors=tuple(self._cleanup_errors),
                    _output=copy_json_value(self._output),
                    _runtime_results=tuple(self._runtime_results),
                    runtime_events=tuple(self._runtime_events),
                    _failed_runtime_usage=tuple(self._failed_runtime_usage),
                )

    def _run_bound(self) -> JSONValue:
        from agentloom.execution.checkpoint.coordinator import CheckpointCoordinator
        from agentloom.execution.goal import (
            GoalStateProvider,
            build_goal_objective,
            goal_objective_fingerprint,
            normalize_goal_config,
        )

        owner = self.owner
        lifecycle_tasks = owner._transform_tasks(self.task)
        if not lifecycle_tasks:
            raise ValueError("Agent task transformation produced no tasks")
        if self.additional_args:
            lifecycle_tasks[0] = task_with_call_data(lifecycle_tasks[0] or "", self.additional_args)
        # Memory is model context, not newly supplied task/evidence. Recording
        # its trusted wrapper in lifecycle events would make the untrusted
        # history sanitizer correctly treat the wrapper as a forged fence.
        transformed_tasks = owner._inject_memory_snapshot(lifecycle_tasks)
        transformed_task = "\n\n".join(
            task for task in transformed_tasks if task is not None
        )

        goal_config = normalize_goal_config(
            owner._config,
            source=owner._config.get("name", "agent"),
        )
        goal_objective = None
        goal_fingerprint = None
        if goal_config.enabled:
            if not self.owns_root_run:
                raise ValueError("Goal mode can only be configured by the root Supervisor Agent")
            phase_index = 0
            if self.resume and self.checkpoint_manager is not None:
                persisted_goal = self.checkpoint_manager.load_goal(self.task_id)
                if persisted_goal is not None:
                    CheckpointCoordinator.validate_goal_resume_boundary(
                        self.checkpoint_manager, self.task_id, persisted_goal
                    )
                    phase_index = persisted_goal.get("phase_index", 0)
            if phase_index >= len(lifecycle_tasks):
                raise ValueError("Cannot resume Goal mode: task phase is out of range")
            goal_objective = build_goal_objective(
                task=lifecycle_tasks[phase_index] or "",
            )
            goal_fingerprint = goal_objective_fingerprint(
                task=lifecycle_tasks[phase_index] or "",
            )

        parent_context = capture_explicit_execution_context()
        current_task_id = parent_context.task_id
        runtime_context = get_current_run_context()
        final_task_id = (
            current_task_id
            or self.task_id
            or (runtime_context.task_id if runtime_context is not None else None)
            or generate_id(f"{owner._get_agent_type().value.lower()}_{owner.name}", prefix="task")
        )
        owner._task_id = final_task_id

        if self.checkpoint_manager is not None:
            coordinator = CheckpointCoordinator.activate(
                self.checkpoint_manager,
                final_task_id,
                transformed_task,
                resume=self.resume,
                effective_config=owner._effective_agent_config or owner._config,
            )
        else:
            coordinator = CheckpointCoordinator.current()

        lifecycle = self.application_lifecycle
        owns_lifecycle = False
        if lifecycle is None and self.checkpoint_manager is not None:
            from agentloom.app.lifecycle import ApplicationRunLifecycle

            lifecycle = ApplicationRunLifecycle()
            lifecycle.enter_execution()
            owns_lifecycle = True

        goal_provider = None
        if goal_config.enabled:
            assert goal_objective is not None and goal_fingerprint is not None
            try:
                goal_provider = GoalStateProvider.initialize(
                    config=goal_config,
                    objective=goal_objective,
                    objective_fingerprint=goal_fingerprint,
                    resume=self.resume,
                )
            except Exception:
                if self.checkpoint_manager is not None and coordinator is not None:
                    CheckpointCoordinator.deactivate(coordinator)
                raise

        def execute() -> JSONValue:
            from agentloom.execution.context_engine.runtime import ensure_task_context_engine
            engine_scope = ensure_task_context_engine(owner._effective_agent_config or owner._config)
            if self.application_lifecycle is not None:
                from agentloom.app.application import current_run_app
                try:
                    app = current_run_app()
                except RuntimeError:
                    app = None
                if app is not None and app.lifecycle is self.application_lifecycle:
                    app._ensure_root_engine(owner._effective_agent_config or owner._config)
                    engine_scope = nullcontext()
            with engine_scope:
                return self._execute_bound(
                    transformed_tasks=transformed_tasks,
                    lifecycle_tasks=lifecycle_tasks,
                    final_task_id=final_task_id,
                    goal_config=goal_config,
                    goal_provider=goal_provider,
                    coordinator=coordinator,
                    lifecycle=lifecycle,
                    owns_lifecycle=owns_lifecycle,
                )

        if current_task_id:
            return execute()
        with bind_explicit_execution_context(replace(parent_context, task_id=final_task_id)):
            return execute()

    def _execute_bound(
        self,
        *,
        transformed_tasks: list[str | None],
        lifecycle_tasks: list[str | None],
        final_task_id: str,
        goal_config: Any,
        goal_provider: Any,
        coordinator: Any,
        lifecycle: ApplicationRunLifecycle | None,
        owns_lifecycle: bool,
    ) -> JSONValue:
        from agentloom.execution.goal import bind_goal_state_provider

        owner = self.owner
        lifecycle_task = "\n\n".join(
            task for task in lifecycle_tasks if task is not None
        )
        session_started = False
        session_result = None
        runtime_result = None
        session_error: BaseException | None = None
        runtime_agent = None
        agent_id = owner.get_agent_id()

        active_context = capture_explicit_execution_context()
        hook_agent_config = owner._effective_agent_config or owner._config
        if goal_config.enabled:
            hook_agent_config = {
                **hook_agent_config,
                "goal": deepcopy(owner._config["goal"]),
            }
        from agentloom.app.tool_factory import current_extension_bindings

        hook_run = HookRun(
            owner._hook_plan,
            local_run_id=active_context.local_run_id or "",
            root_run_id=active_context.root_run_id or "",
            parent=active_context.hook_run,
            bindings=current_extension_bindings(),
            agent_config=hook_agent_config,
            project_root=str(C.agent_root),
        )
        runtime_path = (
            f"{active_context.runtime_agent_path}/{owner.name}"
            if active_context.runtime_agent_path
            else owner.name
        )
        execution_binding = bind_explicit_execution_context(
            replace(
                active_context,
                agent_id=agent_id,
                agent_name=owner.name,
                agent_config=owner._effective_agent_config or owner._config,
                skill_catalog=owner._skill_catalog,
                hook_run=hook_run,
                runtime_agent_path=runtime_path,
            )
        )
        execution_binding.__enter__()
        goal_binding = (
            bind_goal_state_provider(goal_provider)
            if goal_provider is not None
            else nullcontext(None)
        )
        goal_binding.__enter__()

        try:
            self._phase = "runtime_creation"
            from agentloom.app.tool_factory import bind_tool_factory_context

            with bind_tool_factory_context(self.additional_args, agent_name=owner.name):
                runtime_agent = owner.build_runtime()
            self._phase = "invocation"
            owner._bind_hook_message_sink(runtime_agent)
            ensure_workspace_mounted_once()
            if self.owns_root_run:
                owner._emit_session_lifecycle_event(HookEvent.SESSION_START, lifecycle_task)
                session_started = True

            runtime_checkpoint, checkpoint_sink = self._prepare_checkpoint(
                coordinator, goal_provider
            )
            result, runtime_result = self._run_runtime(
                runtime_agent,
                transformed_tasks=transformed_tasks,
                lifecycle_tasks=lifecycle_tasks,
                goal_provider=goal_provider,
                lifecycle=lifecycle,
                runtime_checkpoint=runtime_checkpoint,
                checkpoint_sink=checkpoint_sink,
                coordinator=coordinator,
            )
            self._output = copy_json_value(result)
            self._phase = "task_completion"
            owner._emit_task_lifecycle_event(
                HookEvent.TASK_COMPLETED,
                lifecycle_task,
                result=result,
            )
            session_result = result
            return result
        except BaseException as exc:
            session_error = exc
            self._primary_error = exc
            self._error_phase = self._phase
            self._cleanup_errors.extend(getattr(exc, "_invocation_cleanup_errors", ()))
            for phase, cleanup_error in getattr(exc, "runtime_cleanup_errors", ()):
                self._record_cleanup_error(phase, cleanup_error)
            if isinstance(exc, Exception):
                owner._emit_task_lifecycle_event(
                    HookEvent.STOP_FAILURE,
                    lifecycle_task,
                    error=exc,
                )
            raise
        finally:
            lifecycle_error: BaseException | None = None
            runtime_close_failed = False
            try:
                lifecycle_error = self._finalize(
                    lifecycle_task=lifecycle_task,
                    final_task_id=final_task_id,
                    runtime_result=runtime_result,
                    coordinator=coordinator,
                    lifecycle=lifecycle,
                    owns_lifecycle=owns_lifecycle,
                    session_started=session_started,
                    session_result=session_result,
                    session_error=session_error,
                    goal_provider=goal_provider,
                )
                if lifecycle_error is not None:
                    self._record_cleanup_error("finalization", lifecycle_error)
            except BaseException as exc:
                lifecycle_error = exc
                self._record_cleanup_error("finalization", exc)
            finally:
                try:
                    if runtime_agent is not None:
                        runtime_agent.close()
                except BaseException as exc:
                    runtime_close_failed = True
                    self._record_cleanup_error("runtime_close", exc)
                    if lifecycle_error is None:
                        lifecycle_error = exc
                    elif lifecycle_error is not exc:
                        lifecycle_error.add_note(
                            "Runtime close also failed: "
                            f"{type(exc).__name__}: {exc}"
                        )
                finally:
                    try:
                        from agentloom.execution.resources import close_instance_resources

                        close_instance_resources(agent_id)
                    except BaseException as exc:
                        self._record_cleanup_error("owned_resources", exc)
                        if lifecycle_error is None:
                            lifecycle_error = exc
                        else:
                            lifecycle_error.add_note(f"Resource close also failed: {exc}")
                    if runtime_close_failed:
                        from agentloom.execution.resources import retain_failed_resource

                        retain_failed_resource(
                            f"invocation-runtime:{id(runtime_agent)}",
                            runtime_agent.close,
                            instance_id=agent_id,
                        )
                    try:
                        goal_binding.__exit__(None, None, None)
                    finally:
                        execution_binding.__exit__(None, None, None)
            if lifecycle_error is not None:
                if session_error is None:
                    raise lifecycle_error
                if lifecycle_error is not session_error:
                    session_error.add_note(
                        "Run cleanup also failed: "
                        f"{type(lifecycle_error).__name__}: {lifecycle_error}"
                    )

    def _prepare_checkpoint(self, coordinator: Any, goal_provider: Any) -> tuple[Any, Any]:
        if coordinator is None:
            return None, None
        runtime_checkpoint = None
        if self.resume and self.checkpoint_manager is not None:
            runtime_checkpoint = coordinator.load_runtime_checkpoint()

        checkpoint_sink = None
        if self.checkpoint_manager is not None:
            def save_running_checkpoint(checkpoint: Any) -> None:
                active_phase = (
                    goal_provider.snapshot().to_dict()
                    if goal_provider is not None else None
                )
                coordinator.save_runtime_checkpoint(
                    checkpoint, "running", require_durable=True,
                    goal_active_phase=active_phase,
                )

            checkpoint_sink = save_running_checkpoint
        return runtime_checkpoint, checkpoint_sink

    def _run_runtime(
        self,
        runtime_agent: Any,
        *,
        transformed_tasks: list[str | None],
        lifecycle_tasks: list[str | None],
        goal_provider: Any,
        lifecycle: ApplicationRunLifecycle | None,
        runtime_checkpoint: Any = None,
        checkpoint_sink: Any = None,
        coordinator: Any = None,
    ) -> tuple[Any, Any]:
        runtime_context = get_current_run_context()
        execution_context = capture_explicit_execution_context()
        effective_config = (
            self.owner._effective_agent_config or self.owner._config
        )
        from agentloom.app.validation import AgentConfigNormalizer

        requirements = AgentConfigNormalizer.runtime_requirements(
            self.owner._config, effective_config=effective_config,
            hook_plan=self.owner._hook_plan,
        )
        requirements = replace(requirements, checkpoint_resume=(
            requirements.checkpoint_resume or runtime_checkpoint is not None
            or checkpoint_sink is not None or self.resume
        ))
        request_identity = {
            "application_id": (
                runtime_context.application_id
                if runtime_context is not None
                else None
            ),
            "task_id": (
                runtime_context.task_id
                if runtime_context is not None
                else execution_context.task_id
            ),
            "run_id": (
                runtime_context.run_id
                if runtime_context is not None
                else (
                    execution_context.root_run_id
                    or execution_context.local_run_id
                )
            ),
            "requirements": requirements,
        }
        runtime_events: list[RuntimeEvent] = []
        parent_event_sink = _RUNTIME_EVENT_SINK.get()

        def observe_runtime_event(event: RuntimeEvent) -> None:
            runtime_events.append(event)
            self._runtime_events.append(event)
            if lifecycle is not None:
                lifecycle.observe_runtime_event(event)
            elif parent_event_sink is not None:
                parent_event_sink(event)

        def record_task_item(
            index: int, output: JSONValue, *, commit_id: str | None = None,
            answer_present: bool = True,
        ) -> None:
            from agentloom.execution.observability import get_current_trace_recorder

            recorder = get_current_trace_recorder()
            if recorder is not None:
                recorder.record_task_item_end(
                    item_index=index,
                    item_count=len(transformed_tasks),
                    output=output,
                    commit_id=commit_id,
                    answer_present=answer_present,
                )

        def validate_goal_terminal_output(output: JSONValue) -> JSONValue:
            output_contract = getattr(self.owner._ensure_normalized(), "output_contract", None)
            if output_contract is None:
                return output
            from agentloom.execution.agent_runtime import AgentRuntimeError

            try:
                return output_contract.validate(output)
            except ValueError as validation_error:
                raise AgentRuntimeError(
                    "Goal completed without an output accepted by output_schema",
                    category="output_validation",
                    cause=validation_error,
                ) from validation_error

        def invoke_runtime(request: AgentRuntimeRequest) -> AgentRuntimeResult:
            start = len(runtime_events)
            token = _RUNTIME_EVENT_SINK.set(observe_runtime_event)
            try:
                from agentloom.execution.observability import get_current_trace_recorder

                recorder = get_current_trace_recorder()
                if recorder is not None:
                    binding = getattr(self.owner, "_model_binding", None)
                    selection = getattr(self.owner, "_model_selection", None)
                    if binding is not None:
                        configured_limit = binding.input_token_limit
                    elif selection is not None:
                        configured_limit = selection.settings.get("input_token_limit")
                    else:
                        configured_limit = None
                    input_limit = configured_limit if type(configured_limit) is int else None
                    recorder.record_agent_start(
                        task=request.task,
                        agent_name=self.owner.name,
                        runtime=runtime_agent.runtime_id,
                        input_token_limit=input_limit,
                    )
                try:
                    result = runtime_agent.run(request)
                except BaseException as exc:
                    usage_events = [event for event in runtime_events[start:] if event.kind == "usage"]
                    failed_result = getattr(exc, "runtime_result", None)
                    if isinstance(failed_result, AgentRuntimeResult):
                        self._runtime_results.append(failed_result)
                    elif usage_events:
                        self._failed_runtime_usage.append(RuntimeUsage.from_value(usage_events[-1].details))
                    if recorder is not None:
                        recorder.record_agent_end(state="failed", error=exc)
                    raise
                self._runtime_results.append(result)
                if recorder is not None:
                    recorder.record_agent_end(state=result.state)
                for event in result.events:
                    if event not in runtime_events[start:]:
                        observe_runtime_event(event)
                return result
            finally:
                _RUNTIME_EVENT_SINK.reset(token)

        if self.resume and self.owns_root_run and coordinator is not None:
            from agentloom.execution.observability import get_current_trace_recorder

            committed_item = coordinator.committed_task_item()
            recorder = get_current_trace_recorder()
            if committed_item is not None and recorder is not None:
                prior_index, prior_commit_id, prior_output, prior_answer_present = committed_item
                if not recorder.has_task_item_commit(prior_commit_id):
                    record_task_item(
                        prior_index, prior_output, commit_id=prior_commit_id,
                        answer_present=prior_answer_present,
                    )

        if goal_provider is None:
            result = None
            next_index = (
                coordinator.load_task_item_next_index()
                if self.resume and coordinator is not None and self.checkpoint_manager is not None
                else 0
            )
            if next_index > len(transformed_tasks):
                raise ValueError("Checkpoint task position exceeds the YAML task list")
            if next_index == len(transformed_tasks):
                self.answer_present = coordinator.load_task_item_answer_present()
                return coordinator.load_task_item_output(), None
            for task_index in range(next_index, len(transformed_tasks)):
                current_task = transformed_tasks[task_index]
                self.owner._emit_task_start(
                    runtime_agent,
                    lifecycle_tasks[task_index] or "",
                    additional_args=self.additional_args or {},
                )
                segment_start = len(runtime_events)
                run_result = invoke_runtime(
                    AgentRuntimeRequest(
                        task=current_task,
                        recovery_task_input=lifecycle_tasks[task_index],
                        **request_identity,
                        event_sink=observe_runtime_event,
                        continue_session=self.resume or task_index > 0,
                        record_task=task_index > 0,
                        has_more_task_items=task_index < len(transformed_tasks) - 1,
                        additional_args={},
                        checkpoint=(
                            runtime_checkpoint if task_index == next_index else None
                        ),
                        checkpoint_sink=checkpoint_sink,
                    )
                )
                run_result = _merge_runtime_events(
                    runtime_events,
                    run_result,
                    segment_start=segment_start,
                    lifecycle=lifecycle,
                )
                require_runtime_state(
                    run_result,
                    allowed_states={"success"},
                    error_prefix="Agent run did not complete successfully",
                )
                result = run_result.output
                self.answer_present = True
                commit_id = None
                if coordinator is not None and self.checkpoint_manager is not None:
                    committed_checkpoint = run_result.checkpoint or runtime_agent.snapshot()
                    commit_id = coordinator.save_runtime_checkpoint(
                        committed_checkpoint,
                        "running",
                        result=result,
                        require_durable=True,
                        task_item_next_index=task_index + 1,
                        task_item_answer_present=True,
                    )
                record_task_item(task_index, result, commit_id=commit_id)
            return result, run_result

        segment_index = 0
        total_segments = 0
        while True:
            state = goal_provider.snapshot()
            phase_index = state.phase_index
            if phase_index >= len(transformed_tasks):
                raise ValueError("Goal phase exceeds the configured task list")
            if state.status == "complete":
                if phase_index == len(transformed_tasks) - 1:
                    if coordinator is not None and self.checkpoint_manager is not None:
                        self.answer_present = coordinator.load_task_item_answer_present()
                        return coordinator.load_task_item_output(), None
                    self.answer_present = False
                    return None, None
                next_task = lifecycle_tasks[phase_index + 1] or ""
                goal_provider.advance_to(
                    objective=next_task.strip(),
                    objective_fingerprint=_goal_objective_fingerprint(task=next_task),
                )
                segment_index = 0
                continue
            goal_provider.assert_request_allowed()
            use_initial_context = segment_index == 0 and not state.goal_started
            current_task = (
                transformed_tasks[phase_index]
                if use_initial_context
                else _goal_continuation_prompt(state)
            )
            try:
                self.owner._emit_task_start(
                    runtime_agent,
                    (lifecycle_tasks[phase_index] if use_initial_context else current_task)
                    or "",
                    additional_args=self.additional_args or {},
                )
                segment_start = len(runtime_events)
                run_result = invoke_runtime(
                    AgentRuntimeRequest(
                        task=current_task,
                        **request_identity,
                        event_sink=observe_runtime_event,
                        continue_session=(
                            self.resume
                            or total_segments > 0
                            or phase_index > 0
                            or not use_initial_context
                        ),
                        record_task=phase_index > 0 or not use_initial_context,
                        additional_args={},
                        checkpoint=(
                            runtime_checkpoint if total_segments == 0 else None
                        ),
                        checkpoint_sink=checkpoint_sink,
                    )
                )
                run_result = _merge_runtime_events(
                    runtime_events,
                    run_result,
                    segment_start=segment_start,
                    lifecycle=lifecycle,
                )
            except Exception as exc:
                from agentloom.execution.goal import GoalCompleteError

                terminal_state = goal_provider.snapshot()
                # A completion commit does not authorize hiding a rejected Stop
                # gate, failed tool settlement, or another runtime failure.
                if isinstance(exc, GoalCompleteError):
                    validate_goal_terminal_output(None)
                    commit_id = None
                    if coordinator is not None and self.checkpoint_manager is not None:
                        commit_id = coordinator.save_runtime_checkpoint(
                            runtime_agent.snapshot(),
                            "running",
                            result=None,
                            require_durable=True,
                            task_item_next_index=phase_index + 1,
                            task_item_answer_present=False,
                            goal_phase_commit=terminal_state.to_dict(),
                            goal_active_phase=terminal_state.to_dict(),
                        )
                    record_task_item(
                        phase_index, None, commit_id=commit_id, answer_present=False,
                    )
                    if phase_index == len(transformed_tasks) - 1:
                        self.answer_present = False
                        return None, None
                    continue
                raise
            require_runtime_state(
                run_result,
                allowed_states={"success", "max_steps_error"},
                error_prefix="Agent Goal segment failed",
            )
            segment_output = (
                None if run_result.state == "max_steps_error" else run_result.output
            )
            segment_index += 1
            total_segments += 1
            state = goal_provider.snapshot()
            if state.status == "complete":
                answer_present = run_result.state == "success"
                segment_output = validate_goal_terminal_output(segment_output)
                commit_id = None
                if coordinator is not None and self.checkpoint_manager is not None:
                    commit_id = coordinator.save_runtime_checkpoint(
                        run_result.checkpoint or runtime_agent.snapshot(),
                        "running",
                        result=segment_output,
                        require_durable=True,
                        task_item_next_index=phase_index + 1,
                        task_item_answer_present=answer_present,
                        goal_phase_commit=state.to_dict(),
                        goal_active_phase=state.to_dict(),
                    )
                record_task_item(
                    phase_index, segment_output, commit_id=commit_id,
                    answer_present=answer_present,
                )
                if phase_index == len(transformed_tasks) - 1:
                    self.answer_present = answer_present
                    return segment_output, run_result
                continue
            goal_provider.assert_request_allowed()

    def _finalize(
        self,
        *,
        lifecycle_task: str,
        final_task_id: str,
        runtime_result: Any,
        coordinator: Any,
        lifecycle: ApplicationRunLifecycle | None,
        owns_lifecycle: bool,
        session_started: bool,
        session_result: Any,
        session_error: BaseException | None,
        goal_provider: Any,
    ) -> BaseException | None:
        owner = self.owner
        lifecycle_error: BaseException | None = None
        try:
            goal_snapshot = goal_provider.snapshot().to_dict() if goal_provider is not None else None
            if lifecycle is not None:
                try:
                    lifecycle.report_agent_invocation(
                        coordinator=coordinator,
                        runtime_result=runtime_result,
                        result=session_result,
                        answer_present=self.answer_present,
                        error=session_error,
                        goal=goal_snapshot,
                    )
                    if owns_lifecycle:
                        lifecycle.settle_reported_agent_invocation()
                        lifecycle.commit_checkpoint(
                            checkpoint_manager=self.checkpoint_manager,
                            task_id=final_task_id,
                        )
                except BaseException as exc:
                    lifecycle_error = exc
            if session_started:
                owner._emit_session_lifecycle_event(
                    HookEvent.SESSION_END,
                    lifecycle_task,
                    result=session_result,
                    error=session_error,
                )
                if session_error is None:
                    self._review_finished_run()
        finally:
            if (
                owns_lifecycle
                and self.checkpoint_manager is not None
                and coordinator is not None
            ):
                assert lifecycle is not None
                lifecycle.close_agent_coordinator(coordinator)
        return lifecycle_error

    def _review_finished_run(self) -> None:
        owner = self.owner
        try:
            from agentloom.self_learning.paths import review_config, self_learning_enabled

            effective_config = owner._effective_agent_config or owner._config
            review_policies = (
                review_config(effective_config, scope="application"),
                review_config(effective_config, scope="project"),
            )
            if self_learning_enabled(effective_config) and any(
                policy.get("enabled")
                and str((policy.get("trigger") or {}).get("mode") or "manual") != "manual"
                for policy in review_policies
            ):
                from agentloom.self_learning.reviewer import review_finished_run

                review_finished_run(
                    root_run_id=require_root_run_id(),
                    agent_config=effective_config,
                )
        except Exception:
            if owner._logger:
                owner._logger.warning("Completed-run memory review failed unexpectedly")
