"""Read-only personal MCP tools over the product's authorized owners."""

import asyncio
import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from mcp import types as mcp_types
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select

from .agent_graph_contracts import GraphId, GraphPublication, GraphReference
from .agent_graph_models import AgentGraphRun, AgentGraphVisit
from .analytics import report_range
from .analytics_service import report as analytics_report
from .message_sources import MessageSources
from .models import Artifact, Message, Turn
from .product_history import MAX_OFFSET, MAX_PAGE
from .product_inference import ProductInferenceRequest, read_standing_budget
from .product_routes import HistoryMessagePage, ProductReadService, Reader
from .usage_attribution import amount

if TYPE_CHECKING:
    from .runtime import Runtime

ANALYTICS_TOOL = "get_analytics_summary"
OPERATIONAL_STATUS_TOOL = "get_operational_status"
RUN_OVERVIEW_TOOL = "get_run_overview"
WAIT_FOR_RUN_TOOL = "wait_for_run"
TERMINAL_TURN_STATUSES = frozenset({"completed", "failed", "stopped", "resumed", "included"})
SESSION_FIELDS = (
    "id", "source", "key", "url", "title", "visibility", "surface", "model", "status",
    "created_at", "updated_at", "archived", "deleted", "pinned", "folder", "unread",
    "parent_session_id", "created_by_me", "participated", "can_manage", "capabilities",
)


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _ProcessArguments(_Arguments):
    graph_id: GraphId
    revision: int = Field(strict=True, ge=1, le=2_147_483_647)


class _SessionListArguments(_Arguments):
    query: str = Field(default="", max_length=200)
    source: Literal["all", "native", "legacy"] = "all"
    scope: Literal["all", "mine"] = "all"
    limit: int = Field(default=20, strict=True, ge=1, le=50)
    cursor: str | None = Field(default=None, max_length=512)


class _SessionSummaryArguments(_Arguments):
    session_id: str = Field(min_length=1, max_length=200)
    source: Literal["native", "legacy"] = "native"


class _HistoryArguments(_SessionSummaryArguments):
    offset: int = Field(default=0, strict=True, ge=0, le=MAX_OFFSET)
    limit: int = Field(default=50, strict=True, ge=1, le=MAX_PAGE)


class _SkillFileArguments(_Arguments):
    skill_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    path: str = Field(min_length=1)
    revision: int = Field(strict=True, ge=1, le=2_147_483_647)


class _AnalyticsArguments(_Arguments):
    preset: Literal["24h", "7d", "30d", "custom"] = "7d"
    start: str | None = Field(default=None, max_length=64)
    end: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=200)
    status: str | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def bounded_period(self):
        report_range(self.preset, self.start, self.end)
        return self


class _RunOverviewArguments(_Arguments):
    session_id: str = Field(min_length=1, max_length=200)
    run_id: str = Field(min_length=1, max_length=200)
    include_messages: bool = Field(default=True, strict=True)
    message_limit: int = Field(default=5, strict=True, ge=1, le=20)


class _WaitForRunArguments(_RunOverviewArguments):
    timeout_seconds: int = Field(default=25, strict=True, ge=1, le=55)
    poll_interval_ms: int = Field(default=1000, strict=True, ge=250, le=5000)


class _OperationalStatusArguments(_Arguments):
    window_hours: int = Field(default=24, strict=True, ge=1, le=168)


def _tool(name: str, description: str, model: type[BaseModel]) -> mcp_types.Tool:
    return mcp_types.Tool(
        name=name, description=description, input_schema=model.model_json_schema(),
        annotations=mcp_types.ToolAnnotations(read_only_hint=True),
    )


def _admin(reader: Reader) -> bool:
    return reader.user.enabled and reader.user.role == "admin"


