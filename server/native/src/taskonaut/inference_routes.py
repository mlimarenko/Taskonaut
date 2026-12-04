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
# The installation's standing output ceiling. A Decisions route can only be
# admitted with a documented gateway bound at or below it.
DECISION_OUTPUT_CEILING = 1024


class DecisionOutputBound(BaseModel):
    """A documented, per-gateway-key upper bound for Decisions output tokens.

    The Decisions wire contract carries no token ceiling, so this explicit
    statement is the only pre-dispatch guarantee. It is bound to one gateway
    and one virtual key: a rotated key or a different endpoint must be
    re-verified instead of inheriting the claim.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    gateway_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    key_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    model: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    max_output_tokens: int = Field(strict=True, ge=1, le=DECISION_OUTPUT_CEILING)
    evidence: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def complete(self) -> Self:
        if self.evidence != self.evidence.strip() or not self.evidence.isprintable():
            raise ValueError("A Decisions bound requires a printable evidence reference.")
        return self


class InferenceRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    alias: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    model: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    transport: InferenceTransport
    account: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    roles: tuple[str, ...] = Field(default=("admin", "member"), min_length=1, max_length=32)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    provider: str | None = Field(default=None, min_length=1, max_length=80)
    protocol: InferenceProtocol = "responses"
    # Absent means the route is visible but not admitted for inference.
    decision_bound: DecisionOutputBound | None = None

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
) -> DecisionOutputBound:
    """Return the route's bound only when it covers this exact gateway and key."""
    bound = route.decision_bound
    if route.protocol != "decisions" or bound is None:
        raise ValueError("The Decisions route has no verified per-key output bound.")
    if (
        bound.model != route.model
        or not hmac.compare_digest(bound.gateway_sha256, gateway_sha256)
        or not hmac.compare_digest(bound.key_sha256, key_sha256)
    ):
        raise ValueError("The Decisions output bound does not cover this gateway key.")
    return bound
