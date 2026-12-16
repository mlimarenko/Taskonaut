"""Bounded failure context without provider payloads, credentials, or reasoning."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from sqlalchemy import select
from temporalio.exceptions import ActivityError, ApplicationError

from .agent_graph_contracts import MissingNodeOutputs
from .history_handoff import is_turn_run, latest_turn_snapshot
from .inference_usage import InferenceUsage
from .models import Effect, Event, Turn
from .presentation import private_tool, redact
from .progress import progress_secrets

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database
    from .runtime import Runtime

FAILURE_KIND = "failure_diagnostics"
FAILURE_VERSION = "taskonaut-failure-diagnostics-v1"
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/-]{1,200}")
RESULT_LIMIT = 6_000
FAILURE_LIMIT = 5


def safe_failure_metadata(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Whitelist metadata; exception messages and arbitrary provider details stay out."""
    if not isinstance(value, dict) or not isinstance(value.get("exception_chain"), list):
        return None
    chain = []
    for item in value["exception_chain"][:8]:
        if not isinstance(item, dict):
            continue
        safe = {
            key: item[key] for key in ("type", "application_type", "activity_type", "activity_id")
            if isinstance(item.get(key), str) and IDENTIFIER.fullmatch(item[key])
        }
        if "type" in safe:
            chain.append(safe)
    return {"exception_chain": chain} if chain else None


