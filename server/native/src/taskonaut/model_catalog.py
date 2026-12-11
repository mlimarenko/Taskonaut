"""Readable route capabilities, separate from account entitlement and execution authority."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, get_args, get_origin

from openai.types.shared import ReasoningEffort as SDKReasoningEffort
from pydantic import BaseModel, ConfigDict, Field

from .inference_routes import InferenceProtocol, InferenceRoute, InferenceTransport

ModelAlias = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")]


class ReasoningEffort(StrEnum):
    NONE = "none"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class ModelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_serialization_defaults_required=True)

    model: ModelAlias
    effort: ReasoningEffort | None = None


class ModelDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_serialization_defaults_required=True)

    alias: str
    label: str
    provider: str
    model_id: str
    transport: InferenceTransport
    protocol: InferenceProtocol
    selectable: bool
    supported_efforts: tuple[ReasoningEffort, ...]
    default_effort: ReasoningEffort | None
    capability_source: str | None
    decision_bound_configured: bool


# Public capability facts from OpenAI's immutable Codex model catalog. These do
# not establish account entitlement; no provider request occurs while rendering.
OPENAI_CATALOG_SOURCE = (
    "https://github.com/openai/codex/blob/970111f6cb62cc02fe36a82ea7d71b37a2889c97/"
    "codex-rs/models-manager/models.json"
)
DEEPSEEK_THINKING_SOURCE = "https://api-docs.deepseek.com/guides/thinking_mode/"
_STANDARD = (ReasoningEffort.LOW, ReasoningEffort.MEDIUM, ReasoningEffort.HIGH, ReasoningEffort.XHIGH)
_EXTENDED = (*_STANDARD, ReasoningEffort.MAX)
# The gateway's metered OpenAI identity admits only an explicit maximum
# reasoning request. It is neither a provider default nor a family: any other
# LiteLLM alias keeps its declared capability instead of inheriting `max`.
_GATEWAY_MAX_EFFORT_MODELS = frozenset({"openai/gpt-6.2-sol"})
_OPENAI_MODELS: dict[str, tuple[str, tuple[ReasoningEffort, ...], ReasoningEffort]] = {
    "gpt-6-astra": ("GPT-6-Astra", _EXTENDED, ReasoningEffort.LOW),
    "gpt-6.1-sol": ("GPT-6.1-Sol", _EXTENDED, ReasoningEffort.LOW),
    "gpt-6-sol": ("GPT-6-Sol", _EXTENDED, ReasoningEffort.MEDIUM),
    "gpt-6-luna": ("GPT-6-Luna", _EXTENDED, ReasoningEffort.MEDIUM),
    "gpt-5.6-sol": ("GPT-5.6-Sol", _EXTENDED, ReasoningEffort.LOW),
    "gpt-5.6-terra": ("GPT-5.6-Terra", _EXTENDED, ReasoningEffort.MEDIUM),
    "gpt-5.6-luna": ("GPT-5.6-Luna", _EXTENDED, ReasoningEffort.MEDIUM),
    "gpt-5.5": ("GPT-5.5", _STANDARD, ReasoningEffort.MEDIUM),
}


def _literal_values(annotation: object) -> frozenset[str]:
    if get_origin(annotation) is Literal:
        return frozenset(value for value in get_args(annotation) if isinstance(value, str))
    return frozenset(value for child in get_args(annotation) for value in _literal_values(child))


_SDK_EFFORTS = _literal_values(SDKReasoningEffort)


def is_deepseek_flash_responses(route: InferenceRoute) -> bool:
    return (
        route.transport == "litellm" and route.protocol == "responses"
        and route.model.removeprefix("deepseek/") == "deepseek-flash"
    )


def describe_model(route: InferenceRoute) -> ModelDescriptor:
    known = _OPENAI_MODELS.get(route.model) if route.transport == "openai_subscription" else None
    gateway_max = (
        route.transport == "litellm" and route.protocol == "responses"
        and route.model in _GATEWAY_MAX_EFFORT_MODELS
    )
    flash = is_deepseek_flash_responses(route)
    if known:
        supported = known[1]
    elif flash:
        supported = (ReasoningEffort.NONE, ReasoningEffort.HIGH, ReasoningEffort.MAX)
    else:
        supported = (ReasoningEffort.MAX,) if gateway_max else ()
    efforts = tuple(value for value in supported if value.value in _SDK_EFFORTS)
    default = known[2] if known and known[2] in efforts else None
    return ModelDescriptor(
        alias=route.alias,
        label=route.label or (known[0] if known else route.model),
        provider=route.provider or ("OpenAI" if route.transport == "openai_subscription" else "LiteLLM"),
        model_id=route.model,
        transport=route.transport,
        protocol=route.protocol,
        selectable=route.selectable,
        supported_efforts=efforts,
        default_effort=default,
        capability_source=OPENAI_CATALOG_SOURCE if known else (DEEPSEEK_THINKING_SOURCE if flash else None),
        decision_bound_configured=route.decision_bound is not None,
    )


def validate_selection(
    route: InferenceRoute, selection: ModelSelection, *, requires_forced_tool_choice: bool = False,
) -> None:
    """Reject a route or effort that the agent/Responses path cannot serve."""
    if selection.model != route.alias:
        raise ValueError("The model selection does not match its configured route.")
    if route.protocol != "responses":
        raise ValueError("The selected route does not serve agent model inference.")
    if selection.effort is not None and selection.effort not in describe_model(route).supported_efforts:
        raise ValueError("The selected model does not support this reasoning effort.")
    if (requires_forced_tool_choice and is_deepseek_flash_responses(route)
            and selection.effort != ReasoningEffort.NONE):
        raise ValueError("DeepSeek Flash requires explicit reasoning effort 'none' for a forced tool choice.")
