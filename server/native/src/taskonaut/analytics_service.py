"""Native persistence/authorization adapter for reusable analytics arithmetic."""

import asyncio
import json
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING, Any

from cryptography.fernet import InvalidToken
from fastapi import HTTPException, Response
from sqlalchemy import func, or_, select, tuple_

from . import analytics_billing, performance_report
from .agent_graph_models import AgentGraphAdmission
from .analytics import (
    ReportRange,
    UsageEvent,
    UsageTotals,
    actual_cost,
    cost_per_merge,
    csv_export,
    integer,
    percentile,
    report_range,
    usage_totals,
    utc,
)
from .analytics_identity import ReportIdentities, report_identities
from .inference_usage import InferenceUsage
from .models import Effect, Event, ProductTurnAuthority, Session, Turn, User
from .performance import SPAN_KIND
from .pr_publications import GITLAB_PUBLICATION_PREFIX, PRPublication, is_gitlab_publication, verified_status
from .pull_requests import PullRequestService, parse_pr_url

if TYPE_CHECKING:
    from .product_billing_routes import ProductBillingService

MAX_TURNS = 10_000
MAX_INFERENCES = 50_000
MAX_PR_STATUS_READS = 100
MAX_BASELINE_BYTES = 8 * 1024 * 1024
PROCESS_STEPS_PAGE = 100
USAGE_COUNTERS = ("requests", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "tool_calls")
TURN_COLUMNS = (
    Turn.id, Turn.session_id, Turn.actor_id, Turn.model, Turn.status, Turn.usage,
    Turn.created_at, Turn.accepted_at, Turn.finished_at,
    Turn.parent_turn, Turn.preparation.is_not(None).label("has_preparation"), Turn.workflow_id,
)
LEDGER_COLUMNS = (
    InferenceUsage.id, InferenceUsage.turn_id, InferenceUsage.session_id,
    InferenceUsage.actor_id, InferenceUsage.model, InferenceUsage.created_at,
    InferenceUsage.status,
    InferenceUsage.input_tokens, InferenceUsage.output_tokens, InferenceUsage.total_tokens,
    InferenceUsage.cache_read_tokens, InferenceUsage.cache_write_tokens,
    InferenceUsage.cost_usd, InferenceUsage.cost_status, InferenceUsage.cost_source,
)


