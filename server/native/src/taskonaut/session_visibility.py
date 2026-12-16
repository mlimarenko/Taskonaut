"""Change chat audiences only between admitted turns, under the admission lock."""

import json

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .contracts import SessionVisibilityChange
from .database import SESSION_METADATA, Database, actor_fence, conversation_entry
from .delegation_models import DelegatedSession
from .models import Event, Session, Turn, User, now
from .product_drain import TERMINAL_TURNS
from .product_identity import ProductGrant
from .swarm_models import SwarmMember

_PENDING = "session_visibility:"


async def can_change(db: AsyncSession, row: Session, actor: User) -> bool:
    if (row.owner_id != actor.id or row.surface != "web" or row.deleted or row.archived
            or getattr(getattr(actor, "product_principal", None), "machine", False)):
        return False
    return await db.scalar(select(Session.id).where(
        Session.id == row.id, conversation_entry(),
        ~select(DelegatedSession.session_id).where(DelegatedSession.session_id == row.id).exists(),
        ~select(SwarmMember.session_id).where(SwarmMember.session_id == row.id).exists(),
    )) is not None


async def pending_visibility(db: AsyncSession, session_id: str) -> str | None:
    kind = await db.scalar(select(Event.kind).where(Event.identity == _PENDING + session_id))
    return kind.removeprefix(_PENDING) if kind else None


async def require_new_turn_access(db: AsyncSession, row: Session) -> None:
    if row.visibility == "shared" and await pending_visibility(db, row.id) == "private":
        raise HTTPException(409, "Access is being revoked. Only replies to pending requests are allowed.")


def _unfinished(session_id):
    return select(Turn.id).where(Turn.session_id == session_id, Turn.status.not_in(TERMINAL_TURNS))


def _apply(row: Session, target: str) -> None:
    row.visibility = target
    # Rebuild the next model context from the transcript, not the previous
    # audience's private tool checkpoint, even if the same author continues.
    row.last_grants = None
    row.revision += 1
    row.updated_at = now()


async def change(database: Database, actor: User, session_id: str, body: SessionVisibilityChange) -> None:
    async with database.sessions.begin() as db:
        await database.authorize_new_session(db, actor, body.visibility)
        if not await actor_fence(db, actor.id, auth_version=actor.auth_version):
            raise HTTPException(401, "Your access changed. Sign in again.")
        row = await db.get(Session, session_id, options=SESSION_METADATA, with_for_update=True)
        if row is None or row.deleted or (row.visibility == "private" and row.owner_id != actor.id):
            raise HTTPException(404, "Conversation not found.")
        if not await can_change(db, row, actor):
            raise HTTPException(403, "Only the owner of an ordinary web chat can change access.")
        await database.allowed_session(db, session_id, actor)
        identity = _PENDING + session_id
        pending = await db.scalar(select(Event).where(Event.identity == identity))
        target = pending.kind.removeprefix(_PENDING) if pending else None
        if (row.visibility, target) != (body.expected_visibility, body.expected_pending_visibility):
            raise HTTPException(409, "Conversation access changed. Refresh before confirming.")
        if body.visibility == target:
            return
        if pending:
            await db.delete(pending)
        if row.visibility == body.visibility:
            return
        turn_id = row.active_turn or await db.scalar(_unfinished(session_id).limit(1))
        if turn_id is None:
            _apply(row, body.visibility)
            return
        grant = getattr(actor, "product_grant", None)
        db.add(Event(
            session_id=session_id, turn_id=turn_id, kind=_PENDING + body.visibility, identity=identity,
            content=database.security.seal({
                "owner": actor.id, "version": actor.auth_version, "previous": row.visibility,
                "authority": grant.authority_version if grant else None,
            }),
        ))


async def reconcile(database: Database) -> None:
    """Settle saved requests after success, failure, cancellation or restart."""
    async with database.sessions() as db:
        requests = list(await db.scalars(select(Event).join(Session, Session.id == Event.session_id).where(
            Event.identity.startswith(_PENDING, autoescape=True),
            Session.active_turn.is_(None), ~_unfinished(Session.id).exists(),
        ).order_by(Event.id).limit(32)))
    for request in requests:
        saved = json.loads(database.security.unseal(request.content))
        async with database.sessions.begin() as db:
            authorized = True
            revoking = request.kind == _PENDING + "private"
            if not revoking and database.product_authority_enabled:
                try:
                    principal = await database._identity().authorize_admission(
                        db, ProductGrant(saved["owner"], saved["authority"]),
                    )
                    authorized = principal.individual
                except HTTPException as error:
                    if error.status_code not in (401, 403, 404):
                        raise
                    authorized = False
            actor = await db.get(User, saved["owner"], with_for_update={"read": True})
            row = await db.get(Session, request.session_id, options=SESSION_METADATA, with_for_update=True)
            if row is None or row.active_turn or await db.scalar(_unfinished(row.id).limit(1)):
                continue
            pending = await db.get(Event, request.id)
            if pending is None or pending.content != request.content:
                continue
            # An authorized revocation must survive sign-out, account suspension
            # and archival. Only widening the audience needs live authority.
            if revoking:
                if row.visibility == "shared" and row.owner_id == saved["owner"]:
                    _apply(row, "private")
            elif (authorized and actor and actor.enabled and actor.auth_version == saved["version"]
                  and row.visibility == saved["previous"] and await can_change(db, row, actor)):
                _apply(row, "shared")
            await db.delete(pending)
