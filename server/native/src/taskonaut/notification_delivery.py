"""Durable external notification intents over the existing delivery relations.

A terminal or needs-input turn creates one sealed, bounded intent per registered
destination. The callback carries a stable event identity and an HMAC signature,
so a receiver deduplicates at-least-once delivery. A lost acknowledgement retries
only this notification: the turn and its workflow are never replayed. Execution,
result acceptance, retained outputs and notification delivery remain separate
states, and revocation or disabling refuses a destination before its sealed
payload is opened.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import NAMESPACE_URL, uuid5

import httpx
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from .background_stop import pause
from .models import Delivery, DeliverySchedule, Session, Turn, User
from .notification_models import NotificationDestination

if TYPE_CHECKING:
    from .runtime import Runtime

log = logging.getLogger(__name__)

IDENTITY_PREFIX = "notification"
KIND_BY_STATUS = {
    "completed": "completed",
    "failed": "failed",
    "stopped": "stopped",
    "waiting": "input",
}
PublicState = Literal["pending", "sending", "delivered", "failed", "suppressed"]
PublicKind = Literal["completed", "failed", "stopped", "input"]

# One event identity per turn-kind occurrence. Re-staging or a process restart
# reads the same turn row and therefore derives the same identity.
EVENT_NAMESPACE = uuid5(NAMESPACE_URL, "https://piping.space/taskonaut/notification-event/v1")
DELIVERY_NAMESPACE = uuid5(NAMESPACE_URL, "https://piping.space/taskonaut/notification-delivery/v1")

INTENT_LIMIT = 50
DELIVERY_LIMIT = 20
STAGING_AGE_SECONDS = 86400
MAX_ATTEMPTS = 8
BASE_RETRY_SECONDS = 15
MAX_RETRY_SECONDS = 3600
STALE_CLAIM_SECONDS = 30
INTERVAL_SECONDS = 10
SUMMARY_CHARS = 500
TITLE_CHARS = 200
URL_CHARS = 2048
TIMEOUT_SECONDS = 10
SIGNATURE_PREFIX = "sha256="


@dataclass(frozen=True)
class DeliveryState:
    """Presentation data for one notification delivery; never its payload."""

    event_id: str
    kind: PublicKind
    turn_id: str
    destination_id: str
    state: PublicState
    attempts: int
    error_code: str | None


@dataclass(frozen=True)
class _Staged:
    turn: Turn
    session: Session
    destination: NotificationDestination
    kind: str
    event_id: str
    identity: str


def event_identity(turn: Turn, kind: str) -> str:
    """Stable occurrence identity from durable turn fields only."""
    occurrence = turn.finished_at or turn.created_at or ""
    return str(uuid5(EVENT_NAMESPACE, f"{turn.id}:{kind}:{occurrence}"))


def delivery_identity(kind: str, event_id: str, destination_id: str) -> str:
    return f"{IDENTITY_PREFIX}:{kind}:{event_id}:{destination_id}"


def delivery_id(identity: str) -> str:
    return str(uuid5(DELIVERY_NAMESPACE, identity))


def parse_identity(identity: str) -> tuple[str, str, str] | None:
    parts = identity.split(":")
    if len(parts) != 4 or parts[0] != IDENTITY_PREFIX:
        return None
    return parts[1], parts[2], parts[3]


def retry_delay(attempts: int) -> float:
    return min(float(MAX_RETRY_SECONDS), float(BASE_RETRY_SECONDS) * 2 ** max(0, attempts - 1))


def summary_for(turn: Turn, result: str | None) -> str:
    if turn.status == "waiting":
        return "Taskonaut needs your response before continuing."
    if turn.status == "failed":
        return "The turn failed. Open the session for details."
    if turn.status == "stopped":
        return "The turn stopped before completion."
    return (result or "This task completed without a text answer.")[:SUMMARY_CHARS]


def signature(secret: bytes, timestamp: str, body: bytes) -> str:
    return SIGNATURE_PREFIX + hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


class NotificationDeliveryService:
    """Owns intent creation, signed delivery and destination authorization.

    The service never starts or resumes a workflow; it only reads durable turn
    projections and settles notification rows.
    """

    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self.security = runtime.security
        self.identity = getattr(runtime, "product_identity", None)

    # Intents -----------------------------------------------------------------

    async def enqueue(self, *, now_seconds: float | None = None) -> int:
        moment = time.time() if now_seconds is None else now_seconds
        for _ in range(2):
            try:
                return await self._enqueue_once(moment)
            except IntegrityError:
                # Another coordinator staged the same stable identity first.
                continue
        return 0

    async def _enqueue_once(self, moment: float) -> int:
        oldest = _iso(moment - STAGING_AGE_SECONDS)
        async with self.runtime.database.sessions() as db:
            destinations = list(await db.scalars(select(NotificationDestination)))
            if not destinations:
                return 0
            turns = list(await db.scalars(select(Turn).where(
                Turn.status.in_(tuple(KIND_BY_STATUS)),
                Turn.finished_at.is_not(None),
                Turn.finished_at >= oldest,
            ).order_by(Turn.finished_at.desc()).limit(INTENT_LIMIT)))
            staged: list[_Staged] = []
            for turn in turns:
                session = await db.get(Session, turn.session_id)
                if session is None or session.deleted:
                    continue
                kind = KIND_BY_STATUS[turn.status]
                event = event_identity(turn, kind)
                for destination in destinations:
                    # A destination receives only events staged after it was
                    # registered, and only for its own owner's sessions.
                    if (destination.owner_id != session.owner_id or turn.finished_at is None
                            or turn.finished_at < destination.created_at):
                        continue
                    staged.append(_Staged(
                        turn, session, destination, kind, event,
                        delivery_identity(kind, event, destination.id),
                    ))
            if not staged:
                return 0
            known = set(await db.scalars(select(Delivery.identity).where(
                Delivery.identity.in_([item.identity for item in staged]),
            )))
        pending = [item for item in staged if item.identity not in known]
        if not pending:
            return 0
        created = 0
        async with self.runtime.database.sessions.begin() as db:
            existing = set(await db.scalars(select(Delivery.identity).where(
                Delivery.identity.in_([item.identity for item in pending]),
            )))
            for item in pending:
                if item.identity in existing:
                    continue
                row_id = delivery_id(item.identity)
                db.add(Delivery(
                    id=row_id, identity=item.identity, session_id=item.session.id,
                    turn_id=item.turn.id, destination=item.destination.id,
                    content=self.security.seal(self._payload(item, staged_at=moment)),
                ))
                db.add(DeliverySchedule(delivery_id=row_id, next_attempt=0, checked_at=0))
                created += 1
        return created

    def _payload(self, item: _Staged, *, staged_at: float) -> dict[str, Any]:
        turn, session = item.turn, item.session
        result = None
        if turn.result:
            try:
                result = self.security.unseal(turn.result).decode()
            except Exception:  # noqa: BLE001 - a damaged answer only weakens the summary.
                result = None
        base = getattr(self.runtime.settings, "public_url", "").rstrip("/")
        return {
            "event_id": item.event_id, "kind": item.kind, "status": turn.status,
            "session_id": session.id, "turn_id": turn.id,
            "title": (session.title or "")[:TITLE_CHARS],
            "summary": summary_for(turn, result),
            "url": (f"{base}/#{session.id}" if base else f"/#{session.id}")[:URL_CHARS],
            "staged_at": int(staged_at),
        }

    # Delivery ----------------------------------------------------------------

    async def deliver_due(self, client: httpx.AsyncClient, *, now_seconds: float | None = None) -> int:
        moment = time.time() if now_seconds is None else now_seconds
        async with self.runtime.database.sessions() as db:
            rows = list(await db.scalars(select(Delivery).join(
                DeliverySchedule, DeliverySchedule.delivery_id == Delivery.id,
            ).where(
                Delivery.identity.startswith(IDENTITY_PREFIX + ":"),
                Delivery.status.in_(("pending", "sending")),
                DeliverySchedule.next_attempt <= moment,
            ).order_by(DeliverySchedule.checked_at, Delivery.created_at).limit(DELIVERY_LIMIT)))
        sent = 0
        for row in rows:
            if await self.deliver(row, client, now_seconds=moment):
                sent += 1
        return sent

    async def deliver(self, delivery: Delivery, client: httpx.AsyncClient, *, now_seconds: float) -> bool:
        parsed = parse_identity(delivery.identity)
        if parsed is None:
            return False
        kind, event, destination_id = parsed
        if not await self._claim(delivery.id, now_seconds):
            return False
        refusal = await self._refusal(delivery, destination_id)
        if refusal is not None:
            if refusal == "defer":
                await self._reschedule(delivery.id, now_seconds, attempts=_attempts_of(
                    self.security, delivery.receipt), error="authority_unavailable")
            else:
                await self._suppress(delivery.id, refusal)
            return False
        async with self.runtime.database.sessions() as db:
            destination = await db.get(NotificationDestination, destination_id)
            payload = self._unseal_intent(delivery, kind, event) if destination is not None else None
            sealed_secret = destination.secret if destination is not None else None
            url = destination.url if destination is not None else None
        if destination is None:
            await self._suppress(delivery.id, "destination_revoked")
            return False
        if payload is None or sealed_secret is None or url is None:
            await self._suppress(delivery.id, "intent_invalid")
            return False
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        timestamp = str(int(now_seconds))
        headers = {
            "content-type": "application/json",
            "user-agent": "taskonaut-notification/1",
            "x-taskonaut-event": event,
            "x-taskonaut-delivery": delivery.id,
            "x-taskonaut-timestamp": timestamp,
            "x-taskonaut-signature": signature(self.security.unseal(sealed_secret), timestamp, body),
        }
        attempts = _attempts_of(self.security, delivery.receipt) + 1
        try:
            async with client.stream("POST", url, content=body, headers=headers) as response:
                status = response.status_code
        except httpx.HTTPError:
            await self._retry_or_fail(delivery.id, attempts, now_seconds, "callback_unreachable")
            return False
        if 200 <= status < 300:
            await self._settle(delivery.id, "sent", attempts, f"http_{status}")
            return True
        if status in {408, 425, 429} or status >= 500:
            await self._retry_or_fail(delivery.id, attempts, now_seconds, f"http_{status}")
            return False
        await self._settle(delivery.id, "rejected", attempts, f"http_{status}")
        return False

    async def _claim(self, row_id: str, moment: float) -> bool:
        cutoff = _iso(moment - STALE_CLAIM_SECONDS)
        async with self.runtime.database.sessions.begin() as db:
            claimed = await db.scalar(update(Delivery).where(
                Delivery.id == row_id,
                Delivery.status.in_(("pending", "sending")),
                (Delivery.status == "pending") | (Delivery.claimed_at < cutoff),
            ).values(status="sending", claimed_at=_iso(moment)).returning(Delivery.id))
        return claimed is not None

    async def _refusal(self, delivery: Delivery, destination_id: str) -> str | None:
        """Return a suppression reason, ``defer``, or ``None`` when delivery may proceed."""
        async with self.runtime.database.sessions() as db:
            destination = await db.get(NotificationDestination, destination_id)
            if destination is None:
                return "destination_revoked"
            if not destination.enabled:
                return "destination_disabled"
            session = await db.get(Session, delivery.session_id)
            if session is None or session.deleted or session.owner_id != destination.owner_id:
                return "session_unavailable"
            turn = await db.get(Turn, delivery.turn_id)
            if turn is None:
                return "event_unavailable"
            owner = await db.get(User, destination.owner_id)
            if owner is None or not owner.enabled:
                return "owner_disabled"
            owner_id, registered = destination.owner_id, destination.authority_version
        if self.identity is None:
            return None
        try:
            principal = await self.identity.current(owner_id)
        except HTTPException as error:
            return "authority_revoked" if error.status_code in {401, 403} else "defer"
        except Exception:  # noqa: BLE001 - an authority outage defers, never sends.
            return "defer"
        return None if hmac.compare_digest(principal.authority_version, registered) else "authority_changed"

    def _unseal_intent(self, delivery: Delivery, kind: str, event: str) -> dict[str, Any] | None:
        try:
            payload = json.loads(self.security.unseal(delivery.content))
        except Exception:  # noqa: BLE001 - never send an unreadable or foreign payload.
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("event_id") != event or payload.get("kind") != kind:
            return None
        return payload

    async def _settle(self, row_id: str, status: str, attempts: int, code: str) -> None:
        async with self.runtime.database.sessions.begin() as db:
            await db.execute(update(Delivery).where(Delivery.id == row_id).values(
                status=status,
                receipt=self.security.seal({"attempts": attempts, "outcome": code}),
            ))

    async def _retry_or_fail(self, row_id: str, attempts: int, moment: float, code: str) -> None:
        status = "rejected" if attempts >= MAX_ATTEMPTS else "pending"
        async with self.runtime.database.sessions.begin() as db:
            await db.execute(update(Delivery).where(Delivery.id == row_id).values(
                status=status,
                receipt=self.security.seal({"attempts": attempts, "outcome": code}),
            ))
            await db.execute(update(DeliverySchedule).where(
                DeliverySchedule.delivery_id == row_id,
            ).values(next_attempt=moment + retry_delay(attempts), checked_at=moment))

    async def _reschedule(self, row_id: str, moment: float, *, attempts: int, error: str) -> None:
        async with self.runtime.database.sessions.begin() as db:
            await db.execute(update(Delivery).where(Delivery.id == row_id).values(
                status="pending",
                receipt=self.security.seal({"attempts": attempts, "outcome": error}),
            ))
            await db.execute(update(DeliverySchedule).where(
                DeliverySchedule.delivery_id == row_id,
            ).values(next_attempt=moment + retry_delay(attempts + 1), checked_at=moment))

    async def _suppress(self, row_id: str, reason: str) -> None:
        """Refuse the destination and drop its sealed payload; nothing is opened."""
        async with self.runtime.database.sessions.begin() as db:
            await db.execute(update(Delivery).where(Delivery.id == row_id).values(
                status="suppressed", content="",
                receipt=self.security.seal({"reason": reason}),
            ))

    async def suppress_destination(self, destination_id: str, reason: str) -> int:
        """Revoke or disable: pending and sending intents lose their payload."""
        async with self.runtime.database.sessions.begin() as db:
            result = await db.execute(update(Delivery).where(
                Delivery.identity.startswith(IDENTITY_PREFIX + ":"),
                Delivery.destination == destination_id,
                Delivery.status.in_(("pending", "sending", "rejected")),
            ).values(status="suppressed", content="", receipt=self.security.seal({"reason": reason})))
        return getattr(result, "rowcount", 0) or 0

    # Projection --------------------------------------------------------------

    async def states(self, db, session_id: str, *, limit: int = INTENT_LIMIT) -> Sequence[DeliveryState]:
        rows = list(await db.scalars(select(Delivery).where(
            Delivery.session_id == session_id,
            Delivery.identity.startswith(IDENTITY_PREFIX + ":"),
        ).order_by(Delivery.created_at.desc(), Delivery.id).limit(limit)))
        states: list[DeliveryState] = []
        for row in rows:
            parsed = parse_identity(row.identity)
            if parsed is None:
                continue
            kind, event, destination_id = parsed
            attempts, error = _receipt(self.security, row.receipt)
            states.append(DeliveryState(
                event_id=event, kind=cast(PublicKind, kind), turn_id=row.turn_id,
                destination_id=destination_id, state=_public_state(row.status),
                attempts=attempts, error_code=error,
            ))
        return states

    # Background loop ---------------------------------------------------------

    async def watch(self, *, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
                    await self.enqueue()
                    await self.deliver_due(client)
            except asyncio.CancelledError:
                raise
            except Exception:  # A scan failure must not stop the role.
                log.exception("Notification delivery scan failed")
            await pause(INTERVAL_SECONDS, stop)


def _attempts_of(security, sealed: str | None) -> int:
    return _receipt(security, sealed)[0]


def _receipt(security, sealed: str | None) -> tuple[int, str | None]:
    if not sealed:
        return 0, None
    try:
        receipt = json.loads(security.unseal(sealed))
    except Exception:  # noqa: BLE001 - diagnostics only.
        return 0, None
    if not isinstance(receipt, dict):
        return 0, None
    attempts = receipt.get("attempts")
    code = receipt.get("outcome") or receipt.get("reason") or receipt.get("error")
    return (attempts if isinstance(attempts, int) and attempts >= 0 else 0,
            code if isinstance(code, str) else None)


def _public_state(status: str) -> PublicState:
    label = {"sent": "delivered", "rejected": "failed"}.get(status, status)
    if label in {"pending", "sending", "delivered", "failed", "suppressed"}:
        return cast(PublicState, label)
    return "failed"


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()
