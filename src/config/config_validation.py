"""System-level config validation and normalization."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator


class BoolParser:
    """Utility for tolerant boolean parsing."""

    _TRUTHY_STRINGS = frozenset({"true", "yes", "1", "on", "y"})
    _FALSY_STRINGS = frozenset({"false", "no", "0", "off", "n", ""})

    @classmethod
    def parse(
        cls,
        value: Any,
        *,
        default: bool = False,
        field_name: str = "value",
        logger: Any = None,
    ) -> bool:
        """Parse a boolean value with tolerance for common string representations."""
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value != 0
        if isinstance(value, str):
            normalised = value.strip().lower()
            if normalised in cls._TRUTHY_STRINGS:
                return True
            if normalised in cls._FALSY_STRINGS:
                return False
        if value is None:
            return default

        if logger is not None:
            logger.warning(
                "Unrecognised boolean for '%s': %r — defaulting to %s",
                field_name,
                value,
                default,
            )
        return default


class IntParser:
    """Utility for tolerant integer parsing."""

    @classmethod
    def parse(
        cls,
        value: Any,
        *,
        default: int = 0,
        field_name: str = "value",
        logger: Any = None,
        allow_bypass_strings: tuple[str, ...] = (),
    ) -> int | str:
        """Parse an integer value with tolerance for strings and bypass strings."""
        if isinstance(value, int):
            if isinstance(value, bool):  # bool is subclass of int in Python
                return 1 if value else 0
            return value
        if isinstance(value, str):
            val_str = value.strip()
            if val_str in allow_bypass_strings:
                return val_str
            try:
                return int(val_str)
            except ValueError:
                pass

        if logger is not None:
            logger.warning(
                "Unrecognised integer for '%s': %r — defaulting to %s",
                field_name,
                value,
                default,
            )
        return default


class FloatParser:
    """Utility for tolerant float parsing."""

    @classmethod
    def parse(
        cls,
        value: Any,
        *,
        default: float = 0.0,
        field_name: str = "value",
        logger: Any = None,
    ) -> float:
        """Parse a float value with tolerance for integer and string representations."""
        if isinstance(value, float):
            return value
        if isinstance(value, int):
            if isinstance(value, bool):
                return 1.0 if value else 0.0
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.strip())
            except ValueError:
                pass

        if logger is not None:
            logger.warning(
                "Unrecognised float for '%s': %r — defaulting to %s",
                field_name,
                value,
                default,
            )
        return default


class EnumParser:
    """Utility for tolerant choice parsing."""

    @classmethod
    def parse(
        cls,
        value: Any,
        choices_map: dict[str, Any],
        *,
        default: Any = None,
        ignore_case: bool = True,
        field_name: str = "value",
        logger: Any = None,
    ) -> Any:
        """Parse a choice based on a mapping, returning default if unrecognized."""
        if value is None:
            return default

        if isinstance(value, str):
            normalized = value.strip()
            if ignore_case:
                normalized = normalized.upper()

            if normalized in choices_map:
                return choices_map[normalized]
        else:
            # Also allow direct integer or object values if they exactly match values in choices_map
            # But normally choices_map keys are strings.
            pass

        if logger is not None:
            logger.warning(
                "Unrecognised choice for '%s': %r — defaulting to %r",
                field_name,
                value,
                default,
            )
        return default


class LogLevelParser:
    """Utility for parsing log levels."""

    OFF_LEVEL = logging.CRITICAL + 10

    @classmethod
    def parse(
        cls,
        value: Any,
        *,
        default: int = logging.INFO,
        field_name: str = "level",
        logger: Any = None,
    ) -> int:
        """Parse log level strings or integers into integer logging constants."""
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            normalized = value.strip().upper()
            if not normalized:
                return default
            if normalized == "OFF":
                return cls.OFF_LEVEL
            if normalized in logging._nameToLevel:
                return int(logging._nameToLevel[normalized])

        if logger is not None:
            logger.warning(
                "Unrecognised log level for '%s': %r — defaulting to %r",
                field_name,
                value,
                default,
            )
        return default


class SystemSettings(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str = "AgentLoom"
    version: str = "1.0.1"


class PathValidationRule(BaseModel):
    """A single path-validation rule targeting a group of tools."""
    model_config = ConfigDict(extra="allow")
    tools: list[str] = Field(default_factory=list)
    exclude_paths: list[str] = Field(default_factory=list)
    include_paths: list[str] = Field(default_factory=list)
    path_param_patterns: list[str] = Field(default_factory=list)


class ToolAccessControlSettings(BaseModel):
    """Tool access control settings.

    All path access rules are defined via ``path_validation`` entries.
    There are no global include/exclude fields — each rule specifies
    its own ``include_paths`` and ``exclude_paths`` for the tools it
    covers.  ``include_paths`` / ``exclude_paths`` support tilde (``~``)
    expansion, glob patterns (``fnmatch``), and the wildcard ``"*"``
    (match everything).  When a path matches both include and exclude,
    **exclude takes priority** (security-first).
    """
    model_config = ConfigDict(extra="allow")
    path_validation: list[PathValidationRule] = Field(default_factory=list)


class ExtensionTarget(BaseModel):
    """An explicit import reference. Validation must never execute extension code."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    module: str
    function: str

    @field_validator("module", "function")
    @classmethod
    def _identifier(cls, value: str, info: ValidationInfo) -> str:
        parts = value.split(".") if info.field_name == "module" else [value]
        if not all(part.isidentifier() for part in parts):
            raise ValueError(f"Invalid Python {info.field_name} name")
        return value


