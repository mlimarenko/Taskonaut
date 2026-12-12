"""Read-only personal MCP tools over the product's authorized owners."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from mcp import types as mcp_types
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .agent_graph_contracts import GraphId, GraphPublication, GraphReference
from .analytics import report_range
from .analytics_service import report as analytics_report
from .product_routes import ProductReadService, Reader

if TYPE_CHECKING:
    from .runtime import Runtime

ANALYTICS_TOOL = "get_analytics_summary"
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


def _tool(name: str, description: str, model: type[BaseModel]) -> mcp_types.Tool:
    return mcp_types.Tool(
        name=name, description=description, input_schema=model.model_json_schema(),
        annotations=mcp_types.ToolAnnotations(read_only_hint=True),
    )


def _admin(reader: Reader) -> bool:
    return reader.user.enabled and reader.user.role == "admin"


def available_tools(reader: Reader) -> list[mcp_types.Tool]:
    tools = [
        _tool(
            "list_processes",
            "List published Taskonaut processes this account can select.",
            _Arguments,
        ),
        _tool(
            "get_process",
            "Read one visible process revision: entry, node count and digest. "
            "Instructions, tools and the graph body are never returned.",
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
    if _admin(reader):
        tools.append(_tool(
            ANALYTICS_TOOL,
            "Return the aggregate analytics summary for the selected period. "
            "Requires current administrator access.",
            _AnalyticsArguments,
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


async def _get_process(runtime: Runtime, reader: Reader, args: _ProcessArguments) -> dict[str, Any]:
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


async def call_tool(runtime: Runtime, reader: Reader, name: str, arguments: dict) -> dict[str, Any]:
    """Dispatch one advertised tool; every path is a bounded read."""
    if name not in {tool.name for tool in available_tools(reader)}:
        if name == ANALYTICS_TOOL:
            raise HTTPException(403, "Administrator access is required.")
        raise HTTPException(404, "Unknown tool.")
    if name == "list_processes":
        _Arguments.model_validate(arguments)
        return await _list_processes(runtime, reader)
    if name == "get_process":
        return await _get_process(runtime, reader, _ProcessArguments.model_validate(arguments))
    if name == "list_sessions":
        return await _list_sessions(runtime, reader, _SessionListArguments.model_validate(arguments))
    if name == "get_session_summary":
        return await _get_session_summary(
            runtime, reader, _SessionSummaryArguments.model_validate(arguments),
        )
    if name == ANALYTICS_TOOL:
        return await _analytics_summary(runtime, reader, _AnalyticsArguments.model_validate(arguments))
    raise HTTPException(404, "Unknown tool.")