def available_tools(reader: Reader, *, portal: bool = False) -> list[mcp_types.Tool]:
    tools = [
        _tool(
            "list_processes",
            "List published Taskonaut processes this account can select.",
            _Arguments,
        ),
        _tool(
            "get_process",
            "Read a selectable process revision and its full definition." if portal else
            "Read one visible process revision: entry, node count and digest. No instructions or graph body.",
            _ProcessArguments,
        ),
        _tool(
            "list_sessions",
            "List or search conversations visible to the current account. "
            "Returns session metadata, never message bodies.",
            _SessionListArguments,
        ),
        _tool(
            "get_session_summary",
            "Read one visible conversation's metadata summary. Returns no messages.",
            _SessionSummaryArguments,
        ),
    ]
    if portal:
        if reader.principal is not None:
            tools.append(_tool(
                "get_skill_file", "Read a supporting text file by path and current revision from get_skill.",
                _SkillFileArguments,
            ))
        tools.append(_tool(
            "get_chat_history", "Page through a visible chat using its session_id and source from list_sessions.",
            _HistoryArguments,
        ))
        tools.append(_tool(
            RUN_OVERVIEW_TOOL,
            "Return a compact run overview in one call: status, timing, error, usage, graph visits, "
            "inference summary, artifacts, and recent messages.",
            _RunOverviewArguments,
        ))
        tools.append(_tool(
            WAIT_FOR_RUN_TOOL,
            "Wait up to timeout_seconds for a run to reach a terminal state and return its compact overview.",
            _WaitForRunArguments,
        ))
    if _admin(reader):
        tools.append(_tool(
            ANALYTICS_TOOL,
            "Return the aggregate analytics summary for the selected period. "
            "Requires current administrator access.",
            _AnalyticsArguments,
        ))
        tools.append(_tool(
            OPERATIONAL_STATUS_TOOL,
            "Return active run count, standing inference budget, and per-model health for the recent window. "
            "Requires current administrator access.",
            _OperationalStatusArguments,
        ))
    return tools


