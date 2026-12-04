"""Durable, explicit prepared-runner reservations; never performs transport."""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, Literal

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from pydantic_ai.workspaces import WorkspaceRef, WorkspaceUnavailableError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .compose_runner_authority import read_installation_readiness
from .contracts import RunScope
from .models import Event, Session, Turn, User
from .runner_contracts import (
    PreparedRunnerSlot,
    RunnerAdmission,
    RunnerAdmissionReason,
    RunnerBinding,
    RunnerMode,
    RunnerScope,
    endpoint_key,
    read_control_token,
)

if TYPE_CHECKING:
    from .database import Database


class RunnerAllocation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    reservation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    session_id: str
    scope: RunnerScope
    visibility: str
    surface: str
    grants_key: str
    turn_id: str
    slot: PreparedRunnerSlot
    binding: RunnerBinding
    state: Literal["reserved", "prepared"] = "reserved"


def _key(prefix: str, value: str) -> str:
    return prefix + ":" + hashlib.sha256(value.encode()).hexdigest()


def _context(session_id: str) -> str:
    return _key("runner-allocation-v1", session_id)


def _reservation_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()


def _resources(slot: PreparedRunnerSlot) -> list[str]:
    values = [
        "runner:" + slot.runner_id, "storage:" + slot.storage_id,
        *("storage:" + item for item in slot.component_ids()),
    ]
    for mode in slot.supported_modes():
        url = slot.endpoint_for(mode)
        if url is not None:
            values.append("endpoint:" + endpoint_key(url))
    return [_key("runner-resource", value) for value in values]


