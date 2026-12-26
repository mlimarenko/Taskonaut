"""Durable, explicit prepared-runner reservations; never performs transport."""
import hashlib
import json
import re
from typing import TYPE_CHECKING, Any, Literal

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.workspaces import WorkspaceUnavailableError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .compose_runner_authority import read_installation_readiness
from .contracts import WORKSPACE_REF, RunScope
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
    invocation_id: str | None = None
    generation: int = Field(default=0, ge=0)


_GENERATION_SUFFIX = re.compile(r"(?::g([1-9][0-9]*))?$")


def _validate_identifier(value: str, label: str) -> None:
    if not value or value != value.strip() or "\x00" in value:
        raise ValueError(f"Invalid {label} identity")


def _slot_key(session_id: str, invocation_id: str | None = None) -> str:
    if invocation_id is None:
        return session_id
    _validate_identifier(invocation_id, "invocation")
    return f"{session_id}\x00{invocation_id}"


def _key(prefix: str, value: str) -> str:
    return prefix + ":" + hashlib.sha256(value.encode()).hexdigest()


def _context(session_id: str, invocation_id: str | None = None) -> str:
    return _key("runner-allocation-v1", _slot_key(session_id, invocation_id))


def _context_for_gen(session_id: str, invocation_id: str | None = None, generation: int = 0) -> str:
    base = _context(session_id, invocation_id)
    return base if generation == 0 else f"{base}:g{generation}"


def _reservation_id(session_id: str, invocation_id: str | None = None) -> str:
    return hashlib.sha256(_slot_key(session_id, invocation_id).encode()).hexdigest()


def _reservation_id_for_gen(session_id: str, invocation_id: str | None = None, generation: int = 0) -> str:
    raw = _slot_key(session_id, invocation_id)
    if generation > 0:
        raw = f"{raw}\x00g{generation}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _resource_identity(base: str, generation: int) -> str:
    return base if generation == 0 else f"{base}:g{generation}"


def _release_identity(reservation_id: str) -> str:
    return _key("runner-release", reservation_id)


def _match_generation(identity: str, base: str) -> int | None:
    if identity == base:
        return 0
    prefix = f"{base}:g"
    if not identity.startswith(prefix):
        return None
    suffix = identity[len(prefix):]
    if not suffix or not suffix.isdigit() or suffix.startswith("0"):
        return None
    return int(suffix)


