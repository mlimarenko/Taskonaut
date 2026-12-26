"""Safe write helpers and audit field formatting for personal MCP actions."""

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_ai import ConversationTypeAdapter

from .agent_graph_contracts import GraphReference, LaunchParameters, YouTrackIssueScope
from .browser_login import TOOL_NAME as BROWSER_LOGIN_TOOL
from .contracts import DEFERRED_RESULTS, NewMessage, NewSession
from .model_catalog import ModelSelection
from .models import Turn, User
from .product_requester import answer_actor
from .questions import ordinary_questions, question_answers

if TYPE_CHECKING:
    from .runtime import Runtime

_SAFE_AUDIT_TARGET_KEYS = ("session_id", "run_id", "turn_id", "graph_id", "identity")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_MAX_AUDIT_VALUE_LEN = 200


class AnswerQuestionsInput(BaseModel):
    """Input for answering ordinary clarification questions only."""

    model_config = ConfigDict(extra="forbid")

    turn_id: str = Field(min_length=1, max_length=200)
    request_key: str = Field(min_length=1, max_length=200)
    answers: dict[str, Any] = Field(min_length=1)


class StartSessionRunInput(BaseModel):
    """Single-step input to create a session and submit its initial run."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="New conversation", max_length=300)
    visibility: Literal["private", "shared"] = "shared"
    model: str | None = None
    folder_id: str | None = Field(default=None, min_length=1, max_length=36)
    prompt: str = Field(default="", max_length=500_000)
    request_key: str = Field(min_length=1, max_length=200)
    mode: Literal["asap", "when_idle"] = "when_idle"
    graph: GraphReference | None = None
    selection: ModelSelection | None = None
    parameters: LaunchParameters | None = None
    youtrack_issue: YouTrackIssueScope | None = None
    connections: list[str] = Field(default_factory=list, max_length=30)
    attachments: list[str] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def _validate_combined(self) -> StartSessionRunInput:
        if self.folder_id is not None and "visibility" not in self.model_fields_set:
            raise ValueError("Choose the chat visibility when creating a session in a folder.")
        if not self.prompt.strip() and not self.attachments:
            raise ValueError("Enter a message or attach a file.")
        if len(set(self.attachments)) != len(self.attachments):
            raise ValueError("A file can only be attached once per message.")
        return self


class StartSessionRunReceipt(BaseModel):
    """Minimal receipt returned after creating a session and submitting its first turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    turn_id: str
    status: str


async def answer_session_questions(
    runtime: Runtime,
    user: User,
    session_id: str,
    body: AnswerQuestionsInput,
    *,
    received_at: str | None = None,
) -> Turn:
    """Answer ordinary pending clarification questions without permitting approvals or logins.

    Tool approvals and browser sign-in requests are strictly forbidden on this helper.
    """
    async with runtime.database.sessions() as db:
        await runtime.database.allowed_session(db, session_id, user)
        turn = await db.get(Turn, body.turn_id)
        if not turn or turn.session_id != session_id or not turn.conversation:
            raise HTTPException(409, "This conversation is not waiting for an answer.")
        conversation = ConversationTypeAdapter.validate_json(runtime.security.unseal(turn.conversation))
        pending = conversation.deferred_tool_requests
        if pending is None:
            raise HTTPException(409, "There are no pending requests.")

    # Refuse privileged deferred requests before even evaluating answers.
    if pending.approvals:
        raise HTTPException(403, "Tool approvals cannot be answered through this action.")
    if any(call.tool_name == BROWSER_LOGIN_TOOL for call in pending.calls):
        raise HTTPException(403, "Browser sign-in requests cannot be answered through this action.")
    if not ordinary_questions(pending):
        raise HTTPException(409, "Only ordinary clarification questions can be answered through this action.")

    resumed_actor = await answer_actor(runtime, user, turn)

    questions = {call.tool_call_id: call for call in pending.calls}
    calls = question_answers(questions, body.answers)

    try:
        results = pending.build_results(calls=calls)
        if pending.remaining(results) is not None:
            raise ValueError("Deferred requests are incomplete.")
    except (ValueError, KeyError) as error:
        raise HTTPException(422, "Answer every pending question.") from error

    return await runtime.database.resume(
        resumed_actor,
        session_id,
        turn.id,
        body.request_key,
        DEFERRED_RESULTS.dump_python(results, mode="json"),
        received_at=received_at,
    )


