"""Owner-authenticated HTTPS callback destinations for notification delivery.

A destination is only an authorization record: durable intents and their retry
schedule stay in the existing delivery relations. The signing secret is returned
once at creation, stored sealed, and never listed again. Only its owner can read,
change or revoke it, and every path refuses a non-HTTPS or non-public URL.
"""

from __future__ import annotations

import ipaddress
import secrets
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from .models import User, now
from .notification_models import NotificationDestination

if TYPE_CHECKING:
    from .runtime import Runtime

URL_CHARS = 2048


class NotificationDestinationView(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    id: str
    kind: str
    url: str
    enabled: bool
    created_at: str
    updated_at: str


class NotificationDestinationList(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    destinations: list[NotificationDestinationView]


class NewNotificationDestination(BaseModel):
    url: str = Field(min_length=8, max_length=URL_CHARS)


class NotificationDestinationCreated(NotificationDestinationView):
    # Shown once; recompute nothing from it and never return it again.
    secret: str


class NotificationDestinationUpdate(BaseModel):
    url: str | None = Field(default=None, min_length=8, max_length=URL_CHARS)
    enabled: bool | None = None


class NotificationDestinationRevoked(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    revoked: bool
    suppressed: int


def validate_callback_url(value: str) -> str:
    """Only a public HTTPS endpoint can be a registered callback."""
    value = value.strip()
    if not 8 <= len(value) <= URL_CHARS:
        raise HTTPException(422, "Use a callback URL of at most 2048 characters.")
    parts = urlsplit(value)
    if parts.scheme != "https":
        raise HTTPException(422, "The callback URL must use HTTPS.")
    if parts.username or parts.password or not parts.hostname or parts.fragment:
        raise HTTPException(422, "The callback URL cannot carry credentials or a fragment.")
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise HTTPException(422, "The callback URL must name a public host.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return value
    if not address.is_global:
        raise HTTPException(422, "The callback URL must name a public host.")
    return value


def routes(runtime: Runtime, actor) -> APIRouter:
    service = runtime.product_notifications
    if service is None:
        raise ValueError("Notification routes require the product lifecycle.")
    router = APIRouter(prefix="/api/product/notifications", tags=["notifications"])

    async def owner(request: Request, user: User = Depends(actor)) -> tuple[User, str]:
        principal = getattr(request.state, "product_principal", None)
        if principal is None:
            raise HTTPException(401, "Current product authorization is required.")
        return user, principal.authority_version

    def view(row: NotificationDestination) -> NotificationDestinationView:
        return NotificationDestinationView(
            id=row.id, kind=row.kind, url=row.url, enabled=row.enabled,
            created_at=row.created_at, updated_at=row.updated_at,
        )

    async def owned(db, destination_id: str, user: User) -> NotificationDestination:
        row = await db.scalar(select(NotificationDestination).where(
            NotificationDestination.id == destination_id,
            NotificationDestination.owner_id == user.id,
        ))
        if row is None:
            raise HTTPException(404, "Notification destination not found.")
        return row

    @router.get("/destinations", operation_id="listNotificationDestinations")
    async def list_destinations(identity: tuple[User, str] = Depends(owner)) -> NotificationDestinationList:
        user, _ = identity
        async with runtime.database.sessions() as db:
            rows = list(await db.scalars(select(NotificationDestination).where(
                NotificationDestination.owner_id == user.id,
            ).order_by(NotificationDestination.created_at, NotificationDestination.id)))
        return NotificationDestinationList(destinations=[view(row) for row in rows])

    @router.post("/destinations", operation_id="createNotificationDestination")
    async def create_destination(
        body: NewNotificationDestination, identity: tuple[User, str] = Depends(owner),
    ) -> NotificationDestinationCreated:
        user, authority_version = identity
        url = validate_callback_url(body.url)
        secret = secrets.token_urlsafe(32)
        row = NotificationDestination(
            id=str(uuid4()), owner_id=user.id, kind="callback", url=url,
            secret=runtime.security.seal(secret), authority_version=authority_version,
            enabled=True,
        )
        try:
            async with runtime.database.sessions.begin() as db:
                existing = await db.scalar(select(NotificationDestination.id).where(
                    NotificationDestination.owner_id == user.id,
                    NotificationDestination.url == url,
                ))
                if existing is not None:
                    raise HTTPException(409, "This callback is already registered.")
                db.add(row)
        except IntegrityError:
            raise HTTPException(409, "This callback is already registered.") from None
        return NotificationDestinationCreated(**view(row).model_dump(), secret=secret)

    @router.put("/destinations/{destination_id}", operation_id="updateNotificationDestination")
    async def update_destination(
        destination_id: str, body: NotificationDestinationUpdate,
        identity: tuple[User, str] = Depends(owner),
    ) -> NotificationDestinationView:
        user, _ = identity
        url = validate_callback_url(body.url) if body.url is not None else None
        try:
            async with runtime.database.sessions.begin() as db:
                row = await owned(db, destination_id, user)
                if url is not None:
                    row.url = url
                if body.enabled is not None:
                    row.enabled = body.enabled
                row.updated_at = now()
                await db.flush()
        except IntegrityError:
            raise HTTPException(409, "This callback is already registered.") from None
        if body.enabled is False:
            await service.suppress_destination(destination_id, "destination_disabled")
        async with runtime.database.sessions() as db:
            row = await owned(db, destination_id, user)
        return view(row)

    @router.delete("/destinations/{destination_id}", operation_id="deleteNotificationDestination")
    async def delete_destination(
        destination_id: str, identity: tuple[User, str] = Depends(owner),
    ) -> NotificationDestinationRevoked:
        user, _ = identity
        async with runtime.database.sessions.begin() as db:
            await owned(db, destination_id, user)
        suppressed = await service.suppress_destination(destination_id, "destination_revoked")
        async with runtime.database.sessions.begin() as db:
            await db.execute(delete(NotificationDestination).where(
                NotificationDestination.id == destination_id,
                NotificationDestination.owner_id == user.id,
            ))
        return NotificationDestinationRevoked(revoked=True, suppressed=suppressed)

    return router
