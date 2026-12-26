"""Bounded failure context without provider payloads, credentials, or reasoning."""

import json
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from sqlalchemy import select
from temporalio.exceptions import ActivityError, ApplicationError

from .agent_graph_contracts import (
    HandoffCorrection,
    InvalidHandoff,
    MissingNodeOutputs,
    MissingNodeOutputsValidation,
)
from .agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphClosure,
    AgentGraphInvocation,
    AgentGraphVisit,
)
from .history_handoff import is_turn_run, latest_turn_snapshot, retained_failed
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
PUBLIC_RUNTIME_FAILURE_MESSAGES = {
    "GraphBudgetExceeded": (
        "The process reached an execution or output budget limit. "
        "Inspect the saved activity before continuing."
    ),
    "RefreshAuthorityRefused": (
        "The current task does not authorize refreshing this merge request. "
        "Inspect the saved activity before retrying."
    ),
    "PermissionError": (
        "An operation was refused because the current task does not have the required authorization. "
        "Inspect the saved activity before retrying."
    ),
    "TimeoutError": (
        "The step exceeded its time limit before completing. "
        "Inspect the saved activity before retrying."
    ),
    "ValidationError": (
        "A step returned data that did not match the expected contract. "
        "Inspect the saved activity before retrying."
    ),
    "FileNotFoundError": (
        "A required file or resource could not be found. "
        "Inspect the saved activity before retrying."
    ),
    "ConnectionError": (
        "A required service connection was interrupted. "
        "Inspect the saved activity before retrying."
    ),
}


def public_runtime_failure_message(error: BaseException) -> str | None:
    """Return a safe static message for whitelisted exception types without raw details."""
    for cause in _failure_chain(error):
        names = [type(cause).__name__]
        if isinstance(cause, ApplicationError) and cause.type:
            names.insert(0, cause.type)
        for name in names:
            message = PUBLIC_RUNTIME_FAILURE_MESSAGES.get(name)
            if message is not None:
                return message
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


def output_failure_notice(error: BaseException) -> str | None:
    for cause in _failure_chain(error):
        if isinstance(cause, ApplicationError) and cause.type == InvalidHandoff.__name__ and len(cause.details) == 1:
            try:
                return InvalidHandoff.model_validate(cause.details[0]).notice()
            except ValidationError:
                continue
        if not isinstance(cause, ApplicationError) or cause.type != MissingNodeOutputs.__name__ or len(cause.details) != 2:
            continue
        return MissingNodeOutputs.notice(*cause.details)
    return None


def exhausted_output_error(error: BaseException) -> ApplicationError | None:
    if not isinstance(error, UnexpectedModelBehavior):
        return None
    if isinstance(error.__cause__, HandoffCorrection):
        problem = error.__cause__.problem
        return ApplicationError(problem.notice(), problem.model_dump(), type=InvalidHandoff.__name__, non_retryable=True)
    if not isinstance(error.__cause__, ValidationError):
        return None
    errors = error.__cause__.errors(include_url=False, include_input=False)
    if len(errors) != 1:
        return None
    marker = errors[0].get("ctx", {}).get("error")
    if not isinstance(marker, MissingNodeOutputsValidation):
        return None
    return MissingNodeOutputs(marker.node, marker.fields)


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


