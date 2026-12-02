"""Control replies for a bound Slack thread: no model call and no new session.

Both Slack transports deliver these from one completed control turn, so a
repeated signed event resolves to the same reply instead of new work.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.exc import IntegrityError

from .models import Message, Turn, User, now

if TYPE_CHECKING:
    from .runtime import Runtime


def control_identity(session_id: str, actor_id: str, key: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"taskonaut/slack-control/{session_id}/{actor_id}/{key}"))


async def control_turn(runtime: Runtime, actor: User, session_id: str, key: str, message: str) -> Turn:
    """Reserve the completed control turn whose reply both transports deliver."""
    identity = control_identity(session_id, actor.id, key)
    try:
        async with runtime.database.sessions.begin() as db:
            await runtime.database.allowed_session(db, session_id, actor)
            grant = await runtime.database._actor_product_grant(db, actor)
            turn = await db.get(Turn, identity)
            if turn is None:
                turn = Turn(
                    id=identity, session_id=session_id, actor_id=actor.id,
                    request_key=key, request_fingerprint=hashlib.sha256(key.encode()).hexdigest(),
                    prompt=runtime.security.seal("Slack control"),
                    model=runtime.settings.default_model, status="completed",
                    result=runtime.security.seal(message), finished_at=now(),
                    workflow_id=f"taskonaut-slack-control-{identity}",
                )
                db.add(turn)
                await db.flush()
                from .performance import admission
                admission(db, turn, turn.created_at, source="control", surface="slack")
                await runtime.database._bind_product_grant(db, turn, grant)
                db.add(Message(
                    session_id=session_id, turn_id=turn.id, role="assistant",
                    content=runtime.security.seal(message), identity="slack-control:" + identity,
                ))
    except IntegrityError:
        async with runtime.database.sessions() as db:
            turn = await db.get(Turn, identity)
            if turn is None:
                raise
    return turn
