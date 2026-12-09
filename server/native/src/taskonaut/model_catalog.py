"""Readable route capabilities, separate from account entitlement and execution authority."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, get_args, get_origin

from openai.types.shared import ReasoningEffort as SDKReasoningEffort
from pydantic import BaseModel, ConfigDict, Field

from .inference_routes import InferenceProtocol, InferenceRoute, InferenceTransport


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

    model: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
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


def describe_model(route: InferenceRoute) -> ModelDescriptor:
    known = _OPENAI_MODELS.get(route.model) if route.transport == "openai_subscription" else None
    flash = (
        route.transport == "litellm" and route.protocol == "responses"
        and route.model.removeprefix("deepseek/") == "deepseek-flash"
    )
    # The gateway can turn thinking off explicitly. Omitted effort still
    # leaves the provider default in effect for existing graph selections.
    supported = known[1] if known else ((ReasoningEffort.NONE,) if flash else ())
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


def validate_selection(route: InferenceRoute, selection: ModelSelection) -> None:
    """Reject a route or effort that the agent/Responses path cannot serve."""
    if selection.model != route.alias:
        raise ValueError("The model selection does not match its configured route.")
    if route.protocol != "responses":
        raise ValueError("The selected route does not serve agent model inference.")
    if selection.effort is not None and selection.effort not in describe_model(route).supported_efforts:
        raise ValueError("The selected model does not support this reasoning effort.")
