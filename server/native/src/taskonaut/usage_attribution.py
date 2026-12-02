"""Attribute the durable inference ledger to visits and physical attempts.

This is one projection over rows that already exist, not another accounting
store. Each ledger row is counted once by its primary key; a known subtotal is
reported only when at least one attempt carries a provider-reported amount, and
an unreported amount stays unknown rather than becoming zero. Reserved amounts
and counted tool or computer operations are shown as recorded evidence, never as
a price the product did not receive.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from .agent_graph_contracts import (
    GraphStepAttempt,
    GraphStepCost,
    GraphUnavailableCharge,
    GraphUsageAttribution,
)
from .inference_usage import InferenceUsage, money

ATTEMPT_LIMIT = 50
TERMINAL_FAILURE = frozenset({"failed", "interrupted", "not_dispatched"})
STATUSES = frozenset({"pending", "completed", "failed", "interrupted", "not_dispatched"})
Phases = Literal["inference", "context_preparation", "unrecorded"]
Statuses = Literal["pending", "completed", "failed", "interrupted", "not_dispatched", "unknown"]
CostState = Literal["complete", "partial", "unknown"]


@dataclass(frozen=True)
class RecordedAttempt:
    """Allowlisted ledger columns; no prompt, credential or reasoning text."""

    id: str
    # The durable request identity joins a worst-case reservation to its one
    # physical request, never to every ledger write that mentions it.
    request_key: str
    phase: Phases
    status: Statuses
    model: str
    response_model: str | None
    effort: str | None
    started_at: str
    finished_at: str | None
    input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    cost_usd: str | None
    cost_status: str
    cost_source: str | None
    coverage_error: str | None
    reserved_usd: str | None

    @property
    def amount(self) -> Decimal | None:
        return amount(self.cost_usd)

    @property
    def dispatched(self) -> bool:
        return self.status != "not_dispatched"

    def view(self) -> GraphStepAttempt:
        return GraphStepAttempt(
            id=self.id, phase=self.phase, status=self.status, model=self.model,
            response_model=self.response_model, effort=self.effort,
            started_at=self.started_at, finished_at=self.finished_at,
            input_tokens=self.input_tokens, output_tokens=self.output_tokens,
            cost_usd=self.cost_usd,
            cost_status=(
                "actual" if self.cost_usd is not None
                else "pending" if self.status == "pending" else "missing"
            ),
            cost_source=self.cost_source, reserved_usd=self.reserved_usd,
            coverage_error=self.coverage_error,
        )


@dataclass(frozen=True)
class VisitUsage:
    """One visit's attempt detail, coverage and last durable update."""

    attempts: tuple[GraphStepAttempt, ...]
    limited: bool
    cost: GraphStepCost
    retried_attempts: int
    updated_at: str | None


def amount(value: str | None) -> Decimal | None:
    """Exact validated amount; an unreadable value is unknown, never zero."""
    if value is None or (canonical := money(value)) is None:
        return None
    try:
        return Decimal(canonical)
    except InvalidOperation:  # pragma: no cover - money() already validated the form
        return None


def phase(operation: str | None) -> Phases:
    if operation == "context_preparation":
        return "context_preparation"
    if operation == "inference":
        return "inference"
    return "unrecorded"


def status(value: str | None) -> Statuses:
    return value if value in STATUSES else "unknown"  # type: ignore[return-value]


def record(row: InferenceUsage, reserved_usd: str | None = None) -> RecordedAttempt:
    return RecordedAttempt(
        id=row.id, request_key=row.request_key, phase=phase(row.operation),
        status=status(row.status),
        model=row.model, response_model=row.response_model,
        effort=row.graph_effort, started_at=row.created_at,
        finished_at=row.finished_at,
        input_tokens=row.input_tokens, output_tokens=row.output_tokens,
        reasoning_tokens=row.reasoning_tokens,
        cost_usd=money(row.cost_usd),
        cost_status=row.cost_status or "missing", cost_source=row.cost_source,
        coverage_error=row.coverage_error,
        reserved_usd=money(reserved_usd) if reserved_usd is not None else None,
    )


def ordered(rows: Iterable[RecordedAttempt]) -> tuple[RecordedAttempt, ...]:
    """One row per ledger primary key, in durable creation order."""
    unique: dict[str, RecordedAttempt] = {}
    for row in rows:
        unique.setdefault(row.id, row)
    return tuple(sorted(unique.values(), key=lambda row: (row.started_at, row.id)))


def retried(rows: Sequence[RecordedAttempt]) -> int:
    """Attempts that followed a terminal failure inside the same visit."""
    count = 0
    retrying = False
    for row in ordered(rows):
        if retrying:
            count += 1
            # A succeeding retry ends the retry chain.
            retrying = row.status in TERMINAL_FAILURE
        elif row.status in TERMINAL_FAILURE:
            retrying = True
    return count


