from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from agentloom.__main__ import main
from agentloom.app.run import (
    ApplicationRunError,
    ApplicationRunInterrupted,
    RunInfo,
    RunLifecycleEvent,
    RunRejectedEvent,
    RunRejection,
)
from click.testing import CliRunner
from litellm.exceptions import Timeout

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_info() -> RunInfo:
    run_dir = Path("/tmp/agentloom/runs/demo/run_123")
    return RunInfo(
        application_id="demo",
        task_id="task_123",
        run_id="run_123",
        run_dir=run_dir,
        manifest_path=run_dir / "manifest.json",
        log_path=run_dir / "logs" / "runtime.log",
    )


def _event(
    event: str,
    *,
    output: object | None = None,
    error: str | None = None,
    phase: str | None = None,
    goal: dict | None = None,
    answer_present: bool | None = None,
) -> RunLifecycleEvent:
    return RunLifecycleEvent(
        event=event,
        run=_run_info(),
        occurred_at=datetime(2026, 7, 18, 1, 2, 3, tzinfo=UTC),
        output=output,
        answer_present=answer_present,
        error=error,
        phase=phase,
        goal=goal,
    )


def test_run_rejects_task_override() -> None:
    result = CliRunner().invoke(
        main,
        ["run", "unused.yaml", "--task", "inspect this repository"],
    )

    assert result.exit_code == 2
    assert "No such option: --task" in result.output


def test_run_rejects_ambiguous_task_and_experiment_resume() -> None:
    result = CliRunner().invoke(main, ["run", "unused.yaml", "--resume", "task_123",
                                     "--resume-experiment", "experiment_123"])
    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def test_delivered_partial_experiment_keeps_output_but_exits_unsuccessfully(monkeypatch):
    from agentloom.app.harnessing.models import ApplicationExecutionResult

    experiment = ApplicationExecutionResult("experiment_123", "snapshot_123", "partial",
        selected_trial_id="final1", delivery={"published": True}, errors=("reflection failed",))
    monkeypatch.setattr("agentloom.app.runner.execute_app", lambda *args, **kwargs:
        SimpleNamespace(output="ACTUAL-DELIVERY", answer_present=True, harnessing=experiment))
    result = CliRunner().invoke(main, ["run", "unused.yaml"])
    assert result.exit_code == 1
    assert "ACTUAL-DELIVERY" in result.stdout
    assert "experiment_123 (partial)" in result.stderr


def test_text_run_displays_goal_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def succeed(*_args, **_kwargs):
        return SimpleNamespace(
            output="completed",
            goal={
                "status": "complete",
            },
        )

    monkeypatch.setattr("agentloom.app.runner.execute_app", succeed)

    result = CliRunner().invoke(main, ["run", "unused.yaml"])

    assert result.exit_code == 0
    assert result.stdout == "completed\nGoal: complete\n"

    monkeypatch.setattr(
        "agentloom.app.runner.execute_app",
        lambda *_args, **_kwargs: SimpleNamespace(
            output=None, goal={"status": "complete"}
        ),
    )
    no_reply = CliRunner().invoke(main, ["run", "unused.yaml"])
    assert no_reply.exit_code == 0
    assert no_reply.stdout == "Goal: complete\n"

    monkeypatch.setattr(
        "agentloom.app.runner.execute_app",
        lambda *_args, **_kwargs: SimpleNamespace(
            output=None, goal=None, answer_present=True,
        ),
    )
    explicit_null = CliRunner().invoke(main, ["run", "unused.yaml"])
    assert explicit_null.exit_code == 0
    assert explicit_null.stdout == "null\n"


def test_text_run_pretty_prints_structured_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def succeed(*_args, **_kwargs):
        return SimpleNamespace(
            output={"findings": ["missing guard"]},
            goal=None,
        )

    monkeypatch.setattr("agentloom.app.runner.execute_app", succeed)

    result = CliRunner().invoke(main, ["run", "unused.yaml"])

    assert result.exit_code == 0
    assert result.stdout == (
        '{\n  "findings": [\n    "missing guard"\n  ]\n}\n'
    )




