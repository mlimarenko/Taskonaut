"""Verified Slack events: route, authorize, prepare once, and admit."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from agentchat.channels.slack.host import SlackHost, SlackHostEvent
from app.slack_format import ASIDE_PREFIXES
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from .contracts import NewMessage
from .inbound_events import InboundEvent
from .models import Session, SlackThread, Turn, User
from .product_identity import ProductPrincipal
from .product_slack_controls import answer
from .product_slack_conversations import SlackConversation, SlackConversations
from .product_slack_models import ProductSlackBinding, SlackTurnSource
from .slack_commands import SlackCommand

if TYPE_CHECKING:
    from .product_slack import ProductSlack


@dataclass(frozen=True)
class SlackMessage:
    event: dict[str, Any]
    source: SlackHostEvent
    origin: dict[str, str]
    prompt: str
    mentioned: bool
    direct: bool
    key: str
    command: SlackCommand | None

    @classmethod
    def parse(cls, payload: dict, event: dict, installed: dict) -> SlackMessage | None:
        host = SlackHost(
            bot_user_id=installed["user_id"], workspace_id=installed["team_id"],
            exclude_prefixes=ASIDE_PREFIXES,
        )
        try:
            normalized = host.normalize_event(payload)
        except ValueError:
            raise HTTPException(400, "Invalid Slack event fields.") from None
        if normalized is None:
            return None
        origin = {
            "instance_id": installed["instance_id"],
            "team_id": normalized["team_id"], "channel_id": normalized["channel_id"],
            "thread_ts": normalized["thread_ts"], "user_id": normalized["user_id"],
            "message_ts": normalized["message_ts"], "event_id": payload["event_id"],
        }
        # Turn request keys are session-local; instance identity is on the binding.
        key = hashlib.sha256(json.dumps([
            origin["team_id"], origin["channel_id"], origin["message_ts"],
        ]).encode()).hexdigest()
        prompt = normalized["text"]
        return cls(
            event, normalized, origin, prompt, mentioned=normalized["mentioned"], direct=normalized["direct"],
            key=key, command=SlackCommand.parse(prompt),
        )

    @property
    def command_name(self) -> str:
        return self.command.name if self.command else ""


@dataclass(frozen=True)
class SlackSubmission:
    body: NewMessage
    uploads: list[str]


class SlackEvents:
    def __init__(self, slack: ProductSlack):
        self.slack = slack
        self.conversations = SlackConversations(slack)

    async def receive(self, payload: dict[str, Any], installed: dict) -> dict[str, Any]:
        settings = self.slack.settings
        if not settings.slack_bot_enabled or not settings.slack_session_users:
            raise HTTPException(403, "Slack chat is disabled.")
        if isinstance(payload.get("event"), dict) and payload["event"].get("subtype") in {
            "message_changed", "message_deleted",
        }:
            from .slack_message_updates import receive_update
            return {"ok": True, "updated": await receive_update(self, payload, installed)}
        event = self._eligible_event(payload, installed)
        if event is None:
            return {"ok": True}
        message = SlackMessage.parse(payload, event, installed)
        await self._automation(payload, event, installed)
        if message is None:
            return {"ok": True}
        if message.origin["channel_id"].startswith("D") and (
            not message.direct or not settings.slack_dm_enabled or not settings.slack_thread_chat_enabled
        ):
            return {"ok": True}
        thread = await self.conversations.find(message.origin)
        if thread is None and not message.mentioned and not message.direct:
            return {"ok": True}
        if not settings.slack_thread_chat_enabled and not message.mentioned:
            return {"ok": True}
        actor, principal = await self.slack.actor(installed, message.origin["user_id"])
        cast(Any, actor).slack_channel_evidence = (
            installed["instance_id"], installed["team_id"], message.origin["channel_id"],
        )
        conversation = await self.conversations.resolve(
            thread, actor, message.origin, installed, mentioned=message.mentioned, command=message.command_name,
        )
        if conversation is None:
            return {"ok": True}
        return await self._admit(message, conversation, actor, principal, installed)

    def _eligible_event(self, payload: dict, installed: dict) -> dict | None:
        event = payload.get("event")
        if payload.get("type") != "event_callback" or not isinstance(event, dict):
            return None
        if event.get("user") is not None and not isinstance(event["user"], str):
            raise HTTPException(400, "Invalid Slack event fields.")
        for key in ("item", "metadata"):
            if event.get(key) is not None and not isinstance(event[key], dict):
                raise HTTPException(400, "Invalid Slack event metadata.")
        user = event.get("user", "")
        from .product_slack import allowed_senders
        allowed = allowed_senders(self.slack.settings)
        if (
            payload.get("team_id") != installed["team_id"] or payload.get("is_ext_shared_channel")
            or event.get("is_ext_shared_channel") or not isinstance(user, str)
            or not ("*" in allowed or user in allowed)
            or event.get("bot_id") or event.get("bot_profile") or user == installed["user_id"]
            or (isinstance(event.get("metadata"), dict)
                and str(event["metadata"].get("event_type", "")).startswith("taskonaut"))
        ):
            return None
        return event

    async def _automation(self, payload: dict, event: dict, installed: dict) -> None:
        automation = getattr(self.slack.runtime, "product_automation_events", None)
        channel = event.get("channel") or (event.get("item") or {}).get("channel") or ""
        event_type = event.get("type")
        if (
            automation is None or event_type not in {"message", "reaction_added"}
            or not isinstance(channel, str) or not channel.startswith(("C", "G"))
            or event.get("channel_type") in {"im", "mpim"}
        ):
            return
        kind = "groups" if channel.startswith("G") else "channels"
        required = {kind + ":read", "reactions:read" if event_type == "reaction_added" else kind + ":history"}
        if required <= set(installed["scopes"]) and await self.slack.automation_channel_allowed(channel, installed):
            await automation.receive_verified(payload, authority=installed["authority"])

    async def _selections(self, actor_id: str, ids: list[str], instance_id: str, *, db=None) -> list[str]:
        """Keep only this Slack installation's grant; never borrow a sibling's.

        A grant carries no instance locator, so the exact instance of every
        selected Slack grant is resolved from current authority first.
        """
        if not ids:
            return []
        grants = await self.slack.connections.resolve_grants(
            actor_id, list(ids), shared_session=True, surface="slack", db=db,
        )
        kept: list[str] = []
        for grant in grants:
            if grant.kind != "slack" or (
                await self.slack.connections.instance_id_for_grant(grant, db=db) == instance_id
            ):
                kept.append(grant.id)
        return kept

    @staticmethod
    def _installation_selection(catalog: list[dict[str, Any]], instance_id: str) -> list[str]:
        """This installation's own grants; the catalog is never a default selection."""
        return [
            row["id"] for row in catalog
            if row["kind"] == "slack" and row["instance_id"] == instance_id
        ]

    @staticmethod
    async def _saved_connections(db, session_id: str) -> list[str] | None:
        """The exact connection selection this thread's computer last saved."""
        saved = await db.scalar(select(Turn.connections).join(
            Session, Session.id == Turn.session_id,
        ).where(
            Turn.session_id == session_id, Turn.preparation.is_not(None),
            Session.workspace.is_not(None),
        ).order_by(Turn.created_at.desc(), Turn.id.desc()).limit(1))
        return json.loads(saved) if saved is not None else None

    async def _selection(self, actor_id: str, installed: dict, thread: SlackThread | None) -> list[str]:
        """A thread continues its saved exact selection; a new one starts bounded.

        This decides only the prepared message. Admission re-resolves the saved
        selection in its own transaction before submitting anything.
        """
        if thread is not None:
            async with self.slack.runtime.database.sessions() as db:
                saved = await self._saved_connections(db, thread.session_id)
            if saved is not None:
                return await self._selections(actor_id, saved, thread.instance_id)
        catalog = await self.slack.connections.catalog(actor_id, shared_session=True, surface="slack")
        return self._installation_selection(catalog, installed["instance_id"])

    async def _prepare(
        self, message: SlackMessage, actor: User, principal: ProductPrincipal, installed: dict,
        *, thread: SlackThread | None = None,
    ) -> SlackSubmission:
        attachments = {"uploads": [], "images": [], "context": ""}
        if message.event.get("files"):
            attachments = await self.slack.files.prepare(actor, principal, message.event, message.origin, installed)
        selections = await self._selection(actor.id, installed, thread)
        body = NewMessage.from_event(InboundEvent(
            source="slack", sender_id=actor.id, deduplication_key=message.key,
            text=message.prompt, model_context=attachments["context"],
            attachments=tuple(attachments["images"]),
            provenance={**message.origin, "files": attachments.get("files", [])},
        ), connections=selections)
        return SlackSubmission(body, attachments["uploads"])

    async def _submit(
        self, actor: User, thread: SlackThread, body: NewMessage, message: SlackMessage,
        uploads: list[str], installed: dict,
    ) -> Turn:
        async def admit() -> Turn:
            async with self.slack.runtime.database.sessions.begin() as db:
                binding = await db.get(ProductSlackBinding, thread.session_id)
                current = await self.slack.installation_in(db, thread.instance_id)
                if (
                    binding is None or not binding.matches_thread(thread)
                    or not binding.matches_installation(current) or not binding.matches_installation(installed)
                ):
                    raise HTTPException(403, "This thread belongs to a changed Slack installation.")
                # Continue the computer's existing account selection, including
                # older bot-only threads. Admission still checks every grant
                # against this sender's current authority and workspace scope.
                saved = await self._saved_connections(db, thread.session_id)
                submission = body.model_copy(update={"connections": await self._selections(
                    actor.id, saved, thread.instance_id, db=db,
                )}) if saved is not None else body
                turn = await self.slack.runtime.database.submit(
                    actor, thread.session_id, submission, db=db,
                )
                source = await db.get(SlackTurnSource, turn.id)
                if source is None:
                    db.add(SlackTurnSource(
                        turn_id=turn.id,
                        instance_id=message.origin["instance_id"],
                        team_id=message.origin["team_id"],
                        channel_id=message.origin["channel_id"],
                        thread_ts=message.origin["thread_ts"],
                        message_ts=message.origin["message_ts"],
                        user_id=message.origin["user_id"],
                    ))
                if uploads:
                    await self.slack.files.bind(db, actor.id, thread.session_id, uploads)
                return turn

        try:
            return await admit()
        except IntegrityError:
            return await admit()

    async def _admit(
        self, message: SlackMessage, conversation: SlackConversation, actor: User,
        principal: ProductPrincipal, installed: dict,
    ) -> dict[str, Any]:
        submission = None if message.command else await self._prepare(
            message, actor, principal, installed, thread=conversation.thread,
        )
        thread = conversation.thread
        if (
            thread is None and conversation.source is None
            and message.command is not None and message.command.name == "status"
        ):
            # Reading status never creates the conversation it reads. An
            # authorized historical source keeps its existing bind path.
            return {"ok": True}
        if thread is None:
            thread = await self.conversations.bind(
                conversation, actor, principal, message.origin, installed, message.prompt,
                submission.body if submission else None,
                wake=message.mentioned or message.command_name == "wake",
                uploads=submission.uploads if submission else [],
            )
            if thread is None:
                return {"ok": True, "review_required": True}
        # File/history reads can take time; recheck existing bindings too, as
        # well as any binding returned by a competing first admission.
        resolved = await self.conversations.existing(
            thread, actor, message.origin, installed, mentioned=message.mentioned, command=message.command_name,
        )
        if resolved is None:
            return {"ok": True}
        binding = resolved.binding
        assert binding is not None
        await self.slack.require_installation(installed)
        if message.command:
            await self._control(message, resolved, actor)
            return {"ok": True}
        assert submission is not None
        if binding.paused:
            await self.slack.set_paused(binding.session_id, False)
        await self._submit(actor, thread, submission.body, message, submission.uploads, installed)
        self.slack.runtime.slack_activity.wake.set()
        self.slack.delivery_wakeup.set()
        return {"ok": True}

    async def _control(self, message: SlackMessage, conversation: SlackConversation, actor: User) -> None:
        command, thread, binding = message.command, conversation.thread, conversation.binding
        assert command is not None and thread is not None and binding is not None
        if command.name in {"stop", "sleep", "wake", "status"}:
            await self.slack.command(actor, thread, binding, command.name, message.key)
        elif command.name in {"answer", "continue"}:
            try:
                resumed = await answer(
                    self.slack, actor, thread, command.argument, continuing=command.name == "continue",
                )
                text = "Your response was received; the task is continuing." if resumed else (
                    "Your response was saved. Complete the remaining question, approval, or secure request, then reply /continue."
                )
            except HTTPException as error:
                if error.status_code >= 500:
                    raise
                text = str(error.detail)
            await self.slack.notice(actor, thread, "answer:" + message.key, text)
        else:
            if command.name == "model" and command.argument in self.slack.runtime.settings.models:
                async with self.slack.runtime.database.sessions.begin() as db:
                    await self.slack.runtime.database.allowed_session(db, thread.session_id, actor)
                    await db.execute(update(Session).where(Session.id == thread.session_id).values(model=command.argument))
                text = f"New messages in this session will use {command.argument}. Running turns keep their model."
            elif command.name == "model":
                text = "Choose an enabled model: " + ", ".join(self.slack.runtime.settings.models)
            elif command.name == "harness":
                text = "This session uses the Pydantic core. Switching to an older engine is unavailable."
            else:
                text = "Slack goal controls are not available on this core yet. Use the Taskonaut session."
            await self.slack.notice(actor, thread, "directive:" + message.key, text)