def cost(rows: Sequence[RecordedAttempt]) -> GraphStepCost:
    ordered_rows = ordered(rows)
    priced = [row for row in ordered_rows if row.amount is not None]
    dispatched = [row for row in ordered_rows if row.dispatched]
    unpriced = [
        row for row in dispatched
        if row.amount is None and row.status in {"completed", "failed", "interrupted", "unknown"}
    ]
    pending = [row for row in ordered_rows if row.status == "pending"]
    # A reservation belongs to the request, so two writes about one request
    # contribute one hold rather than the same hold twice.
    requests = {row.request_key for row in dispatched}
    reserved = {
        row.request_key: value for row in dispatched
        if (value := amount(row.reserved_usd)) is not None
    }
    known = sum((row.amount for row in priced if row.amount is not None), Decimal(0)) if priced else None
    # A reservation evidences a hold, not a price; only an unpriced or pending
    # dispatched attempt makes the priced subtotal incomplete.
    incomplete = bool(pending or unpriced)
    state: CostState = "unknown" if known is None else "partial" if incomplete else "complete"
    return GraphStepCost(
        state=state,
        known_usd=_canonical(known),
        priced_attempts=len(priced),
        unpriced_attempts=len(unpriced),
        pending_attempts=len(pending),
        not_dispatched_attempts=sum(row.status == "not_dispatched" for row in ordered_rows),
        # A partial sum would misrepresent what was reserved.
        reservation_usd=_canonical(sum(reserved.values(), Decimal(0)))
        if requests and len(reserved) == len(requests) else None,
    )


def latest(*values: str | None) -> str | None:
    """The original timestamp string of the latest durable update."""
    stamps = [(stamp, value) for value in values if value and (stamp := _instant(value)) is not None]
    return max(stamps)[1] if stamps else None


def visit(rows: Sequence[RecordedAttempt], *, limit: int = ATTEMPT_LIMIT) -> VisitUsage:
    ordered_rows = ordered(rows)
    updated = latest(*(
        stamp for row in ordered_rows for stamp in (row.finished_at, row.started_at)
    ))
    return VisitUsage(
        attempts=tuple(row.view() for row in ordered_rows[:limit]),
        limited=len(ordered_rows) > limit,
        cost=cost(ordered_rows),
        retried_attempts=retried(ordered_rows),
        updated_at=updated,
    )


def run(
    visits: Sequence[tuple[str | None, str, Sequence[RecordedAttempt]]],
    *, tool_reservations: int = 0, compute_tools: bool = False,
) -> GraphUsageAttribution:
    """Run totals over the same rows; repeated visits stay explainable.

    `visits` carries (invocation, node id, attempt rows). A visit beyond the first
    of one (invocation, node) pair is a repeated visit, so a loop or retry stays
    visible without counting its attempts twice.
    """
    rows = ordered(row for _, _, attempts in visits for row in attempts)
    totals = cost(rows)
    seen: set[tuple[str, str]] = set()
    repeated = delegated = 0
    for invocation, node_id, _ in visits:
        delegated += invocation is not None
        key = (invocation or "", node_id)
        repeated += key in seen
        seen.add(key)
    charges: list[GraphUnavailableCharge] = []
    if tool_reservations:
        charges.append(GraphUnavailableCharge(kind="tool", count=tool_reservations, reason="units_only"))
    if compute_tools:
        charges.append(GraphUnavailableCharge(kind="computer", reason="not_recorded"))
    return GraphUsageAttribution(
        attempts=len(rows),
        inference_attempts=sum(row.phase == "inference" for row in rows),
        context_preparation_attempts=sum(row.phase == "context_preparation" for row in rows),
        unrecorded_attempts=sum(row.phase == "unrecorded" for row in rows),
        retried_attempts=sum(retried(attempts) for _, _, attempts in visits),
        repeated_visits=repeated,
        delegated_visits=delegated,
        priced_attempts=totals.priced_attempts,
        unpriced_attempts=totals.unpriced_attempts,
        pending_attempts=totals.pending_attempts,
        not_dispatched_attempts=totals.not_dispatched_attempts,
        known_usd=totals.known_usd,
        reservation_usd=totals.reservation_usd,
        cost_state=totals.state,
        unavailable_charges=tuple(charges),
        updated_at=latest(*(
            stamp for row in rows for stamp in (row.finished_at, row.started_at)
        )),
    )


def _canonical(value: Decimal | None) -> str | None:
    return money(value) if value is not None else None


def _instant(value: str) -> datetime | None:
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    return instant.replace(tzinfo=instant.tzinfo or UTC)