def _json_value(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _session_view(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: _json_value(row[key]) for key in SESSION_FIELDS if key in row}


def _process_view(value: GraphPublication) -> dict[str, Any]:
    return {
        "graph": {"id": value.graph.id, "revision": value.graph.revision},
        "name": value.definition.name,
        "digest": value.digest,
        "created_at": value.created_at,
        "node_count": len(value.definition.nodes),
    }


async def _list_processes(runtime: Runtime, reader: Reader) -> dict[str, Any]:
    async with runtime.database.sessions() as db:
        publications = await runtime.database.graphs.available_publications(db, reader.user)
    return {"processes": [_process_view(value) for value in publications]}


async def _get_process(runtime: Runtime, reader: Reader, args: _ProcessArguments, *, portal: bool) -> dict[str, Any]:
    reference = GraphReference(id=args.graph_id, revision=args.revision)
    async with runtime.database.sessions() as db:
        publications = await runtime.database.graphs.available_publications(db, reader.user)
        visible = next((value for value in publications if value.graph == reference), None)
        if visible is None:
            raise HTTPException(404, "Process revision not found.")
        row = await runtime.database.graphs.retained(db, reference)
        pinned = runtime.database.graphs.pinned_revision(row)
    return {"process": {
        **_process_view(visible),
        **({"definition": visible.definition.model_dump(mode="json")} if portal else {}),
        "entry": pinned.entry.model_dump(mode="json"),
        "allow_entry_override": pinned.allow_entry_override,
        "require_youtrack_issue": visible.definition.require_youtrack_issue,
    }}


async def _list_sessions(runtime: Runtime, reader: Reader, args: _SessionListArguments) -> dict[str, Any]:
    page = await ProductReadService(runtime).listing(
        reader, source=args.source, query=args.query, limit=args.limit,
        cursor=args.cursor, scope=args.scope,
    )
    return {
        "sessions": [_session_view(row) for row in page["sessions"]],
        "ancestors": [_session_view(row) for row in page["ancestors"]],
        "has_more": page["has_more"],
        "next_cursor": page["next_cursor"],
        "sources": page["sources"],
        "partial": page["partial"],
        "notice": page["notice"],
        "search_limits": page["search_limits"],
    }


async def _get_session_summary(
    runtime: Runtime, reader: Reader, args: _SessionSummaryArguments,
) -> dict[str, Any]:
    result = await ProductReadService(runtime).detail(reader, args.session_id, args.source)
    return {"session": _session_view(result["session"])}


async def _analytics_summary(runtime: Runtime, reader: Reader, args: _AnalyticsArguments) -> dict[str, Any]:
    report = await analytics_report(
        runtime, reader.user, args.start, args.end, args.model, args.status,
        None, 0, 0, "json", preset=args.preset,
    )
    return {
        "summary": report["summary"],
        "period": {
            "start": report["start"], "end": report["end"], "preset": report["preset"],
            "timezone": report["timezone"], "currency": report["currency"],
        },
    }


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _elapsed_ms(start: str | None, end: str | None) -> int | None:
    s, e = _parse_iso(start), _parse_iso(end)
    if s is None or e is None:
        return None
    return max(0, round((e - s).total_seconds() * 1000))


async def _get_run_overview(
    runtime: Runtime, reader: Reader, args: _RunOverviewArguments,
) -> dict[str, Any]:
    service = ProductReadService(runtime)
    await service.detail(reader, args.session_id, "native")
    async with runtime.database.sessions() as db:
        turn = (await db.execute(select(
            Turn.id, Turn.session_id, Turn.status, Turn.model, Turn.created_at,
            Turn.finished_at, Turn.error, Turn.usage,
        ).where(Turn.id == args.run_id, Turn.session_id == args.session_id))).one_or_none()
        if turn is None:
            raise HTTPException(404, "Run not found.")
        graph_run = await db.get(AgentGraphRun, turn.id)
        visits_rows = (await db.execute(select(
            AgentGraphVisit.ordinal, AgentGraphVisit.node_id, AgentGraphVisit.started_at, AgentGraphVisit.next_visit,
        ).where(AgentGraphVisit.turn_id == turn.id).order_by(AgentGraphVisit.ordinal))).all() if graph_run else []
        inf_rows = (await db.execute(select(
            ProductInferenceRequest.model, ProductInferenceRequest.status, ProductInferenceRequest.cost_usd,
        ).where(ProductInferenceRequest.turn_id == turn.id).order_by(ProductInferenceRequest.created_at))).all()
        art_rows = (await db.execute(select(
            Artifact.id, Artifact.name, Artifact.media_type, Artifact.size,
        ).where(Artifact.turn_id == turn.id).order_by(Artifact.created_at).limit(25))).all()
        recent_messages: list[dict[str, Any]] = []
        if args.include_messages:
            msg_rows = list(await db.scalars(
                select(Message).where(
                    Message.session_id == args.session_id, Message.role.in_(("user", "assistant")),
                ).order_by(Message.id.desc()).limit(args.message_limit)
            ))
            msg_rows.reverse()
            sources = await MessageSources.load(db, msg_rows)
            for row in msg_rows:
                try:
                    decoded, _origin = sources.project(runtime.database, row)
                    content = decoded[:4000]
                    truncated = len(decoded) > 4000
                except ValueError:
                    content = ""
                    truncated = True
                recent_messages.append({
                    "id": row.id,
                    "turn_id": row.turn_id,
                    "role": row.role,
                    "created_at": row.created_at,
                    "content": content,
                    "content_truncated": truncated,
                })

    visits: list[dict[str, Any]] = []
    for idx, visit in enumerate(visits_rows):
        next_start = visits_rows[idx + 1].started_at if idx + 1 < len(visits_rows) else turn.finished_at
        visits.append({
            "ordinal": visit.ordinal,
            "node_id": visit.node_id,
            "started_at": visit.started_at,
            "duration_ms": _elapsed_ms(visit.started_at, next_start),
            "next_visit": visit.next_visit,
        })

    models_seen: dict[str, None] = {}
    counts = {"completed": 0, "failed": 0, "not_dispatched": 0}
    total_cost = Decimal(0)
    has_cost = False
    for row in inf_rows:
        if row.model:
            models_seen[row.model] = None
        if row.status in counts:
            counts[row.status] += 1
        if (cost := amount(row.cost_usd)) is not None:
            total_cost += cost
            has_cost = True

    try:
        usage = json.loads(turn.usage) if turn.usage else {}
    except ValueError:
        usage = {}

    return {
        "session_id": turn.session_id,
        "run_id": turn.id,
        "status": turn.status,
        "model": turn.model,
        "created_at": turn.created_at,
        "finished_at": turn.finished_at,
        "elapsed_ms": _elapsed_ms(turn.created_at, turn.finished_at),
        "error": turn.error,
        "usage": usage,
        "graph": {
            "state": graph_run.state,
            "node_id": graph_run.node_id,
            "visit": graph_run.visit,
            "transitions": graph_run.transitions,
            "visits": visits,
        } if graph_run is not None else None,
        "inference": {
            "requests": len(inf_rows),
            **counts,
            "models": list(models_seen),
            "total_cost_usd": str(total_cost) if has_cost else None,
        },
        "artifacts": [
            {"id": a.id, "name": a.name, "media_type": a.media_type, "size": a.size}
            for a in art_rows
        ],
        "recent_messages": recent_messages,
    }


async def _wait_for_run(
    runtime: Runtime, reader: Reader, args: _WaitForRunArguments,
) -> dict[str, Any]:
    service = ProductReadService(runtime)
    await service.detail(reader, args.session_id, "native")
    started = time.monotonic()
    deadline = started + args.timeout_seconds
    reached_terminal = False
    while True:
        async with runtime.database.sessions() as db:
            status = await db.scalar(select(Turn.status).where(
                Turn.id == args.run_id, Turn.session_id == args.session_id,
            ))
            if status is None:
                raise HTTPException(404, "Run not found.")
        if status in TERMINAL_TURN_STATUSES:
            reached_terminal = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(args.poll_interval_ms / 1000.0, remaining))
    overview = await _get_run_overview(
        runtime, reader,
        _RunOverviewArguments(
            session_id=args.session_id, run_id=args.run_id,
            include_messages=args.include_messages, message_limit=args.message_limit,
        ),
    )
    return {
        "reached_terminal": reached_terminal,
        "waited_ms": max(0, round((time.monotonic() - started) * 1000)),
        "overview": overview,
    }


