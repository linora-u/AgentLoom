"""Public projection of execution configuration; never reused as runtime input."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agentloom.config.config import EffectiveAgentConfigSnapshot

_SOURCE_NAMES = {"global_system": "global", "application_system": "application", "agent": "agent"}
_PRIVATE_KEYS = {"model", "llm", "langfuse"}
_SECRET_KEYS = {
    "api_key",
    "password",
    "secret",
    "secret_key",
    "private_key",
    "access_token",
    "refresh_token",
    "authorization",
    "cookie",
    "headers",
    "extra_headers",
    "env",
    "base_url",
    # Connection URLs can embed userinfo, signed queries or path credentials.
    # Their public projection is never used as the execution configuration.
    "url",
}


def display_path(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def public_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): "[redacted]"
            if str(key).lower() in _SECRET_KEYS
            or any(marker in str(key).lower() for marker in ("password", "secret", "api_key", "authorization"))
            else public_value(item)
            for key, item in value.items()
            if not str(key).startswith("_") and key not in _PRIVATE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [public_value(item) for item in value]
    return value


def configuration_projection(snapshot: EffectiveAgentConfigSnapshot, root: Path) -> dict[str, Any]:
    sources: dict[str, dict[str, str]] = {}

    def record(value: Mapping, prefix: str, source: dict[str, str]):
        for key, child in value.items():
            if str(key).startswith("_") or key in _PRIVATE_KEYS:
                continue
            path = f"{prefix}.{key}" if prefix else str(key)
            if not isinstance(child, Mapping):
                for prior in tuple(sources):
                    if prior.startswith(path + "."):
                        del sources[prior]
            sources[path] = source.copy()
            if isinstance(child, Mapping):
                record(child, path, source)

    for layer in snapshot.layers:
        record(
            layer.data,
            "",
            {"source": _SOURCE_NAMES.get(layer.name, layer.name), "source_path": display_path(layer.source_path, root)},
        )
    values = public_value(snapshot.values)
    # Hooks compose by stable ID, not by recursive dict/list merging. Present
    # the same compiled plan that execution consumes, with per-handler origins.
    from agentloom.execution.hooks.config import HookConfigLayer, HookPlanCompiler

    plan = HookPlanCompiler().compile(
        tuple(
            HookConfigLayer(layer.name, layer.data, layer.root, layer.source_path, index)
            for index, layer in enumerate(snapshot.layers)
        )
    )
    hook_plan = []
    if any("hooks" in layer.data for layer in snapshot.layers):
        values["hooks"] = {}
    for handler in plan.handlers:
        spec = handler.spec
        if spec is None:
            continue
        entry = {"id": spec.hook_id, "matcher": spec.matcher}
        if handler.python_spec is not None:
            entry.update(spec.target_fields())
        else:
            entry["timeout"] = spec.timeout
        values["hooks"].setdefault(spec.event.value, []).append(entry)
        hook_plan.append(
            {
                **entry,
                "event": spec.event.value,
                "source": _SOURCE_NAMES.get(spec.layer_name, spec.layer_name),
                "source_path": display_path(spec.source_path, root),
            }
        )
    return {"values": values, "sources": sources, "hook_plan": hook_plan}


def configuration_summary(base, yaml_path: str) -> str:
    """Render only public operational fields from the execution preflight."""
    from agentloom.app.application import _system_settings
    from agentloom.app.definition import (
        inspect_application_definition,
        load_prepared_agent_definition,
        model_catalog,
        selected_model_type,
    )
    from agentloom.config.config_validation import ApplicationWorkers
    from agentloom.config.paths import configuration_root, resolve_config_path
    from agentloom.execution.concurrency.policy import resolve_worker_execution
    from agentloom.tools.selection import resolve_runtime_toolsets

    root = base.agent_root
    path = resolve_config_path(yaml_path, root)
    if not path.is_relative_to(root) or path.suffix.lower() not in {".yaml", ".yml"}:
        raise ValueError("Choose an Agent YAML inside the project")
    app = configuration_root(path, root)
    application, _ = _system_settings(base, app) if app != root else ({}, {})
    identity = path.relative_to(app).as_posix()
    roles = [name for name, role in application.get("agents", {}).items() if role["path"] == identity]
    definition = load_prepared_agent_definition(path, project_root=root)
    inspection = inspect_application_definition(
        root, str(path), definition, base_config=base, application_config=application,
        root_is_worker=bool(roles or "input_schema" in definition),
    )
    if inspection.errors:
        raise ValueError("\n".join(inspection.errors))
    snapshot = inspection.snapshots[path]
    display = configuration_projection(snapshot, root)
    settings, sources = display["values"], display["sources"]
    workflow = display_path(path, root)
    lines = []

    def origin(key):
        return sources.get(key, {}).get("source_path", "framework default")

    def row(label, value, source):
        lines.append(f"{label:<15} {value}  ← {source}")

    catalog = snapshot.llm
    profile = selected_model_type(definition, model_catalog(catalog))
    model = catalog.for_type(profile)

    def model_source(key, name=profile):
        source = catalog.source_for(name, key)
        return display_path(source, root) if source else "programmatic configuration"

    row("Agent", definition["name"], workflow)
    row("Runtime", definition["agent_runtime"], workflow)
    row("Model", profile, workflow if definition.get("model_type") else
        model_source("default_model_type", "default_model_type"))
    row("Adapter", model.adapter, model_source("adapter"))
    search = (model.extra_completion_params or {}).get("web_search")
    if search is not None:
        row("Web Search", search, model_source("web_search"))
    policy = resolve_worker_execution(
        identity, project=base.raw.get("worker_execution"),
        application=ApplicationWorkers.model_validate(application).execution_policy(),
    )
    if roles:
        row("Roles", ", ".join(roles), origin(f"agents.{roles[0]}.path"))
    if roles or "input_schema" in definition or policy.source == "application_worker":
        source = {
            "framework_default": "framework default",
            "project_system": "config/system.yaml",
            "application_system": display_path(app / "config/system.yaml", root),
            "application_worker": display_path(app / "config/system.yaml", root),
        }[policy.source]
        row("Concurrency", policy.concurrency, source)

    enabled = settings.get("checkpoint", {}).get("enabled", True)
    row("Checkpoint", "enabled" if enabled else "disabled", origin("checkpoint.enabled"))
    trace = settings.get("runtime", {}).get("trace", {})
    target = trace.get("target")
    backend = "off" if trace.get("mode") == "off" else "local"
    if target:
        backend = f"{target['module']}.{target['function']}"
    row("Trace", backend, origin("runtime.trace"))
    lines.append("\nTools")
    for name in resolve_runtime_toolsets(definition, snapshot.values):
        row("  " + name, "", origin("toolsets" if "toolsets" in settings else "default_toolsets"))
    for tool in settings.get("tools", ()):
        binding = tool.get("factory", tool)
        target = f"{binding['module']}.{binding['function']}" if "module" in binding else ""
        row("  " + tool["name"], target, origin("tools"))
    if display["hook_plan"]:
        lines.append("\nHooks")
        for hook in display["hook_plan"]:
            target = f"{hook['module']}.{hook['function']}" if "module" in hook else "shell"
            row("  " + hook["event"], f"{target} ({hook['id']})", hook["source_path"])
    return "\n".join(lines)
