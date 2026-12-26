"""Durable retry receipts for one admitted connector visit."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken
from sqlalchemy import select

from .agent_graph_contracts import ConnectorAttempt, ConnectorRetry, ConnectorRetryPolicy
from .models import Event

if TYPE_CHECKING:
    from .contracts import RunScope

ATTEMPT_EVENT = "graph_connector_attempt"


def schedule(
    policy: ConnectorRetryPolicy, attempt: int, category: str, retry_after: int | None,
    finished: datetime, deadline: datetime,
) -> ConnectorRetry | None:
    if category not in policy.retry_on or attempt >= policy.max_attempts:
        return None
    interval = 0 if attempt == 1 else min(
        policy.max_interval_seconds, policy.initial_interval_seconds * policy.multiplier ** (attempt - 2),
    )
    remaining = (deadline - finished).total_seconds()
    # Leave room for the last probe. A provider minimum must never be shortened.
    probe = min(60, policy.window_seconds / 10)
    if remaining <= probe:
        return None
    delay = max(min(interval, remaining - probe), retry_after or 0)
    if delay >= remaining:
        return None
    return ConnectorRetry(next_attempt=attempt + 1, wake_at=finished + timedelta(seconds=delay), deadline=deadline)


def identity(run: str, visit: int, attempt: int) -> str:
    return f"{ATTEMPT_EVENT}:{run}:{visit}:{attempt}"


def binding(scope: RunScope, input_id: str, fingerprint: str) -> str:
    assert scope.graph is not None
    return hashlib.sha256(json.dumps([
        scope.session_id, scope.turn_id, scope.actor_id, scope.grants_key, scope.authority_id, scope.goal_generation,
        scope.graph.model_dump(mode="json"), input_id, fingerprint,
    ], sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def require_retry(db, database, scope: RunScope, pin: str, attempt: int) -> datetime:
    graph = scope.graph
    assert graph is not None
    key = identity(graph.run_id, graph.visit, attempt - 1)
    row = await db.scalar(select(Event).where(Event.identity == key))
    if (row is None or row.kind != ATTEMPT_EVENT or row.turn_id != graph.run_id
            or row.session_id != scope.session_id):
        raise PermissionError("The previous connector attempt is missing.")
    data = json.loads(database.security.unseal(row.content))
    previous = ConnectorAttempt.model_validate(data["attempt"])
    deadline = datetime.fromisoformat(data["deadline"])
    if (data["identity"] != key or data["binding"] != pin or previous.attempt != attempt - 1
            or previous.outcome != "retry" or previous.retry_at is None
            or not previous.retry_at <= datetime.now(UTC) < deadline):
        raise PermissionError("This connector retry was not authorized.")
    return deadline


async def record(database, scope: RunScope, pin: str, deadline: datetime, attempt: ConnectorAttempt) -> None:
    graph = scope.graph
    assert graph is not None
    key = identity(graph.run_id, graph.visit, attempt.attempt)
    async with database.sessions.begin() as db:
        db.add(Event(
            kind=ATTEMPT_EVENT, session_id=scope.session_id, turn_id=graph.run_id, identity=key,
            content=database.security.seal({
                "identity": key, "binding": pin, "deadline": deadline.isoformat(),
                "attempt": attempt.model_dump(mode="json"),
            }),
        ))


async def history(db, database, run: str, visits) -> dict[int, list[ConnectorAttempt]]:
    attempts: dict[int, list[ConnectorAttempt]] = {}
    ordinals = {v.ordinal for v in visits}
    for row in await db.scalars(select(Event).where(
        Event.turn_id == run, Event.kind == ATTEMPT_EVENT,
    ).order_by(Event.id)):
        try:
            ordinal = int(row.identity.split(":")[-2])
            if ordinal not in ordinals:
                continue
            data = json.loads(database.security.unseal(row.content))
            attempt = ConnectorAttempt.model_validate(data["attempt"])
            if row.identity == data["identity"] == identity(run, ordinal, attempt.attempt):
                attempts.setdefault(ordinal, []).append(attempt)
        except (InvalidToken, KeyError, ValueError, IndexError, TypeError):
            continue
    return attempts
