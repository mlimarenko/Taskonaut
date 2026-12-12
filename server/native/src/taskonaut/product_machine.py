"""Explicit execution delegation for a supported non-admin machine principal.

A short-lived RFC 9068 access token authenticates one machine caller. Durable
execution may outlive that token only through an immutable delegation row that
names the principal, workflow, revision, targets, operations and output
readership, with a monotonic epoch and a finite deadline. Admission freezes the
minimum of the delegation, requested and root deadlines; a later token never
rebinds or extends the original admitted authority.
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import ProductTurnAuthority, Session, Turn
from .product_identity import ProductPrincipal
from .product_machine_models import (
    ProductExecutionDelegation,
    ProductExecutionDelegationRevocation,
)

OPERATIONS = frozenset({"create", "resume", "read", "notify"})
READERSHIP = frozenset({"none", "outputs"})


class MachineOutputDenied(HTTPException):
    """A single session is no longer readable, not a denial of the entire request."""

    def __init__(self) -> None:
        super().__init__(403, "The admitted execution authority no longer permits this output.")


@dataclass(frozen=True)
class ExecutionDelegation:
    id: str
    principal_id: str
    workflow_id: str
    revision: int
    targets: tuple[str, ...]
    operations: frozenset[str]
    readership: str
    epoch: int
    deadline: datetime
    created_at: str

    @classmethod
    def load(cls, row: ProductExecutionDelegation) -> ExecutionDelegation:
        try:
            raw_targets = json.loads(row.targets)
            raw_operations = json.loads(row.operations)
            if not isinstance(raw_targets, list) or not isinstance(raw_operations, list):
                raise TypeError("The execution delegation payload has the wrong type.")
            targets, operations = tuple(raw_targets), frozenset(raw_operations)
        except (TypeError, ValueError):
            raise ValueError("The execution delegation is malformed.") from None
        if (
            not targets or len(targets) > 32
            or any(not isinstance(item, str) or not item or len(item) > 64 for item in targets)
            or not operations <= OPERATIONS or not operations
            or row.readership not in READERSHIP or row.epoch < 1
        ):
            raise ValueError("The execution delegation is malformed.")
        return cls(
            id=row.id, principal_id=row.principal_id, workflow_id=row.workflow_id,
            revision=row.revision, targets=targets, operations=operations,
            readership=row.readership, epoch=row.epoch,
            deadline=_deadline(row.deadline), created_at=row.created_at,
        )


@dataclass(frozen=True)
class FrozenAuthority:
    """The exact authority admitted for one turn; persisted, never recomputed."""

    deadline: str
    delegation_id: str | None
    delegation_epoch: int | None


def _deadline(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("The execution deadline is not an ISO timestamp.") from None
    if parsed.tzinfo is None:
        raise ValueError("The execution deadline requires an explicit timezone.")
    return parsed.astimezone(UTC)


def _stamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("The execution deadline requires an explicit timezone.")
    return value.astimezone(UTC).isoformat()


def _encode(values: tuple[str, ...] | frozenset[str]) -> str:
    return json.dumps(sorted(set(values)), separators=(",", ":"))


def new_delegation_id() -> str:
    return secrets.token_hex(32)


async def create(
    db: AsyncSession, *,
    principal_id: str,
    workflow_id: str,
    revision: int,
    targets: tuple[str, ...],
    operations: frozenset[str],
    readership: str,
    deadline: datetime,
) -> ExecutionDelegation:
    """Create one immutable delegation. Only a reviewed administrator calls this."""
    if (
        re.fullmatch(r"machine:[0-9a-f]{64}", principal_id) is None
        or not workflow_id or len(workflow_id) > 100
        or revision < 0 or not targets or len(targets) > 32
        or any(not item or len(item) > 64 for item in targets)
        or not operations or not operations <= OPERATIONS or readership not in READERSHIP
    ):
        raise ValueError("The execution delegation is invalid.")
    if _deadline(_stamp(deadline)) <= datetime.now(UTC):
        raise ValueError("The execution delegation deadline must be in the future.")
    row = ProductExecutionDelegation(
        id=new_delegation_id(), principal_id=principal_id, workflow_id=workflow_id,
        revision=revision, targets=_encode(targets), operations=_encode(operations),
        readership=readership, epoch=1, deadline=_stamp(deadline),
    )
    db.add(row)
    await db.flush()
    return ExecutionDelegation.load(row)


async def current_epoch(db: AsyncSession, delegation_id: str) -> int:
    """The monotonic revocation epoch; only appends can raise it."""
    delegation = await db.get(ProductExecutionDelegation, delegation_id)
    if delegation is None:
        raise HTTPException(403, "The execution delegation is unavailable.")
    revoked = await db.scalar(
        select(ProductExecutionDelegationRevocation.epoch).where(
            ProductExecutionDelegationRevocation.delegation_id == delegation_id,
        ).order_by(ProductExecutionDelegationRevocation.epoch.desc()).limit(1)
    )
    return max(delegation.epoch, revoked or 0)


async def revoke(db: AsyncSession, delegation_id: str, *, reason: str) -> int:
    """Append the next epoch. A revoked delegation can never be revived."""
    delegation = await db.get(ProductExecutionDelegation, delegation_id, with_for_update=True)
    if delegation is None:
        raise ValueError("Unknown execution delegation.")
    epoch = await current_epoch(db, delegation_id) + 1
    db.add(ProductExecutionDelegationRevocation(
        delegation_id=delegation_id, epoch=epoch, reason=reason[:200] or "revoked",
    ))
    await db.flush()
    return epoch


async def admit(
    db: AsyncSession, principal: ProductPrincipal, *,
    actor_id: str,
    session_id: str,
    workflow_id: str,
    revision: int,
    requested_deadline: datetime | None,
    delegation_id: str | None,
) -> FrozenAuthority:
    """Freeze the minimum allowed deadline before the turn authority is stored."""
    if not principal.machine or actor_id != principal.id or not principal.token_deadline:
        raise HTTPException(403, "A machine principal with a live access token is required.")
    token_deadline = _deadline(principal.token_deadline)
    now = datetime.now(UTC)
    if now >= token_deadline:
        raise HTTPException(401, "The machine access token expired.")
    if delegation_id is None:
        deadline = min(token_deadline, requested_deadline or token_deadline)
        return FrozenAuthority(_stamp(deadline), None, None)
    delegation = await _live_delegation(
        db, delegation_id, principal_id=principal.id, workflow_id=workflow_id,
        revision=revision, session_id=session_id, operation="create", now=now,
    )
    epoch = await current_epoch(db, delegation.id)
    if epoch > delegation.epoch:
        raise HTTPException(403, "The execution delegation was revoked.")
    # The delegation is the explicit permission to outlive the caller's access
    # token. The token authenticates this admission, and the frozen authority is
    # bounded by the delegation, requested work and the root's own deadline.
    deadline = min(delegation.deadline, requested_deadline or delegation.deadline)
    if now >= deadline:
        raise HTTPException(403, "The admitted execution deadline has already passed.")
    return FrozenAuthority(_stamp(deadline), delegation.id, epoch)


async def _live_delegation(
    db: AsyncSession, delegation_id: str, *,
    principal_id: str, workflow_id: str, revision: int, session_id: str,
    operation: str, now: datetime,
) -> ExecutionDelegation:
    row = await db.get(ProductExecutionDelegation, delegation_id)
    if row is None:
        raise HTTPException(403, "The execution delegation is unavailable.")
    try:
        delegation = ExecutionDelegation.load(row)
    except ValueError:
        raise HTTPException(403, "The execution delegation is invalid.") from None
    if delegation.principal_id != principal_id:
        raise HTTPException(403, "The execution delegation belongs to another principal.")
    if now >= delegation.deadline:
        raise HTTPException(403, "The execution delegation deadline has passed.")
    if delegation.workflow_id != workflow_id or delegation.revision != revision:
        raise HTTPException(403, "The execution delegation does not cover this workflow revision.")
    if session_id not in delegation.targets:
        raise HTTPException(403, "The execution delegation does not cover this target.")
    if operation not in delegation.operations:
        raise HTTPException(403, "The execution delegation does not cover this operation.")
    return delegation


async def require(
    db: AsyncSession, binding: ProductTurnAuthority, *, operation: str,
) -> None:
    """Check a saved admission at an action, resume, read or delivery boundary."""
    if not binding.deadline:
        return
    now = datetime.now(UTC)
    try:
        deadline = _deadline(binding.deadline)
    except ValueError:
        raise HTTPException(403, "The admitted execution deadline is invalid.") from None
    if now >= deadline:
        raise HTTPException(403, "The admitted execution authority has expired.")
    if binding.delegation_id is None:
        return
    row = await db.get(ProductExecutionDelegation, binding.delegation_id)
    if row is None or binding.delegation_epoch is None:
        raise HTTPException(403, "The execution delegation is unavailable.")
    try:
        delegation = ExecutionDelegation.load(row)
    except ValueError:
        raise HTTPException(403, "The execution delegation is invalid.") from None
    if delegation.principal_id != binding.actor_id:
        raise HTTPException(403, "The execution delegation belongs to another principal.")
    if await current_epoch(db, delegation.id) > binding.delegation_epoch:
        raise HTTPException(403, "The execution delegation was revoked.")
    if operation not in delegation.operations:
        raise HTTPException(403, "The execution delegation does not cover this operation.")
    if operation == "read" and delegation.readership != "outputs":
        raise HTTPException(403, "The execution delegation does not allow output reads.")


async def live_sessions(
    db: AsyncSession, principal_id: str, session_ids: list[str],
) -> set[str]:
    """Sessions whose machine output is still readable by an admitted authority."""
    if not session_ids:
        return set()
    rows = (await db.execute(
        select(ProductTurnAuthority, Turn.session_id)
        .join(Turn, Turn.id == ProductTurnAuthority.turn_id)
        .join(Session, Session.id == Turn.session_id)
        .where(
            Turn.session_id.in_(session_ids),
            Session.owner_id == principal_id,
            ProductTurnAuthority.actor_id == principal_id,
        )
    )).all()
    protected = {session_id for _, session_id in rows}
    live: set[str] = set()
    for binding, session_id in rows:
        try:
            await require(db, binding, operation="read")
        except HTTPException:
            continue
        live.add(session_id)
    return live | (set(session_ids) - protected)
