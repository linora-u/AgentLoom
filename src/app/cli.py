"""Application-owned CLI commands."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext, redirect_stdout
from datetime import UTC, datetime
from typing import Any, TextIO

import click

_EX_TEMPFAIL = 75


def _run_info_payload(run_info: Any) -> dict[str, object]:
    return {
        "application_id": run_info.application_id,
        "task_id": run_info.task_id,
        "run_id": run_info.run_id,
        "run_dir": str(run_info.run_dir),
        "manifest_path": str(run_info.manifest_path),
        "log_path": str(run_info.log_path) if run_info.log_path is not None else None,
    }


def _run_event_payload(event: Any) -> dict[str, object]:
    occurred_at = event.occurred_at
    if event.event == "run.rejected":
        return {
            "schema_version": event.schema_version,
            "event": event.event,
            "occurred_at": occurred_at.isoformat(),
            "phase": event.phase,
            "error": {
                "kind": event.error.kind,
                "message": event.error.message,
                "retryable": event.error.retryable,
            },
        }
    payload: dict[str, object] = {
        "schema_version": event.schema_version,
        "event": event.event,
        "occurred_at": occurred_at.isoformat(),
        "run": _run_info_payload(event.run),
    }
    for field in ("output", "answer_present", "error", "phase", "goal", "harnessing"):
        value = getattr(event, field, None)
        if field == "output" and event.event == "run.completed":
            payload[field] = value
        elif field == "answer_present":
            if event.event == "run.completed" and value is not None:
                payload[field] = value
        elif value is not None:
            if field == "harnessing":
                from agentloom.app.harnessing.models import json_value
                payload[field] = json_value(value)
            else:
                payload[field] = dict(value) if field == "goal" else value
    return payload


def _goal_text(goal: Mapping[str, object]) -> str:
    return f"Goal: {goal.get('status')}"


def _emit_jsonl_record(payload: dict[str, object], stream: TextIO) -> None:
    click.echo(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        file=stream,
    )
    stream.flush()


@contextmanager
def _isolated_machine_stdout() -> Iterator[TextIO]:
    """Reserve fd 1 for JSONL and route incidental output to stderr."""

    protocol_stream = click.get_text_stream("stdout")
    try:
        protocol_fd = protocol_stream.fileno()
    except (AttributeError, OSError, ValueError):
        with redirect_stdout(sys.stderr):
            yield protocol_stream
        return

    if protocol_fd != 1:
        with redirect_stdout(sys.stderr):
            yield protocol_stream
        return

    protocol_stream.flush()
    sys.stderr.flush()
    saved_stdout_fd = os.dup(protocol_fd)
    lifecycle_stream: TextIO | None = None
    try:
        lifecycle_fd = os.dup(saved_stdout_fd)
        lifecycle_stream = os.fdopen(
            lifecycle_fd,
            "w",
            encoding=protocol_stream.encoding or "utf-8",
            errors=protocol_stream.errors or "replace",
            buffering=1,
        )
        os.dup2(2, protocol_fd)
        with redirect_stdout(sys.stderr):
            yield lifecycle_stream
    finally:
        if lifecycle_stream is not None:
            lifecycle_stream.flush()
        os.dup2(saved_stdout_fd, protocol_fd)
        os.close(saved_stdout_fd)
        if lifecycle_stream is not None:
            lifecycle_stream.close()


def _run_rejected_payload(
    error: BaseException,
    *,
    message: str | None = None,
    retryable: bool = False,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "event": "run.rejected",
        "occurred_at": datetime.now(UTC).isoformat(),
        "phase": "preflight",
        "error": {
            "kind": type(error).__name__,
            "message": str(error) if message is None else message,
            "retryable": retryable,
        },
    }


def _has_retryable_run_error(error: BaseException) -> bool:
    """Classify transient provider and Node startup failures."""

    from agentloom.execution.agent_runtime import AgentRuntimeError
    from agentloom.execution.model_protocol import ModelProtocolError

    pi_install = sys.modules.get("agentloom.runtimes.pi.install")
    pi_probe_timeouts = () if pi_install is None else (pi_install.PiNodeProbeTimeout,)
    litellm_errors = sys.modules.get("litellm.exceptions")
    transient_types = (
        ()
        if litellm_errors is None
        else (
            litellm_errors.Timeout,
            litellm_errors.APIConnectionError,
            litellm_errors.InternalServerError,
            litellm_errors.ServiceUnavailableError,
            litellm_errors.RateLimitError,
        )
    )
    denied_types: tuple[type[BaseException], ...] = (
        SystemExit,
        KeyboardInterrupt,
        click.ClickException,
        click.exceptions.Exit,
        ModelProtocolError,
    )
    if litellm_errors is not None:
        denied_types += (
            litellm_errors.AuthenticationError,
            litellm_errors.PermissionDeniedError,
            litellm_errors.BadRequestError,
        )
    retry_module = sys.modules.get("agentloom.integrations.litellm.litellm_retry")
    if retry_module is not None:
        denied_types += (retry_module.ProviderCallBudgetExceeded,)
    smol = sys.modules.get("smolagents")
    if smol is not None:
        denied_types += (smol.AgentParsingError, smol.AgentMaxStepsError)

    current: BaseException | None = error
    visited: set[int] = set()
    transient_seen = False
    while current is not None:
        identity = id(current)
        if identity in visited:
            return False
        visited.add(identity)
        if isinstance(current, denied_types):
            return False
        if isinstance(current, pi_probe_timeouts):
            transient_seen = current.retryable
        elif isinstance(current, AgentRuntimeError):
            if current.category != "provider" or not current.retryable:
                return False
            transient_seen = True
        if isinstance(current, transient_types):
            transient_seen = True
        if current.__cause__ is not None:
            current = current.__cause__
        elif not current.__suppress_context__:
            current = current.__context__
        else:
            current = None
    return transient_seen


_RUN_EPILOG = """\
\b
Examples:
  loom run applications/test_demo/workflows/test_agent.yaml
  loom run applications/test_demo/workflows/test_agent.yaml --no-file-log
  loom run applications/test_demo/workflows/test_agent.yaml --resume task_xxx
  loom run applications/test_demo/workflows/test_agent.yaml --output-format json
  loom run applications/test_demo/workflows/test_agent.yaml --output-format jsonl
