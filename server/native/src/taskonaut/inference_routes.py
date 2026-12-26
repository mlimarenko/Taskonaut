"""Explicit transport and account authority for the existing model registry.

`openai_subscription` survives only to read retained manifests and billing
records. Configuration accepts no such route: every active transport is the
LiteLLM gateway.
"""

import hashlib
import hmac
import json
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Self, get_args, get_origin

from openai.types.shared import ReasoningEffort as SDKReasoningEffort
from pydantic import BaseModel, ConfigDict, Field, model_validator

PRINTABLE_ASCII_PATTERN = r"^[!-~]+$"

SUBSCRIPTION_BASE = "https://chatgpt.com/backend-api/codex"
SUBSCRIPTION_GATEWAY_SCOPE = hashlib.sha256(SUBSCRIPTION_BASE.encode()).hexdigest()
InferenceTransport = Literal["litellm", "openai_subscription"]
InferenceProtocol = Literal["responses", "decisions"]
INCLUDED_RESPONSES_FIELDS = frozenset({
    "model", "input", "instructions", "stream", "tools", "tool_choice",
    "parallel_tool_calls", "max_output_tokens", "reasoning", "text",
    "store", "include", "truncation", "prompt_cache_key", "metadata", "user",
})


class NativeModelWindow(BaseModel):
    """Protected provider capabilities, not parameters sent to the model."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    model: str = Field(min_length=1, max_length=200, pattern=PRINTABLE_ASCII_PATTERN)
    input_tokens: int = Field(gt=0, strict=True)
    output_tokens: int = Field(ge=0, strict=True)
    shared_context: bool = Field(default=False, strict=True)
    peak_input_usd_per_million: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    peak_output_usd_per_million: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)


class ReasoningEffort(StrEnum):
    NONE = "none"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


def _literal_values(annotation: object) -> frozenset[str]:
    if get_origin(annotation) is Literal:
        return frozenset(value for value in get_args(annotation) if isinstance(value, str))
    return frozenset(value for child in get_args(annotation) for value in _literal_values(child))


SDK_EFFORTS = _literal_values(SDKReasoningEffort)
# The installation's standing output ceiling. An output-priced Decisions route
# can only be admitted with a documented gateway bound at or below it.
DECISION_OUTPUT_CEILING = 1024


class DecisionBound(BaseModel):
    """A documented, per-gateway-key ceiling for one Decisions route.

    The Decisions wire contract carries no token ceiling, so this explicit
    statement is the only pre-dispatch guarantee. It is bound to one gateway
    and one virtual key: a rotated key or a different endpoint must be
    re-verified instead of inheriting the claim.

    Exactly one paid side is stated. An output-priced route carries the
    gateway's documented ``max_output_tokens``. A route whose provider charges
    only input carries the documented ``max_input_tokens`` instead; output
    tokens are still reported and recorded, never assumed to be zero.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    gateway_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    key_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    model: str = Field(min_length=1, max_length=200, pattern=PRINTABLE_ASCII_PATTERN)
    # Exact provider model ID echoed in the response, when the gateway routes
    # under a provider-qualified ID such as `typesafe/jev-1.14.0`.
    response_model: str | None = Field(default=None, min_length=1, max_length=200, pattern=PRINTABLE_ASCII_PATTERN)
    max_output_tokens: int | None = Field(default=None, strict=True, ge=1, le=DECISION_OUTPUT_CEILING)
    max_input_tokens: int | None = Field(default=None, strict=True, ge=1024)
    evidence: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def complete(self) -> Self:
        if (self.max_output_tokens is None) == (self.max_input_tokens is None):
            raise ValueError("A Decisions bound states exactly one paid token ceiling.")
        if self.evidence != self.evidence.strip() or not self.evidence.isprintable():
            raise ValueError("A Decisions bound requires a printable evidence reference.")
        return self

    @property
    def response_identity(self) -> str:
        """The provider model ID the response must echo."""
        return self.response_model or self.model

    def permits_usage(self, input_tokens: int, output_tokens: int) -> bool:
        if input_tokens < 0 or output_tokens < 0:
            return False
        if self.max_output_tokens is not None:
            return output_tokens <= self.max_output_tokens
        return self.max_input_tokens is not None and 0 < input_tokens <= self.max_input_tokens and output_tokens > 0


class InferenceRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    alias: str = Field(min_length=1, max_length=200, pattern=PRINTABLE_ASCII_PATTERN)
    model: str = Field(min_length=1, max_length=200, pattern=PRINTABLE_ASCII_PATTERN)
    transport: InferenceTransport
    account: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    roles: tuple[str, ...] = Field(default=("admin", "member"), min_length=1, max_length=32)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    provider: str | None = Field(default=None, min_length=1, max_length=80)
    selectable: bool = Field(default=True, strict=True)
    protocol: InferenceProtocol = "responses"
    supported_efforts: tuple[ReasoningEffort, ...] | None = Field(default=None, min_length=1, max_length=7)
    # Absent means the route is visible but not admitted for inference.
    decision_bound: DecisionBound | None = None
    included_only: bool = Field(default=False, strict=True)
    native_window: NativeModelWindow | None = None
    supports_images: bool = Field(default=False, strict=True)
    thinking_enabled_by_default: bool = Field(default=False, strict=True)
    supports_forced_tool_choice_with_thinking: bool = Field(default=True, strict=True)
    send_reasoning_ids: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def complete(self) -> Self:
        if (self.transport == "openai_subscription") != (self.account is not None):
            raise ValueError("Only subscription routes require an explicit account.")
        if any((
            self.supports_images, self.thinking_enabled_by_default,
            not self.supports_forced_tool_choice_with_thinking, self.send_reasoning_ids,
        )) and (self.transport != "litellm" or self.protocol != "responses"):
            raise ValueError("Only gateway Responses routes may declare response capabilities.")
        if not self.roles or any(not role or not role.isascii() or not role.isidentifier() for role in self.roles):
            raise ValueError("Routes require explicit valid roles.")
        for value in (self.label, self.provider):
            if value is not None and (value != value.strip() or not value.isprintable()):
                raise ValueError("Model display metadata requires nonempty printable labels.")
        if self.protocol == "decisions" and self.transport != "litellm":
            raise ValueError("The Decisions protocol is served only by the configured gateway.")
        if self.supported_efforts is not None:
            if self.transport != "litellm" or self.protocol != "responses":
                raise ValueError("Only gateway Responses routes may declare reasoning efforts.")
            if len(set(self.supported_efforts)) != len(self.supported_efforts):
                raise ValueError("Reasoning efforts must be unique.")
            if any(effort.value not in SDK_EFFORTS for effort in self.supported_efforts):
                raise ValueError("A declared reasoning effort is not supported by the installed SDK.")
        if self.decision_bound is not None:
            if self.protocol != "decisions":
                raise ValueError("Only a Decisions route may declare a Decisions output bound.")
            if self.decision_bound.model != self.model:
                raise ValueError("A Decisions output bound must name the route's exact gateway model.")
        if self.included_only:
            if self.transport != "litellm" or self.protocol != "responses" or self.decision_bound is not None:
                raise ValueError("Included-only routes require gateway Responses without a Decisions bound.")
            if self.supported_efforts is None:
                raise ValueError("Included-only routes require explicit allowed reasoning efforts.")
            if self.native_window is None:
                raise ValueError("Included-only routes require a native input/output window.")
            if self.native_window.model != self.model:
                raise ValueError("An included-only native window must name the route's exact gateway model.")
            if self.native_window.output_tokens <= 0:
                raise ValueError("An included-only Responses window requires a positive output allowance.")
            if (
                self.native_window.peak_input_usd_per_million is not None
                or self.native_window.peak_output_usd_per_million is not None
            ):
                raise ValueError("Included-only routes have no paid tariff or peak price.")
        elif self.native_window is not None:
            raise ValueError("Only included-only routes declare a native window.")
        return self

    @property
    def authority_identity(self) -> tuple[object, ...]:
        """Presentation edits cannot change or replace the admitted route authority."""
        identity = (self.alias, self.model, self.transport, self.account, self.roles)
        if self.protocol == "decisions":
            bound = self.decision_bound
            return (*identity, self.protocol, hashlib.sha256(bound.model_dump_json().encode()).hexdigest() if bound else None)
        if self.included_only:
            included = json.dumps({
                "window": self.native_window.model_dump(mode="json"),
                "supported_efforts": [effort.value for effort in self.supported_efforts or ()],
            }, sort_keys=True, separators=(",", ":"))
            return (*identity, "included_only", hashlib.sha256(included.encode()).hexdigest())
        return identity

    def authorize(self, role: str) -> None:
        if role not in self.roles:
            raise PermissionError("The selected model/account is not permitted for this role.")

    def require_selectable(self) -> None:
        if not self.selectable:
            raise ValueError("This model is not offered for new selections.")

    @property
    def subscription_scope(self) -> tuple[str, str]:
        if self.transport != "openai_subscription":
            raise ValueError("Not a subscription route.")
        return (
            SUBSCRIPTION_GATEWAY_SCOPE,
            hashlib.sha256(f"openai_subscription/{self.account}".encode()).hexdigest(),
        )


def verified_decision_bound(
    route: InferenceRoute, *, gateway_sha256: str, key_sha256: str,
) -> DecisionBound:
    """Return the route's bound only when it covers this exact gateway and key."""
    bound = route.decision_bound
    if route.protocol != "decisions" or bound is None:
        raise ValueError("The Decisions route has no verified per-key bound.")
    if (
        bound.model != route.model
        or not hmac.compare_digest(bound.gateway_sha256, gateway_sha256)
        or not hmac.compare_digest(bound.key_sha256, key_sha256)
    ):
        raise ValueError("The Decisions bound does not cover this gateway key.")
    return bound