def _resources(slot: PreparedRunnerSlot) -> list[str]:
    values = [
        "runner:" + slot.runner_id, "storage:" + slot.storage_id,
        *("storage:" + item for item in slot.component_ids()),
    ]
    for url in dict.fromkeys(
        filter(None, (slot.endpoint_for(mode) for mode in slot.supported_modes()))
    ):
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
        *, reservation_id: str | None = None, invocation_id: str | None = None,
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
        target_reservation = reservation_id if reservation_id is not None else _reservation_id(session_id, invocation_id)
        try:
            seen_endpoints: set[str] = set()
            for mode in slot.supported_modes():
                if mode not in modes:
                    continue
                url = slot.endpoint_for(mode)
                if url is None:
                    continue
                key = endpoint_key(url)
                if key in seen_endpoints:
                    continue
                seen_endpoints.add(key)
                if await control.assignment(
                    slot, target_reservation, binding, mode=mode, observe=True,
                ):
                    raise PermissionError("The prepared slot is already assigned")
        except (ObservationError, PermissionError, WorkspaceUnavailableError) as exc:
            raise WorkspaceUnavailableError(
                "The prepared runner did not accept the worker control credential"
            ) from exc

    @staticmethod
    def _slot_supports(slot: PreparedRunnerSlot, mode: RunnerMode) -> bool:
        return mode in slot.supported_modes()

    async def _slot_allocation_state(self, db: AsyncSession, slot: PreparedRunnerSlot) -> tuple[bool, dict[str, int]]:
        from sqlalchemy import or_

        resources = _resources(slot)
        clauses = [Event.identity.in_(resources), *(Event.identity.like(f"{res}:g%") for res in resources)]
        events = list(await db.scalars(
            select(Event).where(Event.kind == "runner_reservation", or_(*clauses)),
        ))
        max_gen: dict[str, int] = {}
        reservation_ids: list[str] = []
        free = True
        for event in events:
            matched_res = None
            matched_gen = None
            for res in resources:
                gen = _match_generation(event.identity, res)
                if gen is not None:
                    matched_res, matched_gen = res, gen
                    break
            if matched_res is None or matched_gen is None:
                continue
            prev = max_gen.get(matched_res, -1)
            if matched_gen > prev:
                max_gen[matched_res] = matched_gen
            try:
                record = RunnerAllocation.model_validate_json(self.database.security.unseal(event.content))
            except (ValueError, TypeError, InvalidToken):
                # Legacy or synthetic reservation without a decodable release link stays busy.
                free = False
                continue
            reservation_ids.append(record.reservation_id)
        if free and reservation_ids:
            release_keys = {_release_identity(rid) for rid in reservation_ids}
            released = set(await db.scalars(
                select(Event.identity).where(
                    Event.kind == "runner_release",
                    Event.identity.in_(release_keys),
                ),
            ))
            if released != release_keys:
                free = False
        next_gens = {res: max_gen[res] + 1 if res in max_gen else 0 for res in resources}
        return free, next_gens

    async def _slot_free(self, db: AsyncSession, slot: PreparedRunnerSlot) -> bool:
        free, _next_gens = await self._slot_allocation_state(db, slot)
        return free

    async def _latest_context_event(
        self, db: AsyncSession, session_id: str, invocation_id: str | None = None,
    ) -> tuple[Event | None, int]:
        from sqlalchemy import or_

        base = _context(session_id, invocation_id)
        events = list(await db.scalars(
            select(Event).where(or_(Event.identity == base, Event.identity.like(f"{base}:g%"))),
        ))
        best_event: Event | None = None
        best_gen = -1
        for event in events:
            gen = _match_generation(event.identity, base)
            if gen is not None and gen > best_gen:
                best_event, best_gen = event, gen
        return best_event, best_gen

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
        invocation_id: str | None = None,
    ) -> RunnerAdmission:
        """Check exact identity, image, storage, mode, control access and free capacity."""
        modes = tuple(sorted(set(modes)))
        if not modes:
            return RunnerAdmission(required=False, admissible=True)
        if not self._control_ready(self.database.settings):
            return self._unavailable(required, modes, "runner_unavailable", "The runner control credential is unavailable.")

        if workspace is not None:
            try:
                ref = WORKSPACE_REF.validate_python(workspace)
            except (TypeError, ValueError):
                return self._unavailable(required, modes, "runner_unavailable", "The saved runner reference is invalid.")
            if ref.provider != "runner":
                return self._unavailable(required, modes, "runner_unavailable", "Retained computers cannot execute.")
            if workspace_scope != scope.workspace_key:
                return self._unavailable(required, modes, "wrong_scope", "The saved runner belongs to another workspace scope.")
            try:
                existing = await self._lookup(db, session_id, scope, invocation_id=invocation_id)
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
            existing = await self._lookup(db, session_id, scope, invocation_id=invocation_id)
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

    def _decode(
        self, event: Event, session_id: str, scope: RunnerScope,
        *, invocation_id: str | None = None, generation: int = 0,
    ) -> RunnerAllocation:
        try:
            record = RunnerAllocation.model_validate_json(self.database.security.unseal(event.content))
        except (ValueError, TypeError, InvalidToken) as exc:
            raise WorkspaceUnavailableError("Invalid retained runner reservation") from exc
        if (record.session_id != session_id or record.scope != scope or event.session_id != session_id
                or event.turn_id != record.turn_id
                or record.invocation_id != invocation_id
                or record.generation != generation
                or event.identity != _context_for_gen(session_id, invocation_id, generation)
                or record.reservation_id != _reservation_id_for_gen(session_id, invocation_id, generation)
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
        *, invocation_id: str | None = None,
    ) -> RunnerAllocation | None:
        event, generation = await self._latest_context_event(db, session_id, invocation_id)
        if event is None:
            return None
        expected_rid = _reservation_id_for_gen(session_id, invocation_id, generation)
        released = await db.scalar(select(Event.id).where(
            Event.kind == "runner_release",
            Event.identity == _release_identity(expected_rid),
        ))
        if released is not None:
            return None
        record = self._decode(event, session_id, scope, invocation_id=invocation_id, generation=generation)
        await self._current_context(db, record, authority)
        prepared = await db.scalar(select(Event).where(Event.identity == _key("runner-prepared", record.reservation_id)))
        if prepared is not None:
            if self.database.security.unseal(prepared.content).decode() != record.reservation_id:
                raise WorkspaceUnavailableError("Invalid runner preparation receipt")
            record = record.model_copy(update={"state": "prepared"})
        return record

    async def allocation(
        self, session_id: str, scope: RunnerScope, workspace_id: str, *, db: AsyncSession | None = None,
        authority: RunScope | None = None, invocation_id: str | None = None,
    ) -> RunnerAllocation | None:
        if db is not None:
            record = await self._lookup(db, session_id, scope, authority, invocation_id=invocation_id)
            if record is not None and record.binding.workspace_id != workspace_id:
                raise WorkspaceUnavailableError("Saved runner reference does not match reservation")
            return record
        async with self.database.sessions() as reader:
            record = await self._lookup(reader, session_id, scope, authority, invocation_id=invocation_id)
            if record is not None and record.binding.workspace_id != workspace_id:
                raise WorkspaceUnavailableError("Saved runner reference does not match reservation")
            return record

    async def resolve(
        self, session_id: str, scope: RunnerScope, *, workspace_id: str | None = None,
        allocate: bool = False, db: AsyncSession | None = None, authority: RunScope | None = None,
        modes: tuple[RunnerMode, ...] = ("shell",), invocation_id: str | None = None,
    ) -> RunnerBinding:
        _validate_identifier(session_id, "session")
        if invocation_id is not None:
            _validate_identifier(invocation_id, "invocation")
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
                record = await self._lookup(writer, session_id, scope, authority, invocation_id=invocation_id)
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
                _prev_ctx, prev_gen = await self._latest_context_event(writer, session_id, invocation_id)
                ctx_gen = prev_gen + 1 if prev_gen >= 0 else 0
                reservation_id = _reservation_id_for_gen(session_id, invocation_id, ctx_gen)
                context_identity = _context_for_gen(session_id, invocation_id, ctx_gen)
                for slot in self.database.settings.runner_capacity:
                    if not all(self._slot_supports(slot, mode) for mode in modes):
                        continue
                    free, next_gens = await self._slot_allocation_state(writer, slot)
                    if not free:
                        continue
                    # Managed mode (a configured public readiness projection) commits
                    # no reservation until current readiness, the worker credential
                    # and the exact free slot all accept it; unmanaged mode keeps the
                    # original reservation path.
                    await self._observe_control(
                        slot, session_id, scope, modes,
                        reservation_id=reservation_id, invocation_id=invocation_id,
                    )
                    record = RunnerAllocation(
                        reservation_id=reservation_id, session_id=session_id,
                        scope=scope, slot=slot, binding=slot.identity_for(scope),
                        visibility=authority.visibility, surface=authority.surface,
                        grants_key=authority.grants_key, turn_id=authority.turn_id,
                        invocation_id=invocation_id, generation=ctx_gen,
                    )
                    content = self.database.security.seal(record.model_dump(mode="json"))
                    resource_identities = [_resource_identity(res, next_gens[res]) for res in _resources(slot)]
                    try:
                        async with writer.begin_nested():
                            writer.add_all([Event(session_id=session_id, turn_id=authority.turn_id,
                                                  kind="runner_reservation", identity=identity, content=content)
                                            for identity in [context_identity, *resource_identities]])
                            await writer.flush()
                    except IntegrityError:
                        continue
                    return record.binding
                raise WorkspaceUnavailableError("No prepared runner capacity available")
        if db is None:
            async with self.database.sessions() as reader:
                record = await self._lookup(reader, session_id, scope, authority, invocation_id=invocation_id)
        else:
            record = await self._lookup(db, session_id, scope, authority, invocation_id=invocation_id)
        if record is not None:
            if not all(self._slot_supports(record.slot, mode) for mode in modes):
                raise WorkspaceUnavailableError("The reserved runner does not support the required modes")
            if workspace_id is not None and record.binding.workspace_id != workspace_id:
                raise WorkspaceUnavailableError("Saved runner reference does not match reservation")
            return record.binding
        if workspace_id is not None:
            return self.configured(self.database.settings, scope, workspace_id)
        raise WorkspaceUnavailableError("No runner assigned")

    async def release(
        self, db: AsyncSession, session_id: str, *,
        invocation_id: str | None = None, turn_id: str | None = None,
    ) -> bool:
        """Append an immutable runner_release event so the slot can be reclaimed."""
        _validate_identifier(session_id, "session")
        if invocation_id is not None:
            _validate_identifier(invocation_id, "invocation")
        event, generation = await self._latest_context_event(db, session_id, invocation_id)
        if event is None:
            return False
        try:
            record = RunnerAllocation.model_validate_json(self.database.security.unseal(event.content))
        except (ValueError, TypeError, InvalidToken) as exc:
            raise WorkspaceUnavailableError("Invalid retained runner reservation") from exc
        if (record.session_id != session_id or event.session_id != session_id
                or record.invocation_id != invocation_id
                or record.generation != generation
                or record.reservation_id != _reservation_id_for_gen(session_id, invocation_id, generation)):
            raise WorkspaceUnavailableError("Runner reservation context mismatch")
        identity = _release_identity(record.reservation_id)
        if await db.scalar(select(Event.id).where(Event.kind == "runner_release", Event.identity == identity)) is not None:
            return False
        resolved_turn_id = turn_id if turn_id is not None else record.turn_id
        if not resolved_turn_id:
            raise WorkspaceUnavailableError("Runner release requires a valid turn_id")
        if await db.get(Turn, resolved_turn_id) is None:
            raise WorkspaceUnavailableError("Runner release turn_id does not exist")
        payload = {
            "reservation_id": record.reservation_id,
            "session_id": session_id,
            "invocation_id": invocation_id,
            "generation": generation,
            "runner_id": record.slot.runner_id,
            "storage_id": record.slot.storage_id,
            "resources": _resources(record.slot),
            "released_from_turn_id": record.turn_id,
        }
        try:
            async with db.begin_nested():
                db.add(Event(
                    session_id=session_id,
                    turn_id=resolved_turn_id,
                    kind="runner_release",
                    identity=identity,
                    content=self.database.security.seal(payload),
                ))
                await db.flush()
        except IntegrityError:
            return False
        return True

    async def reclaim(
        self, session_id: str, *, control: Any,
        invocation_id: str | None = None, turn_id: str | None = None,
    ) -> bool:
        """Reset every unique slot endpoint, then emit runner_release only after confirmed unassigned."""
        _validate_identifier(session_id, "session")
        if invocation_id is not None:
            _validate_identifier(invocation_id, "invocation")
        async with self.database.sessions() as db:
            event, generation = await self._latest_context_event(db, session_id, invocation_id)
            if event is None:
                return False
            try:
                record = RunnerAllocation.model_validate_json(self.database.security.unseal(event.content))
            except (ValueError, TypeError, InvalidToken) as exc:
                raise WorkspaceUnavailableError("Invalid retained runner reservation") from exc
            if (record.session_id != session_id or event.session_id != session_id
                    or record.invocation_id != invocation_id
                    or record.generation != generation
                    or record.reservation_id != _reservation_id_for_gen(session_id, invocation_id, generation)):
                raise WorkspaceUnavailableError("Runner reservation context mismatch")
            identity = _release_identity(record.reservation_id)
            if await db.scalar(select(Event.id).where(Event.kind == "runner_release", Event.identity == identity)) is not None:
                return False
            slot = record.slot
        seen_endpoints: set[str] = set()
        targets: list[RunnerMode] = []
        for mode in slot.supported_modes():
            url = slot.endpoint_for(mode)
            if url is None:
                continue
            key = endpoint_key(url)
            if key in seen_endpoints:
                continue
            seen_endpoints.add(key)
            targets.append(mode)
        if not targets:
            raise WorkspaceUnavailableError("Prepared slot has no resettable endpoints")
        for mode in targets:
            result = await control.reset(slot, mode=mode)
            if getattr(result, "status", None) != "unassigned":
                raise WorkspaceUnavailableError("Prepared slot reset did not confirm unassigned state")
        async with self.database.sessions.begin() as db:
            return await self.release(db, session_id, invocation_id=invocation_id, turn_id=turn_id)

    async def record_preparation(self, record: RunnerAllocation) -> None:
        async with self.database.sessions.begin() as db:
            context_identity = _context_for_gen(record.session_id, record.invocation_id, record.generation)
            event = await db.scalar(select(Event).where(Event.identity == context_identity))
            if event is None:
                raise WorkspaceUnavailableError("Runner reservation not found")
            if await db.scalar(select(Event.id).where(
                Event.kind == "runner_release",
                Event.identity == _release_identity(record.reservation_id),
            )) is not None:
                raise WorkspaceUnavailableError("Runner reservation was released")
            saved = self._decode(
                event, record.session_id, record.scope,
                invocation_id=record.invocation_id, generation=record.generation,
            )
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