def test_python_module_invocation_exposes_run_command() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_REPO_ROOT)

    completed = subprocess.run(
        [sys.executable, "-m", "agentloom", "run", "--help"],
        cwd=_REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0
    assert "Usage:" in completed.stdout
    assert "--output-format [text|json|jsonl]" in completed.stdout


def test_json_run_emits_one_terminal_object_with_structured_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    goal = {
        "status": "complete",
    }

    def execute(*_args, event_sink=None, **_kwargs):
        event_sink(_event("run.started"))
        event_sink(_event("run.completed", output="final answer", goal=goal))
        return SimpleNamespace(output="final answer", goal=goal)

    monkeypatch.setattr("agentloom.app.runner.execute_app", execute, raising=False)

    result = CliRunner().invoke(
        main,
        ["run", "unused.yaml", "--output-format", "json"],
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "schema_version": 1,
        "event": "run.completed",
        "occurred_at": "2026-07-18T01:02:03+00:00",
        "run": {
            "application_id": "demo",
            "task_id": "task_123",
            "run_id": "run_123",
            "run_dir": "/tmp/agentloom/runs/demo/run_123",
            "manifest_path": "/tmp/agentloom/runs/demo/run_123/manifest.json",
            "log_path": "/tmp/agentloom/runs/demo/run_123/logs/runtime.log",
        },
        "output": "final answer",
        "goal": goal,
    }


def test_json_run_preserves_structured_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = {"findings": ["missing guard"]}

    def execute(*_args, event_sink=None, **_kwargs):
        event_sink(_event("run.started"))
        event_sink(_event("run.completed", output=output))
        return SimpleNamespace(output=output, goal=None)

    monkeypatch.setattr(
        "agentloom.app.runner.execute_app",
        execute,
        raising=False,
    )

    result = CliRunner().invoke(
        main,
        ["run", "unused.yaml", "--output-format", "json"],
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout)["output"] == output


def test_json_run_preserves_explicit_null_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply_present = True

    def execute(*_args, event_sink=None, **_kwargs):
        event_sink(_event("run.started"))
        event_sink(_event("run.completed", output=None, answer_present=reply_present))
        return SimpleNamespace(output=None, goal=None)

    monkeypatch.setattr(
        "agentloom.app.runner.execute_app",
        execute,
        raising=False,
    )

    result = CliRunner().invoke(
        main,
        ["run", "unused.yaml", "--output-format", "json"],
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout)["output"] is None
    assert json.loads(result.stdout)["answer_present"] is True

    reply_present = False
    no_reply = CliRunner().invoke(
        main, ["run", "unused.yaml", "--output-format", "json"],
    )
    assert no_reply.exit_code == 0
    assert json.loads(no_reply.stdout)["output"] is None
    assert json.loads(no_reply.stdout)["answer_present"] is False


def test_jsonl_run_emits_only_lifecycle_events_on_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def execute(*_args, event_sink=None, **_kwargs):
        print("application console output")
        event_sink(_event("run.started"))
        event_sink(_event("run.completed", output="final answer"))
        return SimpleNamespace(output="final answer")

    monkeypatch.setattr("agentloom.app.runner.execute_app", execute, raising=False)

    result = CliRunner().invoke(
        main,
        ["run", "unused.yaml", "--output-format", "jsonl"],
    )

    assert result.exit_code == 0
    assert "application console output" in result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert records == [
        {
            "schema_version": 1,
            "event": "run.started",
            "occurred_at": "2026-07-18T01:02:03+00:00",
            "run": {
                "application_id": "demo",
                "task_id": "task_123",
                "run_id": "run_123",
                "run_dir": "/tmp/agentloom/runs/demo/run_123",
                "manifest_path": "/tmp/agentloom/runs/demo/run_123/manifest.json",
                "log_path": "/tmp/agentloom/runs/demo/run_123/logs/runtime.log",
            },
        },
        {
            "schema_version": 1,
            "event": "run.completed",
            "occurred_at": "2026-07-18T01:02:03+00:00",
            "run": {
                "application_id": "demo",
                "task_id": "task_123",
                "run_id": "run_123",
                "run_dir": "/tmp/agentloom/runs/demo/run_123",
                "manifest_path": "/tmp/agentloom/runs/demo/run_123/manifest.json",
                "log_path": "/tmp/agentloom/runs/demo/run_123/logs/runtime.log",
            },
            "output": "final answer",
        },
    ]


def test_jsonl_run_isolates_native_and_child_fd1_from_protocol_stdout() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_REPO_ROOT)
    script = textwrap.dedent(
        """
        import os
        import subprocess
        import sys
        from datetime import UTC, datetime
        from pathlib import Path
        from types import SimpleNamespace

        import agentloom.app.runner
        from agentloom.app.run import RunInfo, RunLifecycleEvent

        run_dir = Path("/tmp/agentloom/runs/demo/run_fd_isolation")
        run = RunInfo(
            application_id="demo",
            task_id="task_fd_isolation",
            run_id="run_fd_isolation",
            run_dir=run_dir,
            manifest_path=run_dir / "manifest.json",
            log_path=run_dir / "logs" / "runtime.log",
        )

        def event(name, output=None):
            return RunLifecycleEvent(
                event=name,
                run=run,
                occurred_at=datetime(2026, 7, 18, 1, 2, 3, tzinfo=UTC),
                output=output,
            )

        def execute(*_args, event_sink=None, **_kwargs):
            print("python stdout contamination", flush=True)
            os.write(1, b"native fd1 contamination\\n")
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import os; os.write(1, b'child fd1 contamination\\\\n')",
                ],
                check=True,
            )
            event_sink(event("run.started"))
            event_sink(event("run.completed", output="final answer"))
            return SimpleNamespace(output="final answer")

        agentloom.app.runner.execute_app = execute
        from agentloom.__main__ import main

        main(["run", "unused.yaml", "--output-format", "jsonl"])
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    records = [json.loads(line) for line in completed.stdout.splitlines()]
    assert [record["event"] for record in records] == [
        "run.started",
        "run.completed",
    ]
    assert "contamination" not in completed.stdout
    assert "python stdout contamination" in completed.stderr
    assert "native fd1 contamination" in completed.stderr
    assert "child fd1 contamination" in completed.stderr


def test_jsonl_preflight_failure_emits_run_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject(*_args, **_kwargs):
        raise ValueError("invalid application configuration")

    monkeypatch.setattr("agentloom.app.runner.execute_app", reject, raising=False)

    result = CliRunner().invoke(
        main,
        ["run", "invalid.yaml", "--output-format", "jsonl"],
    )

    assert result.exit_code == 1
    assert "Execution failed: invalid application configuration" in result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(records) == 1
    rejected = records[0]
    assert rejected["schema_version"] == 1
    assert rejected["event"] == "run.rejected"
    assert rejected["phase"] == "preflight"
    assert rejected["error"] == {
        "kind": "ValueError",
        "message": "invalid application configuration",
        "retryable": False,
    }
    assert "run" not in rejected
    datetime.fromisoformat(rejected["occurred_at"])


def test_jsonl_core_preflight_rejection_is_serialized_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject(*_args, event_sink=None, **_kwargs):
        event_sink(
            RunRejectedEvent(
                occurred_at=datetime(2026, 7, 18, 1, 2, 3, tzinfo=UTC),
                error=RunRejection(
                    kind="ValueError",
                    message="invalid application configuration",
                ),
            )
        )
        raise ValueError("invalid application configuration")

    monkeypatch.setattr("agentloom.app.runner.execute_app", reject, raising=False)

    result = CliRunner().invoke(
        main,
        ["run", "invalid.yaml", "--output-format", "jsonl"],
    )

    assert result.exit_code == 1
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert records == [
        {
            "schema_version": 1,
            "event": "run.rejected",
            "occurred_at": "2026-07-18T01:02:03+00:00",
            "phase": "preflight",
            "error": {
                "kind": "ValueError",
                "message": "invalid application configuration",
                "retryable": False,
            },
        }
    ]


def test_jsonl_allocated_failure_keeps_core_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def execute(*_args, event_sink=None, **_kwargs):
        event_sink(_event("run.started"))
        event_sink(
            _event(
                "run.failed",
                error="Agent execution failed: boom",
                phase="execution",
            )
        )
        raise ApplicationRunError(
            "Agent execution failed: boom",
            run=_run_info(),
            phase="execution",
            original_error=RuntimeError("boom"),
        )

    monkeypatch.setattr("agentloom.app.runner.execute_app", execute)

    result = CliRunner().invoke(
        main,
        ["run", "unused.yaml", "--output-format", "jsonl"],
    )

    assert result.exit_code == 1
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert [record["event"] for record in records] == [
        "run.started",
        "run.failed",
    ]
    assert records[-1]["error"] == "Agent execution failed: boom"
    assert records[-1]["phase"] == "execution"
    assert "Execution failed: Agent execution failed: boom" in result.stderr


def test_jsonl_allocated_interrupt_keeps_core_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def execute(*_args, event_sink=None, **_kwargs):
        event_sink(_event("run.started"))
        event_sink(
            _event(
                "run.interrupted",
                error="Application run interrupted",
                phase="execution",
            )
        )
        raise ApplicationRunInterrupted(
            "Application run interrupted",
            run=_run_info(),
            phase="execution",
            original_error=KeyboardInterrupt(),
        )

    monkeypatch.setattr("agentloom.app.runner.execute_app", execute)

    result = CliRunner().invoke(
        main,
        ["run", "unused.yaml", "--output-format", "jsonl"],
    )

    assert result.exit_code == 130
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert [record["event"] for record in records] == [
        "run.started",
        "run.interrupted",
    ]
    assert "Interrupted. Use --resume to continue." in result.stderr


def test_jsonl_node_probe_timeout_is_retryable_before_dispatch(monkeypatch):
    from agentloom.runtimes.pi.install import PiNodeProbeTimeout

    def execute(*_args, **_kwargs):
        raise PiNodeProbeTimeout('version', '/fixture/node')

    monkeypatch.setattr('agentloom.app.runner.execute_app', execute)
    result = CliRunner().invoke(main, ['run', 'unused.yaml', '--output-format', 'jsonl'])
    assert result.exit_code == 75
    record = json.loads(result.stdout)
    assert record['event'] == 'run.rejected'
    assert record['error']['retryable'] is True


def test_jsonl_transient_provider_failure_keeps_tempfail_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def execute(*_args, event_sink=None, **_kwargs):
        event_sink(_event("run.started"))
        event_sink(
            _event(
                "run.failed",
                error="Agent execution failed: provider timed out",
                phase="execution",
            )
        )
        provider_error = Timeout(
            "provider timed out",
            model="summary",
            llm_provider="openai",
        )
        failure = ApplicationRunError(
            "Agent execution failed: provider timed out",
            run=_run_info(),
            phase="execution",
            original_error=provider_error,
        )
        raise failure from provider_error

    monkeypatch.setattr("agentloom.app.runner.execute_app", execute)

    result = CliRunner().invoke(
        main,
        ["run", "unused.yaml", "--output-format", "jsonl"],
    )

    assert result.exit_code == 75
    assert [json.loads(line)["event"] for line in result.stdout.splitlines()] == [
        "run.started",
        "run.failed",
    ]


def test_text_interrupt_does_not_offer_unavailable_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def execute(*_args, **_kwargs):
        raise ApplicationRunInterrupted(
            "Application run interrupted during cleanup",
            run=_run_info(),
            phase="cleanup",
            original_error=KeyboardInterrupt(),
            resumable=False,
        )

    monkeypatch.setattr("agentloom.app.runner.execute_app", execute)

    result = CliRunner().invoke(main, ["run", "unused.yaml"])

    assert result.exit_code == 130
    assert "no resumable checkpoint is available" in result.stderr
    assert "--resume" not in result.stderr