"""


@click.command("run", epilog=_RUN_EPILOG)
@click.argument("yaml_path")
@click.option(
    "--no-file-log",
    is_flag=True,
    default=False,
    help="Disable this run's file log (configuration is used by default).",
)
@click.option("--resume", "resume_task_id", default=None, help="Resume from a checkpoint task ID.")
@click.option("--resume-experiment", "harness_resume_id", default=None,
              help="Resume an enabled Application's existing harness experiment ID.")
@click.option(
    "--output-format",
    type=click.Choice(("text", "json", "jsonl"), case_sensitive=False),
    default="text",
    show_default=True,
    help="Choose human-readable output, one JSON event, or lifecycle JSON Lines.",
)
@click.option(
    "--require-valid-supervisor-target",
    is_flag=True,
    hidden=True,
)
def run(
    yaml_path: str,
    no_file_log: bool,
    resume_task_id: str | None,
    output_format: str,
    require_valid_supervisor_target: bool,
    harness_resume_id: str | None = None,
) -> None:
    """Run a supervisor agent from a YAML configuration."""
    if resume_task_id is not None and harness_resume_id is not None:
        raise click.UsageError("--resume and --resume-experiment are mutually exclusive")
    harness_options = {"harness_resume_id": harness_resume_id} if harness_resume_id is not None else {}

    emitted_events: set[str] = set()
    event_stream: TextIO | None = None

    def emit_rejected(
        error: BaseException,
        *,
        message: str | None = None,
        retryable: bool = False,
    ) -> None:
        if event_stream is None or emitted_events:
            return
        _emit_jsonl_record(
            _run_rejected_payload(error, message=message, retryable=retryable),
            event_stream,
        )

    machine_output = output_format in {"json", "jsonl"}
    output_context = _isolated_machine_stdout() if machine_output else nullcontext(None)
    with output_context as active_event_stream:
        event_stream = active_event_stream
        try:
            from agentloom.app.runner import execute_app

            if machine_output:

                def emit_event(event: Any) -> None:
                    assert event_stream is not None
                    experiment = getattr(event, "harnessing", None)
                    if output_format == "json" and experiment is not None and not experiment.get("selected"):
                        return
                    if output_format == "jsonl" or event.event != "run.started":
                        _emit_jsonl_record(_run_event_payload(event), event_stream)
                    emitted_events.add(event.event)

                completed = execute_app(
                    yaml_path,
                    file_logging=False if no_file_log else None,
                    resume_task_id=resume_task_id,
                    event_sink=emit_event,
                    require_valid_supervisor_target=require_valid_supervisor_target,
                    **harness_options,
                )
            else:
                completed = execute_app(
                    yaml_path,
                    file_logging=False if no_file_log else None,
                    resume_task_id=resume_task_id,
                    require_valid_supervisor_target=require_valid_supervisor_target,
                    **harness_options,
                )
                rendered_output = (
                    completed.output
                    if isinstance(completed.output, str)
                    else json.dumps(completed.output, ensure_ascii=False, indent=2)
                )
                answer_present = getattr(
                    completed, "answer_present", completed.output is not None,
                )
                if answer_present and not getattr(completed, "final_answer_presented", False):
                    click.echo(rendered_output)
                completed_goal = getattr(completed, "goal", None)
                if isinstance(completed_goal, Mapping):
                    click.echo(_goal_text(completed_goal))
                experiment = getattr(completed, "harnessing", None)
                if experiment is not None:
                    click.echo(f"Experiment: {experiment.experiment_id} ({experiment.status}); "
                               f"selected Trial: {experiment.selected_trial_id}", err=True)
        except KeyboardInterrupt as exc:
            if not emitted_events:
                emit_rejected(exc, message="interrupted before run started")
            from agentloom.app.run import ApplicationRunInterrupted

            if isinstance(exc, ApplicationRunInterrupted) and exc.resumable:
                click.echo("\nInterrupted. Use --resume to continue.", err=True)
            else:
                click.echo(
                    "\nInterrupted; no resumable checkpoint is available.",
                    err=True,
                )
            raise click.exceptions.Exit(130) from exc
        except Exception as exc:
            from agentloom.app.harnessing.supervisor import HarnessingApplicationError
            if isinstance(exc, HarnessingApplicationError):
                experiment = exc.result
                if event_stream is not None:
                    _emit_jsonl_record({"schema_version": 1,
                        "event": "experiment.stopped" if experiment.status == "stopped" else "experiment.failed",
                        "harnessing": experiment.to_dict()}, event_stream)
                click.echo(f"\n{exc}. Resume with --resume-experiment {experiment.experiment_id}", err=True)
                raise click.exceptions.Exit(130 if experiment.status == "stopped" else 1) from exc
            retryable = _has_retryable_run_error(exc)
            if not emitted_events:
                emit_rejected(exc, retryable=retryable)
            click.echo(f"\n Execution failed: {exc}", err=True)
            raise click.exceptions.Exit(_EX_TEMPFAIL if retryable else 1) from exc
        except SystemExit as exc:
            emit_rejected(exc, message="nested process exit")
            click.echo("\n Execution failed: nested process exit", err=True)
            raise click.exceptions.Exit(1) from exc
        experiment = getattr(completed, "harnessing", None)
        if experiment is not None and experiment.status != "completed":
            raise click.exceptions.Exit(130 if experiment.status == "stopped" else 1)


_CREATE_EPILOG = """\
\b
Examples:
  loom create applications/test_demo/workflows/test_agent.yaml
  loom create applications/test_demo/workflows/test_agent.yaml -o my_app.py
