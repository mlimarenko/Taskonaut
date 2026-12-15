"""Idempotent root-run admission and run-scoped control.

A run is the agent-graph root admitted by one native turn; its lineage is every
turn admitted under that root plus the steering inputs that name those turns.
This adapter reuses native admission, cancellation and checkpoint resume instead
of introducing another scheduler or run store. Chat, automation and API callers
therefore keep one admission contract and one authority check.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from .agent_graph_contracts import GraphReference, LaunchParameters
from .artifacts import SOURCE_CAPTURE_PREFIX
from .contracts import NewMessage
from .model_catalog import ModelSelection
from .models import Artifact, Event, Session, Turn, User

if TYPE_CHECKING:
    from .runtime import Runtime

RunAction = Literal["cancel", "resume"]
RunState = Literal[
    "queued", "active", "waiting", "completed", "stopped", "exhausted", "failed", "blocked",
]

ACTIVE = ("starting", "running", "waiting", "steering", "signal_sent", "accepted")
STOPPABLE = ("queued",) + ACTIVE
_RESUME_BYTES = 262_144


class ProductRunCreate(BaseModel):
    """One explicit API admission; a repeated key returns the same native run."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=36)
    request_key: str = Field(min_length=1, max_length=160)
    # Match NewMessage's str.strip(), including the four separators outside Unicode White_Space.
    prompt: str = Field(min_length=1, max_length=500_000, pattern=r"[^\s\u001c-\u001f]")
    graph: GraphReference
    selection: ModelSelection | None = None
    parameters: LaunchParameters | None = None
    connections: list[str] = Field(default_factory=list, max_length=30)


class ProductRunResume(BaseModel):
    request_key: str = Field(min_length=1, max_length=150)
    results: dict[str, Any]