async def _operational_status(
    runtime: Runtime, args: _OperationalStatusArguments,
) -> dict[str, Any]:
    cutoff = datetime.now(UTC) - timedelta(hours=args.window_hours)
    async with runtime.database.sessions() as db:
        active_runs = await db.scalar(
            select(func.count()).select_from(Turn).where(Turn.status.not_in(TERMINAL_TURN_STATUSES))
        )
        budget_view = None
        budget_cfg = getattr(getattr(runtime.database, "settings", None), "inference_budget", None)
        if budget_cfg is not None:
            standing = await read_standing_budget(db, budget_cfg)
            budget_view = {
                "ceiling_usd": str(standing.ceiling_usd) if standing.ceiling_usd is not None else None,
                "settled_usd": str(standing.settled_usd),
                "open_reservations_usd": str(standing.open_reservations_usd),
                "remaining_usd": str(standing.remaining_usd) if standing.remaining_usd is not None else None,
                "coverage": standing.coverage,
                "unknown_dispatched_count": standing.unknown_dispatched_count,
                "exhausted": standing.exhausted,
                "admission_blocked": standing.admission_blocked,
                "block_reason": standing.block_reason,
            }
        recent_rows = (await db.execute(
            select(
                ProductInferenceRequest.model, ProductInferenceRequest.status,
                ProductInferenceRequest.created_at, ProductInferenceRequest.finished_at,
                ProductInferenceRequest.cost_usd,
            ).where(
                ProductInferenceRequest.created_at >= cutoff.isoformat()
            )
        )).all()
    by_model: dict[str, dict[str, Any]] = {}
    for row in recent_rows:
        parsed_created = _parse_iso(row.created_at)
        if parsed_created is not None and parsed_created < cutoff:
            continue
        bucket = by_model.setdefault(row.model, {
            "model": row.model, "total": 0, "completed": 0, "failed": 0, "not_dispatched": 0,
            "_lat_sum": 0, "_lat_cnt": 0, "_cost": Decimal(0), "_has_cost": False,
        })
        bucket["total"] += 1
        if row.status == "completed":
            bucket["completed"] += 1
        elif row.status == "failed":
            bucket["failed"] += 1
        elif row.status == "not_dispatched":
            bucket["not_dispatched"] += 1
        lat = _elapsed_ms(row.created_at, row.finished_at)
        if lat is not None:
            bucket["_lat_sum"] += lat
            bucket["_lat_cnt"] += 1
        if (cost := amount(row.cost_usd)) is not None:
            bucket["_cost"] += cost
            bucket["_has_cost"] = True
    model_health = [
        {
            "model": b["model"],
            "total": b["total"],
            "completed": b["completed"],
            "failed": b["failed"],
            "not_dispatched": b["not_dispatched"],
            "avg_latency_ms": round(b["_lat_sum"] / b["_lat_cnt"]) if b["_lat_cnt"] else None,
            "cost_usd": str(b["_cost"]) if b["_has_cost"] else None,
        }
        for b in sorted(by_model.values(), key=lambda x: (-x["total"], x["model"]))
    ]
    return {
        "window_hours": args.window_hours,
        "active_runs": active_runs,
        "budget": budget_view,
        "model_health": model_health,
    }


