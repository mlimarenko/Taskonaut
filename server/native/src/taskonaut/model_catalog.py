"""Readable route capabilities, separate from account entitlement and execution authority."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from .inference_routes import (
    SDK_EFFORTS,
    InferenceProtocol,
    InferenceRoute,
    InferenceTransport,
    ReasoningEffort,
)

ModelAlias = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")]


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


def is_deepseek_flash_responses(route: InferenceRoute) -> bool:
    return (
        route.transport == "litellm" and route.protocol == "responses"
        and route.model.removeprefix("deepseek/") == "deepseek-flash"
    )


def describe_model(route: InferenceRoute) -> ModelDescriptor:
    known = _OPENAI_MODELS.get(route.model) if route.transport == "openai_subscription" else None
    if known:
        supported = known[1]
    else:
        supported = route.supported_efforts or ()
    efforts = tuple(value for value in supported if value.value in SDK_EFFORTS)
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
        capability_source=OPENAI_CATALOG_SOURCE if known else ("configured_gateway_route" if route.supported_efforts else None),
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
    if route.included_only:
        if selection.effort is None:
            raise ValueError("Included-only routes require an explicit reasoning effort.")
        if selection.effort not in describe_model(route).supported_efforts:
            raise ValueError("The selected model does not support this reasoning effort.")
    elif selection.effort is not None and selection.effort not in describe_model(route).supported_efforts:
        raise ValueError("The selected model does not support this reasoning effort.")
    if (requires_forced_tool_choice and is_deepseek_flash_responses(route)
            and selection.effort != ReasoningEffort.NONE):
        raise ValueError("DeepSeek Flash requires explicit reasoning effort 'none' for a forced tool choice.")