class ProductRunReceipt(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    run_id: str
    turn_id: str
    session_id: str
    request_key: str
    graph: GraphReference
    state: RunState
    created_at: str


class ProductRunStatus(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    run_id: str
    turn_id: str
    session_id: str
    status: str
    state: RunState
    graph: GraphReference | None
    node_id: str | None
    visit: int | None
    deadline: str | None
    created_at: str
    finished_at: str | None
    actions: tuple[RunAction, ...]
    checkpoint: bool


class ProductRunCancel(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    run_id: str
    cancelled: bool
    stopped_turns: int
    awaiting_cancellation: bool


class ProductRunArtifact(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: str
    turn_id: str
    name: str
    media_type: str
    size: int
    created_at: str


class ProductRunArtifacts(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    artifacts: list[ProductRunArtifact]


class ProductRunEvent(BaseModel):
    """An ordered durable run fact; payloads stay in the run's own projection."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    id: int
    turn_id: str
    kind: str
    created_at: str


class ProductRunEvents(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    events: list[ProductRunEvent]
    has_more: bool
    next_after: int | None


def _state(turn: Turn, graph_state: str | None) -> RunState:
    if graph_state in {"completed", "stopped", "exhausted", "blocked"}:
        return cast(RunState, graph_state)
    if turn.status in {"queued", "starting"}:
        return "queued"
    if turn.status in {"running", "steering", "signal_sent", "accepted", "saving"}:
        return "active"
    if turn.status == "waiting":
        return "waiting"
    if turn.status == "completed":
        return "completed"
    if turn.status == "stopped":
        return "stopped"
    if turn.status == "failed":
        return "failed"
    return "active"


async def _root(db, turn_id: str) -> tuple[Turn, str]:
    """Resolve any lineage member to the one admitted root without guessing."""
    from .agent_graph_models import AgentGraphAdmission

    turn = await db.get(Turn, turn_id)
    if turn is None:
        raise HTTPException(404, "Run not found.")
    admission = await db.get(AgentGraphAdmission, turn.id)
    return turn, admission.root_turn_id if admission is not None else turn.id


async def _lineage(db, root: str) -> set[str]:
    from .agent_graph_models import AgentGraphAdmission

    turns = set(await db.scalars(select(AgentGraphAdmission.turn_id).where(
        AgentGraphAdmission.root_turn_id == root,
    )))
    turns.add(root)
    frontier = set(turns)
    while frontier:
        children = set(await db.scalars(select(Turn.id).where(Turn.parent_turn.in_(frontier))))
        frontier = children - turns
        turns |= frontier
    return turns


async def _latest(db, root: str) -> Turn:
    from .agent_graph_models import AgentGraphAdmission

    latest = await db.scalar(
        select(Turn)
        .join(AgentGraphAdmission, AgentGraphAdmission.turn_id == Turn.id, isouter=True)
        .where((AgentGraphAdmission.root_turn_id == root) | (Turn.id == root))
        .order_by(Turn.created_at.desc(), Turn.id.desc())
        .limit(1)
    )
    if latest is None:
        raise HTTPException(404, "Run not found.")
    return latest


def routes(runtime: Runtime, actor) -> APIRouter:
    router = APIRouter(prefix="/api/product/runs")
    database = runtime.database

    @router.post("", status_code=202, operation_id="admitProductRun")
    async def admit(
        body: ProductRunCreate, request: Request, user: User = Depends(actor),
    ) -> ProductRunReceipt:
        async with database.sessions() as db:
            await database.allowed_session(db, body.session_id, user)
        # Keep the stored API key stable; submit binds the receipt to this ingress.
        message = NewMessage(
            prompt=body.prompt,
            request_key=f"api:{body.request_key}",
            graph=body.graph,
            selection=body.selection,
            parameters=body.parameters,
            connections=body.connections,
            mode="when_idle",
        )
        turn = await database.submit(
            user, body.session_id, message,
            received_at=getattr(request.state, "taskonaut_received_at", None),
            entry_source="api",
            require_entry_connection=True,
        )
        async with database.sessions() as db:
            _, root = await _root(db, turn.id)
        return ProductRunReceipt(
            run_id=root, turn_id=turn.id, session_id=turn.session_id,
            request_key=body.request_key, graph=body.graph,
            state=_state(turn, None), created_at=turn.created_at,
        )

    @router.get("/{run_id}", operation_id="getProductRun")
    async def status(run_id: str, user: User = Depends(actor)) -> ProductRunStatus:
        async with database.sessions() as db:
            turn, root = await _root(db, run_id)
            await database.allowed_session(
                db, turn.session_id, user, metadata_only=True,
            )
            current = await _latest(db, root)
            session = await db.get(Session, current.session_id)
            assert session is not None
            from .agent_graph_models import AgentGraphAdmission

            has_graph = await db.get(AgentGraphAdmission, current.id) is not None
            graph_status = await database.graphs.status(db, current.id) if has_graph else None
            checkpoint = bool(
                current.status == "waiting" and session.active_turn == current.id
                and current.preparation is not None
            )
            actions: list[RunAction] = []
            from .swarm_models import SwarmMember

            mission = await db.get(SwarmMember, session.id)
            if (
                current.status in STOPPABLE
                and (mission is None or mission.mission_id == session.id)
                and (
                    await database.same_person(db, user, current.actor_id)
                    or await database.same_person(db, user, session.owner_id)
                    or user.role == "admin"
                )
            ):
                actions.append("cancel")
            if checkpoint and await database.same_person(db, user, current.actor_id):
                actions.append("resume")
            return ProductRunStatus(
                run_id=root, turn_id=current.id, session_id=current.session_id,
                status=current.status,
                state=_state(current, graph_status.state if graph_status else None),
                graph=graph_status.graph if graph_status else None,
                node_id=graph_status.node_id if graph_status else None,
                visit=graph_status.visit if graph_status else None,
                deadline=graph_status.deadline if graph_status else None,
                created_at=current.created_at, finished_at=current.finished_at,
                actions=tuple(actions), checkpoint=checkpoint,
            )

    @router.post("/{run_id}/cancel", status_code=202, operation_id="cancelProductRun")
    async def cancel(run_id: str, user: User = Depends(actor)) -> ProductRunCancel:
        from .workflow_stop import cancel_stopped

        async with database.sessions() as db:
            turn, root = await _root(db, run_id)
            await database.allowed_session(db, turn.session_id, user)
        result = await database.cancel_run(user, root)
        for workflow_id in result.workflow_ids:
            await cancel_stopped(runtime, workflow_id)
        return ProductRunCancel(
            run_id=root, cancelled=bool(result.turn_ids),
            stopped_turns=len(result.turn_ids),
            awaiting_cancellation=bool(result.workflow_ids),
        )

    @router.post("/{run_id}/resume", status_code=202, operation_id="resumeProductRun")
    async def resume(
        run_id: str, body: ProductRunResume, request: Request, user: User = Depends(actor),
    ) -> ProductRunReceipt:
        from .agent_graph_models import AgentGraphAdmission

        encoded = json.dumps(body.results, separators=(",", ":"), ensure_ascii=False)
        if len(encoded.encode()) > _RESUME_BYTES:
            raise HTTPException(413, "The checkpoint answer exceeds the accepted size.")
        async with database.sessions() as db:
            turn, root = await _root(db, run_id)
            await database.allowed_session(db, turn.session_id, user)
            waiting = await db.scalar(
                select(Turn).where(
                    Turn.id.in_(await _lineage(db, root)),
                    Turn.status == "waiting",
                ).order_by(Turn.created_at.desc(), Turn.id.desc()).limit(1)
            )
            if waiting is None or waiting.session_id != turn.session_id:
                raise HTTPException(409, "This run is not waiting at a checkpoint.")
            session = await db.get(Session, waiting.session_id)
            if session is None or session.active_turn != waiting.id:
                raise HTTPException(409, "Another response already resumed this checkpoint.")
            admission = await db.get(AgentGraphAdmission, waiting.id)
            if admission is None:
                raise HTTPException(409, "This checkpoint has no admitted graph revision.")
            graph = GraphReference(id=admission.graph_id, revision=admission.revision)
            session_id = waiting.session_id
            waiting_id = waiting.id
        resumed = await database.resume(
            user, session_id, waiting_id, f"api-resume:{body.request_key}", body.results,
            received_at=getattr(request.state, "taskonaut_received_at", None),
        )
        async with database.sessions() as db:
            _, root = await _root(db, waiting_id)
            resumed_admission = await db.get(AgentGraphAdmission, resumed.id)
            if (
                resumed_admission is None or resumed_admission.root_turn_id != root
                or resumed_admission.graph_id != graph.id or resumed_admission.revision != graph.revision
            ):
                raise HTTPException(409, "The resumed checkpoint changed its admitted graph revision.")
        return ProductRunReceipt(
            run_id=root, turn_id=resumed.id, session_id=resumed.session_id,
            request_key=body.request_key, graph=graph,
            state=_state(resumed, None), created_at=resumed.created_at,
        )

    @router.get("/{run_id}/artifacts", operation_id="listProductRunArtifacts")
    async def artifacts(
        run_id: str, limit: int = Query(100, ge=1, le=200), user: User = Depends(actor),
    ) -> ProductRunArtifacts:
        async with database.sessions() as db:
            turn, root = await _root(db, run_id)
            await database.allowed_session(db, turn.session_id, user, metadata_only=True)
            rows = list(await db.scalars(
                select(Artifact).where(
                    Artifact.turn_id.in_(await _lineage(db, root)),
                    ~Artifact.name.startswith(SOURCE_CAPTURE_PREFIX),
                ).order_by(Artifact.created_at, Artifact.id).limit(limit)
            ))
            return ProductRunArtifacts(artifacts=[
                ProductRunArtifact(
                    id=row.id, turn_id=row.turn_id, name=row.name,
                    media_type=row.media_type, size=row.size, created_at=row.created_at,
                ) for row in rows
            ])

    @router.get("/{run_id}/events", operation_id="listProductRunEvents")
    async def events(
        run_id: str, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
        user: User = Depends(actor),
    ) -> ProductRunEvents:
        async with database.sessions() as db:
            turn, root = await _root(db, run_id)
            await database.allowed_session(db, turn.session_id, user, metadata_only=True)
            rows = list(await db.scalars(
                select(Event).where(
                    Event.turn_id.in_(await _lineage(db, root)), Event.id > after,
                ).order_by(Event.id).limit(limit + 1)
            ))
            has_more = len(rows) > limit
            rows = rows[:limit]
            return ProductRunEvents(
                events=[
                    ProductRunEvent(
                        id=row.id, turn_id=row.turn_id, kind=row.kind, created_at=row.created_at,
                    ) for row in rows
                ],
                has_more=has_more,
                next_after=rows[-1].id if has_more and rows else None,
            )

    return router
