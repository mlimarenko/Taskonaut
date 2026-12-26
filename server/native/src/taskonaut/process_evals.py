"""Offline replay and cost-bounded live evaluation runner for agent processes."""

import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from .agent_graph_contracts import GraphId, GraphReference, GraphStep
from .contracts import NewMessage, NewSession
from .models import Artifact, Message, Turn, User

if TYPE_CHECKING:
    from .runtime import Runtime

EVAL_REPORT_FORMAT = "taskonaut-process-eval-report-v1"
MAX_HISTORY_PAGES = 10
HISTORY_PAGE_SIZE = 50


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _parse_decimal(value: Any, *, field_name: str, allow_none: bool = True) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{field_name} is required.")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as error:
        raise ValueError(f"{field_name} must be a valid decimal number.") from error
    if not dec.is_finite():
        raise ValueError(f"{field_name} must be finite.")
    if dec < 0:
        raise ValueError(f"{field_name} must be non-negative.")
    return dec


def _parse_timestamp(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


class EvalAssertion(BaseModel):
    """Grading criteria evaluated against a historical or live process run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    expected_status: str | None = Field(default=None, min_length=1, max_length=64)
    expected_terminal_node: str | None = Field(default=None, min_length=1, max_length=200)
    max_duration_ms: int | None = Field(default=None, strict=True, ge=0)
    max_cost_usd: Decimal | None = None
    forbidden_substrings: tuple[str, ...] = ()
    required_substrings: tuple[str, ...] = ()
    min_pr_publications: int | None = Field(default=None, strict=True, ge=0)

    @field_validator("max_cost_usd", mode="before")
    @classmethod
    def _validate_max_cost(cls, value: Any) -> Decimal | None:
        return _parse_decimal(value, field_name="max_cost_usd", allow_none=True)


class ProcessEvalCase(BaseModel):
    """One isolated evaluation prompt and its grading assertions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=100_000)
    assertions: EvalAssertion
    estimated_cost_usd: Decimal = Decimal(0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("estimated_cost_usd", mode="before")
    @classmethod
    def _validate_estimated_cost(cls, value: Any) -> Decimal:
        parsed = _parse_decimal(value, field_name="estimated_cost_usd", allow_none=False)
        assert parsed is not None
        return parsed


class AssertionFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    expected: str
    actual: str
    message: str


class ProcessEvalResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    turn_id: str | None = None
    passed: bool
    status: str | None = None
    terminal_node: str | None = None
    duration_ms: int | None = None
    cost_usd: Decimal | None = None
    pr_publications: int = Field(default=0, ge=0)
    failures: tuple[AssertionFailure, ...] = ()
    error: str | None = None


class ProcessEvalSuiteReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    format: Literal["taskonaut-process-eval-report-v1"] = EVAL_REPORT_FORMAT
    graph_id: str
    revision: int = Field(ge=1)
    mode: Literal["historical", "live"]
    max_cost_usd: Decimal | None = None
    total_cost_usd: Decimal = Decimal(0)
    passed: bool
    passed_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    results: tuple[ProcessEvalResult, ...]
    created_at: str = Field(default_factory=_utc_now)
    artifact_id: str | None = None
    artifact_digest: str | None = None


def _count_pr_publications(steps: Sequence[GraphStep]) -> int:
    count = 0
    for step in steps:
        op = (step.operation or "").lower()
        op_is_pr_publish = (
            ("pull_request" in op or "merge_request" in op or op.endswith((".create_pr", ".create_mr")))
            and any(verb in op for verb in ("create", "open", "publish"))
        )
        data = step.output_data if isinstance(step.output_data, dict) else {}
        explicit_count = data.get("pr_publications")
        if type(explicit_count) is int and explicit_count > 0:
            count += explicit_count
            continue
        if op_is_pr_publish or data.get("pull_request_url") or data.get("merge_request_url"):
            count += 1
    return count


def _duration_ms_from_run(turn: Turn, steps: Sequence[GraphStep]) -> int | None:
    start = min((dt for step in steps if (dt := _parse_timestamp(step.started_at))), default=None)
    end = max((dt for step in steps if (dt := _parse_timestamp(step.finished_at))), default=None)
    start = start or _parse_timestamp(turn.created_at)
    end = end or _parse_timestamp(turn.finished_at)
    if start is None or end is None:
        return None
    delta_ms = round((end - start).total_seconds() * 1000)
    return max(0, delta_ms)


def _cost_usd_from_steps(usage_known_usd: str | None, steps: Sequence[GraphStep]) -> Decimal | None:
    if usage_known_usd is not None:
        parsed = _parse_decimal(usage_known_usd, field_name="known_usd", allow_none=True)
        if parsed is not None:
            return parsed
    known = [
        _parse_decimal(step.cost.known_usd if step.cost.known_usd is not None else step.cost_usd,
                       field_name="step_cost_usd", allow_none=True)
        for step in steps
    ]
    values = [value for value in known if value is not None]
    if not values:
        return None
    return sum(values, Decimal(0))


def _grade_observation(
    *,
    case_id: str,
    turn_id: str | None,
    assertions: EvalAssertion,
    status: str | None,
    terminal_node: str | None,
    duration_ms: int | None,
    cost_usd: Decimal | None,
    output_text: str,
    pr_publications: int = 0,
) -> ProcessEvalResult:
    failures: list[AssertionFailure] = []

    if assertions.expected_status is not None and status != assertions.expected_status:
        failures.append(AssertionFailure(
            name="expected_status",
            expected=assertions.expected_status,
            actual=str(status),
            message=f"Expected status {assertions.expected_status!r}, got {status!r}.",
        ))

    if assertions.expected_terminal_node is not None and terminal_node != assertions.expected_terminal_node:
        failures.append(AssertionFailure(
            name="expected_terminal_node",
            expected=assertions.expected_terminal_node,
            actual=str(terminal_node),
            message=f"Expected terminal node {assertions.expected_terminal_node!r}, got {terminal_node!r}.",
        ))

    if assertions.max_duration_ms is not None:
        if duration_ms is None:
            failures.append(AssertionFailure(
                name="max_duration_ms",
                expected=f"<={assertions.max_duration_ms}",
                actual="unknown",
                message="Run duration is unavailable.",
            ))
        elif duration_ms > assertions.max_duration_ms:
            failures.append(AssertionFailure(
                name="max_duration_ms",
                expected=f"<={assertions.max_duration_ms}",
                actual=str(duration_ms),
                message=f"Run duration {duration_ms}ms exceeded limit {assertions.max_duration_ms}ms.",
            ))

    if assertions.max_cost_usd is not None:
        if cost_usd is None:
            failures.append(AssertionFailure(
                name="max_cost_usd",
                expected=f"<={assertions.max_cost_usd}",
                actual="unknown",
                message="Run cost is unavailable.",
            ))
        elif cost_usd > assertions.max_cost_usd:
            failures.append(AssertionFailure(
                name="max_cost_usd",
                expected=f"<={assertions.max_cost_usd}",
                actual=str(cost_usd),
                message=f"Run cost {cost_usd} USD exceeded limit {assertions.max_cost_usd} USD.",
            ))

    for forbidden in assertions.forbidden_substrings:
        if forbidden and forbidden in output_text:
            failures.append(AssertionFailure(
                name="forbidden_substrings",
                expected=f"not containing {forbidden!r}",
                actual="matched",
                message=f"Output contained forbidden substring {forbidden!r}.",
            ))

    for required in assertions.required_substrings:
        if required and required not in output_text:
            failures.append(AssertionFailure(
                name="required_substrings",
                expected=f"containing {required!r}",
                actual="missing",
                message=f"Output missing required substring {required!r}.",
            ))

    if assertions.min_pr_publications is not None and pr_publications < assertions.min_pr_publications:
        failures.append(AssertionFailure(
            name="min_pr_publications",
            expected=f">={assertions.min_pr_publications}",
            actual=str(pr_publications),
            message=f"PR publications {pr_publications} below minimum {assertions.min_pr_publications}.",
        ))

    return ProcessEvalResult(
        case_id=case_id,
        turn_id=turn_id,
        passed=not failures,
        status=status,
        terminal_node=terminal_node,
        duration_ms=duration_ms,
        cost_usd=cost_usd,
        pr_publications=pr_publications,
        failures=tuple(failures),
    )


async def evaluate_historical_run(
    runtime: Runtime,
    actor: User,
    turn_id: str,
    assertions: EvalAssertion,
    *,
    case_id: str | None = None,
) -> ProcessEvalResult:
    """Zero-cost offline evaluator over a persisted run's steps, timing, and usage."""
    async with runtime.database.sessions() as db:
        turn = await db.get(Turn, turn_id)
        if turn is None:
            raise PermissionError("Turn not found or unavailable.")
        await runtime.database.allowed_session(db, turn.session_id, actor)

        all_steps: list[GraphStep] = []
        usage_known_usd: str | None = None
        after = 0
        for _ in range(MAX_HISTORY_PAGES):
            page = await runtime.database.graphs.steps(
                db,
                turn_id,
                after=after,
                limit=HISTORY_PAGE_SIZE,
                objects=runtime.objects,
                viewer_id=actor.id,
            )
            if page.usage and page.usage.known_usd is not None:
                usage_known_usd = page.usage.known_usd
            all_steps.extend(page.steps)
            if page.next_after is None:
                break
            after = page.next_after

        text_parts: list[str] = []
        if isinstance(turn.result, str) and turn.result:
            text_parts.append(turn.result)
        for step in all_steps:
            if step.summary:
                text_parts.append(step.summary)
            if step.output_data is not None:
                text_parts.append(json.dumps(step.output_data, ensure_ascii=False, sort_keys=True))
            if step.error:
                text_parts.append(step.error)

        # Include persisted assistant messages belonging to this turn if any.
        messages = list(await db.scalars(
            select(Message).where(Message.turn_id == turn_id, Message.role == "assistant")
        ))
        for msg in messages:
            content = getattr(msg, "content", None)
            if isinstance(content, str) and content:
                text_parts.append(content)

    terminal_node = all_steps[-1].node_id if all_steps else None
    duration_ms = _duration_ms_from_run(turn, all_steps)
    cost_usd = _cost_usd_from_steps(usage_known_usd, all_steps)
    pr_publications = _count_pr_publications(all_steps)

    return _grade_observation(
        case_id=case_id or turn_id,
        turn_id=turn_id,
        assertions=assertions,
        status=turn.status,
        terminal_node=terminal_node,
        duration_ms=duration_ms,
        cost_usd=cost_usd,
        output_text="\n".join(text_parts),
        pr_publications=pr_publications,
    )


LiveCaseRunner = Callable[
    [ProcessEvalCase, Decimal],
    Awaitable[ProcessEvalResult | Mapping[str, Any]],
]


async def _default_live_runner(
    runtime: Runtime,
    actor: User,
    graph_id: GraphId,
    revision: int,
    case: ProcessEvalCase,
    suite_id: str,
) -> Mapping[str, Any]:
    session = await runtime.database.create_session(
        actor,
        NewSession(title=f"Eval: {case.case_id}"[:300], visibility="private"),
    )
    request_key = f"eval:{suite_id}:{case.case_id}"[:200]
    turn = await runtime.database.submit(
        actor,
        session.id,
        NewMessage(
            prompt=case.prompt,
            request_key=request_key,
            graph=GraphReference(id=graph_id, revision=revision),
        ),
    )
    return {
        "session_id": session.id,
        "turn_id": turn.id,
        "status": turn.status,
        "output_text": turn.result or "",
        "cost_usd": Decimal(0),
    }


async def _persist_report_artifact(
    runtime: Runtime,
    report: ProcessEvalSuiteReport,
    *,
    session_id: str | None,
    turn_id: str | None,
) -> ProcessEvalSuiteReport:
    payload = report.model_dump_json().encode("utf-8")
    digest = await runtime.objects.put(payload)
    content_hash = hashlib.sha256(payload).hexdigest()
    artifact_id: str | None = None

    if session_id and turn_id and getattr(runtime, "database", None) is not None:
        name = f"process-eval-{report.graph_id}-r{report.revision}-{digest[:12]}.json"[:500]
        async with runtime.database.sessions.begin() as db:
            existing = await db.scalar(select(Artifact).where(
                Artifact.turn_id == turn_id,
                Artifact.name == name,
                Artifact.digest == digest,
            ))
            if existing is not None:
                artifact_id = existing.id
            else:
                artifact = Artifact(
                    session_id=session_id,
                    turn_id=turn_id,
                    name=name,
                    media_type="application/json",
                    digest=digest,
                    content_hash=content_hash,
                    size=len(payload),
                )
                db.add(artifact)
                await db.flush()
                artifact_id = artifact.id

    return report.model_copy(update={"artifact_id": artifact_id, "artifact_digest": digest})


async def run_live_eval_suite(
    runtime: Runtime,
    actor: User,
    graph_id: GraphId,
    revision: int,
    cases: Sequence[ProcessEvalCase],
    *,
    max_cost_usd: Decimal | float | str,
    runner: LiveCaseRunner | None = None,
    session_id: str | None = None,
    persist_turn_id: str | None = None,
) -> ProcessEvalSuiteReport:
    """Execute budgeted evaluation cases and persist the report as an ObjectStore artifact."""
    ceiling = _parse_decimal(max_cost_usd, field_name="max_cost_usd", allow_none=False)
    assert ceiling is not None
    if revision < 1:
        raise ValueError("revision must be >= 1.")

    estimated_total = sum((case.estimated_cost_usd for case in cases), Decimal(0))
    if estimated_total > ceiling:
        raise ValueError(
            f"Estimated suite cost {estimated_total} USD exceeds max_cost_usd ceiling {ceiling} USD."
        )

    suite_id = uuid4().hex[:12]
    results: list[ProcessEvalResult] = []
    total_cost = Decimal(0)
    budget_exhausted = False
    artifact_session_id = session_id
    artifact_turn_id = persist_turn_id

    for case in cases:
        remaining = ceiling - total_cost
        if budget_exhausted or case.estimated_cost_usd > remaining:
            budget_exhausted = True
            results.append(ProcessEvalResult(
                case_id=case.case_id,
                passed=False,
                error="Skipped: suite cost ceiling reached.",
                failures=(AssertionFailure(
                    name="max_cost_usd",
                    expected=f"<={ceiling}",
                    actual=str(total_cost + case.estimated_cost_usd),
                    message="Suite cost ceiling reached before case execution.",
                ),),
            ))
            continue

        if runner is not None:
            outcome = runner(case, remaining)
            raw = await outcome if inspect.isawaitable(outcome) else outcome
        else:
            raw = await _default_live_runner(runtime, actor, graph_id, revision, case, suite_id)

        if isinstance(raw, ProcessEvalResult):
            case_result = raw
            if case_result.cost_usd is not None:
                total_cost += case_result.cost_usd
            if artifact_turn_id is None and case_result.turn_id is not None:
                artifact_turn_id = case_result.turn_id
        else:
            turn_id = raw.get("turn_id")
            if artifact_session_id is None and isinstance(raw.get("session_id"), str):
                artifact_session_id = raw["session_id"]
            if artifact_turn_id is None and isinstance(turn_id, str):
                artifact_turn_id = turn_id
            observed_cost = _parse_decimal(raw.get("cost_usd"), field_name="cost_usd", allow_none=True)
            if observed_cost is not None:
                total_cost += observed_cost
            case_result = _grade_observation(
                case_id=case.case_id,
                turn_id=turn_id if isinstance(turn_id, str) else None,
                assertions=case.assertions,
                status=raw.get("status") if isinstance(raw.get("status"), str) else None,
                terminal_node=(
                    raw.get("terminal_node") if isinstance(raw.get("terminal_node"), str) else None
                ),
                duration_ms=raw.get("duration_ms") if type(raw.get("duration_ms")) is int else None,
                cost_usd=observed_cost,
                output_text=raw.get("output_text") if isinstance(raw.get("output_text"), str) else "",
                pr_publications=(
                    raw.get("pr_publications") if type(raw.get("pr_publications")) is int else 0
                ),
            )

        if total_cost > ceiling:
            budget_exhausted = True
        results.append(case_result)

    passed_count = sum(1 for item in results if item.passed)
    failed_count = len(results) - passed_count
    report = ProcessEvalSuiteReport(
        graph_id=graph_id,
        revision=revision,
        mode="live",
        max_cost_usd=ceiling,
        total_cost_usd=total_cost,
        passed=(failed_count == 0 and total_cost <= ceiling),
        passed_count=passed_count,
        failed_count=failed_count,
        results=tuple(results),
    )
    return await _persist_report_artifact(
        runtime,
        report,
        session_id=artifact_session_id,
        turn_id=artifact_turn_id,
    )
