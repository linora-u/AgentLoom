"""Strict, credential-free loading for project ``config/system.yaml``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config_validation import ExtensionTarget, validate_system_snapshot, validate_worker_execution
from .layered_builder import LayeredConfigBuilder
from .yaml_loader import load_unique_yaml

SYSTEM_CONFIG_NAME = "system.yaml"
_LLM_ONLY_TOP_LEVEL_KEYS = {"model", "llm", "langfuse"}


def load_config_mapping(
    path: Path,
    *,
    require_exists: bool = False,
) -> dict[str, Any]:
    """Load one YAML mapping, rejecting duplicate keys and non-file nodes."""

    if path.is_symlink():
        raise ValueError(f"Configuration path must not be a symlink: {path}")
    if not path.exists():
        if require_exists:
            raise FileNotFoundError(f"Configuration file does not exist: {path}")
        return {}
    if not path.is_file():
        raise ValueError(f"Configuration path must be a regular file: {path}")
    with path.open("r", encoding="utf-8") as stream:
        loaded = load_unique_yaml(stream) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Configuration file must contain a mapping: {path}")
    return loaded


def public_catalog(document: dict[str, Any]) -> dict[str, Any]:
    """Keep credentials in the private file or the runtime's credential store."""
    model = document.get("model", {})
    if isinstance(model, dict):
        for profile in model.values():
            if isinstance(profile, dict) and {"api_key", "extra_headers"} & profile.keys():
                raise ValueError("Move api_key and extra_headers from system.yaml to model.local.yaml")
    langfuse = document.get("langfuse", {})
    if isinstance(langfuse, dict) and {"public_key", "private_key", "secret_key"} & langfuse.keys():
        raise ValueError("Move Langfuse credentials from system.yaml to model.local.yaml")
    return {key: document[key] for key in ("model", "langfuse") if key in document}


def filter_llm_only_top_level_keys(
    config_map: dict[str, Any] | None,
    *,
    source_name: str,
) -> dict[str, Any]:
    """Keep model credentials out of system configuration layers."""

    if config_map and "llm" in config_map:
        raise ValueError(f"{source_name}: use model in system.yaml, not llm")
    settings = {k: v for k, v in (config_map or {}).items() if k not in _LLM_ONLY_TOP_LEVEL_KEYS}
    if "trace" in settings:
        runtime = settings.get("runtime", {})
        if not isinstance(runtime, dict) or "trace" in runtime:
            raise ValueError(f"{source_name}: declare only one of trace and runtime.trace")
        trace = settings.pop("trace")
        if isinstance(trace, dict) and set(trace) == {"backend"}:
            backend = "off" if trace["backend"] is False else trace["backend"]
            if backend not in ("local", "off"):
                raise ValueError(f"{source_name}: trace.backend must be local or off")
            policy = {"mode": "full" if backend == "local" else "off"}
        else:
            try:
                target = ExtensionTarget.model_validate(trace)
            except ValueError as exc:
                raise ValueError(f"{source_name}: trace requires backend or module + function") from exc
            policy = {"mode": "full", "target": target.model_dump()}
        settings["runtime"] = {**runtime, "trace": policy}
    return settings


def load_project_system_config(
    project_root: Path | str,
    *,
    require_exists: bool = True,
) -> dict[str, Any]:
    """Load and validate a project's system config without reading LLM secrets."""

    agent_root = Path(project_root).expanduser().resolve()
    system_path = agent_root / "config" / SYSTEM_CONFIG_NAME
    return project_system_settings(load_config_mapping(system_path, require_exists=require_exists), system_path)


def project_system_settings(document: dict[str, Any], system_path: Path) -> dict[str, Any]:
    """Validate the public settings in the same document used for model selection."""
    system_yaml = filter_llm_only_top_level_keys(document, source_name=str(system_path))
    if "agents" in system_yaml:
        raise ValueError("Define agents in the Application config/system.yaml")
    # Validate project scope before an Application can override these values.
    if "worker_execution" in system_yaml:
        validate_worker_execution(system_yaml["worker_execution"], scope="project")
    if "harnessing" in system_yaml:
        from agentloom.app.harnessing.policy import validate_harnessing_source

        validate_harnessing_source(system_yaml["harnessing"], scope="project", source=str(system_path))
    layered_builder = LayeredConfigBuilder(
        validate_hook=lambda snapshot, overlay: validate_system_snapshot(
            snapshot,
            overlay.name,
        )
    )
    layered_builder.apply_mapping("config/system.yaml", system_yaml)
    return layered_builder.build()
