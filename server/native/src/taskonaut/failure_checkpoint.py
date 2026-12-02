"""Preserve settled conversation context without capturing or replacing storage.

This is not an execution retry. A new user turn must still pass ordinary
admission, current authority, and unresolved-effect checks before continuation.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter
from pydantic_ai_harness.step_persistence import is_provider_valid

from .contracts import PreparedTurn
from .history_handoff import latest_turn_snapshot
from .models import Session, Turn
from .workspace_recovery import locked_scope, require_settled

if TYPE_CHECKING:
    from .runtime import Runtime

logger = logging.getLogger(__name__)
WARNING = "Work stopped before its conversation state could be saved. Saved downloads remain available."


async def preserve_failed_workspace(runtime: Runtime, turn_id: str) -> None:
    database = runtime.database
    async with database.sessions() as db:
        turn = await db.get(Turn, turn_id)
        if turn is None or not turn.preparation or turn.result_accepted:
            return
        from .maintenance_workspace import maintenance_workspace

        session = await db.get(Session, turn.session_id)
        if session is not None and maintenance_workspace(session.snapshot) is not None:
            # A published maintenance graph/image is stronger evidence than a
            # newly reconstructed failure frontier. Keep it for reviewed recovery.
            return
        reference = json.loads(session.workspace or "null") if session is not None else None
        if reference and reference.get("provider") in {"modal", "lambda", "docker"}:
            # Preserve the retained record and all its checkpoint bytes unchanged.
            return
        prepared = TypeAdapter(PreparedTurn).validate_json(database.security.unseal(turn.preparation))
    scope = prepared.scope
    try:
        snapshot = await latest_turn_snapshot(runtime, turn_id, include_interrupted=True)
        if snapshot is None or not is_provider_valid(snapshot.messages):
            snapshot = await latest_turn_snapshot(runtime, turn_id)
        if snapshot is None or not is_provider_valid(snapshot.messages):
            raise ValueError("No settled conversation is available.")
        conversation = ConversationTypeAdapter.dump_json(Conversation(
            messages=snapshot.messages, conversation_id=scope.conversation_id,
        ))
        async with database.sessions.begin() as db:
            session, turn = await locked_scope(database, db, scope, status="running")
            if maintenance_workspace(session.snapshot) is not None:
                return
            reference = json.loads(session.workspace or "null")
            if reference and reference.get("provider") in {"modal", "lambda", "docker"}:
                return
            if reference and reference.get("provider") not in {"local", "runner"}:
                raise ValueError("Unsupported workspace provider")
            if reference and reference.get("provider") == "runner" and session.workspace_scope != scope.workspace_key:
                raise PermissionError("The workspace authority changed.")
            # A pending external write must retain its original review barrier.
            await require_settled(db, session.id)
            session.conversation = turn.conversation = database.security.seal(conversation)
            session.last_actor_id, session.last_model = scope.actor_id, scope.model
            session.last_grants = scope.grants_key
            session.revision += 1
            session.save_warning = WARNING
            if not reference or reference.get("provider") == "local":
                return
            if reference.get("provider") == "runner":
                session.save_warning = "Work stopped. The persistent workspace was not snapshotted; its availability must be verified before continuation."
    except Exception:
        logger.warning("Could not preserve the failed turn's workspace.", exc_info=True)
        async with database.sessions.begin() as db:
            session = await db.get(Session, scope.session_id)
            if (
                session and session.active_turn == turn_id and session.status == "running"
                and maintenance_workspace(session.snapshot) is None
                and (json.loads(session.workspace or "null") or {}).get("provider") not in {"modal", "lambda", "docker"}
            ):
                session.save_warning = WARNING