async def start_session_run(
    runtime: Runtime,
    user: User,
    body: StartSessionRunInput,
) -> StartSessionRunReceipt:
    """Create a session and submit its initial task in one canonical helper."""
    session_fields: dict[str, Any] = {
        "title": body.title,
        "model": body.model,
        "folder_id": body.folder_id,
    }
    if body.folder_id is None or "visibility" in body.model_fields_set:
        session_fields["visibility"] = body.visibility
    new_session = NewSession(**session_fields)
    new_message = NewMessage(
        prompt=body.prompt,
        request_key=body.request_key,
        mode=body.mode,
        graph=body.graph,
        selection=body.selection,
        parameters=body.parameters,
        youtrack_issue=body.youtrack_issue,
        connections=body.connections,
        attachments=body.attachments,
    )
    session = await runtime.database.create_session(user, new_session)
    turn = await runtime.database.submit(user, session.id, new_message)
    return StartSessionRunReceipt(session_id=session.id, turn_id=turn.id, status=turn.status)


def _sanitize_audit_value(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)[:_MAX_AUDIT_VALUE_LEN]
    if not isinstance(value, str):
        return None
    cleaned = _CONTROL_CHARS.sub("", value).strip()
    if not cleaned:
        return None
    return cleaned[:_MAX_AUDIT_VALUE_LEN]


def _as_mapping(source: Any) -> Mapping[str, Any] | None:
    if isinstance(source, Mapping):
        return source
    if isinstance(source, BaseModel):
        return source.model_dump()
    return None


def _extract_target_ids(source: Any, fields: dict[str, str]) -> None:
    if source is None:
        return
    mapping = _as_mapping(source)
    if mapping is not None:
        for key in _SAFE_AUDIT_TARGET_KEYS:
            if key in fields:
                continue
            if key in mapping:
                sanitized = _sanitize_audit_value(mapping[key])
                if sanitized is not None:
                    fields[key] = sanitized
        nested = mapping.get("body")
        nested_mapping = _as_mapping(nested)
        if nested_mapping is not None:
            for key in _SAFE_AUDIT_TARGET_KEYS:
                if key in fields:
                    continue
                if key in nested_mapping:
                    sanitized = _sanitize_audit_value(nested_mapping[key])
                    if sanitized is not None:
                        fields[key] = sanitized
        return
    if isinstance(source, BaseException):
        return
    for key in _SAFE_AUDIT_TARGET_KEYS:
        if key in fields:
            continue
        if hasattr(source, key):
            sanitized = _sanitize_audit_value(getattr(source, key))
            if sanitized is not None:
                fields[key] = sanitized


def format_mcp_audit_fields(
    action: str,
    args: Any,
    result_or_err: Any,
) -> dict[str, str]:
    """Extract only safe target identifiers and outcome metadata for audit logs.

    Prompts, answers, tool bodies, credentials, and exception messages are never included.
    """
    fields: dict[str, str] = {
        "action": (_sanitize_audit_value(action) or "unknown")[:100],
    }
    _extract_target_ids(args, fields)
    _extract_target_ids(result_or_err, fields)

    if isinstance(result_or_err, BaseException):
        if isinstance(result_or_err, HTTPException):
            fields["outcome"] = f"error:http_{result_or_err.status_code}"
        else:
            fields["outcome"] = f"error:{type(result_or_err).__name__}"
    else:
        fields["outcome"] = "ok"
    return fields
