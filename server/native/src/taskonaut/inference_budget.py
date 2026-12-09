"""Standing product inference budget: finite output and provable gateway spend.

`InferenceAcceptance` qualifies one finite, time-boxed deployment. Ordinary
product mode needs the same guarantees without an expiry: every admitted route
states its output ceiling at the wire, reserves its worst case before dispatch
and never falls back to an unpriced request.

Only gateway routes with an operator-declared tariff are admitted. The pinned
Codex subscription profile drops `max_tokens`, so a subscription route cannot
prove the required output ceiling and is refused rather than left unbounded.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .inference_wire import MAX_DECISION_REQUEST_BYTES, validate_decision_wire, validate_wire

# One response must be able to carry a bounded file-writing tool call: the
# connector commit schema embeds the complete new file bodies, which exceeds
# 1024 tokens for any non-trivial source change. The request ceiling still
# bounds every response; the standing cost ceiling is unchanged.
DEFAULT_OUTPUT_LIMIT = 8192
# One owner-approved operating grant may cover up to this ceiling. A new
# acceptance or a recorded maintenance approval is still required to raise an
# existing grant; the ceiling itself never widens by restart or amendment alone.
MAX_OPERATING_COST_USD = Decimal(50)


class StandingInferenceBudget(BaseModel):
    """Metered API commitments; subscription request costs are outside this budget."""

    cost_basis: Literal["metered_api"]
    excluded_subscription_requests: int = Field(ge=0)
    ceiling_usd: Decimal
    settled_usd: Decimal
    open_reservations_usd: Decimal
    committed_usd: Decimal
    remaining_usd: Decimal | None
    coverage: Literal["complete", "incomplete"]
    unknown_dispatched_count: int
    budget_digest: str
    since: datetime | None
    exhausted: bool
    admission_blocked: bool
    block_reason: Literal["incomplete_coverage", "exhausted", "no_fitting_reservation"] | None


class RouteTariff(BaseModel):
    """Operator-declared per-token price for one gateway route alias."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    alias: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    input_usd_per_million: Decimal = Field(gt=0, allow_inf_nan=False)
    # A provider may charge only input and report free output tokens. Zero is
    # admitted only where the route's bound and reservation reserve input alone.
    output_usd_per_million: Decimal = Field(ge=0, allow_inf_nan=False)


class InferenceBudget(BaseModel):
    """One installation-wide admission budget over the durable request ledger."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    output_limit: int = Field(default=DEFAULT_OUTPUT_LIMIT, ge=1, le=DEFAULT_OUTPUT_LIMIT, strict=True)
    max_input_tokens: int = Field(ge=1024, strict=True)
    # Optional Decisions byte bound. Responses are bounded by the model's own
    # context window and the graph node's compaction policy, never by a global
    # request-byte cap. None uses the protocol's Decisions limit.
    request_bytes: int | None = Field(default=None, ge=1024, le=1024 * 1024, strict=True)
    max_cost_usd: Decimal = Field(gt=0, allow_inf_nan=False)
    # None includes all recorded history. A scoped operating allowance requires
    # its protected grant; its explicit start never advances on restart.
    since: datetime | None = Field(default=None)
    tariffs: tuple[RouteTariff, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def bounded(self):
        aliases = [tariff.alias for tariff in self.tariffs]
        if len(aliases) != len(set(aliases)):
            raise ValueError("Each budget tariff must name one route alias.")
        if self.since is not None:
            if self.since.tzinfo is None:
                raise ValueError("A budget start requires an aware instant.")
            if self.since > datetime.now(UTC):
                raise ValueError("A budget cannot start in the future.")
        return self

    @property
    def digest(self) -> str:
        raw = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def tariff(self, alias: str) -> RouteTariff | None:
        return next((tariff for tariff in self.tariffs if tariff.alias == alias), None)

    def reservation(
        self, alias: str, *, input_tokens: int | None = None, output_tokens: int | None = None,
    ) -> Decimal | None:
        """Worst-case USD charge for one admitted request; None without a tariff.

        An output-priced route reserves the installation's input ceiling plus
        its documented output bound. A free-output route reserves the
        documented input ceiling only; its reported output tokens cost nothing
        but are still recorded. A zero output reservation is refused when the
        tariff charges output, so a missing bound cannot hide spend.
        """
        tariff = self.tariff(alias)
        if tariff is None:
            return None
        if input_tokens is None:
            input_tokens = self.max_input_tokens
        if type(input_tokens) is not int or not 1 <= input_tokens <= self.max_input_tokens:
            raise ValueError("The reserved input bound is outside the admitted ceiling.")
        if output_tokens is None:
            output_tokens = self.output_limit
        if type(output_tokens) is not int or not 0 <= output_tokens <= self.output_limit:
            raise ValueError("The reserved output bound is outside the admitted ceiling.")
        if output_tokens == 0 and tariff.output_usd_per_million != 0:
            raise ValueError("A zero output reservation needs a free output tariff.")
        return (
            Decimal(input_tokens) * tariff.input_usd_per_million
            + Decimal(output_tokens) * tariff.output_usd_per_million
        ) / Decimal(1_000_000)

    def validate_wire(self, alias: str, body: dict[str, Any]) -> None:
        if self.tariff(alias) is None:
            raise ValueError("This model route has no admitted tariff.")
        validate_wire(body, output_limit=self.output_limit)
        if (
            type(body.get("num_retries")) is not int
            or body["num_retries"] != 0
            or body.get("disable_fallbacks") is not True
        ):
            # The reservation covers exactly one physical gateway attempt.
            raise ValueError("Gateway retries and fallbacks are not admitted.")

    def validate_decision_wire(
        self, alias: str, body: dict[str, Any], byte_count: int, *,
        input_tokens: int | None = None, output_tokens: int | None = None,
    ) -> None:
        """Admit one Decisions request only under its documented paid ceiling.

        Exactly one paid side is stated: an output-priced route passes its
        documented output bound, a free-output route passes its documented
        input ceiling and no output bound.
        """
        tariff = self.tariff(alias)
        if tariff is None:
            raise ValueError("This model route has no admitted tariff.")
        if (input_tokens is None) == (output_tokens is None):
            raise ValueError("A Decisions request states exactly one paid token ceiling.")
        if input_tokens is not None:
            if tariff.output_usd_per_million != 0:
                raise ValueError("An input-only Decisions bound needs a free output tariff.")
            if type(input_tokens) is not int or not 1 <= input_tokens <= self.max_input_tokens:
                raise ValueError("The Decisions input bound is outside the admitted ceiling.")
        else:
            if tariff.output_usd_per_million <= 0:
                raise ValueError("An output-bound Decisions route needs an output tariff.")
            if type(output_tokens) is not int or not 1 <= output_tokens <= self.output_limit:
                raise ValueError("The Decisions bound is outside the admitted output ceiling.")
        if byte_count > min(self.request_bytes or MAX_DECISION_REQUEST_BYTES, MAX_DECISION_REQUEST_BYTES):
            raise ValueError("The Decisions request exceeds the admitted input bound.")
        validate_decision_wire(body, output_tokens=output_tokens)


class OperatingInferenceGrant(BaseModel):
    """One explicitly authorized prospective allowance and its predecessor evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    version: Literal[1]
    grant_id: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    owner_reference: str = Field(min_length=1, max_length=500, pattern=r"^[!-~]+$")
    acceptance_reference: str = Field(min_length=1, max_length=500, pattern=r"^[!-~]+$")
    budget: InferenceBudget
    budget_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    predecessor_budget: InferenceBudget
    predecessor_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    predecessor_configuration_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_state_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    target_revision: str = Field(pattern=r"^[0-9a-f]{40}$")

    @model_validator(mode="after")
    def bounded_grant(self):
        if (
            self.budget.since is None
            or self.budget.since.utcoffset() != timedelta(0)
            or self.budget.max_cost_usd > MAX_OPERATING_COST_USD
            or (self.budget.request_bytes is not None
                and self.budget.max_input_tokens < self.budget.request_bytes * 4)
            or not self.budget.tariffs
            or self.budget.digest != self.budget_digest
            or self.predecessor_budget.digest != self.predecessor_digest
        ):
            raise ValueError("The operating grant or predecessor evidence is invalid.")
        return self

    @property
    def canonical_sha256(self) -> str:
        """Canonical digest of the full grant object, independent of file formatting."""
        raw = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()


