"""Native deferred requests bound to one durable graph wait visit."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter, DeferredToolRequests, DeferredToolResults
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai_harness.ask_user import (
    DECLINED,
    TIMED_OUT,
    AskUserAnswer,
    AskUserRequest,
    AskUserResponse,
    ask_user_result,
)
from sqlalchemy import select, update

from .agent_graph_contracts import WaitDecision, WaitNode
from .agent_graph_service import GraphBudgetExceeded
from .agent_graph_wait import GraphWaits
from .contracts import PreparedTurn
from .goal_models import Goal
from .models import Event, Turn, User

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class WaitHardDeadline(HTTPException):
    def __init__(self) -> None:
        super().__init__(409, "The graph or goal execution deadline expired while waiting.")


async def require_wait_actor(db: AsyncSession, pins: dict[str, Any], actor_id: str) -> None:
    """Lock the requester and retain the original authentication and role pins."""
    version, role = pins.get("actor_auth_version"), pins.get("actor_role")
    if pins.get("actor_id") != actor_id or type(version) is not int or not isinstance(role, str):
        raise PermissionError("The wait has no valid original requester authority.")
    actor = await db.scalar(update(User).where(
        User.id == actor_id, User.enabled.is_(True), User.auth_version == version, User.role == role,
    ).values(auth_version=User.auth_version).returning(User.id))
    if actor is None:
        raise PermissionError("The wait requester's authentication or role changed.")


class GraphWaitDeferred:
    def __init__(self, database: Database):
        self.database = database

    async def prepare(self, prepared: PreparedTurn, decision: WaitDecision) -> str:
        scope = prepared.scope
        input_id = prepared.guidance_input_id or scope.turn_id
        if scope.graph is None or decision.kind != "defer":
            raise PermissionError("The deferred wait has no admitted graph input.")
        async with self.database.sessions.begin() as db:
            from .workspace_recovery import locked_scope

            await locked_scope(self.database, db, scope, status="running")
            await self.database.graphs.lock_run(db, scope.graph.run_id)
            await self.database.authorize_scope(scope, input_id=input_id, db=db)
            node = await self.database.graphs.authorize(db, scope)
            if not isinstance(node, WaitNode) or node.wait.kind not in {"question", "approval"}:
                raise PermissionError("The graph visit is not a human wait.")
            row = await db.scalar(select(Event).where(Event.identity == GraphWaits.identity(scope.graph)))
            if row is None or row.kind != "graph_wait" or row.session_id != scope.session_id:
                raise PermissionError("The persisted wait is unavailable.")
            state = json.loads(self.database.security.unseal(row.content))
            pins = state["binding"]
            await require_wait_actor(db, pins, scope.actor_id)
            if (pins["input_id"] != input_id or pins["actor_id"] != scope.actor_id
                    or pins["node_id"] != scope.graph.node_id or pins["visit"] != scope.graph.visit
                    or pins["manifest_digest"] != scope.graph.manifest_digest
                    or pins["policy_digest"] != scope.graph.policy_digest
                    or pins["run_id"] != scope.graph.run_id
                    or pins["goal_generation"] != scope.goal_generation
                    or pins["goal_contract"] != (scope.goal_contract.model_dump(mode="json") if scope.goal_contract else None)
                    or pins["swarm_id"] != scope.swarm_id or state.get("resolution")
                    or state["progress"] != decision.progress.model_dump(mode="json")
                    or decision.wait_id != row.identity):
                raise PermissionError("The persisted wait binding changed.")
            if state.get("deferred"):
                deferred = state["deferred"]
                if deferred["turn_id"] != scope.turn_id:
                    raise PermissionError("The deferred request belongs to another turn.")
                return deferred["conversation"]
            call_id = "graph-wait-" + _digest(row.identity)[:32]
            metadata = {"taskonaut_graph_wait": row.identity, "manifest_digest": scope.graph.manifest_digest,
                        "policy_digest": scope.graph.policy_digest, "goal_generation": scope.goal_generation,
                        "authority": "no effect authority"}
            if node.wait.kind == "question":
                # The pinned native protocol requires two options. A graph
                # question authors none; the web form presents only free text.
                call = ToolCallPart("ask_user_question", {"questions": [{
                    "header": "Question", "question": node.wait.question,
                    "options": [{"label": "Yes"}, {"label": "No"}], "multi_select": False,
                }]}, tool_call_id=call_id)
                # Validate against the same native boundary used by the answer route.
                AskUserRequest.from_tool_call(call)
                pending = DeferredToolRequests(calls=[call], metadata={call_id: metadata})
            elif node.wait.kind == "approval":
                call = ToolCallPart(
                    "acknowledge_graph_wait",
                    {"wait_id": row.identity, "message": node.wait.message},
                    tool_call_id=call_id,
                )
                pending = DeferredToolRequests(approvals=[call], metadata={call_id: metadata})
            else:
                raise PermissionError("The graph visit is not a human wait.")
            conversation = (ConversationTypeAdapter.validate_json(prepared.conversation)
                            if prepared.conversation else Conversation(conversation_id=scope.conversation_id))
            if conversation.deferred_tool_requests is not None:
                raise PermissionError("Another deferred request is already pending.")
            conversation.messages.append(ModelResponse(parts=[call]))
            conversation.deferred_tool_requests = pending
            serialized = ConversationTypeAdapter.dump_json(conversation).decode()
            state["deferred"] = {"turn_id": scope.turn_id, "call_id": call_id,
                                 "request_fingerprint": _digest(serialized), "conversation": serialized}
            row.content = self.database.security.seal(state)
            return serialized

    async def validate_resume(
        self, db: AsyncSession, previous: Turn, original: PreparedTurn, results: dict[str, Any], *,
        expiry: bool = False,
    ) -> tuple[Event, dict[str, Any], str, dict[str, Any], str] | None:
        """Validate one pending human response."""
        scope = original.scope
        if scope.graph is None:
            return None
        row = await db.scalar(select(Event).where(Event.identity == GraphWaits.identity(scope.graph)))
        if row is None:
            return None
        await self.database.graphs.lock_run(db, scope.graph.run_id)
        await db.refresh(row)
        state = json.loads(self.database.security.unseal(row.content))
        deferred = state.get("deferred")
        if not deferred or deferred.get("turn_id") != previous.id:
            raise HTTPException(409, "The graph wait has no matching deferred request.")
        pins = state["binding"]
        try:
            await require_wait_actor(db, pins, scope.actor_id)
        except PermissionError as error:
            raise HTTPException(409, str(error)) from error
        if (row.kind != "graph_wait" or row.session_id != previous.session_id or state.get("resolution")
                or pins["actor_id"] != previous.actor_id or pins["run_id"] != scope.graph.run_id
                or pins["node_id"] != scope.graph.node_id or pins["visit"] != scope.graph.visit
                or pins["manifest_digest"] != scope.graph.manifest_digest
                or pins["policy_digest"] != scope.graph.policy_digest
                or pins["goal_generation"] != scope.goal_generation
                or pins["goal_contract"] != (scope.goal_contract.model_dump(mode="json") if scope.goal_contract else None)
                or pins["swarm_id"] != scope.swarm_id
                or state["progress"]["state"] != "deferred"
                or pins["input_id"] != await self.database.goals.acceptance_input_frontier(db, previous.id)):
            raise HTTPException(409, "The pending graph wait authority changed.")
        try:
            if scope.goal_contract is not None and scope.goal_contract.terms.expired(datetime.now(UTC)):
                raise WaitHardDeadline()
            node = await self.database.graphs.authorize(db, scope)
            goal = await self.database.goals.authorize(db, previous)
            await self.database.swarms.authorize(db, previous, scope=scope)
            current_goal = await db.get(Goal, previous.session_id, populate_existing=True)
            if ((goal.generation if goal else None) != scope.goal_generation
                    or (self.database.goals.contract(goal) if goal else None) != scope.goal_contract
                    or (goal is None and current_goal is not None)):
                raise PermissionError("The wait's goal binding changed.")
        except GraphBudgetExceeded as error:
            raise WaitHardDeadline() from error
        except PermissionError as error:
            raise HTTPException(409, str(error)) from error
        if not isinstance(node, WaitNode) or node.wait.kind not in {"question", "approval"}:
            raise HTTPException(409, "The current graph visit is not the pending human wait.")
        serialized = self.database.security.unseal(previous.conversation).decode() if previous.conversation else ""
        if serialized != deferred["conversation"] or _digest(serialized) != deferred["request_fingerprint"]:
            raise HTTPException(409, "The pending native request changed.")
        pending = ConversationTypeAdapter.validate_json(serialized).deferred_tool_requests
        try:
            parsed = TypeAdapter(DeferredToolResults).validate_python(results)
            call_id = deferred["call_id"]
            if pending is None or parsed.metadata or pending.remaining(parsed) is not None:
                raise ValueError("Incomplete deferred result.")
            if node.wait.kind == "question":
                if (set(parsed.calls) != {call_id} or parsed.approvals or len(pending.calls) != 1
                        or pending.calls[0].tool_call_id != call_id or pending.approvals):
                    raise ValueError("Invalid question identity.")
                request = AskUserRequest.from_tool_call(pending.calls[0])
                value = parsed.calls[call_id]
                if expiry and value == TIMED_OUT:
                    outcome, data = "timeout", {}
                elif value == DECLINED:
                    outcome, data = "unavailable", {}
                else:
                    if not isinstance(value, dict) or set(value) != {"Question"} or not isinstance(value["Question"], list) or len(value["Question"]) != 1 or not isinstance(value["Question"][0], str):
                        raise ValueError("Invalid question answer.")
                    answer = value["Question"][0]
                    normalized = ask_user_result(request, AskUserResponse(answers=(AskUserAnswer(header="Question", custom_answer=answer),)))
                    if normalized != value:
                        raise ValueError("Invalid question answer.")
                    outcome, data = "satisfied", {"answer": answer}
            else:
                if (set(parsed.approvals) != {call_id} or parsed.calls or len(pending.approvals) != 1
                        or pending.approvals[0].tool_call_id != call_id or pending.calls):
                    raise ValueError("Invalid approval identity.")
                value = parsed.approvals[call_id]
                if type(value) is not bool:
                    raise ValueError("Invalid acknowledgement.")
                if expiry:
                    outcome, data = "timeout", {}
                elif not value:
                    outcome, data = "unavailable", {}
                else:
                    outcome, data = "satisfied", {}
        except (ValueError, KeyError, TypeError) as error:
            raise HTTPException(422, "The deferred answer is invalid or incomplete.") from error
        due = datetime.fromisoformat(state["progress"]["deadline"])
        current = datetime.now(UTC)
        if expiry and current < due:
            raise HTTPException(409, "The authored wait is not yet due.")
        if not expiry and current >= due:
            raise HTTPException(409, "The authored wait has expired.")
        return row, state, outcome, data, current.isoformat()

    def finish_resume(self, validated: tuple[Event, dict[str, Any], str, dict[str, Any], str] | None, turn: Turn) -> None:
        if validated is None:
            return
        row, state, outcome, data, accepted_at = validated
        state["resolution"] = {"turn_id": turn.id, "outcome": outcome, "data": data,
                               "accepted_at": accepted_at,
                               "call_id": state["deferred"]["call_id"],
                               "request_fingerprint": state["deferred"]["request_fingerprint"]}
        row.content = self.database.security.seal(state)

    async def conversation(self, prepared: PreparedTurn) -> str:
        scope = prepared.scope
        if not prepared.conversation or prepared.deferred_results is None or scope.graph is None:
            raise PermissionError("The resolved wait has no native conversation or result.")
        async with self.database.sessions.begin() as db:
            from .workspace_recovery import locked_scope

            await locked_scope(self.database, db, scope, status="running")
            await self.database.graphs.lock_run(db, scope.graph.run_id)
            await self.database.authorize_scope(scope, db=db)
            await self.database.graphs.authorize(db, scope)
            row = await db.scalar(select(Event).where(Event.identity == GraphWaits.identity(scope.graph)))
            turn = await db.get(Turn, scope.turn_id)
            if row is None or row.kind != "graph_wait" or turn is None or not turn.preparation:
                raise PermissionError("The resolved wait receipt is unavailable.")
            state = json.loads(self.database.security.unseal(row.content))
            deferred, resolution = state.get("deferred", {}), state.get("resolution", {})
            pins = state.get("binding", {})
            await require_wait_actor(db, pins, scope.actor_id)
            if await GraphWaits(self.database).progress(db, scope.graph) is None:
                raise PermissionError("The resolved wait binding is unavailable.")
            if (pins.get("goal_generation") != scope.goal_generation
                    or pins.get("goal_contract") != (scope.goal_contract.model_dump(mode="json") if scope.goal_contract else None)
                    or pins.get("swarm_id") != scope.swarm_id):
                raise PermissionError("The resolved wait authority changed.")
            if (resolution.get("turn_id") != scope.turn_id
                    or resolution.get("call_id") != deferred.get("call_id")
                    or resolution.get("request_fingerprint") != deferred.get("request_fingerprint")
                    or deferred.get("conversation") != prepared.conversation
                    or deferred.get("request_fingerprint") != _digest(prepared.conversation)):
                raise PermissionError("The resolved wait does not match its admitted response.")
            saved = TypeAdapter(PreparedTurn).validate_json(self.database.security.unseal(turn.preparation))
            if (saved.scope.turn_id != scope.turn_id or saved.scope.actor_id != scope.actor_id
                    or saved.scope.graph != scope.graph):
                raise PermissionError("The resolved wait preparation changed.")
            result_fingerprint = _digest(json.dumps(prepared.deferred_results, sort_keys=True, separators=(",", ":")))
            consumed = state.get("consumed")
            if consumed is not None:
                if (not isinstance(consumed, dict) or consumed.get("result_fingerprint") != result_fingerprint
                        or turn.deferred_results is not None or saved.deferred_results is not None
                        or not isinstance(saved.conversation, str) or saved.conversation != consumed.get("conversation")):
                    raise PermissionError("The consumed wait receipt changed.")
                return saved.conversation
            if (not turn.deferred_results
                    or json.loads(self.database.security.unseal(turn.deferred_results)) != prepared.deferred_results
                    or saved.deferred_results != prepared.deferred_results or saved.conversation != prepared.conversation):
                raise PermissionError("The resolved wait results do not match their original preparation.")
            conversation = ConversationTypeAdapter.validate_json(prepared.conversation)
            pending = conversation.deferred_tool_requests
            results = TypeAdapter(DeferredToolResults).validate_python(prepared.deferred_results)
            if pending is None or pending.remaining(results) is not None or len(pending.calls) + len(pending.approvals) != 1:
                raise PermissionError("The resolved native wait is incomplete.")
            call = (pending.calls or pending.approvals)[0]
            response = next((message for message in reversed(conversation.messages)
                             if isinstance(message, ModelResponse) and any(
                                 isinstance(part, ToolCallPart) and part.tool_call_id == call.tool_call_id
                                 for part in message.parts)), None)
            if response is None:
                raise PermissionError("The resolved native request has no original tool call.")
            content = results.calls[call.tool_call_id] if pending.calls else {"acknowledged": results.approvals[call.tool_call_id]}
            conversation.messages.append(ModelRequest(parts=[ToolReturnPart(
                call.tool_name, content, call.tool_call_id, timestamp=response.timestamp,
            )]))
            conversation.deferred_tool_requests = None
            serialized = ConversationTypeAdapter.dump_json(conversation).decode()
            saved.conversation = serialized
            saved.deferred_results = None
            turn.preparation = self.database.security.seal(TypeAdapter(PreparedTurn).dump_json(saved))
            turn.deferred_results = None
            turn.conversation = self.database.security.seal(serialized)
            state["consumed"] = {"result_fingerprint": result_fingerprint, "conversation": serialized}
            row.content = self.database.security.seal(state)
            return serialized
