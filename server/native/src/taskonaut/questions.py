"""Clarification answers and optional deadlines around the native deferred protocol."""

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from fastapi import HTTPException
from pydantic import TypeAdapter
from pydantic_ai import ConversationTypeAdapter, DeferredToolRequests
from pydantic_ai.messages import ToolCallPart
from pydantic_ai_harness.ask_user import (
    TIMED_OUT,
    AskUserAnswer,
    AskUserRequest,
    AskUserResponse,
    ask_user_result,
)
from sqlalchemy import select

from .contracts import DEFERRED_RESULTS
from .models import Event, Session, Turn, User, now

if TYPE_CHECKING:
    from .database import Database

OPTIONAL_EVENT = "optional_question"
ASK_USER_RESPONSE = TypeAdapter(AskUserResponse)


def question_answers(
    questions: Mapping[str, ToolCallPart], answers: Mapping[str, Any],
) -> dict[str, Any]:
    """Resolve ordinary questions only; approvals and sign-in stay with their own handlers."""
    calls = {}
    for identity, value in answers.items():
        call = questions.get(identity)
        if call is None or call.tool_name != "ask_user_question":
            raise HTTPException(422, "Unknown question.")
        try:
            calls[identity] = ask_user_result(
                AskUserRequest.from_tool_call(call), ASK_USER_RESPONSE.validate_python(value),
            )
        except ValueError as error:
            raise HTTPException(422, "Provide a valid response to each question.") from error
    return calls


def pending_questions(database: Database, turn: Turn) -> DeferredToolRequests | None:
    if not turn.conversation:
        return None
    return ConversationTypeAdapter.validate_json(database.security.unseal(turn.conversation)).deferred_tool_requests


def ordinary_questions(pending: DeferredToolRequests | None) -> bool:
    return bool(
        pending and pending.calls and not pending.approvals
        and all(call.tool_name == "ask_user_question" for call in pending.calls)
    )


def can_reply_with_text(pending: DeferredToolRequests | None) -> bool:
    return bool(
        ordinary_questions(pending) and pending
        and sum(len(AskUserRequest.from_tool_call(call).questions) for call in pending.calls) == 1
    )


def text_results(pending: DeferredToolRequests, value: str) -> dict[str, Any]:
    if not can_reply_with_text(pending):
        raise HTTPException(409, "Answer the questions or approval requests in their forms.")
    request = AskUserRequest.from_tool_call(pending.calls[0])
    response = AskUserResponse(answers=(AskUserAnswer(header=request.questions[0].header, custom_answer=value),))
    try:
        result = pending.build_results(calls={request.id: ask_user_result(request, response)})
    except ValueError:
        raise HTTPException(422, "Enter a nonempty text answer without control characters.") from None
    return DEFERRED_RESULTS.dump_python(result, mode="json")


def optional_questions(pending: DeferredToolRequests | None) -> bool:
    return bool(
        ordinary_questions(pending) and pending
        and all((pending.metadata.get(call.tool_call_id) or {}).get("taskonaut_question_required") is False
                for call in pending.calls)
    )


def record_optional_deadline(database: Database, db: Any, turn: Turn) -> None:
    if not optional_questions(pending_questions(database, turn)):
        return
    deadline = (datetime.fromisoformat(now()) + timedelta(
        seconds=database.settings.optional_question_timeout_seconds,
    )).isoformat()
    db.add(Event(
        session_id=turn.session_id, turn_id=turn.id, kind=OPTIONAL_EVENT,
        identity=f"optional-question:{turn.id}", content=database.security.seal({"deadline": deadline}),
    ))


async def expire_deferred_requests(database: Database, *, after: int = 0) -> int:
    """A persisted deadline survives restarts; ordinary resume performs all live fences."""
    async with database.sessions() as db:
        pairs = (await db.execute(select(Event, Turn).join(Turn, Turn.id == Event.turn_id).join(
            Session, Session.active_turn == Turn.id,
        ).where(
            Event.kind.in_([OPTIONAL_EVENT, "graph_wait"]), Event.id > after,
            Turn.status == "waiting", Session.status == "waiting",
            Session.deleted.is_(False),
        ).order_by(Event.id).limit(100))).all()
    for event, turn in pairs:
        value = json.loads(database.security.unseal(event.content))
        graph_wait = event.kind == "graph_wait"
        if graph_wait and (value.get("progress", {}).get("mode") not in {"question", "approval"}
                           or value.get("deferred", {}).get("turn_id") != turn.id
                           or value.get("resolution")):
            continue
        deadline = value["progress"]["deadline"] if graph_wait else value["deadline"]
        if datetime.fromisoformat(deadline) > datetime.fromisoformat(now()):
            continue
        pending = pending_questions(database, turn)
        if pending is None or (not graph_wait and not optional_questions(pending)):
            continue
        try:
            async with database.sessions() as db:
                actor = await db.get(User, turn.actor_id)
                if actor is None or not actor.enabled:
                    continue
                grant = await database._saved_product_grant(db, turn)
                if grant is not None:
                    cast(Any, actor).product_grant = grant
            result = pending.build_results(
                calls={call.tool_call_id: TIMED_OUT for call in pending.calls},
                approvals={call.tool_call_id: False for call in pending.approvals} if graph_wait else None,
            )
            await database.resume(
                actor, turn.session_id, turn.id, f"question-timeout:{turn.id}",
                DEFERRED_RESULTS.dump_python(result, mode="json"),
                _trusted_wait_expiry=graph_wait,
            )
        except PermissionError:
            continue
        except HTTPException as error:
            from .graph_wait_deferred import WaitHardDeadline
            if isinstance(error, WaitHardDeadline):
                await database.answers.fail(turn.id, error.detail, only_waiting=True)
                continue
            if error.status_code not in {401, 403, 404, 409}:
                raise
            # A reply, Stop, changed permission or paused swarm wins over timeout.
            continue
    # Old paused or revoked requests must not starve newer eligible deadlines.
    return pairs[-1][0].id if len(pairs) == 100 else 0
