"""Reserve metered requests at their native worst case before dispatch."""

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from .inference_routes import NativeModelWindow
from .inference_wire import MAX_DECISION_REQUEST_BYTES, validate_decision_wire, validate_wire

MAX_OUTPUT_LIMIT = 16384
MAX_INITIAL_OPERATING_COST_USD = Decimal(50)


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
    _active_reservations_usd: Decimal = PrivateAttr(default=Decimal(0))
    _active_included: list[str] = PrivateAttr(default_factory=list)


class RouteTariff(BaseModel):
    """Operator-declared per-token price for one gateway route alias."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    alias: str = Field(min_length=1, max_length=200, pattern=r"^[!-~]+$")
    input_usd_per_million: Decimal = Field(gt=0, allow_inf_nan=False)
    # A provider may charge only input and report free output tokens. Zero is
    # admitted only where the route's bound and reservation reserve input alone.
    output_usd_per_million: Decimal = Field(ge=0, allow_inf_nan=False)
    # Omit absent metadata from canonical grants, including nested predecessors.
    native: NativeModelWindow | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def native_prices(self):
        if native := self.native:
            if native.shared_context and not 0 < native.output_tokens <= native.input_tokens:
                raise ValueError("A shared context must contain the full response allowance.")
            if (native.output_tokens == 0) != (self.output_usd_per_million == 0):
                raise ValueError("Only input-priced Decisions may reserve zero output.")
            if (
                native.peak_input_usd_per_million is not None
                and native.peak_input_usd_per_million < self.input_usd_per_million
            ) or (
                native.peak_output_usd_per_million is not None
                and (self.output_usd_per_million == 0 or native.peak_output_usd_per_million < self.output_usd_per_million)
            ):
                raise ValueError("Peak prices must cover the route's paid tariff.")
        return self


class InferenceBudget(BaseModel):
    """One installation-wide admission budget over the durable request ledger."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    output_limit: int | None = Field(default=None, ge=1, le=MAX_OUTPUT_LIMIT, strict=True)
    max_input_tokens: int | None = Field(default=None, ge=1024, strict=True)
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

    def context_window(self, alias: str) -> int | None:
        tariff = self.tariff(alias)
        if tariff is None or tariff.native is None:
            return self.max_input_tokens
        window = tariff.native.input_tokens
        return min(window, self.max_input_tokens) if self.max_input_tokens is not None else window

    def reservation(
        self, alias: str, *, input_tokens: int | None = None, output_tokens: int | None = None,
    ) -> Decimal | None:
        """Only verified Decisions bounds can narrow a quoted provider window."""
        tariff = self.tariff(alias)
        if tariff is None:
            return None
        native = tariff.native
        # Compaction is a trigger, not proof of the next request's input size.
        inputs = native.input_tokens if native else self.max_input_tokens
        outputs = self.output_limit
        if native:
            outputs = native.output_tokens if outputs is None else min(outputs, native.output_tokens)
        if tariff.output_usd_per_million == 0:
            outputs = 0
        if inputs is None or (outputs is None and output_tokens is None):
            return None
        if input_tokens is None:
            input_tokens = inputs
        if type(input_tokens) is not int or not 1 <= input_tokens <= inputs:
            raise ValueError("The reserved input bound is outside the admitted ceiling.")
        if output_tokens is None:
            output_tokens = outputs
        if type(output_tokens) is not int or output_tokens < 0 or (outputs is not None and output_tokens > outputs):
            raise ValueError("The reserved output bound is outside the admitted ceiling.")
        if output_tokens == 0 and tariff.output_usd_per_million != 0:
            raise ValueError("A zero output reservation needs a free output tariff.")
        input_rate = tariff.input_usd_per_million
        output_rate = tariff.output_usd_per_million
        if native:
            input_rate = native.peak_input_usd_per_million or input_rate
            output_rate = native.peak_output_usd_per_million or output_rate
            if native.shared_context:
                # Maximise cost over input + output <= the shared provider window.
                excess = max(0, input_tokens + output_tokens - native.input_tokens)
                if output_rate > input_rate:
                    input_tokens -= excess
                else:
                    output_tokens -= excess
        return (Decimal(input_tokens) * input_rate + Decimal(output_tokens) * output_rate) / Decimal(1_000_000)

    def validate_wire(self, alias: str, body: dict[str, Any], *, allow_images: bool = False) -> None:
        tariff = self.tariff(alias)
        if tariff is None or not tariff.output_usd_per_million or self.reservation(alias) is None:
            raise ValueError("This model route has no bounded Responses tariff.")
        native = tariff.native
        if native is not None and body.get("model") != native.model:
            raise ValueError("The provider model differs from its admitted window.")
        validate_wire(body, output_limit=self.output_limit, native_output=native.output_tokens if native else None,
                      allow_images=native is not None and allow_images)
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
            if type(input_tokens) is not int or input_tokens < 1 or (
                self.max_input_tokens is not None and input_tokens > self.max_input_tokens
            ):
                raise ValueError("The Decisions input bound is outside the admitted ceiling.")
        else:
            if tariff.output_usd_per_million <= 0:
                raise ValueError("An output-bound Decisions route needs an output tariff.")
            if type(output_tokens) is not int or output_tokens < 1 or (
                self.output_limit is not None and output_tokens > self.output_limit
            ):
                raise ValueError("The Decisions bound is outside the admitted output ceiling.")
        if tariff.native and tariff.native.model != body.get("model"):
            raise ValueError("The Decisions model differs from its admitted window.")
        if self.reservation(alias, input_tokens=input_tokens, output_tokens=output_tokens or 0) is None:
            raise ValueError("The Decisions price is missing a reservation bound.")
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
            or (self.budget.request_bytes is not None and self.budget.max_input_tokens is not None
                and self.budget.max_input_tokens < self.budget.request_bytes * 4)
            or not self.budget.tariffs
            or any(self.budget.reservation(t.alias) is None for t in self.budget.tariffs)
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
        # A new owner acceptance may raise the finite ceiling; it
        # may never lower the ceiling or silently rewrite another protected term.
        or amended_budget.max_cost_usd < previous_budget.max_cost_usd
        or (previous_budget.output_limit is not None and amended_budget.output_limit is not None
            and amended_budget.output_limit < previous_budget.output_limit)
        or amended.predecessor_digest != previous.budget_digest
        or amended.predecessor_budget != previous_budget
        or (previous_budget.max_input_tokens is not None and amended_budget.max_input_tokens is not None
            and amended_budget.max_input_tokens > previous_budget.max_input_tokens)
        or (previous_budget.request_bytes is None) != (amended_budget.request_bytes is None)
        or (
            amended_budget.request_bytes is not None
            and previous_budget.request_bytes is not None
            and amended_budget.request_bytes > previous_budget.request_bytes
        )
        or (
            amended_budget.request_bytes is not None
            and amended_budget.max_input_tokens is not None
            and amended_budget.max_input_tokens < amended_budget.request_bytes * 4
        )
        or amended_budget.digest == previous_budget.digest
    ):
        raise ValueError("The operating grant amendment changes protected terms.")
    retained = {tariff.alias: tariff for tariff in previous_budget.tariffs}
    amended_tariffs = {tariff.alias: tariff for tariff in amended_budget.tariffs}
    for alias, tariff in retained.items():
        candidate = amended_tariffs.get(alias)
        if candidate is None or candidate.model_copy(update={"native": tariff.native}) != tariff:
            raise ValueError("An amendment must retain every existing tariff alias at its exact price.")
        if tariff.native is not None and candidate.native != tariff.native:
            raise ValueError("An amendment cannot replace an admitted provider window.")


def validate_grant_chain(grants: Sequence[OperatingInferenceGrant]) -> None:
    """Validate the append-only grant chain from its oldest grant to the current one."""
    if not grants:
        raise ValueError("An operating grant chain requires at least one grant.")
    if grants[0].budget.max_cost_usd > MAX_INITIAL_OPERATING_COST_USD:
        raise ValueError("The initial operating grant exceeds its cost ceiling.")
    if len({grant.acceptance_reference for grant in grants}) != len(grants):
        raise ValueError("Each operating grant requires a distinct owner acceptance.")
    for previous, amended in pairwise(grants):
        validate_amendment(previous, amended)
