"""Canonical task state of one conversation, shared by its chat surfaces.

The projection is the one the web UI reads: the session row the UI shows as
``status``, the turn it names as ``active_turn``, and — once settlement leaves
the session idle — the last real work turn, never a control reply. Transport
delivery records are never consulted, and reading uses the same audience and
ACL checks as ``GET /api/sessions/{id}``.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select

from .database import Database
from .models import Turn, User

TASK_TEXT = {
    "idle": "No task is running in this conversation.",
    "queued": "A task is queued in this conversation.",
    "running": "A task is running in this conversation.",
    "waiting": "A task is waiting for your answer.",
    "saving": "A task is finishing and saving its answer.",
    "failed": "The last task failed. Open the conversation for details.",
    "stopped": "The last task was stopped.",
}
LAST_TASK_TEXT = {
    "completed": "The last task completed.",
    "failed": "The last task failed. Open the conversation for details.",
    "stopped": "The last task was stopped.",
}


@dataclass(frozen=True)
class TaskState:
    status: str
    turn_status: str | None
    last_status: str | None = None


async def read(database: Database, user: User, session_id: str) -> TaskState:
    """Read the task record with the web reader's audience and ACL checks."""
    await database.prefetch_session_audiences(user, [session_id])
    async with database.sessions() as db:
        session = await database.allowed_session(db, session_id, user, metadata_only=True)
        turn = await db.get(Turn, session.active_turn) if session.active_turn else None
        last = None if session.active_turn else await db.scalar(select(Turn.status).where(
            Turn.session_id == session_id,
            ~Turn.workflow_id.startswith("taskonaut-slack-control-"),
        ).order_by(Turn.created_at.desc(), Turn.id.desc()).limit(1))
        return TaskState(
            status=session.status, turn_status=turn.status if turn is not None else None,
            last_status=last,
        )


def text(state: TaskState) -> str:
    """One short line about the task itself, never about its delivery."""
    if state.status == "idle" and state.turn_status is None:
        if state.last_status is None:
            return "No task has run in this conversation yet."
        return (
            LAST_TASK_TEXT.get(state.last_status)
            or TASK_TEXT.get(state.last_status)
            or f"The last task state is {state.last_status}."
        )
    line = TASK_TEXT.get(state.status, f"The task state is {state.status}.")
    if state.turn_status and state.turn_status != state.status:
        line += f" Active turn: {state.turn_status}."
    return line
