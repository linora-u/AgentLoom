"""Bind a real model catalog to an isolated test project without copying secrets."""

from pathlib import Path

from agentloom.config.config import UnifiedConfig, load_project_config
from agentloom.config.llm_config import LLMConfig


def live_config(workspace: Path, source: Path = Path(__file__).resolve().parents[2] / "config/system.yaml",
                *, limited_profiles: tuple[str, ...] = ()) -> UnifiedConfig:
    if source.name == "system.yaml":
        catalog = LLMConfig.from_directory(source.parent)
    else:
        catalog = LLMConfig.load_from_yaml(source)
    if limited_profiles:
        catalog = catalog.patch({"model": {
            name: {"timeout": 60, "num_retries": 0, "max_tokens": 2048, "max_output_tokens": 2048}
            for name in limited_profiles
        }}, path=Path(__file__))
    settings = load_project_config(workspace)
    return UnifiedConfig(settings.raw, settings.agent_root, catalog)
