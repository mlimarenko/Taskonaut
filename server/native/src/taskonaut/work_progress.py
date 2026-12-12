"""Conversation-scoped work presentation, separate from root answer streaming.

Execution, retries and histories remain owned by the native SDK. This reader
uses its existing lineage, lifecycle events and public response snapshots; it
never republishes a child's text as the parent's answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Literal, TypedDict

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai_harness.step_persistence import RunRecord, StepEvent
from sqlalchemy import select

from .agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphClosure,
    AgentGraphInvocation,
    AgentGraphVisit,
)
from .commentary import public_text_parts
from .delegation_models import DelegatedSession, DelegatedTurn
from .failure_diagnostics import failure_summary
from .history_handoff import failed_attempts, turn_events
from .models import Session, Turn, User
from .presentation import private_tool, redact
from .product_identity import ProductAuthorityBusy
from .progress import progress_secrets, turn_progress
from .workspace import agent_labels, run_lineage

if TYPE_CHECKING:
    from .runtime import Runtime

RUN_LIMIT = 24
TOOL_LIMIT = 80
MESSAGE_LIMIT = 80
TEXT_LIMIT = 32_000
CACHE_LIMIT = 96
ACTION_WINDOW_LIMIT = 100_000
SAVED_ACTIONS_TIMEOUT = 2.0


def action_window(value: str | None, offset: int, limit: int, *, restricted: bool) -> tuple[str | None, dict]:
    if value is None:
        return None, {"state": "restricted" if restricted else "unavailable", "offset": offset,
                      "total_chars": None, "next_offset": None}
    if offset > len(value):
        raise HTTPException(422, "The window starts beyond the retained payload.")
    stop = min(len(value), offset + limit)
    return value[offset:stop], {
        "state": "complete" if offset == 0 and stop == len(value) else "partial",
        "offset": offset, "total_chars": len(value),
        "next_offset": stop if stop < len(value) else None,
    }


class ToolProgress(TypedDict):
    id: str
    name: str
    status: Literal["running", "completed", "failed", "interrupted"]
    created_at: str
    finished_at: str | None
    source_turn_id: str | None
    source_step_ordinal: int | None


class VisitProvenance(TypedDict):
    source_turn_id: str | None
    source_step_ordinal: int | None
    source_node_id: str | None
    source_node_name: str | None


class AgentProgress(VisitProvenance):
    id: str
    session_id: str | None
    parent_id: str | None
    parent_name: str | None
    name: str
    avatar: int
    depth: int
    status: str
    created_at: str
    updated_at: str
    messages: list[dict[str, str]]
    tools: list[ToolProgress]
    messages_limited: bool
    tools_limited: bool


def parse_visit_run_id(run_id: str | None) -> tuple[str, int] | None:
    """Extract (turn_id, visit_ordinal) from a recorded graph-visit run ID.

    Never guesses by timestamp or title; returns None for non-graph or legacy IDs.
    """
    if not run_id or ":visit:" not in run_id:
        return None
    turn_id, _, rest = run_id.partition(":visit:")
    if not turn_id:
        return None
    parts = rest.split(":")
    if len(parts) == 1:
        if parts[0].isascii() and parts[0].isdecimal() and 0 < int(parts[0]) <= 256:
            return turn_id, int(parts[0])
        return None
    if len(parts) == 3 and parts[1] == "segment" and (
        all(part.isascii() and part.isdecimal() and int(part) > 0 for part in (parts[0], parts[2]))
        and int(parts[0]) <= 256
    ):
        return turn_id, int(parts[0])
    return None


def _node_label_from_definition(raw_definition: str | None, node_id: str) -> str | None:
    if not raw_definition:
        return None
    try:
        definition = json.loads(raw_definition)
    except (ValueError, TypeError):
        return None
    for node in definition.get("nodes", ()) if isinstance(definition, dict) else ():
        if isinstance(node, dict) and node.get("id") == node_id:
            label = node.get("label")
            if isinstance(label, str) and label.strip():
                return label.strip()
            return None
    return None


async def resolve_visit_provenance(
    db, references: set[tuple[str, int]],
) -> dict[tuple[str, int], VisitProvenance]:
    """Resolve durable (turn_id, ordinal) references to recorded step provenance."""
    if not references:
        return {}
    turn_ids = {turn_id for turn_id, _ in references}
    admissions = {
        row.turn_id: row
        for row in await db.scalars(select(AgentGraphAdmission).where(AgentGraphAdmission.turn_id.in_(turn_ids)))
    }
    if not admissions:
        return {}
    root_turn_ids = {row.root_turn_id for row in admissions.values()}
    visits = {
        (row.turn_id, row.ordinal): row
        for row in await db.scalars(select(AgentGraphVisit).where(AgentGraphVisit.turn_id.in_(root_turn_ids)))
    }
    invocation_ids: set[str] = set()
    matched: list[tuple[tuple[str, int], AgentGraphAdmission, AgentGraphVisit]] = []
    for ref in references:
        admission = admissions.get(ref[0])
        if admission is None:
            continue
        visit = visits.get((admission.root_turn_id, ref[1]))
        if visit is None:
            continue
        matched.append((ref, admission, visit))
        if visit.invocation_id:
            invocation_ids.add(visit.invocation_id)
    invocations: dict[str, AgentGraphInvocation] = {}
    closures: dict[tuple[str, str, int], str] = {}
    if invocation_ids:
        for inv in await db.scalars(select(AgentGraphInvocation).where(AgentGraphInvocation.id.in_(invocation_ids))):
            invocations[inv.id] = inv
        for inv in invocations.values():
            closure = await db.get(AgentGraphClosure, (inv.root_turn_id, inv.graph_id, inv.revision))
            if closure is not None:
                closures[(inv.root_turn_id, inv.graph_id, inv.revision)] = closure.definition
    resolved: dict[tuple[str, int], VisitProvenance] = {}
    for ref, admission, visit in matched:
        raw_def: str | None = None
        if visit.invocation_id:
            inv = invocations.get(visit.invocation_id)
            if inv is not None:
                raw_def = closures.get((inv.root_turn_id, inv.graph_id, inv.revision))
        else:
            # The admission retains the exact manifest that produced this visit;
            # a later publication of the same graph must not change provenance.
            raw_def = admission.manifest
        resolved[ref] = {
            "source_turn_id": admission.root_turn_id,
            "source_step_ordinal": visit.ordinal,
            "source_node_id": visit.node_id,
            "source_node_name": _node_label_from_definition(raw_def, visit.node_id),
        }
    return resolved


_EMPTY_PROVENANCE: VisitProvenance = {
    "source_turn_id": None,
    "source_step_ordinal": None,
    "source_node_id": None,
    "source_node_name": None,
}


class WorkProgressView(TypedDict):
    messages: list[dict[str, str]]
    tools: list[ToolProgress]
    subagents: list[AgentProgress]
    tools_limited: bool
    subagents_limited: bool


def stamp(value: datetime) -> str:
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC).isoformat()


def tools(events: list[StepEvent], *, terminal: bool, secrets: list[str],
          source_turn_id: str | None = None) -> tuple[list[ToolProgress], bool]:
    from .source_captures import host_run_id

    calls: dict[str, ToolProgress] = {}
    runs: dict[str, set[str]] = {}
    names: dict[str, set[str]] = {}
    for event in events:
        if (
            event.kind not in {"tool_call_started", "tool_call_completed", "tool_call_failed"}
            or not event.tool_call_id or not event.tool_name
        ):
            continue
        item = calls.setdefault(event.tool_call_id, {
            "id": event.tool_call_id, "name": str(redact(event.tool_name, secrets)),
            "status": "running", "created_at": stamp(event.timestamp), "finished_at": None,
            "source_turn_id": None, "source_step_ordinal": None,
        })
        runs.setdefault(event.tool_call_id, set()).add(event.run_id)
        names.setdefault(event.tool_call_id, set()).add(event.tool_name)
        item["status"] = (
            "completed" if event.kind == "tool_call_completed"
            else "failed" if event.kind == "tool_call_failed" else "running"
        )
        item["finished_at"] = None if item["status"] == "running" else stamp(event.timestamp)
    for call_id, item in calls.items():
        run_ids = runs[call_id]
        ref = parse_visit_run_id(next(iter(run_ids))) if len(run_ids) == 1 and len(names[call_id]) == 1 else None
        if ref and ref[0] == source_turn_id and host_run_id(ref[0], call_id) is None:
            item["source_turn_id"], item["source_step_ordinal"] = ref
    if terminal:
        for item in calls.values():
            if item["status"] == "running":
                item["status"] = "interrupted"
    values = list(calls.values())
    return values[-TOOL_LIMIT:], len(values) > TOOL_LIMIT


def retained_returns(snapshot, run_id: str, call_id: str, name: str):
    """Yield (call part, return part) pairs retained for one own-run tool call.

    The call part is yielded alone first so callers can read its input. This is
    the one owner of retained SDK outcome classification for list and detail.
    """
    own = matched = False
    for message in snapshot.messages if snapshot else []:
        if isinstance(message, ModelResponse):
            own, matched = message.run_id == run_id, False
            for part in message.parts if own else ():
                if isinstance(part, ToolCallPart) and part.tool_call_id == call_id and part.tool_name == name:
                    matched = True
                    yield part
        elif isinstance(message, ModelRequest) and own and matched:
            for part in message.parts:
                if isinstance(part, (ToolReturnPart, RetryPromptPart)) and part.tool_call_id == call_id and part.tool_name == name:
                    yield part


def retained_failed(part: object) -> bool:
    return isinstance(part, RetryPromptPart) or getattr(part, "outcome", None) == "failed"


def deterministic_action(capture: dict) -> ToolProgress:
    """Present one retained deterministic host call; the graph emits no tool event."""
    from .source_captures import host_tool_name

    started = capture.get("invocation_started_at") or capture["versions"][0]["created_at"]
    finished = capture.get("invocation_finished_at") or started
    return {
        "id": capture["call_id"],
        "name": host_tool_name(capture["operation"], str(capture["authority"]["grant_id"])),
        "status": "completed",
        "created_at": stamp(datetime.fromisoformat(started)),
        "finished_at": stamp(datetime.fromisoformat(finished)),
        "source_turn_id": None,
        "source_step_ordinal": None,
    }


async def confirm_tool_provenance(database, items: list[ToolProgress]) -> None:
    """Confirm candidate run references in one bounded database query."""
    refs = {(item["source_turn_id"], item["source_step_ordinal"]) for item in items
            if item["source_turn_id"] is not None and item["source_step_ordinal"] is not None}
    if not refs:
        return
    resolved = {}
    if database is not None:
        async with database.sessions() as db:
            rows = await db.execute(
                select(AgentGraphAdmission.turn_id, AgentGraphAdmission.root_turn_id, AgentGraphVisit.ordinal)
                .join(AgentGraphVisit, AgentGraphVisit.turn_id == AgentGraphAdmission.root_turn_id)
                .where(AgentGraphAdmission.turn_id.in_({ref[0] for ref in refs}),
                       AgentGraphVisit.ordinal.in_({ref[1] for ref in refs}))
            )
            resolved = {(turn_id, ordinal): root_id for turn_id, root_id, ordinal in rows}
    for item in items:
        ref = (item["source_turn_id"], item["source_step_ordinal"])
        root_id = resolved.get(ref)
        item["source_turn_id"] = root_id
        if root_id is None:
            item["source_step_ordinal"] = None


@dataclass
class _PublicSnapshot:
    revision: tuple[int, str, int, str]
    expires: float
    messages: list[dict[str, str]]
    limited: bool


class WorkProgress:
    """Small public-text cache; every request still validates current authority."""

    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self._attempts: OrderedDict[str, tuple[tuple, list[StepEvent]]] = OrderedDict()
        self._snapshots: OrderedDict[tuple[str, str], _PublicSnapshot] = OrderedDict()

    def clear(self) -> None:
        self._snapshots.clear()
        self._attempts.clear()

    async def _events(self, turn_id: str) -> list[StepEvent]:
        events = await turn_events(self.runtime, turn_id)
        if not any(event.kind == "model_request_completed" for event in events):
            return events
        last = events[-1]
        revision = (len(events), last.run_id, last.kind, last.step_index, last.timestamp)
        cached = self._attempts.get(turn_id)
        # A model completion can precede snapshot persistence. Keep checking
        # that frontier until a later event establishes its saved contents.
        if cached is None or cached[0] != revision or last.kind == "model_request_completed":
            cached = (revision, await failed_attempts(self.runtime, turn_id, events))
            self._attempts[turn_id] = cached
        self._attempts.move_to_end(turn_id)
        while len(self._attempts) > CACHE_LIMIT:
            self._attempts.popitem(last=False)
        return sorted([*events, *cached[1]], key=lambda event: event.timestamp)

    async def _settle(self, items: list[ToolProgress], events: list[StepEvent]) -> None:
        """Apply detail's retained-failure classification to calls left interrupted.

        Only a retained SDK failure changes the status; a call with no retained
        outcome stays interrupted and no finish time is invented.
        """
        runs = {event.tool_call_id: event.run_id for event in events if event.tool_call_id}
        snapshots: dict[str, object] = {}
        for item in items:
            if item["status"] != "interrupted" or item["id"] not in runs or private_tool(item["name"]):
                continue
            run_id = runs[item["id"]]
            if run_id not in snapshots:
                snapshots[run_id] = await self.runtime.stores.steps.latest_snapshot(
                    run_id=run_id, include_interrupted=True,
                )
            if any(retained_failed(part) for part in retained_returns(
                snapshots[run_id], run_id, item["id"], item["name"],
            ) if not isinstance(part, ToolCallPart)):
                item["status"] = "failed"

    async def _saved_actions(self, turn: Turn, secrets: list[str], reader: User | None) -> list[ToolProgress]:
        """List this turn's saved deterministic host calls by their exact ids.

        The graph records no tool event for them and their payloads stay unread
        until the user opens one through the action endpoint.
        """
        database = getattr(self.runtime, "database", None)
        graphs = getattr(database, "graphs", None)
        captures = getattr(getattr(self.runtime, "product_connections", None), "source_captures", None)
        if database is None or graphs is None or captures is None or reader is None or reader.id != turn.actor_id:
            return []

        async with database.sessions() as db:
            references = await graphs.saved_host_calls(db, turn.id)
        if not references:
            return []
        try:
            allowed = await captures.list_authorized_grants(turn, reader, {ref.grant_id for ref in references})
            candidates = [ref for ref in references if ref.grant_id in allowed]
            if not candidates:
                return []
            saved = await captures.available(turn, [ref.action_id for ref in candidates])
            if not saved:
                return []
            allowed &= await captures.list_authorized_grants(turn, reader, allowed)
        except (HTTPException, PermissionError, ValueError, KeyError, TypeError, InvalidToken):
            return []
        from .source_captures import host_run_id

        return [{
            "id": reference.action_id,
            "name": str(redact(reference.name, secrets)),
            "status": "completed",
            # The index records the first retained observation, not the call's duration.
            "created_at": stamp(datetime.fromisoformat(saved[reference.action_id])),
            "finished_at": None,
            "source_turn_id": ref[0] if (ref := parse_visit_run_id(host_run_id(turn.id, reference.action_id))) else None,
            "source_step_ordinal": ref[1] if ref else None,
        } for reference in candidates if reference.grant_id in allowed and reference.action_id in saved]

    async def action(
        self, turn: Turn, action_id: str, agent_id: str | None,
        input_offset: int = 0, output_offset: int = 0, limit: int = ACTION_WINDOW_LIMIT,
        revision: str | None = None,
        *, reader: User | None = None, capture_id: str | None = None,
    ) -> tuple[dict, str]:
        """Load one action on demand, entering through conversation-scoped progress.

        Never accept an arbitrary run ID or return the rest of a model snapshot.
        Delegated action IDs refer only to turns generated for that assignment.
        """
        if min(input_offset, output_offset) < 0 or not 1 <= limit <= ACTION_WINDOW_LIMIT:
            raise HTTPException(422, "Use non-negative offsets and a bounded window size.")
        if (input_offset or output_offset) and revision is None:
            raise HTTPException(422, "Continuation windows require the returned revision.")
        source, run_id, call_id = turn, turn.id, action_id
        terminal = turn.status in {"completed", "failed", "stopped", "resumed"}
        if agent_id:
            progress = await self.read(turn)
            agent = next((item for item in progress["subagents"] if item["id"] == agent_id), None)
            if agent is None or not any(item["id"] == action_id for item in agent["tools"]):
                raise HTTPException(404, "Action not found.")
            run_id = agent["id"]
            terminal = agent["status"] in {"completed", "failed", "stopped", "interrupted", "resumed"}
            if agent["session_id"]:
                child_id, _, call_id = action_id.partition(":")
                async with self.runtime.database.sessions() as db:
                    source = await db.get(Turn, child_id)
                if source is None or source.session_id != agent["session_id"] or source.actor_id != turn.actor_id:
                    raise HTTPException(404, "Action not found.")
                run_id = source.id
                terminal = source.status in {"completed", "failed", "stopped", "resumed"}
        secrets = progress_secrets(self.runtime, source)
        events = [event for event in await self._events(run_id)
                  if event.tool_call_id == call_id]
        activity, _ = tools(events, terminal=terminal, secrets=secrets, source_turn_id=source.id)
        service = self.runtime.product_connections
        capture = None
        if activity:
            run_id = events[-1].run_id
            item = activity[-1]
        else:
            # Graph host reads emit no native tool event; resolve the exact call.
            if reader is None or service is None or service.source_captures is None:
                raise HTTPException(404, "Action not found.")
            capture = await service.source_captures.read_host_action(source, action_id, reader, capture_id)
            if capture is None:
                raise HTTPException(404, "Action not found.")
            run_id = capture["run_id"]
            item = deterministic_action(capture)
            from .source_captures import host_run_id

            ref = (parse_visit_run_id(capture["run_id"])
                   if capture["run_id"] == host_run_id(source.id, action_id) else None)
            if ref and ref[0] == source.id:
                item["source_turn_id"], item["source_step_ordinal"] = ref
            if private_tool(item["name"]):
                raise HTTPException(404, "Action not found.")
        await confirm_tool_provenance(getattr(self.runtime, "database", None), [item])
        result = {**item, "id": action_id, "input": None, "output": None,
                   "restricted": private_tool(item["name"]), "input_truncated": False, "output_truncated": False}
        fallback = None
        if (reader is not None and not result["restricted"]
                and service is not None and service.source_captures is not None
                and capture is None):
            capture = await service.source_captures.read(source, run_id, call_id, reader, capture_id)
            if capture is None:
                fallback = await service.source_captures.fallback_scope(source, reader, item["name"])
                if fallback:
                    secrets.extend(fallback[1])
        if capture is None and fallback is None:
            from .source_captures import retired_source_tool
            if retired_source_tool(item["name"]):
                # A retired source has no owner left to prove the original
                # requester and live grant; never fall through to its generic
                # retained snapshot.
                raise HTTPException(404, "Action not found.")
        # Do not enumerate list_snapshots: Harness 0.55 loads the entire retained
        # history without a paging bound. Missing latest payloads stay unavailable.
        snapshot = None if result["restricted"] or capture else await self.runtime.stores.steps.latest_snapshot(
            run_id=run_id, include_interrupted=True,
        )
        for part in retained_returns(snapshot, run_id, call_id, item["name"]):
            if isinstance(part, ToolCallPart):
                result["input"] = part.args
            else:
                result["output"] = part.content
                if retained_failed(part):
                    result["status"] = "failed"
        if capture:
            result["input"], result["output"] = capture["input"], capture["output"]
        elif fallback and isinstance(result["output"], dict) and result["status"] == "completed":
            from .source_captures import source_owner
            owner = source_owner(fallback[0])
            # A retired source keeps the payload it already projected at retain
            # time; only a live owner still projects it here.
            if owner is not None:
                result["output"] = owner.source_capture(fallback[0], result["output"])[0]
        if fallback:
            assert service is not None and service.source_captures is not None and reader is not None
            await service.source_captures._preauthorize(source, reader)
        for field in ("input", "output"):
            value = result[field]
            if value is None:
                continue
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2, default=str)
            text = str(redact(text, secrets))
            result[field] = text
        # Pin to the selected action's complete redacted representation, never a
        # raw-secret hash or an unrelated snapshot update. Redact before slicing
        # so a secret crossing a requested window boundary cannot leak fragments.
        identity = [run_id, call_id, result["name"], result["status"], result["restricted"],
                    result["input"], result["output"]]
        if capture:
            # Distinct immutable observations can retain the same clipped prefix.
            # Continuation must still pin the selected observation, not mix versions.
            identity.append(capture["capture_id"])
        result["revision"] = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        if revision is not None and revision != result["revision"]:
            raise HTTPException(409, "The retained action changed. Restart from the first window.")
        result["content_scope"] = "original_source_capture" if capture else "retained_tool_payload"
        result["source_completeness"] = capture["description"]["source_completeness"] if capture else "unknown"
        result["source_capture"] = None
        if capture:
            description = capture["description"]
            result["source_capture"] = {
                "kind": capture["kind"], "operation": capture["operation"],
                "id": capture["capture_id"], "versions": capture["versions"],
                "retention": capture["retention"],
                "read_window": ("search_result" if capture["kind"] == "search" else "unavailable"
                                if description["readability"] in {"processing", "failed", "unavailable"} else "complete"),
                "readability": description["readability"], "source_revision": description["source_revision"],
                "selected_scope": json.dumps(capture["selected_scope"], ensure_ascii=False),
                "observed_scope": json.dumps(description["observed_scope"], ensure_ascii=False),
                "original_coordinates": description["source_coordinates"],
                "observations": capture["observations"], "staleness": capture["staleness"],
                "later_source_revision": capture["later_source_revision"],
                "retained_output_chars": len(capture["output"]),
                "observed_output_chars": capture["original_output_chars"],
            }
        for field, offset in (("input", input_offset), ("output", output_offset)):
            result[field], window = action_window(result[field], offset, limit, restricted=result["restricted"])
            result[f"{field}_window"] = window
            result[f"{field}_truncated"] = window["state"] == "partial"
        return result, source.session_id

    async def _delegated(
        self, turn: Turn, *, limit: int, root_events: list[StepEvent] | None = None,
    ) -> tuple[list[AgentProgress], bool]:
        """Read only the assignment's generated turns, never later private chat."""
        queue: list[tuple[str, str | None, int]] = [(turn.id, None, 0)]
        found: list[AgentProgress] = []
        visit_refs: dict[str, tuple[str, int]] = {}
        events_by_turn: dict[str, list[StepEvent]] = {turn.id: list(root_events or ())}
        visible_sessions: list[str] = []
        seen: set[str] = set()
        limited = False
        while queue and len(found) < limit:
            parent_turn, parent_name, depth = queue.pop(0)
            async with self.runtime.database.sessions() as db:
                links = list(await db.scalars(select(DelegatedSession).join(
                    Session, Session.id == DelegatedSession.session_id,
                ).where(
                    DelegatedSession.parent_turn_id == parent_turn,
                    DelegatedSession.actor_id == turn.actor_id,
                    Session.owner_id == turn.actor_id, Session.deleted.is_(False),
                ).order_by(DelegatedSession.created_at).limit(limit + 1)))
            parent_events = events_by_turn.get(parent_turn, ())
            for link in links:
                if len(found) >= limit:
                    limited = True
                    break
                if link.session_id in seen:
                    continue
                seen.add(link.session_id)
                async with self.runtime.database.sessions() as db:
                    generated = list(await db.scalars(select(Turn).join(
                        DelegatedTurn, DelegatedTurn.turn_id == Turn.id,
                    ).where(
                        DelegatedTurn.session_id == link.session_id,
                        Turn.session_id == link.session_id, Turn.actor_id == turn.actor_id,
                    ).order_by(Turn.created_at.desc()).limit(17)))
                history_limited = len(generated) > 16
                generated = list(reversed(generated[:16]))
                if not generated:
                    continue
                messages, activity = [], []
                tools_limited = False
                updated = link.created_at
                for child in generated:
                    child_messages = await turn_progress(self.runtime, child)
                    messages.extend(child_messages)
                    events = await self._events(child.id)
                    events_by_turn[child.id] = events
                    child_tools, clipped = tools(
                        events, terminal=child.status in {"completed", "failed", "stopped", "resumed"},
                        secrets=progress_secrets(self.runtime, child), source_turn_id=child.id,
                    )
                    await self._settle(child_tools, events)
                    activity.extend({**item, "id": f"{child.id}:{item['id']}"} for item in child_tools)
                    tools_limited = tools_limited or clipped
                    updated = max(updated, child.finished_at or child.created_at,
                                  stamp(events[-1].timestamp) if events else "")
                    if child.result and child.result_accepted and child.status in {"completed", "saving", "resumed"}:
                        messages.append({
                            "id": f"result:{child.id}", "phase": "final_answer", "created_at": updated,
                            "text": str(redact(
                                self.runtime.security.unseal(child.result).decode(),
                                progress_secrets(self.runtime, child),
                            )),
                        })
                    if child.status == "failed":
                        async with self.runtime.database.sessions() as db:
                            summary = await failure_summary(self.runtime.database, db, child)
                        messages.append({
                            "id": f"failure:{child.id}", "phase": "commentary", "created_at": updated,
                            "text": summary,
                        })
                    if depth < 12:
                        queue.append((child.id, link.name, depth + 1))
                messages_limited = history_limited or len(messages) > MESSAGE_LIMIT
                recent, remaining = [], TEXT_LIMIT
                for message in reversed(messages[-MESSAGE_LIMIT:]):
                    if remaining <= 0:
                        messages_limited = True
                        break
                    text = message["text"][:remaining]
                    messages_limited = messages_limited or len(text) < len(message["text"])
                    recent.append({**message, "text": text})
                    remaining -= len(text)
                spawning_event = next(
                    (event for event in parent_events if event.tool_call_id == link.tool_call_id),
                    None,
                )
                visit_ref = parse_visit_run_id(spawning_event.run_id if spawning_event else None)
                if visit_ref is not None:
                    visit_refs[link.initial_turn_id] = visit_ref
                visible_sessions.append(link.session_id)
                found.append({
                    "id": link.initial_turn_id, "session_id": link.session_id,
                    "parent_id": parent_turn, "parent_name": parent_name,
                    **_EMPTY_PROVENANCE,
                    "name": link.name, "avatar": link.avatar, "depth": depth,
                    "status": generated[-1].status, "created_at": link.created_at, "updated_at": updated,
                    "messages": list(reversed(recent)), "tools": activity[-TOOL_LIMIT:],
                    "messages_limited": messages_limited,
                    "tools_limited": tools_limited or len(activity) > TOOL_LIMIT,
                })
        # A child can be deleted while its asynchronous native reads are pending.
        async with self.runtime.database.sessions() as db:
            allowed = set(await db.scalars(select(Session.id).where(
                Session.id.in_(visible_sessions), Session.owner_id == turn.actor_id, Session.deleted.is_(False),
            )))
            resolved = await resolve_visit_provenance(db, set(visit_refs.values())) if visit_refs else {}
        visible: list[AgentProgress] = []
        for item in found:
            if item["session_id"] not in allowed:
                continue
            ref = visit_refs.get(item["id"])
            if ref and ref in resolved:
                visible.append({**item, **resolved[ref]})
            else:
                visible.append(item)
        return visible, limited or bool(queue)

    async def _messages(
        self, turn: Turn, record: RunRecord, events: list[StepEvent], secrets: list[str],
    ) -> tuple[list[dict[str, str]], bool]:
        last = events[-1] if events else None
        revision = (
            len(events), last.kind if last else "", last.step_index if last else -1,
            stamp(last.timestamp) if last else "",
        )
        key = (turn.id, record.run_id)
        cached = self._snapshots.get(key)
        # A model-completed event can precede the saved frontier. Re-read that
        # boundary until a subsequent native event confirms that it has advanced.
        if (
            cached and cached.revision == revision and cached.expires > monotonic()
            and (last is None or last.kind != "model_request_completed")
        ):
            self._snapshots.move_to_end(key)
            return [
                {**message, "text": str(redact(message["text"], secrets))}
                for message in cached.messages
            ], cached.limited
        snapshot = await self.runtime.stores.steps.latest_snapshot(
            run_id=record.run_id, include_interrupted=True,
        )
        messages: list[dict[str, str]] = []
        for message in snapshot.messages if snapshot else []:
            if not isinstance(message, ModelResponse) or message.run_id != record.run_id:
                continue
            for index, content, phase in public_text_parts(message):
                messages.append({
                    "id": f"{record.run_id}:{message.provider_response_id or stamp(message.timestamp)}:{index}",
                    "text": str(redact(content, secrets)), "phase": phase,
                    "created_at": stamp(message.timestamp),
                })
        # Retain recent public updates without caching model history, tool
        # arguments/results, inherited messages, media or private reasoning.
        limited = len(messages) > MESSAGE_LIMIT
        selected: list[dict[str, str]] = []
        remaining = TEXT_LIMIT
        for message in reversed(messages[-MESSAGE_LIMIT:]):
            if remaining <= 0:
                limited = True
                break
            text = message["text"]
            if len(text) > remaining:
                text = text[:remaining]
                limited = True
            selected.append({**message, "text": text})
            remaining -= len(text)
        selected.reverse()
        self._snapshots[key] = _PublicSnapshot(revision, monotonic() + 60, selected, limited)
        self._snapshots.move_to_end(key)
        while len(self._snapshots) > CACHE_LIMIT:
            self._snapshots.popitem(last=False)
        return selected, limited

    async def read(self, turn: Turn, *, reader: User | None = None) -> WorkProgressView:
        secrets = progress_secrets(self.runtime, turn)
        messages = await turn_progress(self.runtime, turn)
        lineage, limited = await run_lineage(self.runtime, [turn], limit=RUN_LIMIT)
        labels = await agent_labels(self.runtime, turn.session_id, [record for record, _, _ in lineage])
        semaphore = asyncio.Semaphore(4)

        lineage_by_id = {record.run_id: record for record, _, _ in lineage}

        def lineage_visit_ref(record: RunRecord) -> tuple[str, int] | None:
            cursor: RunRecord | None = record
            visited: set[str] = set()
            while cursor and cursor.parent_run_id and len(visited) < 32:
                parent_id = cursor.parent_run_id
                if parent_id in visited:
                    break
                visited.add(parent_id)
                parsed = parse_visit_run_id(parent_id)
                if parsed is not None:
                    return parsed
                cursor = lineage_by_id.get(parent_id)
            return None

        child_visit_refs = {
            record.run_id: ref
            for record, _, _ in lineage
            if (ref := lineage_visit_ref(record)) is not None
        }
        resolved_visits: dict[tuple[str, int], VisitProvenance] = {}
        database = getattr(self.runtime, "database", None)
        if child_visit_refs and database is not None:
            async with database.sessions() as db:
                resolved_visits = await resolve_visit_provenance(db, set(child_visit_refs.values()))

        async def child(record: RunRecord, depth: int) -> AgentProgress:
            async with semaphore:
                events = await self.runtime.stores.steps.list_events(run_id=record.run_id)
                terminal = next(
                    (event.kind for event in reversed(events) if event.kind in {"run_completed", "run_failed"}),
                    None,
                )
                status = (
                    "completed" if terminal == "run_completed" else "failed" if terminal
                    else "running" if turn.status in {"starting", "running", "saving"}
                    else "waiting" if turn.status == "waiting"
                    else "stopping" if turn.status == "stopping" else "interrupted"
                )
                public_messages, messages_limited = await self._messages(turn, record, events, secrets)
                activity, tools_limited = tools(
                    events, terminal=status in {"completed", "failed", "interrupted"}, secrets=secrets,
                    source_turn_id=turn.id,
                )
                await self._settle(activity, events)
            label = labels[record.run_id]
            parent = labels.get(record.parent_run_id or "")
            ref = child_visit_refs.get(record.run_id)
            provenance = resolved_visits.get(ref, _EMPTY_PROVENANCE) if ref else _EMPTY_PROVENANCE
            return {
                "id": record.run_id, "session_id": None, "parent_id": record.parent_run_id,
                "parent_name": parent.name if parent else None,
                **provenance,
                "name": label.name, "avatar": label.avatar, "depth": depth, "status": status,
                "created_at": stamp(record.started_at),
                "updated_at": stamp(events[-1].timestamp if events else record.started_at),
                "messages": public_messages, "tools": activity,
                "messages_limited": messages_limited, "tools_limited": tools_limited,
            }

        root_events = await self._events(turn.id)
        activity, tools_limited = tools(
            root_events, terminal=turn.status in {"completed", "failed", "stopped", "resumed"}, secrets=secrets,
            source_turn_id=turn.id,
        )
        await self._settle(activity, root_events)
        children = list(await asyncio.gather(*(child(record, depth) for record, _, depth in lineage)))
        delegated, delegated_limited = await self._delegated(
            turn, limit=max(0, RUN_LIMIT - len(children)), root_events=root_events,
        )
        listed = {item["id"] for item in activity}
        # Discovery is optional on a four-second poll. A busy historical grant
        # must not withhold the conversation's independently authorized activity.
        try:
            async with asyncio.timeout(SAVED_ACTIONS_TIMEOUT):
                additions = await self._saved_actions(turn, secrets, reader)
        except (ProductAuthorityBusy, TimeoutError):
            additions = []
        conflicts = {item["id"] for item in additions} & {
            event.tool_call_id for event in root_events if event.tool_call_id
        }
        for item in activity:
            if item["id"] in conflicts:
                item["source_turn_id"] = item["source_step_ordinal"] = None
        saved = [item for item in additions if item["id"] not in listed]
        for item in saved:
            if item["id"] in conflicts:
                item["source_turn_id"] = item["source_step_ordinal"] = None
        if saved:
            activity = sorted([*activity, *saved], key=lambda item: item["created_at"])
            if len(activity) > TOOL_LIMIT:
                activity, tools_limited = activity[-TOOL_LIMIT:], True
        await confirm_tool_provenance(database, [
            *activity, *(tool for agent in children + delegated for tool in agent["tools"]),
        ])
        return {
            "messages": messages, "tools": activity, "subagents": children + delegated,
            "tools_limited": tools_limited, "subagents_limited": limited or delegated_limited,
        }