def _failure_chain(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        yield current
        cause = getattr(current, "cause", None) or current.__cause__
        if cause is None and not current.__suppress_context__:
            cause = current.__context__
        current = cause if isinstance(cause, BaseException) else None


def missing_output_notice(error: BaseException) -> str | None:
    for cause in _failure_chain(error):
        if not isinstance(cause, ApplicationError) or cause.type != MissingNodeOutputs.__name__ or len(cause.details) != 2:
            continue
        return MissingNodeOutputs.notice(*cause.details)
    return None


def capture_failure(error: BaseException) -> dict[str, Any] | None:
    chain = []
    for current in _failure_chain(error):
        item = {"type": type(current).__name__}
        if isinstance(current, ApplicationError) and current.type:
            item["application_type"] = current.type
        if isinstance(current, ActivityError):
            item["activity_type"] = current.activity_type
            item["activity_id"] = current.activity_id
        chain.append(item)
    return safe_failure_metadata({"exception_chain": chain})


async def failure_summary(database: Database, db: AsyncSession, turn: Turn) -> str:
    """Only whitelisted runtime identifiers cross into parent context and cards."""
    recorded = await db.scalar(select(Event).where(
        Event.turn_id == turn.id, Event.kind == FAILURE_KIND,
    ).order_by(Event.id).limit(1))
    metadata = safe_failure_metadata(json.loads(database.security.unseal(recorded.content))) if recorded else None
    if not metadata:
        return "The subagent failed before completing its assignment. Open its conversation for failure details."
    chain = metadata["exception_chain"]
    cause = chain[-1].get("application_type", chain[-1]["type"])
    activity = next((item["activity_type"] for item in chain if item.get("activity_type")), None)
    return f"Subagent failed: {cause}" + (f" during {activity}" if activity else "") + ". Open its conversation for failure details."


async def failure_details(runtime: Runtime, turn: Turn) -> dict[str, Any]:
    secrets = progress_secrets(runtime, turn)
    async with runtime.database.sessions() as db:
        recorded = await db.scalar(select(Event).where(
            Event.turn_id == turn.id, Event.kind == FAILURE_KIND,
        ).order_by(Event.id).limit(1))
        # A graph snapshot can cover just the last node. Usage spans the whole turn.
        attempts = (await db.execute(select(
            InferenceUsage.model, InferenceUsage.response_model, InferenceUsage.response_id,
            InferenceUsage.input_tokens, InferenceUsage.output_tokens, InferenceUsage.total_tokens,
            InferenceUsage.reasoning_tokens, InferenceUsage.status,
        ).where(
            InferenceUsage.session_id == turn.session_id, InferenceUsage.turn_id == turn.id,
            InferenceUsage.actor_id == turn.actor_id, InferenceUsage.operation == "inference",
        ).order_by(InferenceUsage.created_at, InferenceUsage.id))).all()
        actions = (await db.scalars(select(Effect.state).where(
            Effect.session_id == turn.session_id, Effect.turn_id == turn.id, Effect.actor_id == turn.actor_id,
        ))).all()
    metadata = safe_failure_metadata(json.loads(runtime.security.unseal(recorded.content))) if recorded else None
    notes = [] if metadata else ["Runtime exception details were not captured for this turn."]
    calls: dict[tuple[str, str], dict[str, Any]] = {}
    last_action = None
    failures = []
    history_error = False
    try:
        snapshot = await latest_turn_snapshot(runtime, turn.id, include_interrupted=True)
    except Exception:  # noqa: BLE001 - the failure record remains useful during history-store outages.
        snapshot = None
        history_error = True
        notes.append("Tool history is temporarily unavailable.")
    if snapshot is None and not history_error:
        notes.append("No saved tool history is available for this turn.")
    active_run = None
    for message in snapshot.messages if snapshot else []:
        if isinstance(message, ModelResponse):
            active_run = message.run_id if is_turn_run(message.run_id, turn.id) else None
            if active_run:
                for part in message.parts:
                    if isinstance(part, ToolCallPart):
                        last_action = {
                            "id": part.tool_call_id, "tool": part.tool_name,
                            "timestamp": message.timestamp.isoformat() if message.timestamp else None,
                            "status": "interrupted",
                        }
                        calls[(active_run, part.tool_call_id)] = last_action
        elif isinstance(message, ModelRequest) and active_run:
            for part in message.parts:
                if not isinstance(part, (ToolReturnPart, RetryPromptPart)):
                    continue
                call = calls.get((active_run, part.tool_call_id or ""))
                if call is None or call["tool"] != part.tool_name:
                    continue
                failed = isinstance(part, RetryPromptPart) or getattr(part, "outcome", None) == "failed"
                call["status"] = "failed" if failed else "completed"
                if failed:
                    restricted = private_tool(part.tool_name)
                    content = None if restricted else (
                        part.content if isinstance(part.content, str)
                        else json.dumps(part.content, ensure_ascii=False, default=str)
                    )
                    content = str(redact(content, secrets)) if content is not None else None
                    failures.append({
                        **call, "timestamp": message.timestamp.isoformat() if message.timestamp else None,
                        "error": content[:RESULT_LIMIT] if content is not None else None,
                        "restricted": restricted, "truncated": content is not None and len(content) > RESULT_LIMIT,
                    })
    # A gateway rejection can echo the requested model without generating a response.
    responses = [row for row in attempts if row.response_id or any(value is not None for value in (
        row.input_tokens, row.output_tokens, row.total_tokens,
    ))]
    usage_view: dict[str, int | bool] = {}
    models = {}
    if responses:
        configured = {route.model for route in runtime.settings.model_routes}
        for row in responses:
            if row.response_model and (row.response_model in configured or row.response_model == row.model):
                models[row.response_model] = None
        usage_view["requests"] = len(responses)
        for field in ("input_tokens", "output_tokens"):
            values = [value for row in responses if (value := getattr(row, field)) is not None]
            if values:
                usage_view[field] = sum(values)
            if len(values) < len(responses):
                usage_view["partial_tokens"] = True
    last = attempts[-1] if attempts else None
    return redact({
        "session_id": turn.session_id, "turn_id": turn.id, "workflow_id": turn.workflow_id,
        "status": turn.status, "summary": turn.error,
        "models": list(models),
        "confirmed_actions": actions.count("confirmed"),
        "unverified_actions": sum(state not in ("confirmed", "not_dispatched") for state in actions),
        "reasoning_only": bool(last and last.status == "interrupted" and last.output_tokens
                               and last.reasoning_tokens == last.output_tokens),
        "created_at": turn.created_at, "finished_at": turn.finished_at,
        "runtime": metadata, "notes": notes,
        "last_action": last_action,
        "recent_failures": failures[-FAILURE_LIMIT:],
        "failures_limited": len(failures) > FAILURE_LIMIT,
        "usage": usage_view,
    }, secrets)
