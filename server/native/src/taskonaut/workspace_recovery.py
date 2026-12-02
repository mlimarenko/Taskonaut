"""Checkpoint files at settled SDK boundaries; restore before native execution.

Temporal owns retries. These records never authorize a tool replay or replace a
conversation, approval, effect receipt, or canonical execution context.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select, update

from .contracts import PreparedTurn, RunScope
from .models import ComputerLease, ComputerOperation, Effect, Session, Turn, User
from .product_continuation_errors import preparation_blocked

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database
    from .runtime import Runtime

VERSION = "taskonaut-workspace-checkpoint-v1"


class WorkspaceCheckpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    kind: Literal["answer", "interrupted"] = "answer"
    session_id: str
    workspace: dict[str, str]
    scope: str
    turn_id: str
    result_fingerprint: str
    conversation_digest: str
    image_id: str | None = None
    product_context: str | None = None
    restoration_manifest: str | None = None


def checkpoint(value: str | None) -> WorkspaceCheckpoint | None:
    # Pre-checkpoint raw image IDs have no source/authority binding. They are
    # retained for evidence, but cannot silently authorize restoration.
    if not value:
        return None
    try:
        return WorkspaceCheckpoint.model_validate_json(value)
    except ValidationError:
        return None


def pending_checkpoint(
    scope: RunScope, reference: dict, conversation: str, result_fingerprint: str,
) -> str:
    return WorkspaceCheckpoint(
        session_id=scope.session_id, workspace=reference, scope=scope.workspace_key, turn_id=scope.turn_id,
        result_fingerprint=result_fingerprint,
        conversation_digest=hashlib.sha256(conversation.encode()).hexdigest(),
    ).model_dump_json()


async def locked_scope(
    database: Database, db: AsyncSession, scope: RunScope, *, status: str | tuple[str, ...],
) -> tuple[Session, Turn]:
    """Fence current authority and phases in source → actor → session lock order.

    Operations valid across a lifecycle transition may admit multiple phases.
    Check that set in the locking write, never against an earlier unlocked read.
    Preparation and checkpoint publication still require their single phase.
    """
    statuses = (status,) if isinstance(status, str) else status
    turn = await db.get(Turn, scope.turn_id)
    if turn is None or turn.actor_id != scope.actor_id or turn.session_id != scope.session_id:
        raise PermissionError("The workspace task changed.")
    await database._check_product_turn(db, turn, scope.product_grant)
    actor_id = await db.scalar(update(User).where(
        User.id == scope.actor_id, User.enabled.is_(True),
    ).values(auth_version=User.auth_version).returning(User.id))
    if actor_id is None:
        raise PermissionError("The workspace requester no longer has access.")
    locked = await db.scalar(update(Session).where(
        Session.id == scope.session_id, Session.active_turn == scope.turn_id,
        Session.status.in_(statuses), Session.deleted.is_(False),
    ).values(revision=Session.revision).returning(Session.id))
    if locked is None:
        raise PermissionError("The workspace task stopped or was superseded.")
    session = await db.get(Session, scope.session_id, populate_existing=True)
    await db.refresh(turn)
    assert session is not None
    if (
        turn.status != session.status or session.visibility != scope.visibility
        or session.surface != scope.surface
        or (session.visibility == "private" and session.owner_id != scope.actor_id)
    ):
        raise PermissionError("The workspace authority changed.")
    current = await database.scope_grants(db, scope, session)
    if [(g.id, g.revision) for g in current] != [(g.id, g.revision) for g in scope.grants]:
        raise PermissionError("Workspace account access changed.")
    return session, turn


async def require_settled(db: AsyncSession, session_id: str) -> None:
    if await db.scalar(select(Effect.id).where(
        Effect.session_id == session_id, Effect.state == "pending",
    ).limit(1)):
        raise preparation_blocked("workspace_uncertain_effect")
    operation = await db.get(ComputerOperation, session_id)
    lease = await db.get(ComputerLease, session_id)
    if (operation and operation.expires_at > time.time()) or (lease and lease.expires_at > time.time()):
        raise preparation_blocked("workspace_in_use")


async def product_bindings(db: AsyncSession, scope: RunScope, reference: dict) -> tuple[str | None, str | None]:
    from .product_continuation_models import ProductExecutionContext, ProductWorkspaceRestoration

    context = await db.get(ProductExecutionContext, scope.turn_id)
    restoration = await db.get(ProductWorkspaceRestoration, (scope.session_id, reference["id"]))
    if restoration is not None and restoration.workspace_scope != scope.workspace_key:
        raise PermissionError("The workspace's original restoration scope changed.")
    return (
        context.fingerprint if context else None,
        restoration.manifest_fingerprint if restoration else None,
    )


async def live_sandbox(reference: dict) -> bool:
    """Only an authoritative missing/terminated result permits restoration."""
    raise RuntimeError("Retained computers are read-only; provider observation is disabled")


async def validate_checkpoint(
    database: Database, db: AsyncSession, session: Session, scope: RunScope, reference: dict,
) -> WorkspaceCheckpoint:
    saved = checkpoint(session.snapshot)
    if (
        saved is None or not saved.image_id or saved.workspace != reference or saved.session_id != session.id
        or saved.scope != scope.workspace_key or session.workspace_scope != saved.scope
        or session.conversation is None
        or hashlib.sha256(database.security.unseal(session.conversation)).hexdigest() != saved.conversation_digest
    ):
        raise preparation_blocked("workspace_checkpoint_missing")
    source = await db.get(Turn, saved.turn_id)
    valid_source = source is not None and source.session_id == session.id
    if saved.kind == "interrupted":
        valid_source = valid_source and source is not None and (
            source.status == "failed" and not source.result_accepted and bool(source.conversation)
            and hashlib.sha256(database.security.unseal(source.conversation)).hexdigest() == saved.conversation_digest
            and saved.result_fingerprint == saved.conversation_digest
        )
    else:
        valid_source = valid_source and source is not None and (
            source.result_accepted and source.result_fingerprint == saved.result_fingerprint
            and source.status in {"completed", "waiting", "resumed"}
        )
    if not valid_source:
        raise preparation_blocked("workspace_checkpoint_missing")
    if database.product_authority_enabled and await product_bindings(db, scope, reference) != (
        saved.product_context, saved.restoration_manifest,
    ):
        raise preparation_blocked("workspace_checkpoint_missing")
    await require_settled(db, session.id)
    return saved


async def restored_sandbox(runtime: Runtime, scope: RunScope, saved: WorkspaceCheckpoint):
    """Stable names recover a lost create reply across Temporal activity retries."""
    raise RuntimeError("Retained computers are read-only; restoration is disabled")


async def preserve_restoration(db: AsyncSession, session_id: str, old_id: str, new_id: str, scope: str) -> None:
    from .product_continuation_models import ProductWorkspaceRestoration

    original = await db.get(ProductWorkspaceRestoration, (session_id, old_id))
    if original is None:
        return
    if original.workspace_scope != scope:
        raise PermissionError("The saved workspace restoration scope changed.")
    existing = await db.get(ProductWorkspaceRestoration, (session_id, new_id))
    if existing is not None:
        if (
            existing.workspace_scope != original.workspace_scope
            or existing.manifest_fingerprint != original.manifest_fingerprint
        ):
            raise PermissionError("The restored computer has conflicting provenance.")
        return
    db.add(ProductWorkspaceRestoration(
        session_id=session_id, workspace_id=new_id, workspace_scope=original.workspace_scope,
        manifest_fingerprint=original.manifest_fingerprint, files=original.files, bytes=original.bytes,
    ))


async def prepare_workspace(runtime: Runtime, prepared: PreparedTurn) -> PreparedTurn:
    reference = prepared.workspace
    if not reference:
        from .maintenance_workspace import maintenance_workspace

        async with runtime.database.sessions.begin() as db:
            session = await db.get(Session, prepared.scope.session_id)
            held = maintenance_workspace(session.snapshot) if session is not None else None
            if held is not None:
                if held.workspace is not None or held.image_id is not None:
                    raise preparation_blocked("workspace_checkpoint_invalid")
                session, _ = await locked_scope(runtime.database, db, prepared.scope, status="running")
                # A stopped text-only graph has no files to restore. Its
                # immutable event/object remain; a new task gets no old actions.
                session.snapshot = None
        return prepared
    if reference.get("provider") == "local":
        return prepared
    if reference.get("provider") in {"runner", "modal", "lambda", "docker"}:
        from .runner_contracts import RunnerScope
        from .runner_control import RunnerControl

        scope = prepared.scope
        await runtime.database.authorize_scope(scope)
        async with runtime.database.sessions.begin() as db:
            session, turn = await locked_scope(runtime.database, db, scope, status="running")
            if json.loads(session.workspace or "null") != reference or session.workspace_scope != scope.workspace_key:
                raise PermissionError("The workspace authority changed.")
            from .maintenance_workspace import maintenance_workspace
            if maintenance_workspace(session.snapshot) is not None:
                raise preparation_blocked("workspace_maintenance_recovery_required")
            await require_settled(db, session.id)
            revision, preparation = session.revision, turn.preparation
        if reference.get("provider") != "runner":
            return prepared
        await RunnerControl(runtime.settings, database=runtime.database, session_id=scope.session_id).get(
            reference["id"], scope=RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key),
        )
        async with runtime.database.sessions.begin() as db:
            session, turn = await locked_scope(runtime.database, db, scope, status="running")
            if (json.loads(session.workspace or "null") != reference or session.workspace_scope != scope.workspace_key
                    or session.revision != revision or turn.preparation != preparation):
                raise PermissionError("The workspace changed during availability verification.")
            await require_settled(db, session.id)
        return prepared
    raise preparation_blocked("workspace_checkpoint_invalid")
