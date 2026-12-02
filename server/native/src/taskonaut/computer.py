"""Authenticated product controls around the conversation's existing workspace."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator
from pydantic_ai.workspaces import Workspace, WorkspaceRef, WorkspaceUnavailableError
from sqlalchemy import delete, select, text, update

from .contracts import RunScope
from .models import ComputerDesktop, ComputerLease, ComputerOperation, Session, Turn, User, new_id
from .runner_contracts import RunnerScope

if TYPE_CHECKING:
    from .runtime import Runtime

GUEST = Path(__file__).parent / "resources" / "desktop.py"
if not GUEST.is_file():
    GUEST = Path(__file__).resolve().parents[2] / "desktop.py"
GUEST_CONTENT = GUEST.read_bytes()
BROWSER_GUEST = GUEST.with_name("browser_guest.py")
BROWSER_CONTENT = BROWSER_GUEST.read_bytes()
DRIVER_CONTENT = GUEST.with_name("browser_driver.py").read_bytes()
OCU_CONTENT = GUEST.with_name("ocu_guest.py").read_bytes()
DESKTOP_VERSION = hashlib.sha256(GUEST_CONTENT + BROWSER_CONTENT + DRIVER_CONTENT + OCU_CONTENT).hexdigest()
LEASE_SECONDS = 180
logger = logging.getLogger(__name__)


def supports_surface(provider: str, surface: Literal["desktop", "browser", "stream", "browser_login"]) -> bool:
    """Provider capabilities, independent of grants and per-request authority."""
    return provider == "runner"


async def lock_workspace(db, reference: WorkspaceRef, session_id: str) -> None:
    """Serialize all human and agent writers of a fixed runner in PostgreSQL."""
    if reference.provider != "runner":
        raise HTTPException(409, "Retained computers cannot execute.")
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"),
                         {"scope": "taskonaut-desktop:" + reference.id})
    else:
        # SQLite's transaction write lock serializes local test writers only.
        await db.execute(update(Session).where(Session.id == session_id).values(revision=Session.revision + 1))


async def reject_other_writers(db, reference: WorkspaceRef, session_id: str) -> None:
    rows = (await db.execute(select(Session.id, Session.workspace).where(
        Session.id != session_id, Session.workspace.is_not(None),
    ))).all()
    now = time.time()
    for other_id, encoded in rows:
        try:
            other = TypeAdapter(WorkspaceRef).validate_json(encoded)
        except ValueError:
            continue
        if other.provider != "runner" or other.id != reference.id:
            continue
        current = await db.get(ComputerLease, other_id)
        operation = await db.get(ComputerOperation, other_id)
        if (current and current.expires_at > now) or (operation and operation.expires_at > now):
            raise HTTPException(409, "Another conversation is using this workspace desktop.")


class DesktopCommandFailed(HTTPException):
    """The guest exited and returned an error; no foreground command remains."""

    def __init__(self):
        super().__init__(422, "The desktop command failed. Inspect the screen before another action.")


class ComputerCommand(BaseModel):
    action: Literal["start", "claim", "release", "handoff", "heartbeat", "open", "terminal", "click", "type", "key", "scroll"]
    x: int = Field(default=0, ge=0, lt=1280)
    y: int = Field(default=0, ge=0, lt=800)
    button: Literal[1, 2, 3] = 1
    text: str = Field(default="", max_length=2000)
    key: str = Field(default="", max_length=12)
    ctrl: bool = False
    alt: bool = False
    shift: bool = False
    direction: Literal["up", "down"] = "down"
    steps: int = Field(default=3, ge=1, le=10)
    url: str = Field(default="", max_length=2048)
    client_id: str = Field(default="", max_length=36)

    @field_validator("client_id")
    @classmethod
    def browser_identity(cls, value: str) -> str:
        return str(UUID(value)) if value else ""

    @field_validator("url")
    @classmethod
    def safe_url(cls, value: str) -> str:
        if value:
            parsed = urlsplit(value)
            if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("Use an HTTP(S) address without embedded credentials.")
        return value


class ComputerState(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    available: bool
    has_workspace: bool
    controlled: bool
    can_release: bool = False
    busy: bool
    controller: str | None
    workspace_state: Literal["assigned", "unassigned", "retained", "unavailable"]


class ComputerControlResult(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    controlled: bool
    # Guest readiness; absent for claim/release/heartbeat. Frames travel through noVNC.
    available: bool | None = None
    width: int | None = None
    height: int | None = None


async def authorize(runtime: Runtime, session_id: str, user: User) -> Session:
    if runtime.settings.product_mode == "existing" and runtime.product_identity is None:
        raise HTTPException(503, "Canonical product authority is unavailable.")
    current_user = await runtime.database.user(user.id)
    if current_user.auth_version != user.auth_version:
        raise HTTPException(401, "Your session expired.")
    if runtime.product_identity is not None:
        await runtime.product_identity.require_current(getattr(user, "product_grant", None))
    async with runtime.database.sessions() as db:
        session = await runtime.database.allowed_session(db, session_id, user)
        active = await db.get(Turn, session.active_turn) if session.active_turn else None
        requester = active.actor_id if active else session.last_actor_id
        if session.visibility == "private" and (
            session.owner_id != user.id or (requester is not None and requester != user.id)
        ):
            raise HTTPException(403, "The computer is private to its requester.")
        context = active or await db.scalar(select(Turn).where(
            Turn.session_id == session_id
        ).order_by(Turn.created_at.desc()).limit(1))
        if session.workspace and context:
            policy = await runtime.database.execution_context(db, session)
            grants = await runtime.database.resolve_grants(
                db, user.id, json.loads(context.connections), shared_session=policy.visibility == "shared",
                surface=policy.surface,
            )
            scope = RunScope(session.id, context.id, user.id, context.model, grants, session.visibility, session.surface)
            if session.workspace_scope != scope.workspace_key:
                raise HTTPException(403, "This computer's account permissions changed.")
        return session


async def lease(runtime: Runtime, session_id: str, user: User, action: str, client_id: str = "") -> str | None:
    session = await authorize(runtime, session_id, user)
    authorized_scope = session.workspace_scope
    if not session.workspace:
        raise HTTPException(409, "Send Taskonaut a task to start this conversation's computer.")
    reference = TypeAdapter(WorkspaceRef).validate_json(session.workspace)
    if action not in {"release", "handoff"} and not supports_surface(reference.provider, "desktop"):
        raise HTTPException(409, "This computer is not available for execution.")
    async with runtime.database.sessions.begin() as db:
        await lock_workspace(db, reference, session_id)
        if action not in {"release", "handoff"}:
            await reject_other_writers(db, reference, session_id)
        # Serialize human control and agent desktop/browser input. Chat and
        # native coding continue independently.
        locked = await db.scalar(update(Session).where(
            Session.id == session_id, Session.deleted.is_(False),
        ).values(revision=Session.revision + 1).returning(Session.id))
        if locked is None:
            raise HTTPException(404, "Conversation not found.")
        from .maintenance_workspace import maintenance_workspace

        session = await db.get(Session, session_id, populate_existing=True)
        assert session is not None
        if not session.workspace:
            raise HTTPException(409, "This conversation no longer has a computer.")
        if TypeAdapter(WorkspaceRef).validate_json(session.workspace) != reference:
            raise HTTPException(409, "The computer changed. Reopen its panel.")
        if action not in {"release", "handoff"}:
            if not authorized_scope or session.workspace_scope != authorized_scope:
                raise HTTPException(409, "This workspace has no verified authority binding.")
            from .runner_capacity import RunnerCapacity

            try:
                binding = await RunnerCapacity(runtime.database).resolve(
                    session_id, RunnerScope(actor_id=user.id, workspace_key=authorized_scope),
                    workspace_id=reference.id, db=db,
                )
            except (WorkspaceUnavailableError, ValueError) as error:
                raise HTTPException(409, "This computer's desktop is unavailable.") from error
            if binding.desktop_url is None:
                raise HTTPException(409, "This computer's desktop is unavailable.")
        if action not in {"release", "handoff"} and maintenance_workspace(session.snapshot) is not None:
            raise HTTPException(409, "This computer is preserved for maintenance. Wait for execution to resume.")
        current = await db.get(ComputerLease, session_id)
        reference = TypeAdapter(WorkspaceRef).validate_json(session.workspace)
        desktop = await db.get(ComputerDesktop, session_id)
        if desktop is None:
            desktop = ComputerDesktop(
                session_id=session_id, workspace_id=reference.id, control_client="", control_epoch=new_id(),
            )
            db.add(desktop)
        stamp = int(time.time())
        lifetime = 660 if action == "start" else LEASE_SECONDS
        pending = await db.get(ComputerOperation, session_id)
        if pending and pending.expires_at > stamp and action in {"claim", "heartbeat"} and (
            current is None or current.expires_at <= stamp or current.actor_id != user.id
        ):
            raise HTTPException(409, "A computer action is still settling. Inspect the screen before taking control.")
        if pending and pending.expires_at > stamp and action not in {"claim", "heartbeat"}:
            raise HTTPException(409, "Wait for the current desktop action to settle before continuing or releasing control.")
        if action in {"release", "handoff"}:
            if action == "handoff" and current and current.expires_at > stamp and current.actor_id != user.id:
                raise HTTPException(409, "Another person is controlling this computer.")
            if current and current.actor_id == user.id:
                # Only an explicit handoff may return this person's control
                # from another tab. Delayed unmount cleanup stays client-bound.
                if action == "release" and desktop.control_client and desktop.control_client != client_id:
                    raise HTTPException(409, "Release control from the browser that owns it.")
                await db.delete(current)
                desktop.control_epoch = new_id()
                desktop.control_client = ""
            return
        if current and current.expires_at > stamp and current.actor_id != user.id:
            raise HTTPException(409, "Another person is controlling this computer.")
        if (
            current and current.expires_at > stamp
            and desktop.control_client and desktop.control_client != client_id
        ):
            raise HTTPException(409, "Another browser is controlling this computer.")
        if action not in {"claim", "start"} and (
            current is None or current.actor_id != user.id or current.expires_at <= stamp
        ):
            raise HTTPException(409, "Take control before interacting with the computer.")
        if action != "heartbeat":
            # Human work after a savepoint must not be silently rolled back if
            # this computer later expires. A new settled turn can checkpoint it.
            await db.execute(update(Session).where(Session.id == session_id).values(snapshot=None))
        if current is None:
            db.add(ComputerLease(session_id=session_id, actor_id=user.id, expires_at=stamp + lifetime))
        else:
            current.actor_id = user.id
            current.expires_at = max(current.expires_at, stamp + lifetime)
        if desktop.control_client != client_id or action in {"claim", "start"}:
            # A fresh explicit claim fences already-open sockets, including a
            # release/reclaim by the same person. Heartbeats preserve the epoch.
            desktop.control_client = client_id
            desktop.control_epoch = new_id()
        if action not in {"claim", "heartbeat"}:
            identity = new_id()
            deadline = stamp + (660 if action == "start" else 90)
            if pending is None:
                db.add(ComputerOperation(session_id=session_id, identity=identity, expires_at=deadline))
            else:
                pending.identity = identity
                pending.expires_at = deadline
            return identity
        return None


async def guest_request(workspace: Workspace, body: dict) -> dict:
    """One bounded guest dispatch, used by HTTP and native Temporal tools."""
    reference = workspace.ref
    if reference is None or reference.provider != "runner":
        raise HTTPException(409, "Retained computers cannot execute.")
    from .runner_workspace import RunnerBackend, RunnerProductComputer

    backend = workspace.backend
    if not isinstance(backend, RunnerBackend):
        raise HTTPException(409, "Runner authority is unavailable.")
    computer = RunnerProductComputer(backend.settings, reference.id, scope=backend.scope, mode="desktop",
                                     database=backend.database, session_id=backend.session_id)
    body = {**body, "browser_helper": "/opt/taskonaut/helpers/browser_guest.py",
            "browser_driver": "/opt/taskonaut/helpers/browser_driver.py", "ocu_helper": "/opt/taskonaut/helpers/ocu_guest.py"}
    try:
        process = await computer.exec.aio("python3", "/opt/taskonaut/helpers/desktop.py", json.dumps(body),
                                          timeout=600 if body.get("action") == "start" else 30)
    except WorkspaceUnavailableError as error:
        raise HTTPException(409, "This computer's desktop is unavailable.") from error
    if process.returncode:
        raise DesktopCommandFailed()
    try:
        value = json.loads(await process.stdout.read.aio())
    except ValueError as error:
        raise DesktopCommandFailed() from error
    if not isinstance(value, dict) or value.get("error"):
        raise DesktopCommandFailed()
    return value


async def request(runtime: Runtime, session: Session, body: dict, *, actor_id: str) -> dict:
    if not session.workspace:
        raise HTTPException(409, "Send Taskonaut a task to start this conversation's computer.")
    reference = TypeAdapter(WorkspaceRef).validate_json(session.workspace)
    surface = "browser" if body.get("action") == "browser" else "desktop"
    if not supports_surface(reference.provider, surface):
        raise HTTPException(409, "This computer does not support the requested surface.")
    if not session.workspace_scope:
        raise HTTPException(409, "This workspace has no verified authority binding.")
    from .runner_workspace import RunnerBackend
    scope = RunnerScope(actor_id=actor_id, workspace_key=session.workspace_scope)
    return await guest_request(Workspace(RunnerBackend(runtime.settings, scope=scope, ref=reference,
                                                       database=runtime.database, session_id=session.id)), body)


def routes(runtime: Runtime, actor, *, cookie_name: str = "taskonaut_session") -> APIRouter:
    router = APIRouter()
    from .browser import routes as browser_routes
    from .computer_stream import routes as stream_routes
    router.include_router(stream_routes(runtime, cookie_name=cookie_name))
    router.include_router(browser_routes(runtime, actor))

    @router.get("/api/sessions/{session_id}/computer", operation_id="getComputer")
    async def state(session_id: str, client_id: str = "", user: User = Depends(actor)) -> ComputerState:
        session = await authorize(runtime, session_id, user)
        async with runtime.database.sessions() as db:
            current = await db.get(ComputerLease, session_id)
            desktop = await db.get(ComputerDesktop, session_id)
            controlled = bool(
                current and current.actor_id == user.id and current.expires_at > time.time()
                and desktop and desktop.control_client == client_id
            )
            controller = await db.get(User, current.actor_id) if current and current.expires_at > time.time() else None
            # The same person may adopt an older client's unbound lease.
            if controller and controller.id == user.id and (desktop is None or not desktop.control_client):
                controller = None
        reference = TypeAdapter(WorkspaceRef).validate_json(session.workspace) if session.workspace else None
        executable = False
        if reference and reference.provider == "runner" and session.workspace_scope:
            from .runner_capacity import RunnerCapacity

            try:
                binding = await RunnerCapacity(runtime.database).resolve(
                    session.id, RunnerScope(actor_id=user.id, workspace_key=session.workspace_scope),
                    workspace_id=reference.id,
                )
                executable = binding.desktop_url is not None
            except (WorkspaceUnavailableError, ValueError):
                pass  # A missing or stale saved binding is reported as unavailable.
        return ComputerState(
            available=bool(
                executable and desktop and reference
                and desktop.workspace_id == reference.id and desktop.version == DESKTOP_VERSION
            ), has_workspace=bool(reference),
            controlled=controlled and executable, can_release=bool(executable and current and current.actor_id == user.id and current.expires_at > time.time()),
            busy=bool(session.active_turn),
            controller=controller.display_name if executable and controller else None,
            workspace_state=("unassigned" if reference is None else "assigned" if executable else
                             "unavailable" if reference.provider == "runner" else "retained"),
        )

    @router.post("/api/sessions/{session_id}/computer", operation_id="controlComputer")
    async def control(session_id: str, body: ComputerCommand, user: User = Depends(actor)) -> ComputerControlResult:
        operation = await lease(runtime, session_id, user, body.action, body.client_id)
        session = await authorize(runtime, session_id, user)
        if body.action in {"claim", "release", "handoff", "heartbeat"}:
            return ComputerControlResult(controlled=body.action not in {"release", "handoff"})
        duration = 600 if body.action == "start" else 30
        try:
            async with asyncio.timeout(duration):
                if body.action == "start":
                    if operation is None or not session.workspace or not session.workspace_scope:
                        raise HTTPException(409, "Desktop start has no verified operation.")
                    from .runner_capacity import RunnerCapacity
                    from .runner_control import RunnerControl

                    reference = TypeAdapter(WorkspaceRef).validate_json(session.workspace)
                    scope = RunnerScope(actor_id=user.id, workspace_key=session.workspace_scope)
                    binding = await RunnerCapacity(runtime.database).resolve(
                        session_id, scope, workspace_id=reference.id, modes=("desktop",),
                    )
                    await RunnerControl(runtime.settings).start_desktop(binding, operation)
                    session = await authorize(runtime, session_id, user)
                value = await request(runtime, session, {
                    **body.model_dump(), "deadline": time.time() + duration,
                }, actor_id=user.id)
        except TimeoutError as error:
            raise HTTPException(503, "The desktop action timed out. Check the screen before retrying.") from error
        except HTTPException as error:
            # A missing helper or expired computer cannot execute further input;
            # its workspace ref is never replaced. Ambiguous failures keep the fence.
            if isinstance(error, DesktopCommandFailed) or error.status_code in {409, 410}:
                async with runtime.database.sessions.begin() as db:
                    cleared = await db.scalar(delete(ComputerOperation).where(
                        ComputerOperation.session_id == session_id, ComputerOperation.identity == operation,
                    ).returning(ComputerOperation.identity))
                    if cleared is not None and body.action == "start":
                        await db.execute(delete(ComputerLease).where(
                            ComputerLease.session_id == session_id, ComputerLease.actor_id == user.id,
                        ))
            raise
        await authorize(runtime, session_id, user)
        async with runtime.database.sessions.begin() as db:
            settled = await db.scalar(delete(ComputerOperation).where(
                ComputerOperation.session_id == session_id, ComputerOperation.identity == operation,
            ).returning(ComputerOperation.identity))
            if settled is not None and body.action == "start":
                await db.execute(update(ComputerLease).where(
                    ComputerLease.session_id == session_id, ComputerLease.actor_id == user.id,
                ).values(expires_at=int(time.time()) + LEASE_SECONDS))
                desktop = await db.get(ComputerDesktop, session_id)
                if desktop and session.workspace:
                    desktop.workspace_id = TypeAdapter(WorkspaceRef).validate_json(session.workspace).id
                    desktop.version = DESKTOP_VERSION
        # Frames travel through noVNC. A start response only needs readiness.
        return ComputerControlResult.model_validate({**value, "controlled": True})

    return router