async def call_tool(
    runtime: Runtime, reader: Reader, name: str, arguments: dict, *, portal: bool = False,
) -> dict[str, Any]:
    """Dispatch one advertised tool; every path is a bounded read."""
    if name not in {tool.name for tool in available_tools(reader, portal=portal)}:
        if name in {ANALYTICS_TOOL, OPERATIONAL_STATUS_TOOL}:
            raise HTTPException(403, "Administrator access is required.")
        raise HTTPException(404, "Unknown tool.")
    if name == "list_processes":
        _Arguments.model_validate(arguments)
        return await _list_processes(runtime, reader)
    if name == "get_process":
        return await _get_process(runtime, reader, _ProcessArguments.model_validate(arguments), portal=portal)
    if name == "get_skill_file":
        args = _SkillFileArguments.model_validate(arguments)
        if reader.principal is None or runtime.product_skill_catalog is None:
            raise HTTPException(404)
        return {"result": await runtime.product_skill_catalog.file(
            reader.principal.grant, args.skill_id, args.path, revision=args.revision,
        )}
    if name == "get_chat_history":
        args = _HistoryArguments.model_validate(arguments)
        service = ProductReadService(runtime)
        await service.current(reader)
        page = await service.messages(reader, args.session_id, args.source, limit=args.limit, offset=args.offset)
        return {"result": HistoryMessagePage.model_validate(page).model_dump(mode="json")}
    if name == RUN_OVERVIEW_TOOL:
        return await _get_run_overview(runtime, reader, _RunOverviewArguments.model_validate(arguments))
    if name == WAIT_FOR_RUN_TOOL:
        return await _wait_for_run(runtime, reader, _WaitForRunArguments.model_validate(arguments))
    if name == "list_sessions":
        return await _list_sessions(runtime, reader, _SessionListArguments.model_validate(arguments))
    if name == "get_session_summary":
        return await _get_session_summary(
            runtime, reader, _SessionSummaryArguments.model_validate(arguments),
        )
    if name == ANALYTICS_TOOL:
        return await _analytics_summary(runtime, reader, _AnalyticsArguments.model_validate(arguments))
    if name == OPERATIONAL_STATUS_TOOL:
        return await _operational_status(runtime, _OperationalStatusArguments.model_validate(arguments))
    raise HTTPException(404, "Unknown tool.")
