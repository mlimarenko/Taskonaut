"""Explicit transport and account authority for the existing model registry."""

from __future__ import annotations

import hashlib
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

SUBSCRIPTION_BASE = "https://chatgpt.com/backend-api/codex"
SUBSCRIPTION_GATEWAY_SCOPE = hashlib.sha256(SUBSCRIPTION_BASE.encode()).hexdigest()
InferenceTransport = Literal["litellm", "openai_subscription"]


class InferenceRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    alias: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    model: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    transport: InferenceTransport
    account: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    roles: tuple[str, ...] = Field(default=("admin", "member"), min_length=1, max_length=32)
    label: str | None = Field(default=None, min_length=1, max_length=120)
    provider: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def complete(self) -> Self:
        if (self.transport == "openai_subscription") != (self.account is not None):
            raise ValueError("Only subscription routes require an explicit account.")
        if not self.roles or any(not role or not role.isascii() or not role.isidentifier() for role in self.roles):
            raise ValueError("Routes require explicit valid roles.")
        for value in (self.label, self.provider):
            if value is not None and (value != value.strip() or not value.isprintable()):
                raise ValueError("Model display metadata requires nonempty printable labels.")
        return self

    @property
    def authority_identity(self) -> tuple[str, str, InferenceTransport, str | None, tuple[str, ...]]:
        """Presentation edits cannot change or replace the admitted route authority."""
        return self.alias, self.model, self.transport, self.account, self.roles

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
