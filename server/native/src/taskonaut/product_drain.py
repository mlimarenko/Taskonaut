"""Maintenance control around the existing SDK/Temporal execution owner."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from .agent_graph_models import AgentGraphAdmission
from .inference_usage import InferenceUsage
from .models import ComputerOperation, Effect, Turn, now
from .product_drain_models import (
    BOOTSTRAP_FINGERPRINT,
    ProductDrainReceipt,
    ProductDrainState,
    ProductDrainWorker,
)
from .product_inference import ProductInferenceRequest
from .product_role_authority import ProductRoleAuthority

if TYPE_CHECKING:
    from .agent_graph_contracts import GraphBinding
    from .runtime import Runtime

DRAIN_VERSION = "taskonaut-product-maintenance-v1"
# Included steering inputs are finished; the parent retains its own drain checks.
TERMINAL_TURNS = ("completed", "failed", "stopped", "resumed", "included")
SETTLED_REQUESTS = ("completed", "failed", "not_dispatched")
PLANNED_PREFIX = "planned-drain-v1:"


def planned_worker_id(pid: int, started: str) -> str:
    return hashlib.sha256(f"{PLANNED_PREFIX}{pid}:{started}".encode()).hexdigest()


def planned_pause(state: Any) -> bool:
    return state.paused and state.request_key.startswith(PLANNED_PREFIX)


def request_fingerprint(*, paused, expected_generation, request_key, owner_pid, owner_started,
                        source_policy, worker_policy, native_schema, task_queue):
    return hashlib.sha256(json.dumps({
        "paused": paused, "expected_generation": expected_generation, "request_key": request_key,
        "owner_pid": owner_pid, "owner_started": owner_started, "source_policy": source_policy,
        "worker_policy": worker_policy, "native_schema": native_schema, "task_queue": task_queue,
    }, sort_keys=True).encode()).hexdigest()


class ProductDrainError(RuntimeError):
    """Fixed operator messages; no credentials, content or SQL details."""


async def require_bootstrap_receipt(sessions: Callable[[], AsyncSession]) -> None:
    """Every serving role starts only against the durable maintenance control row."""
    async with sessions() as db:
        if await db.get(ProductDrainState, 1) is None:
            raise ProductDrainError("The maintenance bootstrap receipt is missing.")


async def require_untouched_bootstrap(connection, *, native_schema: str, task_queue: str) -> dict:
    """Assert the exact closed preactivation control state on the caller's transaction."""
    if (not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", native_schema)
            or native_schema in {"public", "information_schema"} or native_schema.startswith("pg_")):
        raise ProductDrainError("The native schema identity is invalid.")
    await connection.execute(text(f'SET LOCAL search_path TO "{native_schema}", pg_catalog'))
    observer = ProductDrainService(
        sessions=cast(Any, lambda: None), authority=lambda: None,
        native_schema=native_schema, task_queue=task_queue,
    )
    async with AsyncSession(bind=connection, expire_on_commit=False) as db:
        status = await observer.observe(db)
    if (
        status["generation"] != 0 or status["request_key"] != "bootstrap"
        or status["request_fingerprint"] != BOOTSTRAP_FINGERPRINT
        or status["state"] != "drained" or any(status["counts"].values())
    ):
        raise ProductDrainError(
            "The installation does not hold the untouched closed preactivation control state."
        )
    return status


@dataclass(frozen=True)
class DrainDecision:
    generation: int
    paused: bool


async def checkpoint_owner(
    db: AsyncSession, turn: Turn, workflow_id: str, graphs, state: ProductDrainState,
) -> Literal["parent"] | GraphBinding | None:
    """Only an admitted, unparked root may have a child finishing a visit."""
    if workflow_id and workflow_id == turn.workflow_id:
        return "parent"
    prefix = f"taskonaut-root-visit:{turn.id}:"
    if not turn.workflow_id or not workflow_id.startswith(prefix):
        return await _subworkflow_owner(db, turn, workflow_id, graphs, state)
    suffix = workflow_id[len(prefix):]
    if not re.fullmatch(r"[1-9][0-9]*", suffix) or len(suffix) > 9:
        return None
    admission = await db.get(AgentGraphAdmission, turn.id)
    if admission is None or admission.root_turn_id != turn.id or graphs is None:
        return None
    if state.paused:
        receipt = await db.get(ProductDrainReceipt, (turn.id, state.generation))
        if (state.generation == 0 or turn.status not in {"starting", "running"}
                or (receipt is not None and receipt.phase == "parked")):
            return None
    try:
        binding, _ = await graphs.binding(db, turn.id, root_visit=int(suffix), dispatch_receipt=True)
    except PermissionError:
        return None
    return binding


