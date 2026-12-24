"""
Model type definitions and configuration.
"""

import json
from dataclasses import dataclass
from typing import Any, ClassVar

from agentloom.config import C
from agentloom.config.defaults import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL_CONTEXT_CACHE,
    DEFAULT_MODEL_MAX_RETRY_DELAY,
    DEFAULT_MODEL_NUM_RETRIES,
    DEFAULT_MODEL_REQUESTS_PER_MINUTE,
    DEFAULT_MODEL_RETRY_DELAY,
    DEFAULT_MODEL_TEMPERATURE,
    DEFAULT_MODEL_TIMEOUT,
)
from agentloom.config.model_adapters import AdapterKind
from agentloom.execution.logging import get_logger

logger = get_logger(__name__)


def _available_types_text(available: list[str]) -> str:
    return ", ".join(available) if available else "(none)"


def _missing_default_model_type_error(available: list[str]) -> str:
    return (
        "No model_type was provided and config/system.yaml does not set "
        "`model.default_model_type`; the model call was not started. "
        "Fix: add `model_type: <type>` to the Agent YAML, or set "
        "`model.default_model_type: <type>` in config/system.yaml. "
        f"Available model types: {_available_types_text(available)}."
    )


def _unknown_model_type_error(model_type: str, available: list[str]) -> str:
    return (
        f"Model type '{model_type}' is not defined in config/system.yaml; "
        "the model call was not started. "
        f"Available model types: {_available_types_text(available)}. "
        "Fix: set Agent YAML `model_type` to one of the available types, "
        f"or add `model.{model_type}.model: <provider/model>` in config/system.yaml."
    )


@dataclass
class ModelConfig:
    """Model configuration."""
    adapter: AdapterKind
    model_id: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    temperature: float = DEFAULT_MODEL_TEMPERATURE
    max_tokens: int = DEFAULT_MAX_TOKENS
    context_window: int = DEFAULT_MAX_TOKENS
    max_output_tokens: int | None = None
    input_token_reserve: int | None = None
    input_reserve_source: str | None = None
    output_cap_source: str | None = None
    max_model_output_tokens: int | None = None
    model_output_capability_source: str | None = None
    input_token_limit: int | None = None
    timeout: int = DEFAULT_MODEL_TIMEOUT  # seconds
    description: str = ""
    num_retries: int = DEFAULT_MODEL_NUM_RETRIES
    retry_delay: float = DEFAULT_MODEL_RETRY_DELAY
    max_retry_delay: float = DEFAULT_MODEL_MAX_RETRY_DELAY
    extra_headers: dict | None = None
    context_cache: bool = DEFAULT_MODEL_CONTEXT_CACHE
    system_prompt_boundary: str | None = None
    requests_per_minute: int = DEFAULT_MODEL_REQUESTS_PER_MINUTE
    # Whether the model supports provider-native structured output.
    supports_structured_output: bool = False
    # Extra parameters passed through to litellm.completion() (e.g. reasoning_effort,
    # extra_body for provider-specific features like DeepSeek thinking mode).
    extra_completion_params: dict[str, Any] | None = None

    def __post_init__(self):
        from agentloom.config.llm_config import LlmModelTypeSettings
        budget = {"model": self.model_id or "", "adapter": self.adapter, "context_window": self.context_window,
                  "max_output_tokens": self.max_output_tokens, "extra_completion_params": self.extra_completion_params,
                  "max_model_output_tokens": self.max_model_output_tokens,
                  "model_output_capability_source": self.model_output_capability_source}
        for name in ("input_token_reserve", "input_token_limit", "input_reserve_source", "output_cap_source"):
            if getattr(self, name) is not None:
                budget[name] = getattr(self, name)
        resolved = LlmModelTypeSettings(**budget)
        for name in ("max_output_tokens", "input_token_reserve", "input_token_limit", "input_reserve_source",
                     "output_cap_source", "extra_completion_params"):
            setattr(self, name, getattr(resolved, name))

    @property
    def usable_input_tokens(self) -> int:
        return self.input_token_limit


class ModelType:
    """
    Dynamic model type.
    """

    POWERFUL: ClassVar["ModelType"]
    FAST: ClassVar["ModelType"]
    SUMMARY: ClassVar["ModelType"]
    CUSTOM: ClassVar["ModelType"]

    def __init__(self, type_name: str):
        self._name = type_name.lower().strip()

    @property
    def value(self) -> str:
        return self._name

    @property
    def name(self) -> str:
        return self._name.upper()

    def __eq__(self, other) -> bool:
        if isinstance(other, ModelType):
            return self._name == other._name
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._name)

    def __repr__(self) -> str:
        return f"ModelType({self._name!r})"


    @classmethod
    def _make_const(cls, name: str) -> "ModelType":
        return cls(name)