"""


@click.command("create", epilog=_CREATE_EPILOG)
@click.argument("yaml_path")
@click.option(
    "-o",
    "--output",
    default=None,
    help="Output file path. Defaults to applications/{category}/{name}_app.py.",
)
def create(yaml_path: str, output: str | None) -> None:
    """Generate a minimal demo script for a supervisor YAML config."""

    from agentloom.app.scaffold import create_demo_script

    try:
        generated = create_demo_script(
            yaml_path,
            output_path=output,
            interactive=True,
        )
        click.echo(f" Demo script generated: {generated}")
    except FileExistsError as exc:
        click.echo(f"\n  {exc}", err=True)
        raise click.exceptions.Exit(1) from exc
    except Exception as exc:
        click.echo(f"\n Failed: {exc}", err=True)
        raise click.exceptions.Exit(1) from exc


@click.group()
def config() -> None:
    """Inspect effective Agent configuration."""


@config.command("show")
@click.argument("yaml_path", type=click.Path(dir_okay=False))
def show_config(yaml_path: str) -> None:
    """Show the selected Agent, its capabilities and their sources without starting a Run."""
    import yaml
    from agentloom.app.definition import definition_error
    from agentloom.app.presentation import configuration_summary
    from agentloom.config.config import get_config

    try:
        click.echo(configuration_summary(get_config(), yaml_path))
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        raise click.ClickException(definition_error(exc)) from None
