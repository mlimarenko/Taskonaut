"""Private conversation ingress for one explicitly bound Botron Telegram flow."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .agent_graph_contracts import GraphReference
from .agent_graph_models import AgentGraphAdmission
from .contracts import NewMessage
from .inbound_events import InboundEvent
from .models import Event, MessageSource, Session, Turn, User
from .presentation import redact
from .product_runs import _latest as latest_run_turn
from .progress import progress_secrets

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .product_identity import ProductIdentityAdapter, ProductPrincipal
    from .runtime import Runtime


_DELIVERY_LIMIT = 4_096
_MAX_BODY = 64 * 1024
_TELEGRAM_ID = 2**52 - 1
_ADMISSION_EVENT = "telegram_admission"
TelegramAccountID = Annotated[int, Field(strict=True, gt=0, le=_TELEGRAM_ID)]
TelegramChatID = Annotated[int, Field(strict=True, ge=-_TELEGRAM_ID, le=_TELEGRAM_ID)]
TelegramMessageID = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
_ORIGIN = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
_OUTPUT = ConfigDict(json_schema_serialization_defaults_required=True)


class TelegramAddress(BaseModel):
    model_config = _ORIGIN

    instance_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    bot_id: TelegramAccountID
    chat_id: TelegramChatID
    topic_id: TelegramMessageID | None
    sender_id: TelegramAccountID

    @model_validator(mode="after")
    def actual_chat(self) -> TelegramAddress:
        if self.chat_id == 0:
            raise ValueError("A Telegram chat ID cannot be zero.")
        return self


class TelegramOrigin(BaseModel):
    model_config = _ORIGIN

    address: TelegramAddress
    message_id: TelegramMessageID

    @property
    def deduplication_key(self) -> str:
        # A redelivery can have another envelope or topic projection. Telegram
        # identifies the original by bot, chat and message, not those fields.
        return hashlib.sha256(
            f"{self.address.bot_id}:{self.address.chat_id}:{self.message_id}".encode()
        ).hexdigest()


class BotronTelegramMessage(BaseModel):
    model_config = _ORIGIN

    origin: TelegramOrigin
    text: str = Field(min_length=1, max_length=_DELIVERY_LIMIT, pattern=r"\S")


class BotronTelegramBinding(BaseModel):
    model_config = _ORIGIN

    address: TelegramAddress
    user_id: str = Field(min_length=1, max_length=512, pattern=r"^\S+$")
    session_id: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    graph: GraphReference


class BotronTelegramSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TASKONAUT_BOTRON_TELEGRAM_", hide_input_in_errors=True,
    )

    binding: BotronTelegramBinding | None = None
    token: SecretStr | None = None

    @model_validator(mode="after")
    def complete_binding(self) -> BotronTelegramSettings:
        if self.binding is None and self.token is None:
            return self
        if self.binding is None or self.token is None or not re.fullmatch(
            r"[A-Za-z0-9_-]{43,128}", self.token.get_secret_value(),
        ):
            raise ValueError("Botron Telegram requires a binding and a dedicated random URL-safe token.")
        return self


class BotronTelegramAdmission(BaseModel):
    model_config = _OUTPUT

    status: Literal["accepted", "duplicate"]
    turn_id: str


class BotronTelegramReply(BaseModel):
    model_config = _OUTPUT

    status: Literal["pending", "ready", "unavailable"]
    turn_id: str
    origin: TelegramOrigin
    text: str | None = None


class BotronTelegram:
    def __init__(
        self, runtime: Runtime, identity: ProductIdentityAdapter,
        binding: BotronTelegramBinding, token: SecretStr,
    ):
        self.runtime = runtime
        self.identity = identity
        self.binding = binding
        self.credential = ("Bearer " + token.get_secret_value()).encode()

    def authenticate(self, request: Request) -> None:
        supplied = request.headers.getlist("authorization")
        if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), self.credential):
            raise HTTPException(401, "Botron authentication is required.")

    def _address(self, origin: TelegramOrigin) -> None:
        if origin.address != self.binding.address:
            raise HTTPException(404, "This Telegram conversation is not bound.")

    async def _principal(self) -> ProductPrincipal:
        principal = await self.identity.current(self.binding.user_id)
        if not principal.individual or principal.role != "member":
            raise HTTPException(403, "The binding requires an active individual member.")
        return principal

    async def _authorize(self, db: AsyncSession, principal: ProductPrincipal) -> User:
        await self.identity.authorize_admission(db, principal.grant)
        # Same lock order as native turn admission: product authority, user,
        # then session. This also serializes admission and reply with revocation.
        await db.scalar(select(User.id).where(User.id == principal.id).with_for_update())
        actor = await self.identity.read_native_user(db, principal)
        session = await db.scalar(
            select(Session).where(Session.id == self.binding.session_id).with_for_update()
        )
        if (
            actor is None or session is None or session.owner_id != actor.id
            or session.surface != "web" or session.visibility != "private"
            or session.archived or session.deleted
        ):
            raise HTTPException(404, "The bound private conversation is unavailable.")
        return actor

    async def _origin(self, db: AsyncSession, turn: Turn) -> TelegramOrigin:
        if (turn.session_id, turn.actor_id) != (self.binding.session_id, self.binding.user_id):
            raise HTTPException(404, "This Telegram message has no matching receipt.")
        source = await db.get(MessageSource, f"user:{turn.id}")
        admission = await db.get(AgentGraphAdmission, turn.id)
        if (
            source is None or source.kind != "telegram" or source.mirror or source.revision != 0
            or admission is None or admission.root_turn_id != turn.id
            or (admission.graph_id, admission.revision) != (self.binding.graph.id, self.binding.graph.revision)
        ):
            raise HTTPException(404, "This Telegram message has no matching receipt.")
        try:
            data = json.loads(self.runtime.security.unseal(source.data))
            stored = TelegramOrigin.model_validate(data["origin"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(404, "This Telegram message has no matching receipt.") from None
        if stored.address != self.binding.address or self._event(stored).request_key != turn.request_key:
            raise HTTPException(404, "This Telegram message has no matching receipt.")
        return stored

    def _event(self, origin: TelegramOrigin, text: str = "") -> InboundEvent:
        return InboundEvent(
            source="telegram", sender_id=self.binding.user_id,
            deduplication_key=origin.deduplication_key, text=text,
            provenance={"origin": origin.model_dump(mode="json")},
        )

    async def admit(self, body: BotronTelegramMessage) -> BotronTelegramAdmission:
        self._address(body.origin)
        principal = await self._principal()
        database = self.runtime.database
        event = self._event(body.origin, body.text)
        message = NewMessage.from_event(event, graph=self.binding.graph, mode="when_idle")
        async with database.sessions.begin() as db:
            actor = await self._authorize(db, principal)
            receipt = await db.scalar(select(Event).where(
                Event.identity == event.request_key, Event.kind == _ADMISSION_EVENT,
            ))
            if receipt is not None:
                turn = await db.get(Turn, receipt.turn_id)
                if turn is None or turn.session_id != self.binding.session_id or turn.actor_id != actor.id:
                    raise HTTPException(409, "This Telegram message belongs to an earlier binding.")
                if await self._origin(db, turn) != body.origin or turn.request_fingerprint != message.request_fingerprint():
                    raise HTTPException(409, "This Telegram message was already admitted with different text.")
                await database._check_product_turn(db, turn, principal.grant)
                return BotronTelegramAdmission(status="duplicate", turn_id=turn.id)
            # Use only an explicitly selected session graph, never the
            # installation default or a graph chosen by the incoming message.
            await database.graphs.lock_selection(db)
            graph, selection, session_selected = await database.graphs.stored_entry(db, self.binding.session_id)
            if not session_selected or graph != self.binding.graph or selection is not None:
                raise HTTPException(409, "Select the bound graph revision in the private conversation.")
            turn = await database.submit(actor, self.binding.session_id, message, db=db)
            if await self._origin(db, turn) != body.origin:
                raise HTTPException(409, "This request key belongs to another message.")
            # Native request keys are session-local. A unique event also
            # rolls back a competing admission across a binding change.
            recorded = await db.scalar(insert(Event).values(
                identity=event.request_key, kind=_ADMISSION_EVENT, turn_id=turn.id,
                session_id=turn.session_id, content=self.runtime.security.seal({}),
            ).on_conflict_do_nothing(index_elements=[Event.identity]).returning(Event.id))
            if recorded is None:
                raise HTTPException(409, "This Telegram message was already admitted.")
            return BotronTelegramAdmission(status="accepted", turn_id=turn.id)

    async def reply(self, turn_id: str) -> BotronTelegramReply:
        principal = await self._principal()
        database = self.runtime.database
        async with database.sessions.begin() as db:
            await self._authorize(db, principal)
            root = await db.get(Turn, turn_id)
            if root is None:
                raise HTTPException(404, "This Telegram message has no matching receipt.")
            stored = await self._origin(db, root)
            receipt = await db.scalar(select(Event.id).where(
                Event.identity == root.request_key, Event.kind == _ADMISSION_EVENT, Event.turn_id == root.id,
            ))
            if receipt is None:
                raise HTTPException(404, "This Telegram message has no matching receipt.")
            await database._check_product_turn(db, root, principal.grant)
            turn = root
            if root.status == "resumed":
                turn = await latest_run_turn(db, root.id)
                if (turn.session_id, turn.actor_id) != (root.session_id, root.actor_id):
                    raise HTTPException(404, "This Telegram message has no matching receipt.")
                await database._check_product_turn(db, turn, principal.grant)
            if turn.status == "completed" and turn.result_accepted is True and turn.result:
                text = redact(self.runtime.security.unseal(turn.result).decode(), progress_secrets(self.runtime, turn))
                if len(text) > _DELIVERY_LIMIT:
                    suffix = "\n[Continued in Taskonaut]"
                    text = text[:_DELIVERY_LIMIT - len(suffix)] + suffix
                if text.strip():
                    return BotronTelegramReply(status="ready", turn_id=root.id, origin=stored, text=text)
            status = "pending" if turn.status in {"queued", "starting", "running", "saving", "waiting"} else "unavailable"
            return BotronTelegramReply(status=status, turn_id=root.id, origin=stored)


def routes(runtime: Runtime, settings: BotronTelegramSettings) -> APIRouter:
    # This server-to-server protocol has no Web SDK consumer.
    router = APIRouter(prefix="/hooks/botron/telegram", include_in_schema=False)
    if runtime.product_identity is None or settings.binding is None or settings.token is None:
        return router
    adapter = BotronTelegram(runtime, runtime.product_identity, settings.binding, settings.token)

    @router.post("/messages", status_code=202)
    async def admit(request: Request, response: Response) -> BotronTelegramAdmission:
        adapter.authenticate(request)
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > _MAX_BODY:
                raise HTTPException(413, "Botron message is too large.")
            data.extend(part)
        try:
            body = BotronTelegramMessage.model_validate_json(data)
        except ValidationError:
            raise HTTPException(422, "Invalid Botron Telegram message.") from None
        admitted = await adapter.admit(body)
        if admitted.status == "duplicate":
            response.status_code = 200
        return admitted

    @router.get("/replies/{turn_id}")
    async def reply(request: Request, turn_id: UUID) -> BotronTelegramReply:
        adapter.authenticate(request)
        return await adapter.reply(str(turn_id))

    return router
