"""Launch inputs belong to one chat instance; each admitted turn reads its own snapshot."""

import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import INTERACTIVE_PARAMETER, GraphReference, LaunchParameters, YouTrackIssueScope
from .agent_graph_models import AgentGraphAdmission, AgentGraphDefault
from .model_catalog import ModelSelection
from .models import Event, Turn
from .security import Security

if TYPE_CHECKING:
    from .contracts import NewMessage
    from .database import Database


_KIND = "process_launch"


class LaunchInputs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    parameters: LaunchParameters = Field(default_factory=dict)
    youtrack_issue: YouTrackIssueScope | None = None


@dataclass(frozen=True)
class ChatInstance:
    graph: GraphReference
    selection: ModelSelection | None
    inputs: LaunchInputs
    connection_ids: tuple[str, ...]
    mission_id: str | None = None

    def check_request(self, body: NewMessage) -> None:
        if (body.graph is not None and body.graph != self.graph
                or body.selection is not None and body.selection != self.selection
                or body.parameters is not None
                or body.youtrack_issue is not None and body.youtrack_issue != self.inputs.youtrack_issue):
            raise HTTPException(409, "Start a new chat to change the process or its launch parameters.")


def _read(security: Security, event: Event) -> LaunchInputs:
    try:
        return LaunchInputs.model_validate_json(security.unseal(event.content))
    except (InvalidToken, ValueError):
        raise HTTPException(409, "The recorded process inputs cannot be read.") from None


async def chat_instance(database: Database, db: AsyncSession, session_id: str) -> ChatInstance | None:
    row = await db.scalar(select(Event).where(Event.identity == f"process-instance:{session_id}"))
    if row is None:
        member = await database.swarms.member(db, session_id)
        return await database.swarms.launch_instance(db, member) if member is not None else None
    admission = await db.get(AgentGraphAdmission, row.turn_id)
    turn = await db.get(Turn, row.turn_id)
    pin = await db.get(AgentGraphDefault, "session:" + session_id)
    if (row.kind != _KIND or row.session_id != session_id or admission is None or turn is None
            or turn.session_id != session_id or admission.root_turn_id != turn.id or pin is None
            or (pin.graph_id, pin.revision) != (admission.graph_id, admission.revision)):
        raise HTTPException(409, "The original process admission is unavailable.")
    return ChatInstance(
        graph=GraphReference(id=admission.graph_id, revision=admission.revision),
        selection=ModelSelection.model_validate_json(pin.selection) if pin.selection else None,
        inputs=_read(database.security, row), connection_ids=tuple(json.loads(turn.connections)),
    )


async def review_instance(
    database: Database, db: AsyncSession, instance: ChatInstance | None, body: NewMessage,
) -> ChatInstance:
    """Use the explicitly selected default for this root without repinning the chat."""
    if (instance is None or instance.mission_id or instance.inputs.youtrack_issue is not None
            or body.graph is None or body.graph.id != instance.graph.id
            or body.graph.revision < instance.graph.revision or body.selection is not None
            or instance.selection is not None or body.parameters is not None or body.youtrack_issue is not None
            or body.graph != await database.graphs.selected(db)):
        raise HTTPException(409, "Select the current default revision of the original process for review.")
    return replace(instance, graph=body.graph)


def record_inputs(
    database: Database, db: AsyncSession, turn: Turn, inputs: LaunchInputs, *, start_instance: bool,
) -> None:
    identity = f"process-instance:{turn.session_id}" if start_instance else f"process-inputs:{turn.id}"
    db.add(Event(
        session_id=turn.session_id, turn_id=turn.id, kind=_KIND, identity=identity,
        content=database.security.seal(inputs.model_dump_json()),
    ))


async def admitted_parameters(database: Database, db: AsyncSession, run_id: str) -> LaunchParameters:
    event = (await db.scalars(select(Event).where(Event.turn_id == run_id, Event.kind == _KIND))).one_or_none()
    if event is not None:
        return _read(database.security, event).parameters
    admission = await db.get(AgentGraphAdmission, run_id)
    if admission is not None and json.loads(admission.manifest).get("parameters"):
        raise HTTPException(409, "The admitted process parameter snapshot is unavailable.")
    return {}


async def questions_allowed(database: Database, db: AsyncSession, run_id: str) -> bool:
    """A pinned false disables ordinary questions, not approval gates."""
    return (await admitted_parameters(database, db, run_id)).get(INTERACTIVE_PARAMETER) is not False