async def _subworkflow_owner(
    db: AsyncSession, turn: Turn, workflow_id: str, graphs, state: ProductDrainState,
) -> GraphBinding | None:
    """Resolve an exact active subworkflow invocation, never a prefix alone."""
    prefix = f"taskonaut-subworkflow:{turn.id}:"
    if not workflow_id.startswith(prefix):
        return None
    invocation_id = workflow_id[len(prefix):]
    if not re.fullmatch(r"[0-9a-f]{64}", invocation_id) or graphs is None:
        return None
    from .agent_graph_models import AgentGraphAdmission, AgentGraphInvocation

    admission = await db.get(AgentGraphAdmission, turn.id)
    if admission is None or admission.root_turn_id != turn.id:
        return None
    invocation = await db.get(AgentGraphInvocation, invocation_id)
    if (
        invocation is None or invocation.root_turn_id != turn.id
        or invocation.state not in {"queued", "active"}
    ):
        return None
    if state.paused:
        receipt = await db.get(ProductDrainReceipt, (turn.id, state.generation))
        if (state.generation == 0 or turn.status not in {"starting", "running"}
                or (receipt is not None and receipt.phase == "parked")):
            return None
    try:
        binding, _ = await graphs.binding(db, turn.id, invocation_id=invocation_id)
    except PermissionError:
        return None
    return binding


@dataclass(frozen=True)
class PausePin:
    generation: int
    fingerprint: str
    native_schema: str
    task_queue: str


@asynccontextmanager
async def guard_pause(database_url: str, pin: PausePin, *, allow_workers: bool):
    """Hold the canonical pause row while the caller publishes or mutates."""
    from .postgres import create_engine

    if (not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", pin.native_schema)
            or pin.native_schema in {"public", "information_schema"} or pin.native_schema.startswith("pg_")
            or type(pin.generation) is not int or pin.generation < 0
            or not re.fullmatch(r"[0-9a-f]{64}", pin.fingerprint)):
        raise ProductDrainError("The recorded maintenance pause identity is invalid.")
    engine = create_engine(database_url, connect_args={"server_settings": {
        "search_path": f'"{pin.native_schema}",pg_catalog',
    }})
    try:
        async with engine.begin() as connection:
            # Observation-only service: it reads the pause row, never a session factory.
            observer = ProductDrainService(sessions=cast(Any, lambda: None), authority=lambda: None,
                native_schema=pin.native_schema, task_queue=pin.task_queue)
            yield await observer.observe_locked(connection, pin, allow_workers=allow_workers)
    finally:
        await engine.dispose()