def usage_json(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def record_time(value: str) -> datetime:
    parsed = utc(value)
    if parsed is None:
        raise HTTPException(503, "An analytics record has an invalid timestamp.")
    return parsed


async def usage_deltas(runtime: Any, db: Any, records: list[Any]) -> dict[str, dict[str, int | None]]:
    """Subtract the exact admitted seed; never sum cumulative SDK RunUsage.

    Preparation contains private content, so read a bounded amount only inside
    this adapter and return counters alone. Missing/oversize/invalid seeds stay
    unknown, rather than borrowing another turn's possibly different context.
    """
    lengths = (await db.execute(select(Turn.id, func.length(Turn.preparation)).where(
        Turn.id.in_([row.id for row in records]),
    ))).all()
    selected, remaining = [], MAX_BASELINE_BYTES
    for identity, size in sorted(lengths, key=lambda item: item[1] or 0):
        if size is not None and 0 < size <= min(2 * 1024 * 1024, remaining):
            selected.append(identity)
            remaining -= size
    baselines: dict[str, dict[str, Any] | None] = {}
    for identity, encrypted in (await db.execute(select(Turn.id, Turn.preparation).where(Turn.id.in_(selected)))).all():
        try:
            prepared = json.loads(runtime.security.unseal(encrypted))
            if not isinstance(prepared, dict) or "conversation" not in prepared:
                continue
            if prepared["conversation"] is None:
                baselines[identity] = dict.fromkeys(USAGE_COUNTERS, 0)
            elif isinstance(prepared["conversation"], str):
                conversation = json.loads(prepared["conversation"])
                seed = conversation.get("usage") if isinstance(conversation, dict) else None
                if isinstance(seed, dict):
                    baselines[identity] = seed
        except (ValueError, TypeError, InvalidToken, UnicodeError):
            continue
    result = {}
    for row in records:
        current, seed = usage_json(row.usage), baselines.get(row.id)
        deltas = {}
        for key in USAGE_COUNTERS:
            value = integer(current.get(key))
            previous = integer(seed.get(key)) if seed is not None else None
            deltas[key] = value - previous if value is not None and previous is not None and value >= previous else None
        result[row.id] = deltas
    return result


def legacy_event(row: Any, usage: dict[str, int | None]) -> UsageEvent:
    inputs, outputs = usage["input_tokens"], usage["output_tokens"]
    return UsageEvent(
        f"legacy:{row.id}", row.id, row.session_id, row.actor_id, row.model, record_time(row.created_at),
        requests=usage["requests"] or 0, input_tokens=inputs, output_tokens=outputs,
        total_tokens=inputs + outputs if inputs is not None and outputs is not None else None,
        cache_read_tokens=usage["cache_read_tokens"],
        cache_write_tokens=usage["cache_write_tokens"], legacy=True,
        request_count_known=usage["requests"] is not None,
    )


async def undispatched_failures(runtime: Any, db: Any, records: list[Any]) -> set[str]:
    """Canonical dispatch commits an admission before any upstream request.

    A terminal failure with product authority and no SDK usage is known unsent
    only when both ledgers have no attempts or exclusively proven-not-dispatched
    reservations. Historical/standalone unknowns and dispatched attempts retain
    their existing missing-cost treatment.
    """
    if not getattr(runtime.database, "product_authority_enabled", False):
        return set()
    from .product_inference import ProductInferenceRequest

    candidates = {
        row.id for row in records if row.status == "failed"
        and not usage_json(row.usage)
    }
    if not candidates:
        return set()
    return set(await db.scalars(select(ProductTurnAuthority.turn_id).where(
        ProductTurnAuthority.turn_id.in_(candidates),
        ~select(ProductInferenceRequest.id).where(
            ProductInferenceRequest.turn_id == ProductTurnAuthority.turn_id,
            or_(ProductInferenceRequest.status != "not_dispatched", ProductInferenceRequest.cost_usd.is_not(None)),
        ).exists(),
        ~select(InferenceUsage.id).where(
            InferenceUsage.turn_id == ProductTurnAuthority.turn_id,
            or_(InferenceUsage.status != "not_dispatched", InferenceUsage.cost_usd.is_not(None)),
        ).exists(),
    )))


def inference_event(row: Any) -> UsageEvent:
    return UsageEvent(
        row.id, row.turn_id, row.session_id, row.actor_id, row.model, record_time(row.created_at),
        requests=0 if row.status == "not_dispatched" else 1,
        input_tokens=integer(row.input_tokens), output_tokens=integer(row.output_tokens),
        total_tokens=integer(row.total_tokens), cache_read_tokens=integer(row.cache_read_tokens),
        cache_write_tokens=integer(row.cache_write_tokens),
        cost=actual_cost(row.cost_usd, row.cost_status, row.cost_source),
    )


def elapsed(start: str | None, end: str | None) -> float | None:
    lower, upper = utc(start), utc(end)
    return (upper - lower).total_seconds() * 1000 if lower and upper and upper >= lower else None


def turn_view(
    row: Any, events: list[UsageEvent], delta: dict[str, int | None], unknown: set[str], gaps: set[str],
    *, steering: bool = False,
) -> dict[str, Any]:
    totals = usage_totals(events, unknown_turns=unknown & {row.id}, capture_gaps=gaps & {row.id})
    return {
        "id": row.id, "user_id": row.actor_id, "model": row.model, "status": row.status,
        "cost_models": sorted({event.model for event in events}),
        "usage_role": "steering_input" if steering else "inference_turn",
        "created_at": row.created_at, "accepted_at": row.accepted_at, "finished_at": row.finished_at,
        **totals.view(),
        "tool_calls": delta["tool_calls"] or 0,
        "queue_ms": elapsed(row.created_at, row.accepted_at),
        "latency_ms": elapsed(row.accepted_at, row.finished_at),
        "total_ms": elapsed(row.created_at, row.finished_at),
    }


def turn_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    durations = [row["latency_ms"] for row in rows if row["latency_ms"] is not None]
    return {
        "turns": len(rows), "completed": sum(row["status"] == "completed" for row in rows),
        "failed": sum(row["status"] == "failed" for row in rows),
        "latency_samples": len(durations),
        "mean_latency_ms": sum(durations) / len(durations) if durations else None,
        "p50_latency_ms": percentile(durations, .5), "p95_latency_ms": percentile(durations, .95),
        "priced_turns": sum(row["pricing_status"] == "priced" for row in rows if row["usage_role"] != "steering_input"),
        "unpriced_turns": sum(row["pricing_status"] in {"partial", "unpriced"} for row in rows
                             if row["usage_role"] != "steering_input"),
    }


def filtered(query: Any, model: str | None, status: str | None, actor_ids: set[str] | None, *, table: Any = Turn):
    if model:
        query = query.where(table.model == model)
    if actor_ids is not None:
        query = query.where(table.actor_id.in_(actor_ids))
    if status:
        query = query.where(Turn.status == status)
    return query


def unique_publications(rows: list[PRPublication]) -> list[PRPublication]:
    """Prefer stable provider IDs; aliases alone never replace a known identity."""
    github_ids: dict[tuple[int, int], set[int]] = defaultdict(set)
    for row in rows:
        if not is_gitlab_publication(row) and row.github_id and row.repository_id:
            github_ids[(row.repository_id, row.number)].add(row.github_id)

    def stable_key(row: PRPublication) -> str | None:
        if is_gitlab_publication(row):
            return row.id
        if row.github_id:
            return f"github:{row.github_id}"
        if row.repository_id:
            candidates = github_ids[(row.repository_id, row.number)]
            return f"github:{next(iter(candidates))}" if len(candidates) == 1 else f"repo:{row.repository_id}:{row.number}"
        return None

    identities: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        if not is_gitlab_publication(row) and (key := stable_key(row)):
            identities[row.url_key].add(key)
    result: dict[str, PRPublication] = {}
    for row in sorted(rows, key=lambda value: (value.created_at, value.id)):
        known = identities[row.url_key]
        key = stable_key(row) or (next(iter(known)) if len(known) == 1 else f"url:{row.url_key}")
        if key not in result:
            result[key] = row
        elif not result[key].github_id and row.github_id or not result[key].repository_id and row.repository_id:
            # Enrich a minimal earlier receipt without changing its creator or
            # confirmation date, and without mutating a persisted ORM record.
            first = result[key]
            projected = PRPublication(**{
                column.name: getattr(first, column.name) for column in PRPublication.__table__.columns
            })
            projected.github_id = first.github_id or row.github_id
            projected.repository_id = first.repository_id or row.repository_id
            result[key] = projected
    return list(result.values())


def gitlab_publication_status(runtime: Any, row: PRPublication) -> dict[str, Any] | None:
    try:
        target = json.loads(runtime.security.unseal(row.target))
    except (ValueError, UnicodeError, InvalidToken):
        return None
    if (not isinstance(target, dict) or target.get("provider") != "gitlab"
            or target.get("project_id") != row.repository_id or type(target.get("created")) is not bool
            or target.get("state") not in ("open", "draft", "closed", "merged")):
        return None
    state = target["state"]
    return {"state": state, "created": target["created"], "merged_at": (
        utc(target.get("merged_at"), require_timezone=True) if state == "merged" else None
    )}


def linked_publication(row: PRPublication, receipt: PRPublication) -> bool:
    if is_gitlab_publication(row) or is_gitlab_publication(receipt):
        return row.id == receipt.id
    return bool(
        row.github_id and row.github_id == receipt.github_id
        or row.url_key == receipt.url_key and not (
            row.github_id and receipt.github_id and row.github_id != receipt.github_id
        )
    )


async def publication_statuses(
    runtime: Any, user: User, publications: list[PRPublication], period: ReportRange, service: PullRequestService,
) -> tuple[dict[str, dict[str, Any]], int]:
    github_rows: list[PRPublication] = []
    statuses: dict[str, dict[str, Any]] = {}
    for row in publications:
        if is_gitlab_publication(row):
            if snapshot := gitlab_publication_status(runtime, row):
                statuses[row.id] = snapshot
        else:
            github_rows.append(row)
    if not github_rows:
        return statuses, 0
    ids = list({row.session_id for row in github_rows})
    scopes = await service.contexts(user, ids)
    checked = 0
    # Prioritize the visible creation cohort; older receipts can contribute
    # merge events, but an unbounded historical network scan is not permitted.
    wanted = sorted(github_rows, key=lambda row: (
        not period.contains(utc(row.created_at)), row.created_at,
    ))[:MAX_PR_STATUS_READS]

    async def load(row: PRPublication) -> None:
        nonlocal checked
        scope = scopes.get(row.session_id)
        if scope is None:
            return
        try:
            target = json.loads(runtime.security.unseal(row.target))
            pr = parse_pr_url(target["url"])
        except (ValueError, UnicodeError, InvalidToken, KeyError, HTTPException):
            return
        result = await service.get(scope, pr.path)
        checked += 1
        if result.error:
            return
        snapshot = verified_status(row, result.value)
        if snapshot:
            statuses[row.id] = snapshot

    try:
        async with asyncio.timeout(10):
            await asyncio.gather(*(load(row) for row in wanted))
    except TimeoutError:
        pass
    # Cache entries are scoped to the viewer's CURRENT native connections.
    # A read must not survive account revocation while GitHub is awaited.
    fresh = await service.contexts(user, ids)
    for row in github_rows:
        if row.session_id not in fresh or fresh[row.session_id] != scopes.get(row.session_id):
            statuses.pop(row.id, None)
    return statuses, checked


def pr_metrics(
    publications: list[PRPublication], statuses: dict[str, dict[str, Any]], period: ReportRange,
) -> dict[str, Any]:
    created = [
        row for row in publications if period.contains(utc(row.created_at))
        and (not is_gitlab_publication(row) or statuses.get(row.id, {}).get("created") is True)
    ]
    distribution = dict.fromkeys(("open", "draft", "closed", "merged", "unknown"), 0)
    for row in created:
        distribution[statuses.get(row.id, {}).get("state", "unknown")] += 1
    merged = [
        row for row in publications
        if statuses.get(row.id, {}).get("merged_at") and period.contains(statuses[row.id]["merged_at"])
    ]
    return {
        "prs_created": len(created), "prs_merged": len(merged), "pr_status_counts": distribution,
        "prs_open": distribution["open"], "prs_draft": distribution["draft"],
        "prs_closed": distribution["closed"], "prs_unknown": distribution["unknown"],
        "prs_merged_current": distribution["merged"],
        "pr_status_coverage": (len(created) - distribution["unknown"]) / len(created) if created else None,
    }


async def report(
    runtime: Any, user: User, start: str | None, end: str | None, model: str | None,
    status: str | None, user_id: str | None, limit: int, offset: int, format: str,
    *, preset: str = "7d", export: str = "turns", service: PullRequestService | None = None,
    billing: ProductBillingService | None = None,
    billing_data: dict[str, Any] | None = None,
    identities: ReportIdentities | None = None,
) -> Any:
    if user.role != "admin" or not user.enabled:
        raise HTTPException(403, "Administrator access is required.")
    try:
        period = report_range(preset, start, end)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    lower, upper = period.start.isoformat(), period.end.isoformat()
    identities = identities if identities is not None else await report_identities(runtime)
    people: dict[str, str] = {}
    actor_ids = identities.actors(user_id)
    person = identities.canonical
    if billing is not None:
        people = analytics_billing.identity_map(billing, identities)
        selected = analytics_billing.selected_user(billing, identities, user_id)
        actor_ids = None if selected is None else {
            actor for actor, canonical in people.items() if canonical == selected
        }

        def person(actor_id: str) -> str:
            return people.get(actor_id, identities.canonical(actor_id))
    users = identities.users
    async with runtime.database.sessions() as db:
        turns = list((await db.execute(filtered(select(*TURN_COLUMNS).where(
            Turn.created_at >= lower, Turn.created_at < upper,
        ), model, status, actor_ids).limit(MAX_TURNS + 1))).all())
        ledger_query = select(*LEDGER_COLUMNS).join(
            Turn, Turn.id == InferenceUsage.turn_id, isouter=True,
        ).where(InferenceUsage.created_at >= lower, InferenceUsage.created_at < upper)
        if model:
            ledger_query = ledger_query.where(Turn.model == model)
        ledger = list((await db.execute(filtered(
            ledger_query, None, status, actor_ids, table=InferenceUsage,
        ).limit(MAX_INFERENCES + 1))).all())
        if len(turns) > MAX_TURNS or len(ledger) > MAX_INFERENCES:
            raise HTTPException(422, "Too many matching records. Narrow the date range or filters.")
        ids = {row.id for row in turns}
        missing_ids = {row.turn_id for row in ledger} - ids
        # Native admission IDs are bounded by ledger records; do not load prompt,
        # result, conversation or session title columns.
        if missing_ids:
            turns.extend((await db.execute(select(*TURN_COLUMNS).where(Turn.id.in_(missing_ids)))).all())
        if len(turns) > MAX_TURNS:
            raise HTTPException(422, "More than 10,000 active turns match. Narrow the filters.")
        timing = await performance_report.observations(db, turns, period)
        ledger_counts = dict((await db.execute(select(InferenceUsage.turn_id, func.count()).where(
            InferenceUsage.turn_id.in_([row.id for row in turns]),
        ).group_by(InferenceUsage.turn_id))).all())
        steering = {row.id for row in turns if row.parent_turn and not row.has_preparation and row.id not in ledger_counts}
        undispatched = await undispatched_failures(runtime, db, turns)
        inference_turns = [row for row in turns if row.id not in steering | undispatched]
        deltas = await usage_deltas(runtime, db, inference_turns)
        unknown = {row.id for row in inference_turns if deltas[row.id]["requests"] is None}
        gaps = {
            row.id for row in inference_turns if ledger_counts.get(row.id, 0)
            and deltas[row.id]["requests"] is not None
            and deltas[row.id]["requests"] > ledger_counts[row.id]
        }
        session_query = select(Session.id, Session.owner_id, Session.created_at).where(
            Session.created_at >= lower, Session.created_at < upper,
        )
        if actor_ids is not None:
            session_query = session_query.where(Session.owner_id.in_(actor_ids))
        if model:
            session_query = session_query.where(Session.model == model)
        if status:
            session_query = session_query.where(select(Turn.id).where(
                Turn.session_id == Session.id, Turn.status == status,
            ).exists())
        created_sessions = list((await db.execute(session_query.limit(MAX_TURNS + 1))).all())
        publications = list(await db.scalars(filtered(select(PRPublication).join(
            Turn, Turn.id == PRPublication.turn_id, isouter=True,
        ).where(PRPublication.created_at < upper), model, status, actor_ids, table=PRPublication).limit(MAX_TURNS + 1)))
        if len(publications) > MAX_TURNS or len(created_sessions) > MAX_TURNS:
            raise HTTPException(422, "Too many sessions or publication receipts match. Narrow the filters.")
        if publications and (user_id or model or status):
            # Filters select candidate identities, never their creator. Bring
            # every receipt for those identities into canonical attribution
            # before filtering; a later actor cannot claim an existing PR.
            github = [row for row in publications if not is_gitlab_publication(row)]
            gitlab_ids = {row.id for row in publications if is_gitlab_publication(row)}
            github_ids = {row.github_id for row in github if row.github_id}
            repo_ids = {(row.repository_id, row.number) for row in github if row.repository_id}
            urls = {row.url_key for row in github}
            github_match = ~PRPublication.id.startswith(GITLAB_PUBLICATION_PREFIX) & or_(
                PRPublication.github_id.in_(github_ids),
                tuple_(PRPublication.repository_id, PRPublication.number).in_(repo_ids),
                PRPublication.url_key.in_(urls),
            )
            publications = list(await db.scalars(select(PRPublication).where(
                PRPublication.created_at < upper, or_(PRPublication.id.in_(gitlab_ids), github_match),
            ).limit(MAX_TURNS + 1)))
            if len(publications) > MAX_TURNS:
                raise HTTPException(422, "Too many correlated publication receipts match. Narrow the filters.")
        publication_turn_status = dict((await db.execute(select(Turn.id, Turn.status).where(
            Turn.id.in_({row.turn_id for row in publications}),
        ))).all()) if status else {}
        candidate_effects = select(Effect.actor_id, func.count()).select_from(Effect).join(Turn, Turn.id == Effect.turn_id).where(
            Effect.state == "confirmed", Effect.tool_name.like("github\\_%\\_create\\_pull\\_request", escape="\\"),
            Effect.created_at < upper,
            ~select(PRPublication.id).where(PRPublication.id == Effect.id).exists(),
        ).group_by(Effect.actor_id)
        untracked_by_user: dict[str, int] = defaultdict(int)
        for actor_id, count in (await db.execute(filtered(candidate_effects, model, status, actor_ids))).all():
            untracked_by_user[person(actor_id)] += count
        untracked = sum(untracked_by_user.values())
    events = [inference_event(row) for row in ledger]
    events.extend(legacy_event(row, deltas[row.id]) for row in inference_turns if row.id not in ledger_counts)
    events = [replace(event, user_id=person(event.user_id)) for event in events]
    per_turn: dict[str, list[UsageEvent]] = defaultdict(list)
    for event in events:
        per_turn[event.turn_id].append(event)
    turns.sort(key=lambda row: (row.created_at, row.id), reverse=True)
    rows = [turn_view(
        row, per_turn[row.id], deltas.get(row.id, dict.fromkeys(USAGE_COUNTERS, 0)), unknown, gaps,
        steering=row.id in steering,
    ) for row in turns]
    for row in rows:
        if person(row["user_id"]) != row["user_id"]:
            row["actor_id"], row["user_id"] = row["user_id"], person(row["user_id"])
        row.update(timing.get(row["id"], {
            **performance_report.timing_view({}),
            **{f"{name}_timing_status": "outside_range" for name in performance_report.CARD_FIELDS},
        }))
    receipt_rows = publications
    publications = [
        row for row in unique_publications(publications)
        if (actor_ids is None or row.actor_id in actor_ids) and (not model or row.model == model)
        and (not status or publication_turn_status.get(row.turn_id) == status)
    ]
    service = service or PullRequestService(runtime)
    statuses, checked = await publication_statuses(runtime, user, publications, period, service)

    # Legacy PR analytics attribute cost to explicitly linked session families.
    # Native sessions already contain their delegated turns. Count each actor /
    # session pair once and require complete cost + status coverage for ratios.
    merged = [row for row in publications if statuses.get(row.id, {}).get("merged_at")
              and period.contains(statuses[row.id]["merged_at"])]
    linked_pairs = {
        (person(row.actor_id), receipt.session_id)
        for row in merged for receipt in receipt_rows if linked_publication(row, receipt)
    }
    linked_events: list[UsageEvent] = []
    linked_unknown: set[str] = set()
    linked_gaps: set[str] = set()
    linked_actors: dict[str, str] = {}
    linked_limited = False
    if linked_pairs:
        linked_ids = {session for _, session in linked_pairs}
        async with runtime.database.sessions() as db:
            linked_ledger_query = select(*LEDGER_COLUMNS).join(Turn, Turn.id == InferenceUsage.turn_id, isouter=True).where(
                InferenceUsage.session_id.in_(linked_ids), InferenceUsage.created_at < upper,
            )
            linked_turn_query = select(*TURN_COLUMNS).where(
                Turn.session_id.in_(linked_ids), Turn.created_at < upper,
            )
            if model:
                linked_ledger_query = linked_ledger_query.where(Turn.model == model)
                linked_turn_query = linked_turn_query.where(Turn.model == model)
            linked_ledger = list((await db.execute(linked_ledger_query.limit(MAX_INFERENCES + 1))).all())
            linked_turns = list((await db.execute(linked_turn_query.limit(MAX_TURNS + 1))).all())
            linked_limited = len(linked_ledger) > MAX_INFERENCES or len(linked_turns) > MAX_TURNS
            linked_deltas = await usage_deltas(runtime, db, linked_turns)
            linked_counts = dict((await db.execute(select(InferenceUsage.turn_id, func.count()).where(
                InferenceUsage.turn_id.in_([row.id for row in linked_turns]),
            ).group_by(InferenceUsage.turn_id))).all())
            linked_undispatched = await undispatched_failures(runtime, db, linked_turns)
            linked_turns = [
                row for row in linked_turns if row.id not in linked_undispatched
                and (not row.parent_turn or row.has_preparation or row.id in linked_counts)
            ]
        if not linked_limited:
            linked_actors = {row.id: person(row.actor_id) for row in linked_turns}
            linked_unknown = {
                row.id for row in linked_turns if (person(row.actor_id), row.session_id) in linked_pairs
                and linked_deltas[row.id]["requests"] is None
            }
            linked_gaps = {
                row.id for row in linked_turns if (person(row.actor_id), row.session_id) in linked_pairs
                and linked_counts.get(row.id, 0) and linked_deltas[row.id]["requests"] is not None
                and linked_deltas[row.id]["requests"] > linked_counts[row.id]
            }
            linked_events = [
                inference_event(row) for row in linked_ledger if (person(row.actor_id), row.session_id) in linked_pairs
            ] + [
                legacy_event(row, linked_deltas[row.id]) for row in linked_turns
                if row.id not in linked_counts and (person(row.actor_id), row.session_id) in linked_pairs
            ]
            linked_events = [replace(event, user_id=person(event.user_id)) for event in linked_events]
    def complete_status(values: list[PRPublication]) -> bool:
        return all(row.id in statuses and not (
            statuses[row.id]["state"] == "merged" and statuses[row.id]["merged_at"] is None
        ) for row in values)

    active_sessions = {row.session_id for row in turns} | {row.session_id for row in ledger}
    events_by_user: dict[str, list[UsageEvent]] = defaultdict(list)
    events_by_model: dict[str, list[UsageEvent]] = defaultdict(list)
    events_by_day: dict[str, list[UsageEvent]] = {day: [] for day in period.dates()}
    model_turn_ids: dict[str, set[str]] = defaultdict(set)
    period_models: set[str] = set()
    for item in events:
        events_by_user[item.user_id].append(item)
        events_by_model[item.model].append(item)
        model_turn_ids[item.model].add(item.turn_id)
        if period.contains(item.created_at):
            period_models.add(item.model)
            events_by_day[item.created_at.date().isoformat()].append(item)
    turns_by_user: dict[str, list[Any]] = defaultdict(list)
    turn_created: dict[str, datetime] = {}
    turn_finished: dict[str, datetime | None] = {}
    for row in turns:
        turns_by_user[person(row.actor_id)].append(row)
        model_turn_ids[row.model].add(row.id)
        turn_created[row.id] = record_time(row.created_at)
        turn_finished[row.id] = record_time(row.finished_at) if row.finished_at else None
    rows_by_id = {row["id"]: row for row in rows}
    rows_by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        rows_by_user[row["user_id"]].append(row)
    created_session_times = [(person(row.owner_id), utc(row.created_at)) for row in created_sessions]
    created_sessions_by_user: dict[str, int] = defaultdict(int)
    for owner_id, _ in created_session_times:
        created_sessions_by_user[owner_id] += 1
    prs_by_user: dict[str, list[PRPublication]] = defaultdict(list)
    for row in publications:
        prs_by_user[person(row.actor_id)].append(row)
    merged_by_user: dict[str, list[PRPublication]] = defaultdict(list)
    for row in merged:
        merged_by_user[person(row.actor_id)].append(row)
    linked_events_by_user: dict[str, list[UsageEvent]] = defaultdict(list)
    for item in linked_events:
        linked_events_by_user[item.user_id].append(item)
    linked_ids_by_user: dict[str, set[str]] = defaultdict(set)
    for key, actor_id in linked_actors.items():
        linked_ids_by_user[actor_id].add(key)

    with localcontext() as decimal_context:
        decimal_context.prec = 128
        totals = usage_totals(events, unknown_turns=unknown, capture_gaps=gaps)
        summary = {
            **turn_metrics(rows), **totals.view(), "sessions": len(active_sessions),
            "sessions_active": len(active_sessions), "sessions_created": len(created_sessions),
            **pr_metrics(publications, statuses, period),
            "cost_per_merged_pr_usd": cost_per_merge(
                usage_totals(linked_events, unknown_turns=linked_unknown, capture_gaps=linked_gaps), len(merged),
                statuses_complete=complete_status(publications) and not untracked,
            ),
        }
        by_user = []
        contributors = (
            set(turns_by_user) | set(events_by_user) | set(created_sessions_by_user)
            | {person(row.actor_id) for row in publications if period.contains(utc(row.created_at))}
            | set(merged_by_user)
        )
        for identity in sorted(contributors):
            user_events = events_by_user.get(identity, [])
            user_turns = turns_by_user.get(identity, [])
            user_prs = prs_by_user.get(identity, [])
            user_merged = merged_by_user.get(identity, [])
            user_ids = {row.id for row in user_turns}
            linked_user_ids = linked_ids_by_user.get(identity, set())
            active = {row.session_id for row in user_turns} | {item.session_id for item in user_events}
            by_user.append({
                "user_id": identity, **turn_metrics(rows_by_user.get(identity, [])),
                **usage_totals(user_events, unknown_turns=unknown & user_ids, capture_gaps=gaps & user_ids).view(),
                "sessions": len(active), "sessions_active": len(active),
                "sessions_created": created_sessions_by_user.get(identity, 0),
                **pr_metrics(user_prs, statuses, period),
                "cost_per_merged_pr_usd": cost_per_merge(
                    usage_totals(
                        linked_events_by_user.get(identity, ()),
                        unknown_turns=linked_unknown & linked_user_ids, capture_gaps=linked_gaps & linked_user_ids,
                    ), len(user_merged),
                    statuses_complete=complete_status(user_prs) and not untracked_by_user.get(identity, 0),
                ),
            })
        by_user.sort(key=lambda row: (-row["prs_merged"], -row["turns"], row["user_id"]))
        sorted_period_models = sorted(period_models)
        series = []
        cumulative = UsageTotals()
        cumulative_incomplete = False
        for day_key, day_events in events_by_day.items():
            day_start = utc(day_key)
            assert day_start is not None
            day_period = ReportRange(max(day_start, period.start), min(day_start + timedelta(days=1), period.end), "custom")
            day_model_totals = {name: UsageTotals() for name in sorted_period_models}
            day_totals = UsageTotals()
            for item in day_events:
                cumulative.add(item)
                day_totals.add(item)
                day_model_totals[item.model].add(item)
            created_turns = [row for row in turns if day_period.contains(turn_created[row.id])]
            day_turn_ids = {item.turn_id for item in day_events} | {row.id for row in created_turns}
            day_active = {item.session_id for item in day_events} | {row.session_id for row in created_turns}
            possible_ids = {
                row.id for row in turns if turn_created[row.id] < day_period.end
                and (turn_finished[row.id] is None or turn_finished[row.id] >= day_period.start)
            }
            day_unknown, day_gaps = unknown & possible_ids, gaps & possible_ids
            day_totals.unknown_request_turns.update(day_unknown)
            day_totals.capture_gap_turns.update(day_gaps)
            cumulative_incomplete |= bool(day_unknown or day_gaps)
            cum_view = cumulative.view()
            cum_status = (
                ("partial" if cum_view["cost_usd"] is not None else "unpriced")
                if cumulative_incomplete else cumulative.pricing_status
            )
            day_models = []
            for name in sorted_period_models:
                mt = day_model_totals[name]
                if day_unknown or day_gaps:
                    mids = model_turn_ids[name]
                    mt.unknown_request_turns.update(day_unknown & mids)
                    mt.capture_gap_turns.update(day_gaps & mids)
                day_models.append({"model": name, **mt.view()})
            series.append({
                "date": day_key,
                **day_totals.view(),
                "models": day_models,
                "cumulative_cost_usd": cum_view["cost_usd"],
                "cumulative_cost_usd_exact": cum_view["cost_usd_exact"],
                "cumulative_pricing_status": cum_status,
                **turn_metrics([rows_by_id[tid] for tid in day_turn_ids if tid in rows_by_id]),
                "sessions": len(day_active), "sessions_active": len(day_active),
                "sessions_created": sum(day_period.contains(created_at) for _, created_at in created_session_times),
                **pr_metrics(publications, statuses, day_period),
            })
        by_model = []
        for name in sorted(events_by_model):
            mids = model_turn_ids[name]
            by_model.append({
                "model": name,
                **usage_totals(
                    events_by_model[name], unknown_turns=unknown & mids, capture_gaps=gaps & mids,
                ).view(),
            })
    financial = None
    private_activity_details = 0
    if billing is not None:
        financial = billing_data if billing_data is not None else await analytics_billing.read(
            billing, identities, viewer_id=user.id, start=lower, end=upper,
            preset=preset, user_id=user_id, model=model, status=status,
        )
        by_user, by_model, users = analytics_billing.apply(
            financial, identities, billing, summary=summary, series=series, by_user=by_user, users=users,
        )
        # Accounting aggregates retain private usage. Adding activity to the
        # canonical billing API must not disclose another owner's turn IDs.
        async with runtime.database.sessions() as db:
            visible_turns = set(await db.scalars(select(Turn.id).join(
                Session, Session.id == Turn.session_id,
            ).where(
                Turn.id.in_([row["id"] for row in rows]),
                or_(Session.visibility == "shared", Session.owner_id == user.id),
            )))
        private_activity_details = sum(row["id"] not in visible_turns for row in rows)
        rows = [row for row in rows if row["id"] in visible_turns]
    if format == "csv":
        exported = rows if export == "turns" else by_user if export == "users" else series if export == "daily" else by_model
        if export == "users":
            user_labels = {row["id"]: row for row in users}
            exported = [{
                **row, "display_name": user_labels.get(row["user_id"], {}).get("display_name"),
                "username": user_labels.get(row["user_id"], {}).get("username"),
            } for row in exported]
        flattened = [{
            **row, **({"cost_models": json.dumps(row["cost_models"])} if "cost_models" in row else {}),
            **{f"prs_status_{key}": value for key, value in row.get("pr_status_counts", {}).items()},
        } for row in exported]
        columns = list(dict.fromkeys(
            key for row in flattened for key in row if key not in {"pr_status_counts", "models"}
        )) or (["id"] if export == "turns" else ["user_id"] if export == "users" else ["date"] if export == "daily" else ["model"])
        # The exact decimal subtotal is exported alongside its numeric chart value.
        response: Any = Response(
            csv_export(flattened, columns), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="taskonaut-{export}.csv"'},
        )
    else:
        response = {
            "rows": rows[offset:offset + limit], "summary": summary, "series": series,
            "by_user": by_user, "by_model": by_model,
            "models": financial["root_models"] if financial is not None else sorted({row.model for row in turns}),
            "users": users, "total": len(rows), "limit": limit, "offset": offset,
            "start": lower, "end": upper, "preset": period.preset, "timezone": "UTC", "currency": "USD",
            "performance": performance_report.summarize(timing, turns, period),
            "coverage": {
                "legacy_turns": len(totals.legacy_turns), "ledger_requests": len(ledger),
                "unknown_request_turns": len(totals.unknown_request_turns),
                "capture_gap_turns": len(gaps),
                "undispatched_failed_turns": len(undispatched),
                "linked_cost_limited": linked_limited,
                "priced_requests": totals.priced_requests, "unpriced_requests": totals.unpriced_requests,
                "pr_receipts": len(publications), "pr_status_checked": checked,
                "pr_status_unknown": sum(row.id not in statuses for row in publications),
                "pr_merge_date_unknown": sum(
                    statuses.get(row.id, {}).get("state") == "merged" and not statuses[row.id]["merged_at"]
                    for row in publications
                ),
                "unclassified_confirmed_create_calls": untracked,
                "pr_tracking": "confirmed_native_github_and_gitlab_tool_receipts",
            },
            "methodology": {
                **performance_report.METHODOLOGY,
                "users": "User totals and filters combine saved Slack accounting links with their Google or SSO account. Names and emails alone never merge users; recorded actor IDs are preserved.",
                "sessions": "Created uses Session.created_at; active is distinct sessions with a newly admitted turn or recorded inference in range. Daily active counts are distinct per UTC date.",
                "prs_created": "Confirmed native GitHub PR and GitLab MR creation receipts, dated by confirmation. Attachments, mentions, shell/CLI creations and old engine history are not counted.",
                "prs_merged": "Verified merge dates in range, including older creations. GitHub uses current authorized reads; GitLab uses the latest recorded confirmed observation. Missing dates are unknown. Unclassified creation calls cover GitHub only.",
                "cost": "Actual reported USD subtotal only; partial coverage excludes missing amounts, never estimates them. Inference attempts use their recorded timestamp. Historical usage subtracts the exact admitted conversation's cumulative seed and stays unknown if that seed is unavailable. Only turns with no attempt ledger use this unpriced fallback.",
                "requests": "New ledger requests count observed HTTP attempts, including retries. Historical fallback uses the admitted-seed usage delta. Attached steering inputs remain in input/turn counts but their inference belongs to the parent turn; they do not add missing-cost records.",
                "coverage": "Coverage concerns observed records. Failed product turns with no SDK usage and no dispatched request in either durable ledger do not add missing costs. A verified SDK request delta above ALL attempt rows demonstrates a capture gap; retries can mask gaps, so absence of that signal is not proof of complete billing. Baseline reads are bounded and missing baselines remain unknown.",
                "model": "The model filter selects root turns and their PR/session cohort, including child-model attempts. Ledger breakdowns use the actual requested alias. Historical fallback is attributed only to its recorded root model and marked legacy; historical per-request aliases are unavailable.",
                "cost_per_merged_pr": "Actor inference spend through end across distinct sessions linked to that actor's merged PRs, matching the selected root-turn model filter, divided by verified merge events. Null when linked cost or PR status coverage is incomplete; this is session correlation, not exact per-PR billing.",
            },
            "capabilities": {"pr_analytics": True, "reported_costs": True, "unified_billing": financial is not None},
            "limits": {"max_turns": MAX_TURNS, "max_inferences": MAX_INFERENCES,
                       "max_pr_status_reads": MAX_PR_STATUS_READS,
                       "max_baseline_bytes_per_cohort": MAX_BASELINE_BYTES},
            "cost_note": "Only reported costs are summed. Missing and historical prices remain unpriced; partial subtotals exclude them.",
            "latency_note": "Latency is accepted-to-finished wall time, including tools and waits; it is not model TTFT.",
        }
        if financial is not None:
            response["coverage"].update({
                "legacy_observations": financial["coverage"]["legacy_observations"],
                "native_observations": financial["coverage"]["native_observations"],
                "ledger_requests": financial["total"]["observations"],
                "priced_requests": financial["total"]["priced_requests"],
                "unpriced_requests": financial["total"]["unpriced_requests"],
                "unknown_requests": financial["total"]["unknown_requests"],
                "private_details_omitted": financial["coverage"]["private_details_omitted"],
                "private_activity_details_omitted": private_activity_details,
                "activity_legacy_turns": len(totals.legacy_turns),
                "activity_unknown_request_turns": len(unknown),
                "activity_capture_gap_turns": len(gaps),
                "legacy_turns": 0, "unknown_request_turns": 0, "capture_gap_turns": 0,
            })
            response["methodology"].update({
                "cost": financial["methodology"]["cost"],
                "requests": "Request counts and tokens use the same reconciled historical and native ledger as billing.",
                "coverage": "Missing prices, estimates and unresolved request identities remain explicit. Historical records are included; absent amounts are never reconstructed from token prices.",
                "model": financial["methodology"]["root_model"] + " Model breakdowns use the recorded inference alias.",
                "sessions": response["methodology"]["sessions"] + " Session, turn and PR activity covers the native runtime; spend includes both historical and native billing.",
            })
            response["cost_note"] = financial["methodology"]["cost"]
    fresh = await runtime.database.user(user.id)
    if fresh.role != "admin" or fresh.auth_version != user.auth_version:
        raise HTTPException(401, "Your access changed. Sign in again.")
    return response


def _duration_ms(start: str | None, end: str | None) -> float | None:
    first, last = utc(start), utc(end)
    if first is None or last is None or last < first:
        return None
    return (last - first).total_seconds() * 1000


def _known_int(values: list[int | None]) -> int | None:
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _step_cost_view(cost: Any) -> dict[str, Any]:
    return {
        "state": cost.state, "known_usd": cost.known_usd,
        "priced_attempts": cost.priced_attempts, "unpriced_attempts": cost.unpriced_attempts,
        "pending_attempts": cost.pending_attempts, "not_dispatched_attempts": cost.not_dispatched_attempts,
    }


def _process_cost_view(steps: list[Any]) -> dict[str, Any]:
    costs = [step.cost for step in steps]
    states = {cost.state for cost in costs}
    state = "unknown" if not costs or "unknown" in states else "partial" if "partial" in states else "complete"
    amounts = [Decimal(cost.known_usd) for cost in costs if cost.known_usd is not None]
    return {
        "state": state,
        "known_usd": format(sum(amounts), "f") if amounts else None,
        "priced_attempts": sum(cost.priced_attempts for cost in costs),
        "unpriced_attempts": sum(cost.unpriced_attempts for cost in costs),
        "pending_attempts": sum(cost.pending_attempts for cost in costs),
        "not_dispatched_attempts": sum(cost.not_dispatched_attempts for cost in costs),
    }


def _parse_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        return utc(value)
    return None


def _clipped_interval(
    raw_start: Any,
    raw_end: Any,
    step_start: datetime | None,
    step_end: datetime | None,
) -> tuple[datetime, datetime] | None:
    start = _parse_utc(raw_start)
    end = _parse_utc(raw_end)
    if start is None or end is None or start >= end:
        return None
    if step_start is not None:
        start = max(start, step_start)
    if step_end is not None:
        end = min(end, step_end)
    return (start, end) if start < end else None


def _merged_interval_ms(intervals: list[tuple[datetime, datetime]]) -> float:
    ordered = sorted(intervals)
    total = 0.0
    covered_until: datetime | None = None
    for start, end in ordered:
        uncovered_start = start if covered_until is None else max(start, covered_until)
        if end > uncovered_start:
            total += (end - uncovered_start).total_seconds() * 1000.0
            covered_until = end
    return total


def _performance_step(
    step: Any,
    turn_finished_at: str | None,
    now: str,
    *,
    spans: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
) -> dict[str, Any]:
    started_at = utc(step.started_at)
    recorded_finished_at = getattr(step, "finished_at", None)
    recorded_end = utc(recorded_finished_at)
    if recorded_finished_at is not None:
        duration = _duration_ms(step.started_at, recorded_finished_at)
        step_end = recorded_end if duration is not None else None
    elif getattr(step, "output_digest", None) is not None or turn_finished_at is not None:
        # A committed result without a bound finish receipt, or an ended run,
        # has no reliable end. Never borrow the next visit, the turn end or now.
        duration = None
        step_end = None
    else:
        duration = _duration_ms(step.started_at, now)
        step_end = utc(now) if duration is not None else None
    attempts = []
    model_intervals: list[tuple[datetime, datetime]] = []
    for attempt in step.attempts:
        attempt_duration = _duration_ms(attempt.started_at, attempt.finished_at)
        attempts.append({
            "id": attempt.id, "phase": attempt.phase, "status": attempt.status,
            "model": attempt.model, "response_model": attempt.response_model,
            "effort": attempt.effort, "started_at": attempt.started_at,
            "finished_at": attempt.finished_at, "duration_ms": attempt_duration,
            "input_tokens": attempt.input_tokens, "output_tokens": attempt.output_tokens,
            "cost_usd": attempt.cost_usd, "cost_status": attempt.cost_status,
            "cost_source": attempt.cost_source, "reserved_usd": attempt.reserved_usd,
        })
        if attempt_duration is not None:
            clipped = _clipped_interval(attempt.started_at, attempt.finished_at, started_at, step_end)
            if clipped is not None:
                model_intervals.append(clipped)

    sandbox_intervals: list[tuple[datetime, datetime]] = []
    connector_intervals: list[tuple[datetime, datetime]] = []
    for span in spans:
        if not isinstance(span, dict):
            continue
        clipped = _clipped_interval(span.get("started_at"), span.get("finished_at"), started_at, step_end)
        if clipped is None:
            continue
        category = span.get("category")
        if category == "sandbox":
            sandbox_intervals.append(clipped)
        elif category in ("connector", "mcp"):
            connector_intervals.append(clipped)

    wait_intervals: list[tuple[datetime, datetime]] = []
    wait = getattr(step, "wait", None)
    if wait is not None:
        wait_start = wait.get("started_at") if isinstance(wait, dict) else getattr(wait, "started_at", None)
        wait_ready = wait.get("ready_at") if isinstance(wait, dict) else getattr(wait, "ready_at", None)
        clipped = _clipped_interval(wait_start, wait_ready, started_at, step_end)
        if clipped is not None:
            wait_intervals.append(clipped)

    retry_intervals: list[tuple[datetime, datetime]] = []
    raw_connector_attempts = getattr(step, "connector_attempts", ()) or ()
    ordered_attempts = sorted(
        raw_connector_attempts,
        key=lambda item: (
            item.get("attempt", 0) if isinstance(item, dict) else getattr(item, "attempt", 0),
            _parse_utc(item.get("started_at") if isinstance(item, dict) else getattr(item, "started_at", None))
            or datetime.min.replace(tzinfo=UTC),
        ),
    )
    for index, conn_attempt in enumerate(ordered_attempts):
        c_start = conn_attempt.get("started_at") if isinstance(conn_attempt, dict) else getattr(conn_attempt, "started_at", None)
        c_end = conn_attempt.get("finished_at") if isinstance(conn_attempt, dict) else getattr(conn_attempt, "finished_at", None)
        clipped = _clipped_interval(c_start, c_end, started_at, step_end)
        if clipped is not None:
            connector_intervals.append(clipped)
        outcome = conn_attempt.get("outcome") if isinstance(conn_attempt, dict) else getattr(conn_attempt, "outcome", None)
        if outcome == "retry":
            retry_end = None
            if index + 1 < len(ordered_attempts):
                next_item = ordered_attempts[index + 1]
                retry_end = next_item.get("started_at") if isinstance(next_item, dict) else getattr(next_item, "started_at", None)
            else:
                retry_end = conn_attempt.get("retry_at") if isinstance(conn_attempt, dict) else getattr(conn_attempt, "retry_at", None)
            retry_clipped = _clipped_interval(c_end, retry_end, started_at, step_end)
            if retry_clipped is not None:
                retry_intervals.append(retry_clipped)

    model_ms = _merged_interval_ms(model_intervals)
    if duration is not None:
        model_ms = min(model_ms, duration)
    sandbox_ms = _merged_interval_ms(sandbox_intervals) if sandbox_intervals else None
    wait_ms = _merged_interval_ms(wait_intervals) if wait_intervals else None
    connector_ms = _merged_interval_ms(connector_intervals) if connector_intervals else None
    retry_wait_ms = _merged_interval_ms(retry_intervals) if retry_intervals else None
    if duration is not None:
        if sandbox_ms is not None:
            sandbox_ms = min(sandbox_ms, duration)
        if wait_ms is not None:
            wait_ms = min(wait_ms, duration)
        if connector_ms is not None:
            connector_ms = min(connector_ms, duration)
        if retry_wait_ms is not None:
            retry_wait_ms = min(retry_wait_ms, duration)
        attributed_ms = _merged_interval_ms(
            model_intervals + sandbox_intervals + wait_intervals + connector_intervals + retry_intervals,
        )
        unattributed_ms: float | None = max(0.0, duration - min(attributed_ms, duration))
    else:
        unattributed_ms = None
    return {
        "ordinal": step.ordinal, "node_id": step.node_id, "node_kind": step.node_kind,
        "operation": step.operation,
        "model": step.selection.model if step.selection is not None else None,
        "effort": step.selection.effort if step.selection is not None else None,
        "started_at": step.started_at, "duration_ms": duration,
        "model_ms": model_ms, "other_ms": max(0.0, (duration or 0.0) - model_ms),
        "sandbox_ms": sandbox_ms, "wait_ms": wait_ms,
        "connector_ms": connector_ms, "retry_wait_ms": retry_wait_ms,
        "unattributed_ms": unattributed_ms,
        "inference_requests": step.inference_requests,
        "attempts_limited": step.attempts_limited,
        "input_tokens": step.input_tokens, "output_tokens": step.output_tokens,
        "reasoning_tokens": step.reasoning_tokens,
        "cost": _step_cost_view(step.cost), "attempts": attempts,
    }


async def _process_steps(database: Any, db: Any, turn_id: str) -> list[Any]:
    steps: list[Any] = []
    seen: set[int] = set()
    after = 0
    try:
        while True:
            detail = await database.graphs.steps(
                db, turn_id, after=after, limit=PROCESS_STEPS_PAGE, objects=None, viewer_id=None,
            )
            page = list(detail.steps)
            for step in page:
                if step.ordinal in seen:
                    continue
                seen.add(step.ordinal)
                steps.append(step)
            next_after = detail.next_after
            if next_after is None or next_after <= after or not page:
                break
            after = next_after
    except PermissionError:
        return []
    return steps


async def processes(
    runtime: Any, user: User, start: str | None, end: str | None, model: str | None,
    status: str | None, user_id: str | None, limit: int, offset: int, *, preset: str = "7d",
) -> dict[str, Any]:
    """Process, step and provider-attempt timings for the Performance explorer.

    This is an admin-only read. It deliberately projects timings, tokens and
    prices only; prompts, outputs, plans and context bodies never leave the
    step service.
    """
    if user.role != "admin" or not user.enabled:
        raise HTTPException(403, "Administrator access is required.")
    try:
        period = report_range(preset, start, end)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    lower, upper = period.start.isoformat(), period.end.isoformat()
    identities = await report_identities(runtime)
    actor_ids = identities.actors(user_id)
    async with runtime.database.sessions() as db:
        measured = select(InferenceUsage.graph_run_id).outerjoin(
            Turn, Turn.id == InferenceUsage.graph_run_id,
        ).where(
            InferenceUsage.created_at >= lower, InferenceUsage.created_at < upper,
            InferenceUsage.graph_run_id.is_not(None), InferenceUsage.graph_run_id != "",
        )
        # Prefer root-turn attribution. The ledger is the surviving source
        # for actor/model when a carried run no longer has a root turn.
        if model:
            measured = measured.where(func.coalesce(Turn.model, InferenceUsage.model) == model)
        if actor_ids is not None:
            measured = measured.where(func.coalesce(Turn.actor_id, InferenceUsage.actor_id).in_(actor_ids))
        if status:
            measured = measured.where(Turn.status == status)
        runs = measured.distinct().subquery()
        total = await db.scalar(select(func.count()).select_from(runs)) or 0
        query = select(
            Turn.id, Turn.session_id, Turn.actor_id, Turn.model, Turn.status,
            Turn.created_at, Turn.finished_at,
        ).join(
            AgentGraphAdmission, AgentGraphAdmission.turn_id == Turn.id,
        ).where(Turn.id.in_(select(runs.c.graph_run_id)))
        rows = list((await db.execute(
            query.order_by(Turn.created_at.desc(), Turn.id.desc()).limit(limit).offset(offset),
        )).all()) if total else []
        session_ids = {row.session_id for row in rows}
        titles = dict((await db.execute(
            select(Session.id, Session.title).where(Session.id.in_(session_ids)),
        )).all()) if session_ids else {}
        turn_ids = [row.id for row in rows]
        admissions = {
            row.turn_id: row for row in await db.scalars(select(AgentGraphAdmission).where(
                AgentGraphAdmission.turn_id.in_(turn_ids),
            ))
        }
        spans_by_step: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
        if turn_ids:
            span_rows = await db.execute(
                select(Event.turn_id, Event.content).where(
                    Event.turn_id.in_(turn_ids),
                    Event.kind == SPAN_KIND,
                ),
            )
            for span_turn_id, raw_content in span_rows.all():
                try:
                    payload = json.loads(raw_content)
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, dict) and isinstance(payload.get("visit"), int) and not isinstance(payload.get("visit"), bool):
                    spans_by_step[(span_turn_id, payload["visit"])].append(payload)
        processes: list[dict[str, Any]] = []
        now = datetime.now(UTC).isoformat()
        for row in rows:
            admission = admissions.get(row.id)
            if admission is None:
                continue
            manifest = json.loads(admission.manifest) if admission.manifest else {}
            if not isinstance(manifest, dict):
                manifest = {}
            name = manifest.get("name") if isinstance(manifest.get("name"), str) else admission.graph_id
            step_rows = await _process_steps(runtime.database, db, row.id)
            step_views = [
                _performance_step(
                    step,
                    row.finished_at,
                    now,
                    spans=spans_by_step.get((row.id, step.ordinal), ()),
                )
                for step in step_rows
            ]
            processes.append({
                "turn_id": row.id, "session_id": row.session_id,
                "session_title": titles.get(row.session_id) or None,
                "actor_id": row.actor_id, "status": row.status, "model": row.model,
                "created_at": row.created_at, "finished_at": row.finished_at,
                "duration_ms": _duration_ms(row.created_at, row.finished_at or now),
                "input_tokens": _known_int([step.input_tokens for step in step_rows]),
                "output_tokens": _known_int([step.output_tokens for step in step_rows]),
                "reasoning_tokens": _known_int([step.reasoning_tokens for step in step_rows]),
                "cost": _process_cost_view(step_rows),
                "graph": {"id": admission.graph_id, "name": name, "revision": admission.revision},
                "steps": step_views,
            })
    fresh = await runtime.database.user(user.id)
    if not fresh.enabled or fresh.role != "admin" or fresh.auth_version != user.auth_version:
        raise HTTPException(401, "Your access changed. Sign in again.")
    return {"processes": processes, "total": total, "limit": limit, "offset": offset}