class RunnerCapacity:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def configured(settings, scope: RunnerScope, workspace_id: str) -> RunnerBinding:
        matches = [binding for binding in settings.runner_bindings if binding.workspace_id == workspace_id]
        if len(matches) != 1:
            raise WorkspaceUnavailableError("Saved runner reference is unavailable")
        binding = matches[0]
        binding.identity.require_scope(scope)
        return binding

    @staticmethod
    def _control_ready(settings: Any) -> bool:
        if settings.runner_public_readiness_file is not None:
            # A configured public proof is the only authority here: it must name
            # this exact installation, and an invalid projection is unavailable,
            # never a reason to read a worker token.
            try:
                read_installation_readiness(
                    settings.runner_public_readiness_file, settings.installation_id,
                )
            except (OSError, TypeError, ValueError):
                return False
            return True
        try:
            read_control_token(settings.runner_identity_token_file)
        except (OSError, TypeError, ValueError):
            return False
        return True

    async def _observe_control(
        self, slot: PreparedRunnerSlot, session_id: str, scope: RunnerScope, modes: tuple[RunnerMode, ...],
    ) -> None:
        """Managed mode proves readiness and the worker credential before reserving a slot."""
        settings = self.database.settings
        if settings.runner_public_readiness_file is None:
            return
        token_file = settings.runner_identity_token_file
        if token_file is None:
            raise WorkspaceUnavailableError("The managed runner control credential is unavailable")
        try:
            read_installation_readiness(settings.runner_public_readiness_file, settings.installation_id)
            read_control_token(token_file)
        except (OSError, TypeError, ValueError) as exc:
            raise WorkspaceUnavailableError(
                "The managed runner control credential is unavailable"
            ) from exc
        from .runner_control import ObservationError, RunnerControl

        binding = slot.identity_for(scope)
        control = RunnerControl(settings)
        try:
            for mode in slot.supported_modes():
                if mode not in modes:
                    continue
                if await control.assignment(
                    slot, _reservation_id(session_id), binding, mode=mode, observe=True,
                ):
                    raise PermissionError("The prepared slot is already assigned")
        except (ObservationError, PermissionError, WorkspaceUnavailableError) as exc:
            raise WorkspaceUnavailableError(
                "The prepared runner did not accept the worker control credential"
            ) from exc

    @staticmethod
    def _slot_supports(slot: PreparedRunnerSlot, mode: RunnerMode) -> bool:
        return mode in slot.supported_modes()

    async def _slot_free(self, db: AsyncSession, slot: PreparedRunnerSlot) -> bool:
        reserved = await db.scalar(
            select(Event.id).where(Event.identity.in_(_resources(slot))).limit(1),
        )
        return reserved is None

    @staticmethod
    def _unavailable(required: bool, modes: tuple[RunnerMode, ...], reason: RunnerAdmissionReason, detail: str) -> RunnerAdmission:
        return RunnerAdmission(
            required=required, admissible=False, reason=reason, detail=detail, modes=modes,
        )

    async def capability(
        self,
        db: AsyncSession,
        session_id: str,
        scope: RunnerScope,
        *,
        modes: tuple[RunnerMode, ...],
        required: bool = True,
        workspace: dict[str, Any] | None = None,
        workspace_scope: str | None = None,
    ) -> RunnerAdmission:
        """Check exact identity, image, storage, mode, control access and free capacity."""
        modes = tuple(sorted(set(modes)))
        if not modes:
            return RunnerAdmission(required=False, admissible=True)
        if not self._control_ready(self.database.settings):
            return self._unavailable(required, modes, "runner_unavailable", "The runner control credential is unavailable.")

        if workspace is not None:
            try:
                ref = TypeAdapter(WorkspaceRef).validate_python(workspace)
            except (TypeError, ValueError):
                return self._unavailable(required, modes, "runner_unavailable", "The saved runner reference is invalid.")
            if ref.provider != "runner":
                return self._unavailable(required, modes, "runner_unavailable", "Retained computers cannot execute.")
            if workspace_scope != scope.workspace_key:
                return self._unavailable(required, modes, "wrong_scope", "The saved runner belongs to another workspace scope.")
            try:
                existing = await self._lookup(db, session_id, scope)
            except WorkspaceUnavailableError:
                return self._unavailable(required, modes, "runner_unavailable", "The retained runner reservation context changed.")
            if existing is not None:
                if existing.binding.workspace_id != ref.id or existing.state != "prepared":
                    return self._unavailable(required, modes, "runner_unavailable", "The saved runner does not match a prepared reservation.")
                binding = existing.binding
            else:
                matches = [binding for binding in self.database.settings.runner_bindings
                           if binding.workspace_id == ref.id]
                if len(matches) != 1:
                    return self._unavailable(required, modes, "runner_unavailable", "The saved runner reference is unavailable.")
                binding = matches[0]
            if binding.scope != scope:
                return self._unavailable(required, modes, "wrong_scope", "The saved runner belongs to another execution scope.")
            unsupported = [mode for mode in modes if (binding.shell_url if mode == "shell" else binding.desktop_url) is None]
            if unsupported:
                return self._unavailable(required, modes, "unsupported_mode", "The saved runner has no " + ", ".join(unsupported) + " mode.")
            return RunnerAdmission(
                required=required, admissible=True, modes=modes, identity=binding.identity,
            )

        try:
            existing = await self._lookup(db, session_id, scope)
        except WorkspaceUnavailableError:
            return self._unavailable(required, modes, "runner_unavailable", "The retained runner reservation context changed.")
        if existing is not None:
            binding = existing.binding
            if binding.scope != scope:
                return self._unavailable(required, modes, "wrong_scope", "The retained runner belongs to another execution scope.")
            unsupported = [mode for mode in modes if (binding.shell_url if mode == "shell" else binding.desktop_url) is None]
            if unsupported:
                return self._unavailable(required, modes, "unsupported_mode", "The retained runner has no " + ", ".join(unsupported) + " mode.")
            return RunnerAdmission(
                required=required, admissible=True, modes=modes, identity=binding.identity,
            )

        slots = list(self.database.settings.runner_capacity)
        if not slots:
            return self._unavailable(required, modes, "runner_unavailable", "No prepared runner capacity is configured.")
        supported = [slot for slot in slots if all(self._slot_supports(slot, mode) for mode in modes)]
        if not supported:
            return self._unavailable(required, modes, "unsupported_mode", "No prepared runner supports " + ", ".join(modes) + " mode.")
        for slot in supported:
            if await self._slot_free(db, slot):
                binding = slot.identity_for(scope)
                return RunnerAdmission(
                    required=required, admissible=True, modes=modes, identity=binding.identity,
                )
        return self._unavailable(required, modes, "capacity_exhausted", "Every prepared runner slot is reserved.")

    def _decode(self, event: Event, session_id: str, scope: RunnerScope) -> RunnerAllocation:
        try:
            record = RunnerAllocation.model_validate_json(self.database.security.unseal(event.content))
        except (ValueError, TypeError, InvalidToken) as exc:
            raise WorkspaceUnavailableError("Invalid retained runner reservation") from exc
        if (record.session_id != session_id or record.scope != scope or event.session_id != session_id
                or event.turn_id != record.turn_id
                or event.identity != _context(session_id) or record.reservation_id != _reservation_id(session_id)
                or record.binding != record.slot.identity_for(scope)):
            raise WorkspaceUnavailableError("Runner reservation context mismatch")
        configured = [slot for slot in self.database.settings.runner_capacity if slot.runner_id == record.slot.runner_id]
        if configured != [record.slot]:
            raise WorkspaceUnavailableError("Retained runner slot pins changed or are missing")
        return record

    async def _current_context(
        self, db: AsyncSession, record: RunnerAllocation, authority: RunScope | None,
    ) -> None:
        session = await db.get(Session, record.session_id, populate_existing=True)
        actor = await db.get(User, record.scope.actor_id, populate_existing=True)
        turn = await db.get(Turn, record.turn_id, populate_existing=True)
        if (session is None or session.deleted or actor is None or not actor.enabled or turn is None
                or turn.session_id != record.session_id or turn.actor_id != record.scope.actor_id
                or session.visibility != record.visibility
                or (session.visibility == "private" and session.owner_id != actor.id)):
            raise WorkspaceUnavailableError("Runner reservation context changed")
        try:
            context = await self.database.execution_context(db, session, turn_id=turn.id)
            surface = "automation" if context.surface == "automation" else session.surface
            ids = json.loads(turn.connections)
            if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
                raise ValueError("Invalid retained connection selection")
            grants = await self.database.resolve_grants(
                db, actor.id, ids, shared_session=context.visibility == "shared", surface=context.surface,
            )
            if session.active_turn:
                active = await db.get(Turn, session.active_turn, populate_existing=True)
                if active is None or active.session_id != session.id or active.actor_id != actor.id:
                    raise ValueError("Current task actor changed")
                active_ids = json.loads(active.connections)
                if not isinstance(active_ids, list) or sorted(active_ids) != sorted(ids):
                    raise ValueError("Current connection selection changed")
        except (HTTPException, PermissionError, ValueError, TypeError) as exc:
            raise WorkspaceUnavailableError("Runner reservation context changed") from exc
        from .database import grant_fingerprint
        if (surface != record.surface or grant_fingerprint(grants) != record.grants_key
                or (authority is not None and (
                    authority.session_id != record.session_id or authority.actor_id != record.scope.actor_id
                    or authority.workspace_key != record.scope.workspace_key
                    or authority.visibility != record.visibility or authority.surface != record.surface
                    or authority.grants_key != record.grants_key
                ))):
            raise WorkspaceUnavailableError("Runner reservation context changed")

    async def _lookup(
        self, db: AsyncSession, session_id: str, scope: RunnerScope, authority: RunScope | None = None,
    ) -> RunnerAllocation | None:
        event = await db.scalar(select(Event).where(Event.identity == _context(session_id)))
        if event is None:
            return None
        record = self._decode(event, session_id, scope)
        await self._current_context(db, record, authority)
        prepared = await db.scalar(select(Event).where(Event.identity == _key("runner-prepared", record.reservation_id)))
        if prepared is not None:
            if self.database.security.unseal(prepared.content).decode() != record.reservation_id:
                raise WorkspaceUnavailableError("Invalid runner preparation receipt")
            record = record.model_copy(update={"state": "prepared"})
        return record

    async def allocation(
        self, session_id: str, scope: RunnerScope, workspace_id: str, *, db: AsyncSession | None = None,
        authority: RunScope | None = None,
    ) -> RunnerAllocation | None:
        if db is not None:
            record = await self._lookup(db, session_id, scope, authority)
            if record is not None and record.binding.workspace_id != workspace_id:
                raise WorkspaceUnavailableError("Saved runner reference does not match reservation")
            return record
        async with self.database.sessions() as reader:
            record = await self._lookup(reader, session_id, scope, authority)
            if record is not None and record.binding.workspace_id != workspace_id:
                raise WorkspaceUnavailableError("Saved runner reference does not match reservation")
            return record

    async def resolve(
        self, session_id: str, scope: RunnerScope, *, workspace_id: str | None = None,
        allocate: bool = False, db: AsyncSession | None = None, authority: RunScope | None = None,
        modes: tuple[RunnerMode, ...] = ("shell",),
    ) -> RunnerBinding:
        if not session_id or session_id != session_id.strip() or "\x00" in session_id:
            raise ValueError("Invalid session identity")
        if db is not None and allocate:
            raise ValueError("Allocation requires an independently committed transaction")
        if allocate:
            if (authority is None or authority.session_id != session_id or authority.actor_id != scope.actor_id
                    or authority.workspace_key != scope.workspace_key):
                raise PermissionError("Runner allocation requires exact execution authority")
            # The fence and current authority check share the reservation transaction.
            from .workspace_recovery import locked_scope
            async with self.database.sessions.begin() as writer:
                await locked_scope(self.database, writer, authority, status="running")
                await self.database.authorize_scope(authority, db=writer)
                record = await self._lookup(writer, session_id, scope, authority)
                if record is not None:
                    if not all(self._slot_supports(record.slot, mode) for mode in modes):
                        raise WorkspaceUnavailableError("The reserved runner does not support the required modes")
                    if (record.visibility != authority.visibility or record.surface != authority.surface
                            or record.grants_key != authority.grants_key):
                        raise WorkspaceUnavailableError("Runner reservation authority changed")
                    if workspace_id is not None and record.binding.workspace_id != workspace_id:
                        raise WorkspaceUnavailableError("Saved runner reference does not match reservation")
                    return record.binding
                if workspace_id is not None:
                    return self.configured(self.database.settings, scope, workspace_id)
                for slot in self.database.settings.runner_capacity:
                    if not all(self._slot_supports(slot, mode) for mode in modes):
                        continue
                    if not await self._slot_free(writer, slot):
                        continue
                    # Managed mode (a configured public readiness projection) commits
                    # no reservation until current readiness, the worker credential
                    # and the exact free slot all accept it; unmanaged mode keeps the
                    # original reservation path.
                    await self._observe_control(slot, session_id, scope, modes)
                    record = RunnerAllocation(reservation_id=_reservation_id(session_id), session_id=session_id,
                                              scope=scope, slot=slot, binding=slot.identity_for(scope),
                                              visibility=authority.visibility, surface=authority.surface,
                                              grants_key=authority.grants_key, turn_id=authority.turn_id)
                    content = self.database.security.seal(record.model_dump(mode="json"))
                    try:
                        async with writer.begin_nested():
                            writer.add_all([Event(session_id=session_id, turn_id=authority.turn_id,
                                                  kind="runner_reservation", identity=identity, content=content)
                                            for identity in [_context(session_id), *_resources(slot)]])
                            await writer.flush()
                    except IntegrityError:
                        continue
                    return record.binding
                raise WorkspaceUnavailableError("No prepared runner capacity available")
        if db is None:
            async with self.database.sessions() as reader:
                record = await self._lookup(reader, session_id, scope, authority)
        else:
            record = await self._lookup(db, session_id, scope, authority)
        if record is not None:
            if not all(self._slot_supports(record.slot, mode) for mode in modes):
                raise WorkspaceUnavailableError("The reserved runner does not support the required modes")
            if workspace_id is not None and record.binding.workspace_id != workspace_id:
                raise WorkspaceUnavailableError("Saved runner reference does not match reservation")
            return record.binding
        if workspace_id is not None:
            return self.configured(self.database.settings, scope, workspace_id)
        raise WorkspaceUnavailableError("No runner assigned")

    async def record_preparation(self, record: RunnerAllocation) -> None:
        async with self.database.sessions.begin() as db:
            event = await db.scalar(select(Event).where(Event.identity == _context(record.session_id)))
            if event is None:
                raise WorkspaceUnavailableError("Runner reservation not found")
            saved = self._decode(event, record.session_id, record.scope)
            if saved != record.model_copy(update={"state": "reserved"}):
                raise WorkspaceUnavailableError("Runner reservation changed")
            identity = _key("runner-prepared", record.reservation_id)
            if await db.scalar(select(Event.id).where(Event.identity == identity)) is None:
                try:
                    async with db.begin_nested():
                        db.add(Event(session_id=event.session_id, turn_id=event.turn_id, kind="runner_prepared",
                                     identity=identity, content=self.database.security.seal(record.reservation_id)))
                        await db.flush()
                except IntegrityError:
                    # Another observer recorded the same deterministic success receipt.
                    existing = await db.scalar(select(Event).where(Event.identity == identity))
                    if existing is None or self.database.security.unseal(existing.content).decode() != record.reservation_id:
                        raise WorkspaceUnavailableError("Invalid runner preparation receipt") from None