ModelType.POWERFUL = ModelType._make_const("powerful")
ModelType.FAST = ModelType._make_const("fast")
ModelType.SUMMARY = ModelType._make_const("summary")
ModelType.CUSTOM = ModelType._make_const("custom")


def _build_model_config_from_yaml(type_name: str) -> ModelConfig:
    """
    Build a ModelConfig by reading merged config model section.
    """
    resolved = C.llm.for_type(type_name)

    # Parse extra_headers: accept dict or JSON string.
    raw_headers = resolved.extra_headers
    extra_headers: dict[str, Any] | None
    if isinstance(raw_headers, dict):
        extra_headers = raw_headers
    elif isinstance(raw_headers, str) and raw_headers.strip():
        try:
            parsed = json.loads(raw_headers)
            extra_headers = parsed if isinstance(parsed, dict) else None
        except (json.JSONDecodeError, ValueError):
            extra_headers = None
    else:
        extra_headers = None

    return ModelConfig(
        model_id=resolved.model,
        adapter=resolved.adapter,
        base_url=resolved.base_url or None,
        api_key=resolved.api_key or None,
        temperature=float(resolved.temperature),
        max_tokens=int(resolved.max_tokens),
        context_window=int(resolved.context_window),
        max_output_tokens=resolved.max_output_tokens,
        input_token_reserve=resolved.input_token_reserve,
        input_reserve_source=resolved.input_reserve_source,
        output_cap_source=resolved.output_cap_source,
        max_model_output_tokens=resolved.max_model_output_tokens,
        model_output_capability_source=resolved.model_output_capability_source,
        input_token_limit=int(resolved.input_token_limit),
        timeout=int(resolved.timeout),
        description=resolved.description,
        num_retries=int(resolved.num_retries),
        retry_delay=float(resolved.retry_delay),
        max_retry_delay=float(resolved.max_retry_delay),
        extra_headers=extra_headers,
        context_cache=bool(resolved.context_cache),
        system_prompt_boundary=getattr(resolved, 'system_prompt_boundary', None),
        requests_per_minute=int(resolved.requests_per_minute),
        supports_structured_output=resolved.supports_structured_output,
        extra_completion_params=getattr(resolved, 'extra_completion_params', None),
    )

class ModelTypeManager:
    """Model type manager – fully YAML-driven."""

    @classmethod
    def _get_available_types(cls) -> list[str]:
        """
        Return all model type names defined in config under 'model:',
        excluding reserved keys like 'default_model_type'.
        """
        return list(C.llm.available_types)

    @classmethod
    def get_llm_config(cls, model_type: "ModelType") -> ModelConfig:
        """
        Get LLM config for a model type.

        Args:
            model_type: ModelType instance.

        Returns:
            ModelConfig: LLM config for the model type.

        Raises:
            ValueError: Raised when the model type is not defined in YAML.
        """
        available = cls._get_available_types()
        if model_type.value not in available:
            raise ValueError(_unknown_model_type_error(model_type.value, available))
        return _build_model_config_from_yaml(model_type.value)

    @classmethod
    def get_description(cls, model_type: "ModelType") -> str:
        """
        Get model-type description.

        Args:
            model_type: ModelType instance.

        Returns:
            str: Model description.
        """
        return cls.get_llm_config(model_type).description

    @classmethod
    def resolve_model_type(cls, model_type: str | None) -> "ModelType":
        """
        Resolve a model type string to a ModelType instance.

        If `model_type` is None or empty, uses the effective default model type
        from YAML (model.default_model_type). If that key is unset, the
        framework raises ``ValueError`` immediately.

        If `model_type` is explicitly specified but not defined in
        system.yaml, a ``ValueError`` is raised to surface configuration
        errors early.

        Args:
            model_type: Model type string (can be None),
                      e.g. "powerful", "fast", "my_custom_type"

        Returns:
            ModelType: Resolved model type.

        Raises:
            ValueError: When the explicitly requested model type is not
                defined in system.yaml.
        """
        if not model_type:
            default_type = (C.default_model_type or "").strip()
            if not default_type:
                raise ValueError(_missing_default_model_type_error(cls._get_available_types()))
            return ModelType(default_type)

        type_name = model_type.lower().strip()
        available = cls._get_available_types()

        if type_name in available:
            return ModelType(type_name)

        raise ValueError(_unknown_model_type_error(model_type, available))