async def require_unsent_handoff(database: Database, db: AsyncSession, turn: Turn, visit) -> None:
    """Corroborate an admission refusal with both ledgers and the graph's reservations."""
    from .agent_graph_models import AgentGraphReservation
    from .product_continuation_errors import UNSENT_HANDOFF_TYPES
    from .product_inference import ProductInferenceRequest

    marker = await db.scalar(select(Event).where(
        Event.session_id == turn.session_id, Event.turn_id == turn.id, Event.kind == FAILURE_KIND,
        Event.identity == f"failure-diagnostics:{turn.id}",
    ))
    if (marker is None or turn.status != "failed" or turn.result is not None
            or not turn.finished_at or not turn.created_at <= visit.started_at <= turn.finished_at
            or visit.turn_id != turn.id or marker.created_at < visit.started_at):
        raise PermissionError("The failed handoff lacks a matching failure record.")
    raw = json.loads(database.security.unseal(marker.content))
    metadata = safe_failure_metadata(raw)
    chain = metadata["exception_chain"] if metadata else []
    if (len(chain) < 2 or chain != raw["exception_chain"] or chain[0].get("type") != "ActivityError"
            or chain[0].get("activity_type") != "agent__taskonaut__model_request_stream"
            or chain[1].get("type") != "ApplicationError"
            or chain[1].get("application_type") not in UNSENT_HANDOFF_TYPES):
        raise PermissionError("The failure is not a recorded refusal before model dispatch.")
    if await db.scalar(select(AgentGraphReservation.id).where(
        AgentGraphReservation.turn_id == turn.id, AgentGraphReservation.visit >= visit.ordinal,
    ).limit(1)):
        raise PermissionError("The handoff already reserved work.")
    for model in (ProductInferenceRequest, InferenceUsage):
        conflict = ((model.status != "completed") | (model.finished_at.is_(None))
                    | (model.finished_at >= visit.started_at) | (model.created_at >= visit.started_at))
        if model is InferenceUsage:
            conflict |= (model.graph_visit >= visit.ordinal)
        if await db.scalar(select(model.id).where(
            (model.turn_id == turn.id) | (model.authority_root_id == turn.id),
            conflict,
        ).limit(1)):
            raise PermissionError("The failed handoff has competing inference activity.")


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
        admission = await db.get(AgentGraphAdmission, turn.id)
        completed_visits: list[tuple[str | None, str]] = []
        if admission is not None:
            visits = (await db.scalars(select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == admission.root_turn_id,
                AgentGraphVisit.output_digest.is_not(None),
            ).order_by(AgentGraphVisit.ordinal))).all()
            invocation_ids = {visit.invocation_id for visit in visits if visit.invocation_id}
            definitions: dict[str, str] = {}
            if invocation_ids:
                for invocation in await db.scalars(select(AgentGraphInvocation).where(
                    AgentGraphInvocation.id.in_(invocation_ids),
                )):
                    closure = await db.get(AgentGraphClosure, (
                        invocation.root_turn_id, invocation.graph_id, invocation.revision,
                    ))
                    if closure is not None:
                        definitions[invocation.id] = closure.definition
            completed_visits = [
                (definitions.get(visit.invocation_id) if visit.invocation_id else admission.manifest, visit.node_id)
                for visit in visits
            ]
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
                if not isinstance(part, ToolReturnPart):
                    continue
                call = calls.get((active_run, part.tool_call_id or ""))
                if call is None or call["tool"] != part.tool_name:
                    continue
                failed = retained_failed(part)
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
    completed_tool_calls = sum(1 for call in calls.values() if call["status"] == "completed")
    step_labels = [_node_label_from_definition(raw, node_id) for raw, node_id in completed_visits]
    last_completed_step = step_labels[-1] if step_labels else None
    return redact({
        "session_id": turn.session_id, "turn_id": turn.id, "workflow_id": turn.workflow_id,
        "status": turn.status, "summary": turn.error,
        "models": list(models),
        "confirmed_actions": actions.count("confirmed"),
        "unverified_actions": sum(state not in ("confirmed", "not_dispatched") for state in actions),
        "completed_steps": len(completed_visits),
        "completed_tool_calls": completed_tool_calls,
        "last_completed_step": last_completed_step,
        "reasoning_only": bool(last and last.status == "interrupted" and last.output_tokens
                               and last.reasoning_tokens == last.output_tokens),
        "created_at": turn.created_at, "finished_at": turn.finished_at,
        "runtime": metadata, "notes": notes,
        "last_action": last_action,
        "recent_failures": failures[-FAILURE_LIMIT:],
        "failures_limited": len(failures) > FAILURE_LIMIT,
        "usage": usage_view,
    }, secrets)