class ProductDrainService:
    def __init__(
        self, *, sessions: Callable[[], async_sessionmaker[AsyncSession]],
        authority: Callable[[], ProductRoleAuthority | None],
        native_schema: str, task_queue: str, maintenance_drain: bool = False, graphs=None,
    ):
        self.sessions, self.authority = sessions, authority
        self.native_schema, self.task_queue = native_schema, task_queue
        self.maintenance_drain = maintenance_drain
        self.graphs = graphs

    def _observation_table(self, model):
        return model.__table__

    @classmethod
    def from_runtime(cls, runtime: Runtime) -> ProductDrainService:
        product, config = runtime.product, runtime.product_config
        if product is None or config is None or config.role == "standalone":
            raise ProductDrainError("Maintenance control requires a distributed product role.")
        return cls(
            sessions=lambda: runtime.database.sessions, authority=lambda: product.authority,
            native_schema=config.native_schema or "", task_queue=config.native_task_queue,
            maintenance_drain=product.settings.maintenance_drain,
            graphs=runtime.database.graphs,
        )

    async def admit(self, db: AsyncSession) -> bool:
        """Caller retains this share lock through queued -> starting admission."""
        row = await db.get(ProductDrainState, 1, with_for_update={"read": True})
        # Only the reviewed v12 migration may create the bootstrap receipt.
        return row is not None and not row.paused

    def _worker_authority(self) -> ProductRoleAuthority:
        authority = self.authority()
        if authority is None or authority.role != "worker":
            raise ProductDrainError("A verified canonical worker owner is required.")
        return authority

    @staticmethod
    def _started(owner: ProductRoleAuthority) -> str:
        return owner.owner_started.astimezone(UTC).isoformat()

    @staticmethod
    async def _live_workers(db: AsyncSession) -> list[ProductDrainWorker]:
        return list(await db.scalars(select(ProductDrainWorker).where(text("""
            EXISTS (
                SELECT 1 FROM pg_stat_activity a
                WHERE a.pid=taskonaut_product_drain_workers.owner_pid
                AND a.backend_start=CAST(taskonaut_product_drain_workers.owner_started AS timestamptz)
            )
        """)).order_by(ProductDrainWorker.registered_at, ProductDrainWorker.id)))

    async def register_worker(self) -> None:
        """Publish intent before SDK polling; an undrained worker never auto-resumes."""
        owner = self._worker_authority()
        started = self._started(owner)
        identity = planned_worker_id(owner.owner_pid, started)
        async with self.sessions().begin() as db:
            state = await db.get(ProductDrainState, 1, with_for_update=True)
            if state is None:
                raise ProductDrainError("The maintenance bootstrap receipt is missing.")
            previous = await db.get(ProductDrainWorker, identity)
            if previous is None:
                db.add(ProductDrainWorker(
                    id=identity, owner_pid=owner.owner_pid, owner_started=started,
                    requested_drain=self.maintenance_drain, source_policy=owner.cluster_policy,
                    worker_policy=owner.role_policy,
                ))
            elif previous.requested_drain != self.maintenance_drain:
                raise ProductDrainError("A live worker cannot change its declared maintenance mode.")
            if self.maintenance_drain and not state.paused:
                self._write_intent(
                    state, owner, paused=True, request_key=f"worker:{identity}",
                    fingerprint=hashlib.sha256(f"worker-pause:{identity}".encode()).hexdigest(),
                )

    @staticmethod
    def _write_intent(
        state: ProductDrainState, owner: ProductRoleAuthority, *,
        paused: bool, request_key: str, fingerprint: str,
    ) -> None:
        state.generation += 1
        state.paused, state.request_key, state.request_fingerprint = paused, request_key, fingerprint
        state.requested_at = now()
        state.owner_pid, state.owner_started = owner.owner_pid, ProductDrainService._started(owner)
        state.source_policy = owner.cluster_policy

    async def request(
        self, *, paused: bool, expected_generation: int, request_key: str,
    ) -> dict:
        """Single CAS intent; an uncertain caller must inspect status before retrying."""
        owner = self._worker_authority()
        if not 1 <= len(request_key) <= 200 or expected_generation < 0:
            raise ProductDrainError("The maintenance intent is invalid.")
        fingerprint = request_fingerprint(paused=paused, expected_generation=expected_generation, request_key=request_key,
            owner_pid=owner.owner_pid, owner_started=self._started(owner), source_policy=owner.cluster_policy,
            worker_policy=owner.role_policy, native_schema=self.native_schema, task_queue=self.task_queue)
        async with self.sessions().begin() as db:
            state = await db.get(ProductDrainState, 1, with_for_update=True)
            if state is None:
                raise ProductDrainError("The maintenance bootstrap receipt is missing.")
            if state.request_key == request_key:
                if state.request_fingerprint != fingerprint:
                    raise ProductDrainError("The maintenance intent identity changed.")
                return self._receipt(state)
            if state.generation != expected_generation:
                raise ProductDrainError("The maintenance generation changed; inspect its receipt.")
            workers = await self._live_workers(db)
            expected = [
                w for w in workers if w.owner_pid == owner.owner_pid
                and w.owner_started == self._started(owner)
                and w.source_policy == owner.cluster_policy and w.worker_policy == owner.role_policy
            ]
            if len(expected) != 1:
                raise ProductDrainError("The expected native worker has not registered.")
            if paused and request_key.startswith(PLANNED_PREFIX) and any(
                w.id != planned_worker_id(w.owner_pid, w.owner_started) for w in workers
            ):
                raise ProductDrainError("A live worker does not support planned maintenance.")
            if not paused:
                if expected[0].requested_drain or any(w.requested_drain for w in workers):
                    raise ProductDrainError("A live maintenance worker has not retired.")
                await self._require_adoption_retired(db)
                counts = await self._counts(db, state)
                if counts["unsafe_turns"] or counts["effects"] or counts["requests"]:
                    raise ProductDrainError("Execution or unknown outcomes still prevent resume.")
            self._write_intent(state, owner, paused=paused, request_key=request_key, fingerprint=fingerprint)
            return self._receipt(state)

    async def _require_adoption_retired(self, db: AsyncSession) -> None:
        # Seal holds this same native pause row FOR SHARE until its role/member
        # capture commits. Resume already holds it FOR UPDATE, so it cannot miss
        # a concurrent seal. No pool or connection is retained through shutdown.
        from .fleet_registry import SCHEMA

        installed = await db.scalar(text("SELECT to_regclass(:table)"), {"table": SCHEMA + ".schema_version"})
        if installed is None:
            return
        live = await db.scalar(text(f"""
            SELECT EXISTS(
                SELECT 1 FROM {SCHEMA}.fleets f
                JOIN {SCHEMA}.roles r ON r.fleet=f.fleet
                JOIN {SCHEMA}.members m
                    ON (m.fleet,m.generation,m.role)=(r.fleet,r.generation,r.role)
                JOIN pg_stat_activity a ON a.pid=m.owner_pid AND a.backend_start=m.owner_started
                WHERE f.native_schema=:schema AND f.task_queue=:queue AND f.enabled
                    AND r.role='worker' AND r.worker_deployment='' AND r.worker_build=''
                    AND r.state IN ('draining','retired') AND m.drain_request=r.drain_request
            )
        """), {"schema": self.native_schema, "queue": self.task_queue})
        if live:
            raise ProductDrainError("The sealed adoption worker has not retired.")

    async def require_checkpoint_retirement(self, request_id: str) -> None:
        """Recheck durable safety immediately before an unversioned poller stops."""
        async with self.sessions().begin() as db:
            state = await db.get(ProductDrainState, 1, with_for_update={"read": True})
            if state is None or not state.paused or state.request_key != request_id:
                raise ProductDrainError("The adoption checkpoint pause changed.")
            counts = await self._counts(db, state)
            if any(counts[key] for key in ("unsafe_turns", "effects", "requests")):
                raise ProductDrainError("The adoption worker still has unsafe work.")

    def _receipt(self, state: Any) -> dict:
        return {
            "protocol": 1, "core": "pydantic-v1", "native_schema": self.native_schema,
            "task_queue": self.task_queue, "generation": state.generation, "paused": state.paused,
            "request_key": state.request_key, "request_fingerprint": state.request_fingerprint,
            "requester": {"pid": state.owner_pid, "backend_start": state.owner_started},
            "source_policy": state.source_policy,
        }

    @staticmethod
    async def _unsettled(
        db: AsyncSession, turn_id: str | None = None, tables=None, *, for_maintenance: bool = False,
    ) -> tuple[int, int]:
        from .failed_action_attempts import failed_action_attempt

        effect, turn, operation, request, usage = tables or tuple(
            model.__table__ for model in (Effect, Turn, ComputerOperation, ProductInferenceRequest, InferenceUsage)
        )
        e, t, o = effect.c, turn.c, operation.c

        ended = failed_action_attempt(e, t)
        if for_maintenance:
            # A resolved continuation is idle, not proof of a successful write.
            parent = turn.alias("parent")
            reviewed = select(t.id).join(parent, parent.c.id == t.parent_turn).where(
                t.status == "included", t.session_id == e.session_id, t.actor_id == e.actor_id,
                parent.c.session_id == t.session_id, parent.c.actor_id == t.actor_id,
                parent.c.status.in_(("completed", "failed", "stopped")),
                parent.c.finished_at.is_not(None),
            )
            ended |= (
                e.state.in_(("reviewed_completed", "reviewed_not_executed"))
                & e.settled_at.is_not(None) & e.resolution.is_not(None) & e.turn_id.in_(reviewed)
            )
        effects = select(func.count()).select_from(effect).where(
            e.state.not_in(["confirmed", "not_dispatched"]),
            or_(
                ~ended,
                # A failed attempt no longer requires human evidence,
                # but its bounded guest operation must finish before maintenance.
                select(o.session_id).where(
                    o.session_id == e.session_id,
                    o.expires_at > time.time(),
                ).exists(),
            ),
        )
        if turn_id is not None:
            effects = effects.where(e.turn_id == turn_id)
        request_count = 0
        for model in (request, usage):
            terminal = SETTLED_REQUESTS
            if for_maintenance:
                terminal += ("unknown",) if model is request else ("interrupted",)
            query = select(func.count()).select_from(model).where(model.c.status.not_in(terminal))
            if turn_id is not None:
                query = query.where(model.c.turn_id == turn_id)
            request_count += (await db.scalar(query)) or 0
        return (await db.scalar(effects)) or 0, request_count

    async def checkpoint(
        self, turn_id: str, *, workflow_id: str, workflow_run_id: str, boundary: str, observe_only: bool = False,
    ) -> DrainDecision:
        async with self.sessions().begin() as db:
            state = await db.get(ProductDrainState, 1, with_for_update={"read": True})
            if state is None:
                return DrainDecision(-1, True)  # Fail closed; no invented bootstrap/park receipt.
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise ProductDrainError("The maintenance checkpoint does not own this turn.")
            owner = await checkpoint_owner(db, turn, workflow_id, self.graphs, state)
            if owner is None:
                raise ProductDrainError("The maintenance checkpoint does not own this turn.")
            if owner != "parent" or observe_only:
                # An active child or a coordinator with outstanding children cannot park the turn.
                return DrainDecision(state.generation, state.paused and not planned_pause(state))
            if not state.paused or planned_pause(state):
                receipts = await db.scalars(select(ProductDrainReceipt).where(
                    ProductDrainReceipt.turn_id == turn_id,
                    ProductDrainReceipt.resumed_generation.is_(None),
                ))
                for receipt in receipts:
                    receipt.resumed_generation, receipt.resumed_at = state.generation, now()
                return DrainDecision(state.generation, False)
            effects, requests = await self._unsettled(db, turn_id)
            await self._park(
                db, turn_id, state.generation, workflow_id=workflow_id, workflow_run_id=workflow_run_id,
                boundary=boundary, phase="blocked" if effects or requests or turn.status == "stopping" else "parked",
            )
            return DrainDecision(state.generation, True)

    @staticmethod
    async def _park(
        db: AsyncSession, turn_id: str, generation: int, *, workflow_id: str,
        workflow_run_id: str, boundary: str, phase: str,
    ) -> None:
        values = {
            "workflow_id": workflow_id, "workflow_run_id": workflow_run_id,
            "boundary": boundary, "phase": phase,
        }
        await db.execute(insert(ProductDrainReceipt).values(
            turn_id=turn_id, generation=generation, **values,
        ).on_conflict_do_update(
            index_elements=[ProductDrainReceipt.turn_id, ProductDrainReceipt.generation], set_=values,
        ))

    async def park_deferred(
        self, turn_id: str, generation: int, *, workflow_id: str, workflow_run_id: str,
    ) -> None:
        """Caller first verifies this exact Temporal run completed with status waiting."""
        async with self.sessions().begin() as db:
            state = await db.get(ProductDrainState, 1, with_for_update={"read": True})
            if state is None or not state.paused or state.generation != generation:
                return
            turn = await db.get(Turn, turn_id, with_for_update=True)
            if (
                turn is None or turn.status != "waiting" or not turn.result_accepted
                or not turn.conversation or turn.workflow_id != workflow_id
            ):
                return
            effects, requests = await self._unsettled(db, turn_id)
            await self._park(
                db, turn_id, generation, workflow_id=workflow_id, workflow_run_id=workflow_run_id,
                boundary="deferred_waiting", phase="blocked" if effects or requests else "parked",
            )

    async def _counts(self, db: AsyncSession, state: Any) -> dict[str, int]:
        turn = self._observation_table(Turn)
        receipt = self._observation_table(ProductDrainReceipt)
        fields = ("id", "session_id", "actor_id", "model", "status", "mode", "parent_turn", "workflow_id",
                  "enqueue_id", "accepted_at", "preparation", "result", "conversation", "deferred_results",
                  "result_accepted", "finished_at", "result_fingerprint", "error", "usage", "connections")
        projection = tuple(turn.c[name] for name in fields)
        turns = (await db.execute(select(*projection).where(turn.c.status.not_in(TERMINAL_TURNS)))).all()
        receipts = (await db.execute(select(
            receipt.c.turn_id, receipt.c.workflow_id, receipt.c.workflow_run_id, receipt.c.boundary,
        ).where(
            receipt.c.generation == state.generation,
            receipt.c.phase == "parked",
            receipt.c.resumed_generation.is_(None),
        ))).all()
        parked = {r.turn_id: r for r in receipts}
        queued = sum(t.status == "queued" for t in turns)
        deferred = {
            t.id for t in turns
            if t.id in parked and parked[t.id].workflow_id == t.workflow_id
            and t.status == "waiting" and bool(t.result_accepted) and bool(t.conversation)
            and bool(parked[t.id].workflow_run_id)
            and parked[t.id].boundary == "deferred_waiting"
        }
        safe = deferred | {
            t.id for t in turns
            if t.id in parked and parked[t.id].workflow_id == t.workflow_id
            and t.status in {"starting", "running", "saving"}
        }
        accepted = [t for t in turns if t.status == "accepted"]
        parents = {
            t.id: t for t in (await db.execute(select(*projection).where(
                turn.c.id.in_(select(turn.c.parent_turn).where(turn.c.status == "accepted")),
            ))).all()
        } if accepted else {}
        # Accepted steering is durably enqueued in its parent's workflow, not
        # dispatched as a separate workflow. Its parent must still prove safety;
        # never invent a checkpoint or make all accepted rows terminal.
        def safe_input(t: Any) -> bool:
            parent = parents.get(t.parent_turn or "")
            if not (
                t.mode == "asap" and t.enqueue_id and t.accepted_at
                and t.preparation is None and t.result is None and t.conversation is None
                and t.deferred_results is None and t.result_accepted is None and t.finished_at is None
                and t.result_fingerprint is None and t.error is None
                and parent is not None and parent.parent_turn is None and parent.workflow_id
                and parent.session_id == t.session_id
                and parent.actor_id == t.actor_id and parent.model == t.model
            ):
                return False
            try:
                usage = json.loads(t.usage)
                connections = (json.loads(t.connections), json.loads(parent.connections))
            except (TypeError, ValueError):
                return False
            if (
                not isinstance(usage, dict) or usage
                or any(not isinstance(ids, list) or not all(isinstance(key, str) for key in ids)
                       for ids in connections)
                or set(connections[0]) != set(connections[1])
            ):
                return False
            # SDK enqueue cannot precede preparation of a live agent run.
            # A deferred-waiting receipt instead proves its exact completed
            # Temporal run and saved result; it does not require preparation.
            return parent.status in {"completed", "failed", "stopped", "resumed"} or (
                parent.id in safe and (parent.status == "waiting" or bool(parent.preparation))
            )

        safe_inputs = sum(safe_input(t) for t in accepted)
        effects, requests = await self._unsettled(db, tables=tuple(
            self._observation_table(model)
            for model in (Effect, Turn, ComputerOperation, ProductInferenceRequest, InferenceUsage)
        ), for_maintenance=True)
        return {
            "queued": queued, "parked": len(safe), "deferred": len(deferred),
            "unfinished": len(turns) - len(deferred),
            "unsafe_turns": len(turns) - queued - len(safe) - safe_inputs,
            "effects": effects, "requests": requests,
        }

    async def status(self) -> dict:
        """Read observations only; never changes intent or settles an effect."""
        async with self.sessions().begin() as db:
            return await self.observe(db)

    async def observe(self, db: AsyncSession) -> dict:
        """Observe using the caller's transaction, including its existing locks."""
        state_table = self._observation_table(ProductDrainState)
        state = (await db.execute(select(*(state_table.c[name] for name in (
            "generation", "paused", "request_key", "request_fingerprint", "owner_pid", "owner_started", "source_policy"
        ))).where(state_table.c.id == 1))).one_or_none()
        if state is None:
            raise ProductDrainError("The maintenance bootstrap receipt is missing.")
        counts = await self._counts(db, state)
        worker = self._observation_table(ProductDrainWorker)
        worker_name = cast(Any, worker).fullname
        workers = (await db.execute(select(*(worker.c[name] for name in (
            "id", "owner_pid", "owner_started", "requested_drain", "source_policy", "worker_policy"
        ))).where(text(f'''EXISTS (SELECT 1 FROM pg_stat_activity a
            WHERE a.pid={worker_name}.owner_pid
            AND a.backend_start=CAST({worker_name}.owner_started AS timestamptz))'''))
            .order_by(worker.c.registered_at, worker.c.id))).all()
        return {
            **self._receipt(state), "counts": counts,
            "state": ("running" if not state.paused else
                      "draining" if counts["unsafe_turns"] or counts["effects"] or counts["requests"]
                      or (planned_pause(state) and (counts["parked"] != counts["deferred"] or any(
                          w.id != planned_worker_id(w.owner_pid, w.owner_started) for w in workers
                      ))) else "drained"),
            "workers": [{"pid": w.owner_pid, "backend_start": w.owner_started,
                         "maintenance_drain": w.requested_drain, "source_policy": w.source_policy,
                         "worker_policy": w.worker_policy} for w in workers],
        }

    async def observe_locked(self, connection, pin: PausePin, *, allow_workers: bool) -> dict:
        """Hold the pause row through the caller's mutation or state publication."""
        state = self._observation_table(ProductDrainState)
        row = (await connection.execute(select(state.c.generation, state.c.paused, state.c.request_fingerprint)
                                        .where(state.c.id == 1).with_for_update(read=True))).one_or_none()
        if row is None or tuple(row) != (pin.generation, True, pin.fingerprint):
            raise ProductDrainError("The recorded maintenance pause changed.")
        async with AsyncSession(bind=connection, expire_on_commit=False) as db:
            status = await self.observe(db)
        if (status["state"] != "drained" or not status["paused"] or status["generation"] != pin.generation
                or status["request_fingerprint"] != pin.fingerprint or (status["workers"] and not allow_workers)):
            raise ProductDrainError("The recorded maintenance pause is not safely drained.")
        return status

    async def notify(self, runtime: Runtime) -> None:
        """Wake existing workflow waits; Temporal remains the execution owner."""
        from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError
        from temporalio.service import RPCError

        async with self.sessions().begin() as db:
            state = await db.get(ProductDrainState, 1)
            if state is None:
                return
            generation, paused = state.generation, state.paused
            turns = list(await db.scalars(select(Turn).where(
                Turn.status.in_(["starting", "running", "saving", "waiting"]),
            ).order_by(Turn.created_at, Turn.id).limit(100)))
            receipts = {
                r.turn_id: r for r in await db.scalars(select(ProductDrainReceipt).where(
                    ProductDrainReceipt.turn_id.in_([t.id for t in turns]),
                    ProductDrainReceipt.resumed_generation.is_(None),
                ).order_by(ProductDrainReceipt.generation))
            } if turns else {}
        client = await runtime.connect()
        for turn in turns:
            row = receipts.get(turn.id)
            if paused and row is not None and row.generation == generation and row.phase == "parked":
                continue
            if not paused and row is None:
                continue
            try:
                handle = client.get_workflow_handle(turn.workflow_id)
                if turn.status == "waiting":
                    if not paused:
                        continue  # User input, not maintenance, resumes deferred SDK requests.
                    description = await handle.describe()
                    if description.status != WorkflowExecutionStatus.COMPLETED:
                        continue
                    result = await client.get_workflow_handle(
                        turn.workflow_id, run_id=description.run_id,
                    ).result(follow_runs=False)
                    if (
                        isinstance(result, dict) and result.get("turn_id") == turn.id
                        and result.get("status") == "waiting"
                    ):
                        await self.park_deferred(
                            turn.id, generation, workflow_id=turn.workflow_id,
                            workflow_run_id=description.run_id,
                        )
                    continue
                if paused and row is not None and row.generation == generation and row.phase == "blocked":
                    async with self.sessions().begin() as db:
                        if any(await self._unsettled(db, turn.id)):
                            continue
                await handle.signal("maintenance_changed", generation)
            except (RPCError, WorkflowFailureError):
                pass  # Startup/terminal race; the dispatcher retains the durable intent.


@activity.defn(name="taskonaut_product_drain_checkpoint_v1")
async def drain_checkpoint(turn_id: str, boundary: str, observe_only: bool = False) -> DrainDecision:
    from .runtime import current

    service = getattr(current(), "product_drain", None)
    if service is None:
        return DrainDecision(0, False)  # Standalone/test contexts have no release controller.
    info = activity.info()
    return await service.checkpoint(
        turn_id, workflow_id=info.workflow_id or "", workflow_run_id=info.workflow_run_id or "",
        boundary=boundary, observe_only=observe_only,
    )


def main() -> None:
    from .product_drain_cli import main as command
    command()


if __name__ == "__main__":
    main()
