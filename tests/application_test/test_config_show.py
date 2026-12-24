"""Inspect the same configuration as a Run without executing application code."""

from __future__ import annotations

import pytest
import yaml
from agentloom.__main__ import main
from agentloom.config.config import bind_config, load_project_config
from click.testing import CliRunner


@pytest.fixture
def workspace(tmp_path):
    app = tmp_path / "applications/a"
    for folder in (tmp_path / "config", app / "config", app / "workflows"):
        folder.mkdir(parents=True)
    (tmp_path / "config/system.yaml").write_text(
        "model:\n  default_model_type: test\n  test: {model: example, adapter: openai_chat}\n"
        "trace: {backend: local}\n"
    )
    (app / "config/system.yaml").write_text(
        "agents:\n  research: {path: workflows/check.yaml, concurrency: 7}\n"
        "trace: {backend: 'off'}\ncheckpoint: {enabled: false}\n"
    )
    (app / "config/model.local.yaml").write_text(
        "model:\n  test: {api_key: 'do-not-display', base_url: 'https://private.invalid'}\n"
    )
    path = app / "workflows/check.yaml"
    (app / "plugin.py").write_text("raise RuntimeError('config show must never import this module')")
    path.write_text(yaml.safe_dump({
        "name": "check", "task": "Keep this private", "description": "Check facts",
        "agent_runtime": "pi", "toolsets": [], "tools": [{"name": "read"}],
        "hooks": {"Stop": [{"id": "done", "module": "applications.a.plugin", "function": "guard"}],
                  "SessionEnd": [{"id": "final", "command": "echo private-command"}]},
    }))
    return path


def invoke(tmp_path, path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with bind_config(load_project_config(tmp_path)):
        return CliRunner().invoke(main, ["config", "show", str(path.relative_to(tmp_path))])


def test_show_resolves_effective_sources_without_starting_a_run(tmp_path, workspace, monkeypatch):
    result = invoke(tmp_path, workspace, monkeypatch)
    assert result.exit_code == 0, result.output
    for line, parts in {
        "Runtime": ("pi", "applications/a/workflows/check.yaml"),
        "Model": ("test", "config/system.yaml"),
        "Adapter": ("openai_chat", "config/system.yaml"),
        "Concurrency": ("7", "applications/a/config/system.yaml"),
        "Trace": ("off", "applications/a/config/system.yaml"),
        "Checkpoint": ("disabled", "applications/a/config/system.yaml"),
        "Stop": ("applications.a.plugin.guard", "applications/a/workflows/check.yaml"),
    }.items():
        actual = next(row for row in result.output.splitlines() if row.strip().startswith(line))
        assert all(part in actual for part in parts), actual
    assert "read" in result.output
    assert not any(value in result.output for value in (
        "private-command", "Keep this private", "do-not-display", "private.invalid",
    ))
    assert not (tmp_path / ".agentloom").exists()


def test_show_rejects_invalid_hook_without_executing_it(tmp_path, workspace, monkeypatch):
    data = yaml.safe_load(workspace.read_text())
    del data["hooks"]["Stop"][0]["function"]
    workspace.write_text(yaml.safe_dump(data))
    result = invoke(tmp_path, workspace, monkeypatch)
    assert result.exit_code != 0
    assert "function" in result.output
    assert "private-command" not in result.output
