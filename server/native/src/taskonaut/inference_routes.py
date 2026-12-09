"""Explicit transport and account authority for the existing model registry.

`openai_subscription` survives only to read retained manifests and billing
records. Configuration accepts no such route: every active transport is the
LiteLLM gateway.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

SUBSCRIPTION_BASE = "https://chatgpt.com/backend-api/codex"
SUBSCRIPTION_GATEWAY_SCOPE = hashlib.sha256(SUBSCRIPTION_BASE.encode()).hexdigest()
InferenceTransport = Literal["litellm", "openai_subscription"]
InferenceProtocol = Literal["responses", "decisions"]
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
    model: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    # Exact provider model ID echoed in the response, when the gateway routes
    # under a provider-qualified ID such as `typesafe/jev-1.14.0`.
    response_model: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"^[!-~]+$")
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

    alias: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    model: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    transport: InferenceTransport
    account: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    roles: tuple[str, ...] = Field(default=("admin", "member"), min_length=1, max_length=32)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    provider: str | None = Field(default=None, min_length=1, max_length=80)
    selectable: bool = Field(default=True, strict=True)
    protocol: InferenceProtocol = "responses"
    # Absent means the route is visible but not admitted for inference.
    decision_bound: DecisionBound | None = None

    @model_validator(mode="after")
    def complete(self) -> Self:
        if (self.transport == "openai_subscription") != (self.account is not None):
            raise ValueError("Only subscription routes require an explicit account.")
        if not self.roles or any(not role or not role.isascii() or not role.isidentifier() for role in self.roles):
            raise ValueError("Routes require explicit valid roles.")
        for value in (self.label, self.provider):
            if value is not None and (value != value.strip() or not value.isprintable()):
                raise ValueError("Model display metadata requires nonempty printable labels.")
        if self.protocol == "decisions" and self.transport != "litellm":
            raise ValueError("The Decisions protocol is served only by the configured gateway.")
        if self.decision_bound is not None:
            if self.protocol != "decisions":
                raise ValueError("Only a Decisions route may declare a Decisions output bound.")
            if self.decision_bound.model != self.model:
                raise ValueError("A Decisions output bound must name the route's exact gateway model.")
        return self

    @property
    def authority_identity(self) -> tuple[object, ...]:
        """Presentation edits cannot change or replace the admitted route authority."""
        identity = (self.alias, self.model, self.transport, self.account, self.roles)
        if self.protocol == "decisions":
            bound = self.decision_bound
            return (*identity, self.protocol, hashlib.sha256(bound.model_dump_json().encode()).hexdigest() if bound else None)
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