class TraceSettings(BaseModel):
    """Persistence policy for model, Tool and execution Trace payloads."""

    model_config = ConfigDict(extra="forbid")
    mode: Literal["full", "off"] = "full"
    target: ExtensionTarget | None = None

    @model_validator(mode="after")
    def _active_target(self) -> TraceSettings:
        if self.mode == "off" and self.target is not None:
            raise ValueError("A disabled trace cannot specify a recording function")
        return self

    @field_validator("mode", mode="before")
    @classmethod
    def _normalize_yaml_off(cls, value: Any) -> Any:
        # YAML 1.1 readers, including PyYAML, decode an unquoted ``off`` as
        # false. Accept that exact result so documented ``mode: off`` works.
        # True is intentionally rejected because it has no unambiguous mode.
        return "off" if value is False else value


class RuntimeSettings(BaseModel):
    """Canonical runtime-home and retention settings."""

    model_config = ConfigDict(extra="forbid")
    root_dir: str = ".agentloom"
    trace: TraceSettings = Field(default_factory=TraceSettings)
    successful_run_retention_days: int = Field(default=7, ge=0)
    failed_run_retention_days: int = Field(default=30, ge=0)
    artifact_retention_days: int = Field(default=3, ge=0)
    cleanup_interval_hours: int = Field(default=24, ge=24)

    @field_validator("root_dir")
    @classmethod
    def _validate_root_dir(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("runtime.root_dir must not be empty")
        return cleaned


class RedactionSettings(BaseModel):
    """Global redaction default; Applications may override it."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(default=True, strict=True)


class LoggingSettings(BaseModel):
    """Run-scoped logging settings with bounded file retention."""

    model_config = ConfigDict(extra="forbid")
    level: str | int = "INFO"
    console_enabled: bool = True
    file_enabled: bool = True
    max_file_bytes: int = Field(default=25 * 1024 * 1024, ge=1)
    backup_count: int = Field(default=3, ge=0)


class ApplicationReviewTriggerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["manual", "batch", "after_run"] = "batch"
    min_completed_runs: int = Field(default=5, ge=1)


class ProjectReviewTriggerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["manual", "batch", "after_run"] = "batch"
    min_candidates: int = Field(default=5, ge=1)


class ReviewApprovalSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fact: Literal["auto", "manual"] = "manual"
    experience: Literal["auto", "manual"] = "manual"


class ApplicationReviewSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_model: str = ""
    trigger: ApplicationReviewTriggerSettings = Field(
        default_factory=ApplicationReviewTriggerSettings
    )
    approval: ReviewApprovalSettings = Field(default_factory=ReviewApprovalSettings)

    @field_validator("review_model")
    @classmethod
    def _normalize_review_model(cls, value: str) -> str:
        return str(value or "").strip()


class ProjectReviewSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_model: str = ""
    trigger: ProjectReviewTriggerSettings = Field(
        default_factory=ProjectReviewTriggerSettings
    )
    approval: ReviewApprovalSettings = Field(default_factory=ReviewApprovalSettings)

    @field_validator("review_model")
    @classmethod
    def _normalize_review_model(cls, value: str) -> str:
        return str(value or "").strip()


class ReviewArtifactsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    markdown: bool = True
    review_auto_applied: bool = True


class SelfLearningReviewSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    application: ApplicationReviewSettings = Field(
        default_factory=ApplicationReviewSettings
    )
    project: ProjectReviewSettings = Field(default_factory=ProjectReviewSettings)
    artifacts: ReviewArtifactsSettings = Field(default_factory=ReviewArtifactsSettings)

    @model_validator(mode="after")
    def _require_models_when_enabled(self) -> SelfLearningReviewSettings:
        if not self.enabled:
            return self
        missing = [
            scope
            for scope in ("application", "project")
            if not getattr(self, scope).review_model
        ]
        if missing:
            fields = ", ".join(
                f"self_learning.review.{scope}.review_model" for scope in missing
            )
            raise ValueError(f"review.enabled=true requires non-empty {fields}")
        return self


class SelfLearningSettings(BaseModel):
    model_config = ConfigDict(extra="allow")
    enabled: bool = True
    review: SelfLearningReviewSettings = Field(default_factory=SelfLearningReviewSettings)


class SkillsSettings(BaseModel):
    """Additional local Skill discovery roots."""

    model_config = ConfigDict(extra="forbid")
    paths: list[str] = Field(default_factory=list)


class WorkerConcurrencySettings(BaseModel):
    """One explicit finite-map capacity; omitted values do not override defaults."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    concurrency: int = Field(default=1, gt=0, strict=True)


class AgentRoleSettings(BaseModel):
    """A named Application Worker and its queue capacity."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str
    concurrency: int = Field(gt=0, strict=True)

    @field_validator("path")
    @classmethod
    def _canonical_path(cls, value: str) -> str:
        path = Path(value)
        if (path.is_absolute() or ".." in path.parts or "\\" in value or
                value != path.as_posix() or path.suffix not in {".yaml", ".yml"}):
            raise ValueError("agents paths must be canonical Application-relative YAML paths")
        return value


class WorkerExecutionSettings(BaseModel):
    """System-level finite Worker execution policy, never an Agent YAML setting."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    defaults: WorkerConcurrencySettings = Field(default_factory=WorkerConcurrencySettings)
    workers: dict[str, WorkerConcurrencySettings] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _reject_supervisor_policy(cls, value: Any) -> Any:
        if isinstance(value, dict) and any(key in value for key in ("supervisor", "supervisors")):
            raise ValueError(
                "Supervisor worker_execution configuration is not supported in v1; "
                "use Application defaults/workers or the map concurrency argument"
            )
        return value


def validate_worker_execution(
    section: Mapping[str, Any] | WorkerExecutionSettings | None, *, scope: Literal["project", "application"]
) -> WorkerExecutionSettings:
    """Validate each source before composition can override invalid values."""
    settings = WorkerExecutionSettings.model_validate({} if section is None else section)
    if scope == "project" and "workers" in settings.model_fields_set:
        raise ValueError(
            "Project worker_execution must not contain Application-private workers; "
            "move workers to the Application config/system.yaml"
        )
    return settings


class ApplicationWorkers(BaseModel):
    """Compile role names into the existing path-keyed policy for maps and queues."""

    worker_execution: WorkerExecutionSettings = Field(default_factory=WorkerExecutionSettings)
    agents: dict[str, AgentRoleSettings] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_agents(self) -> ApplicationWorkers:
        if "agents" in self.model_fields_set:
            if "workers" in self.worker_execution.model_fields_set:
                raise ValueError("Declare either agents or worker_execution.workers, not both")
            capacities: dict[str, int] = {}
            for name, agent in self.agents.items():
                if not name.strip():
                    raise ValueError("agents names must be non-empty")
                if capacities.setdefault(agent.path, agent.concurrency) != agent.concurrency:
                    raise ValueError(f"Conflicting concurrency for shared Agent path {agent.path}")
        return self

    def execution_policy(self) -> WorkerExecutionSettings:
        if "agents" not in self.model_fields_set:
            return self.worker_execution
        workers = {
            role.path: WorkerConcurrencySettings(concurrency=role.concurrency)
            for role in self.agents.values()
        }
        return self.worker_execution.model_copy(update={"workers": workers})


class RootSettings(ApplicationWorkers):
    model_config = ConfigDict(extra="allow")
    system: SystemSettings = Field(default_factory=SystemSettings)
    tool_access_control: ToolAccessControlSettings = Field(default_factory=ToolAccessControlSettings)
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    redaction: RedactionSettings = Field(default_factory=RedactionSettings)
    context_engine: dict[str, Any] = Field(default_factory=dict)
    model: dict[str, Any] = Field(default_factory=dict)
    tools: list[Any] = Field(default_factory=list)
    default_toolsets: list[str] = Field(default_factory=list)
    toolsets: list[str] = Field(default_factory=list)
    shell_settings: dict[str, Any] = Field(default_factory=dict)
    tool_metadata: dict[str, Any] = Field(default_factory=dict)
    tool_output_limits: dict[str, Any] = Field(default_factory=dict)
    self_learning: SelfLearningSettings = Field(default_factory=SelfLearningSettings)
    hooks: dict[str, Any] = Field(default_factory=dict)
    skills: SkillsSettings = Field(default_factory=SkillsSettings)
    harnessing: dict[str, Any] = Field(default_factory=dict)

    @field_validator("harnessing", mode="before")
    @classmethod
    def _validate_harnessing_source(cls, value: Any, info: ValidationInfo) -> Any:
        # Keep configuration loading independent of importing Application at
        # module initialization. Complete policy resolution belongs to the
        # Application boundary, after project defaults have been composed.
        from agentloom.app.harnessing.policy import validate_harnessing_source

        validate_harnessing_source(
            value, scope="application", source=(info.context or {}).get("source", "system configuration")
        )
        return value


def raise_project_key_error(source: str) -> ValueError:
    return ValueError(
        f"Unsupported top-level key 'project' in {source}. "
        "Use 'tool_access_control' instead."
    )


def validate_system_snapshot(snapshot: dict[str, Any], source: str) -> None:
    if "project" in snapshot:
        raise raise_project_key_error(source)
    if "default_loaded_tools" in snapshot:
        raise ValueError(
            f"Unsupported top-level key 'default_loaded_tools' in {source}. "
            "Use 'default_toolsets' in system config or 'toolsets' in Agent YAML."
        )
    self_learning = snapshot.get("self_learning")
    if isinstance(self_learning, dict) and "root_dir" in self_learning:
        raise ValueError(
            f"Unsupported key 'self_learning.root_dir' in {source}. "
            "Use the single canonical 'runtime.root_dir'."
        )
    memory = self_learning.get("memory") if isinstance(self_learning, dict) else None
    if isinstance(memory, dict):
        legacy_review_keys = sorted(
            key for key in ("review_model", "write_approval") if key in memory
        )
        if legacy_review_keys:
            qualified = ", ".join(
                f"self_learning.memory.{key}" for key in legacy_review_keys
            )
            raise ValueError(
                f"Unsupported legacy review key(s) in {source}: {qualified}. "
                "Move review_model to self_learning.review.application.review_model "
                "and self_learning.review.project.review_model; replace "
                "write_approval with the per-scope approval.fact and "
                "approval.experience policies."
            )
    if "tools_mapping" in snapshot:
        raise ValueError(
            f"Unsupported key 'tools_mapping' in {source}. "
            "Skills no longer declare or map tool authority."
        )
    RootSettings.model_validate(snapshot, context={"source": source})


def normalize_tool_access_control_section(raw: dict[str, Any], agent_root: Path) -> None:
    tac_cfg = raw.setdefault("tool_access_control", {})
    if not isinstance(tac_cfg, dict):
        raise ValueError("tool_access_control must be a mapping")
