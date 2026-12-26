"""Finite inference qualification with an upfront, operator-verified tariff ceiling."""

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .inference_wire import validate_wire
from .model_catalog import ModelSelection


class InferenceAcceptance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    selection: ModelSelection
    deployment_id: UUID
    started_at: datetime
    expires_at: datetime
    request_limit: int = Field(ge=1, le=100, strict=True)
    turn_request_limit: int | None = Field(default=None, ge=1, le=100, strict=True, exclude_if=lambda value: value is None)
    output_limit: int = Field(ge=1, le=1024, strict=True)
    request_bytes: int = Field(ge=1024, le=1024 * 1024, strict=True)
    max_input_tokens: int = Field(ge=1, strict=True)
    input_usd_per_million: Decimal = Field(gt=0, allow_inf_nan=False)
    output_usd_per_million: Decimal = Field(gt=0, allow_inf_nan=False)
    max_cost_usd: Decimal = Field(gt=0, allow_inf_nan=False)

    @property
    def policy_digest(self) -> str:
        """Bind the complete frozen quote and selection across worker and broker."""
        raw = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    @property
    def reserved_cost_usd(self) -> Decimal:
        return (
            self.request_limit
            * (
                self.max_input_tokens * self.input_usd_per_million
                + self.output_limit * self.output_usd_per_million
            )
            / Decimal(1_000_000)
        )

    @model_validator(mode="after")
    def bounded_quote(self):
        if "effort" not in self.selection.model_fields_set:
            raise ValueError(
                "Qualification requires an explicit selection effort; use null for provider default."
            )
        if (
            self.started_at.tzinfo is None
            or self.expires_at.tzinfo is None
            or self.expires_at <= self.started_at
        ):
            raise ValueError("Acceptance requires an aware, finite admission interval.")
        if self.reserved_cost_usd > self.max_cost_usd:
            raise ValueError("The full request allowance exceeds the acceptance budget.")
        if self.max_input_tokens < self.request_bytes * 4:
            raise ValueError("The quoted context must conservatively cover the text request bound.")
        return self

    def validate_wire(self, alias: str, body: dict[str, Any], byte_count: int, created_at: str,
                      *, allow_images: bool = False) -> None:
        now = datetime.now(UTC)
        if not self.started_at <= datetime.fromisoformat(created_at) <= now < self.expires_at:
            raise ValueError("The acceptance admission interval is closed.")
        reasoning = body.get("reasoning")
        if self.selection.effort is None:
            effort_matches = "reasoning" not in body or (
                isinstance(reasoning, dict) and "effort" not in reasoning
            )
        else:
            effort_matches = (
                isinstance(reasoning, dict) and reasoning.get("effort") == self.selection.effort.value
            )
        metadata = body.get("metadata")
        validate_wire(body, output_limit=self.output_limit, allow_images=allow_images)
        if (
            alias != self.selection.model
            or byte_count > self.request_bytes
            or not effort_matches
            or type(body.get("num_retries")) is not int
            or body["num_retries"] != 0
            or body.get("disable_fallbacks") is not True
            or not isinstance(metadata, dict)
            or metadata.get("taskonaut_acceptance_id") != str(self.id)
        ):
            raise ValueError("The request does not match the acceptance wire limits.")