def grant_history_entry(grant: OperatingInferenceGrant) -> dict[str, Any]:
    """Append-only history keeps the full prior grant and its canonical hash, never raw bytes."""
    return {"grant": grant.model_dump(mode="json"), "grant_sha256": grant.canonical_sha256}


def read_grant_history(raw: Any) -> list[OperatingInferenceGrant]:
    """Read full prior grants from protected state and verify each canonical hash."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TypeError("The operating grant history is invalid.")
    grants = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != {"grant", "grant_sha256"}:
            raise ValueError("The operating grant history is invalid.")
        grant = OperatingInferenceGrant.model_validate(entry["grant"])
        if grant.canonical_sha256 != entry["grant_sha256"]:
            raise ValueError("The operating grant history changed.")
        grants.append(grant)
    return grants


def validate_amendment(previous: OperatingInferenceGrant, amended: OperatingInferenceGrant) -> None:
    """Validate one protected policy amendment against its immediate predecessor."""
    previous_budget = previous.budget
    amended_budget = amended.budget
    if (
        amended.grant_id != previous.grant_id
        or amended.owner_reference != previous.owner_reference
        or amended.acceptance_reference == previous.acceptance_reference
        or amended_budget.since != previous_budget.since
        # A new owner acceptance may raise the ceiling up to the hard cap; it
        # may never lower the ceiling or silently rewrite another protected term.
        or amended_budget.max_cost_usd < previous_budget.max_cost_usd
        or amended_budget.output_limit < previous_budget.output_limit
        or amended.predecessor_digest != previous.budget_digest
        or amended.predecessor_budget != previous_budget
        or amended_budget.max_input_tokens > previous_budget.max_input_tokens
        or (previous_budget.request_bytes is None) != (amended_budget.request_bytes is None)
        or (
            amended_budget.request_bytes is not None
            and previous_budget.request_bytes is not None
            and amended_budget.request_bytes > previous_budget.request_bytes
        )
        or (
            amended_budget.request_bytes is not None
            and amended_budget.max_input_tokens < amended_budget.request_bytes * 4
        )
        or amended_budget.digest == previous_budget.digest
    ):
        raise ValueError("The operating grant amendment changes protected terms.")
    retained = {tariff.alias: tariff for tariff in previous_budget.tariffs}
    amended_tariffs = {tariff.alias: tariff for tariff in amended_budget.tariffs}
    if any(amended_tariffs.get(alias) != tariff for alias, tariff in retained.items()):
        raise ValueError("An amendment must retain every existing tariff alias at its exact price.")


def validate_grant_chain(grants: Sequence[OperatingInferenceGrant]) -> None:
    """Validate the append-only grant chain from its oldest grant to the current one."""
    if not grants:
        raise ValueError("An operating grant chain requires at least one grant.")
    for previous, amended in pairwise(grants):
        validate_amendment(previous, amended)
