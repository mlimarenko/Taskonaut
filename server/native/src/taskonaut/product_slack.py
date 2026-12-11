"""Signed canonical Slack ingress around native admission and durable delivery.

The API only verifies/persists hooks. Parent CoordinatorHandoff owns HookInbox
and delivery pump lifetimes, including drain. This module elects no coordinator
and starts no old agent runtime. Existing source Slack rows remain historical.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import re
import time
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx
from agentchat.channels.slack.rendering import message_request
from agentchat.models import RichReply
from app.db import database as source_database
from app.slack_format import ID, STAMP
from fastapi import APIRouter, HTTPException, Request
from pydantic_ai import ConversationTypeAdapter
from sqlalchemy import String, cast, func, select, update
from sqlalchemy.exc import IntegrityError

from .acceptance_evidence import delivery_artifact_bytes
from .artifacts import SOURCE_CAPTURE_PREFIX
from .background_stop import finish, pause
from .failure_report import FailureReport
from .links import session_url
from .models import (
    Artifact,
    Delivery,
    DeliverySchedule,
    Message,
    MessageSource,
    ProductTurnAuthority,
    Session,
    SlackThread,
    Turn,
    User,
    new_id,
    now,
)
from .product_connections import ProductConnections
from .product_identity import ProductGrant, ProductPrincipal
from .product_slack_events import SlackEvents
from .product_slack_files import ProductSlackFiles
from .product_slack_installation import (
    SlackInstallationUnavailable,
    ingress_installation,
    resolved_instance,
    selector_identities,
    selector_rows,
    signed_selector,
    verified_identity,
)
from .product_slack_installation import (
    installation as read_installation,
)
from .product_slack_installation import (
    snapshot as installation_snapshot,
)
from .product_slack_models import ProductSlackBinding
from .slack_control import control_turn
from .slack_file_delivery import SlackFileDelivery
from .slack_messages import navigation_action, pr_cards, thread_message
from .slack_questions import CHOICE_ACTION, SUBMIT_ACTION, SlackQuestions

if TYPE_CHECKING:
    from .product_identity import ProductIdentityAdapter
    from .runtime import Runtime

logger = logging.getLogger(__name__)
DELIVERY_POLL_SECONDS = 3.0
MIN_DELIVERY_INTERVAL = 1.0


def interaction_key(action: dict[str, Any], message_ts: str) -> str:
    action_ts = action.get("action_ts")
    return action_ts if isinstance(action_ts, str) and action_ts else message_ts


def allowed_senders(settings) -> set[str]:
    """The exact parsed ``slack_session_users`` set shared by the chat intake."""
    return {value.strip() for value in settings.slack_session_users.split(",")}


class ProductSlackAuthority:
    """Narrow identity hook for source users enrolled by signed Slack intake.

    Parent wires ``identity.slack_authority`` and delegates only row.kind=slack
    from _current. Browser authenticate still rejects the method. The canonical
    writer lock and native enabled/auth_version controls remain with identity.
    """

    def __init__(self, identity: ProductIdentityAdapter):
        self.identity = identity

    async def current(self, db: Any, row: Any, controls: tuple[bool, int]) -> ProductPrincipal:
        identity, settings = self.identity, self.identity.settings
        instance_id, team, user = (row.get(key) for key in ("slack_instance_id", "slack_team_id", "slack_user_id"))
        if not instance_id or not all(isinstance(value, str) and ID.fullmatch(value) for value in (team, user)):
            raise HTTPException(401, "Invalid canonical Slack identity.")
        allowed = allowed_senders(settings)
        if (
            not controls[0] or not settings.slack_bot_enabled or not settings.slack_signing_secret
            or not ("*" in allowed or user in allowed)
        ):
            raise HTTPException(403, "This Slack sender is no longer authorized.")
        from app.connector_errors import ConnectorError

        try:
            bot = await installation_snapshot(db, identity.schema, identity.legacy_security, settings, instance_id)
        except (SlackInstallationUnavailable, ConnectorError):
            raise HTTPException(403, "The Slack bot connection is unavailable.") from None
        if bot["team_id"] != team:
            raise HTTPException(403, "The Slack workspace changed.")
        if any(row.get(key) for key in ("profile_conflict", "disabled", "disabled_at", "deleted_at", "revoked_at")):
            raise HTTPException(403, "The Slack account requires review.")
        if row.get("link_status") in {"ineligible", "email_changed", "review"}:
            raise HTTPException(403, "The Slack identity is no longer eligible.")
        email = row.get("email", "") or ""
        if settings.organization_allowed_emails and (
            not row.get("profile_eligible") or not settings.organization_identity_allowed(email)
        ):
            raise HTTPException(403, "This Slack sender is outside the exact organization email policy.")
        # A verified Slack sender is a member, not an administrator merely
        # because its profile/email happens to match a web administrator.
        state = {
            "id": row["id"], "created_at": row["created_at"],
            "organization_policy": identity.legacy_security.oidc_policy(),
            "connection": bot["epoch"],
            "bot_user_id": bot.get("user_id"), "team": team,
            "native_auth_version": controls[1], "allowed_users": sorted(allowed),
            "enabled": settings.slack_bot_enabled, "thread_chat": settings.slack_thread_chat_enabled,
            "dm": settings.slack_dm_enabled,
            "read_only": bot["read_only"],
            "signature_version": hashlib.sha256(settings.slack_signing_secret.encode()).hexdigest(),
            "profile": {key: row.get(key) for key in (
                "email", "linked_user_id", "profile_eligible", "profile_conflict", "link_status",
            )},
        }
        revision = hmac.new(
            identity.legacy_security.secret.encode(), json.dumps(state, sort_keys=True).encode(), hashlib.sha256,
        ).hexdigest()
        return ProductPrincipal(
            id=row["id"], kind="slack", method="slack", email=email, name=row["name"] or user,
            role="member", enabled=True, authority_version=revision,
            linked_user_id=row.get("linked_user_id"),
            account_created_at=row["created_at"], native_auth_version=controls[1],
        )


class ProductSlack:
    """Compose intake services with shared identity and durable Slack delivery."""

    def __init__(self, runtime: Runtime):
        from app.coordinator_handoff import HookInbox

        self.runtime = runtime
        product = runtime.product
        assert product is not None
        self.product = product
        self.store, self.settings = product.store_proxy, product.settings
        connections = getattr(runtime, "product_connections", None)
        if connections is None:
            raise RuntimeError("Product Slack requires canonical connection services.")
        self.connections: ProductConnections = connections
        self.connectors = self.connections.connectors
        self.files = ProductSlackFiles(self)
        self.events = SlackEvents(self)
        from .slack_mentions import SlackMentionNames
        self.mention_names = SlackMentionNames(self)
        runtime.database.slack_mentions = self.mention_names.decorate
        from .slack_audience import (
            can_read,
            historical_access,
            historical_messages,
            prefetch_historical,
            prefetch_sessions,
        )
        runtime.database.slack_access = lambda db, session, actor: can_read(self, db, session, actor)
        runtime.database.slack_prefetch = lambda actor, ids, deleted=False: prefetch_sessions(
            self, actor, ids, deleted=deleted,
        )
        if runtime.product_history is not None:
            runtime.product_history.slack_prefetch = lambda principal, ids: prefetch_historical(self, principal, ids)
            runtime.product_history.slack_access = lambda conn, principal, ids, **options: historical_access(
                self, conn, principal, ids, **options,
            )
            runtime.product_history.decorate_messages = lambda conn, principal, run, rows: historical_messages(self, conn, principal, run, rows)
        self.inbox = HookInbox(self.store, self, list, security=self.product.security)
        self.delivery_task: asyncio.Task[None] | None = None
        self.activity_task: asyncio.Task[None] | None = None
        self.delivery_wakeup = asyncio.Event()
        self.profile_task: asyncio.Task[None] | None = None
        self.stopping = asyncio.Event()

    def start(self) -> None:
        """Call only inside the parent's CoordinatorHandoff background context."""
        if self.delivery_task is not None or self.stopping.is_set():
            raise RuntimeError("Product Slack background lifecycle already started.")
        self.inbox.start()
        self.delivery_task = asyncio.create_task(self.watch(), name="product-slack-delivery")
        self.activity_task = asyncio.create_task(
            self.runtime.slack_activity.watch(stop=self.stopping), name="product-slack-activity",
        )
        from .slack_profile_refresh import watch
        self.profile_task = asyncio.create_task(watch(self, stop=self.stopping), name="product-slack-profiles")

    def stop_admitting(self) -> None:
        """Keep accepted sends and their receipts inside the existing leader fence."""
        self.stopping.set()
        self.inbox.stop_admitting()

    async def close(self) -> None:
        """Parent retains its coordinator lock until this drain returns."""
        if self.stopping.is_set():
            tasks = [task for task in (
                self.inbox.task, self.profile_task, self.activity_task, self.delivery_task,
            ) if task is not None]

            async def drain():
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result

            await finish(asyncio.create_task(drain(), name="product-slack-drain"))
            self.profile_task = self.activity_task = self.delivery_task = None
            return
        await self.inbox.close()
        if self.profile_task is not None:
            self.profile_task.cancel()
            await asyncio.gather(self.profile_task, return_exceptions=True)
            self.profile_task = None
        if self.activity_task is not None:
            self.activity_task.cancel()
            await asyncio.gather(self.activity_task, return_exceptions=True)
            self.activity_task = None
        if self.delivery_task is not None:
            self.delivery_task.cancel()
            await asyncio.gather(self.delivery_task, return_exceptions=True)
            self.delivery_task = None

    async def watch(self) -> None:
        while not self.stopping.is_set():
            # Clear before scanning so a commit during the pump cannot get lost
            # between deciding to wait and beginning the wait.
            self.delivery_wakeup.clear()
            try:
                await self.pump()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - preserve the durable queue across provider/store outages
                logger.warning("Product Slack delivery remains saved (%s).", type(error).__name__)
            finished = time.monotonic()
            await pause(DELIVERY_POLL_SECONDS, self.stopping, wake=self.delivery_wakeup)
            # Pump sends at most one update per channel. Even a burst of commit
            # hints must respect Slack's per-channel pacing; missed hints and
            # disconnected listeners retain the existing three-second fallback.
            remaining = MIN_DELIVERY_INTERVAL - (time.monotonic() - finished)
            if remaining > 0:
                await pause(remaining, self.stopping)

    def verify_signature(self, body: bytes, headers: Any) -> None:
        stamp = headers.get("x-slack-request-timestamp", "")
        try:
            recent = abs(time.time() - int(stamp)) <= 300
        except ValueError:
            recent = False
        secret = self.settings.slack_signing_secret
        expected = "v0=" + hmac.new(
            secret.encode(), b"v0:" + stamp.encode() + b":" + body, hashlib.sha256,
        ).hexdigest()
        if not secret or not recent or not hmac.compare_digest(expected, headers.get("x-slack-signature", "")):
            raise HTTPException(401, "Invalid Slack request.")

    def signature_version(self) -> str:
        return hashlib.sha256(self.settings.slack_signing_secret.encode()).hexdigest()

    def installation(self, instance_id: str, *, connection=None) -> dict[str, Any]:
        return read_installation(self.store, self.connectors, self.product.security, instance_id, connection=connection)

    async def installation_in(self, db, instance_id: str) -> dict[str, Any]:
        return await installation_snapshot(
            db, self.product.identity.schema, self.product.security, self.settings, instance_id,
        )

    def ingress_ready(self) -> bool:
        """An organization installation the signed intake would actually verify.

        The shared signing secret, the bot switch and a sender allowlist that
        names somebody gate receiving; then the intake's own selector and
        identity rules decide. Personal Slack read tokens live in
        ``personal_slack_grants`` and never qualify. A read failure propagates.
        """
        settings = self.settings
        if not (
            settings.slack_signing_secret and settings.slack_bot_enabled
            and allowed_senders(settings) - {""}
        ):
            return False
        return ingress_installation(self.store, self.connectors, self.product.security) is not None

    async def require_installation(self, installed: dict) -> None:
        current = await source_database(self.installation, installed["instance_id"])
        if current["authority"] != installed["authority"]:
            raise HTTPException(403, "The Slack installation changed.")

    async def bot_token(self, installed: dict) -> str:
        """Delegate the captured generation and epoch to the canonical reader."""
        from app.connector_errors import ConnectorError

        instance_id, generation, epoch = (
            installed.get("instance_id"), installed.get("generation"), installed.get("epoch"),
        )
        if (not isinstance(instance_id, str) or not instance_id or type(generation) is not int
                or not isinstance(epoch, str) or not epoch):
            raise HTTPException(403, "The Slack installation is unavailable.")
        await self.require_installation(installed)
        try:
            token = await self.connectors.slack_bot_token(
                instance_id, expected_generation=generation, expected_epoch=epoch,
            )
        except ConnectorError as error:
            if error.code in {"access_changed", "connection_not_found"}:
                raise HTTPException(403, "The Slack installation changed.") from None
            raise HTTPException(503, "The Slack installation is unavailable.") from None
        await self.require_installation(installed)
        return token

    def resolve_inbound(self, payload: dict, *, interaction: bool) -> dict:
        if not self.settings.slack_bot_enabled or not self.settings.slack_session_users:
            raise HTTPException(403, "Slack ingress is disabled.")
        selector = signed_selector(payload, interaction=interaction)
        with self.store.connect() as connection:
            from app.connector_errors import ConnectorError

            rows = selector_rows(self.store, connection=connection)
            try:
                identities = selector_identities(
                    self.store, self.product.security, rows, connection=connection,
                )
            except Exception:  # noqa: BLE001 - unreadable identity cannot be proved unrelated
                raise HTTPException(403, "Slack installation could not be uniquely verified.") from None
            instance_id = resolved_instance(identities, selector)
            try:
                bot = read_installation(
                    self.store, self.connectors, self.product.security, instance_id,
                    connection=connection, require_enabled=False,
                )
            except (SlackInstallationUnavailable, ConnectorError):
                # The uniquely matched account has a malformed/disabled policy:
                # refuse rather than let any sibling receive its signed traffic.
                raise HTTPException(403, "Slack installation could not be uniquely verified.") from None
        if not verified_identity(bot, selector):
            raise HTTPException(403, "Slack ingress is not verified for this installation.")
        return bot

    async def actor(self, installed: dict, user: str, *, refresh_profile: bool = False) -> tuple[User, ProductPrincipal]:
        instance_id, team = installed["instance_id"], installed["team_id"]

        def enroll():
            with self.store.connect() as conn:
                conn.begin_write()
                current = self.installation(instance_id, connection=conn)
                if current["authority"] != installed["authority"]:
                    raise HTTPException(403, "The Slack installation changed.")
                return self.store.slack_identity_in(conn, team, user, instance_id=instance_id)

        identity = await source_database(enroll)
        if self.settings.slack_identity_linking_enabled:
            rows = await source_database(self.store.rows, "SELECT * FROM users WHERE id=?", (identity,))
            if rows and (refresh_profile or rows[0].get("profile_next_check", 0) <= time.time()):
                await self.connections.identities.resolve(rows[0], team, instance_id=instance_id)
        await self.require_installation(installed)
        principal = await self.product.identity.current(identity)
        async with self.runtime.database.sessions.begin() as db:
            actor = await self.product.identity.project_native_user(db, principal)
        return actor, principal

    async def receive_payload(self, envelope: dict[str, Any], _missing_cloud: Any = None) -> dict[str, Any]:
        """Recheck the exact saved binding before the durable drain admits work."""
        kind, payload = envelope.get("kind"), envelope.get("payload")
        if (
            kind not in {"event", "interaction"} or not isinstance(payload, dict)
            or envelope.get("signature_version") != self.signature_version()
        ):
            raise HTTPException(403, "This Slack request has no verified installation binding.")
        installed = await source_database(self.resolve_inbound, payload, interaction=kind == "interaction")
        if (installed["instance_id"], installed["authority"]) != (
            envelope.get("instance_id"), envelope.get("authority"),
        ):
            raise HTTPException(403, "The Slack request belongs to a changed installation.")
        if kind == "interaction":
            await self.interact(payload, installed)
            return {"ok": True}
        return await self.events.receive(payload, installed)

    async def automation_channel_allowed(self, channel_id: str, installed: dict[str, Any]) -> bool:
        """A G-prefixed reaction can be an MPIM; signed IDs aren't channel kinds."""
        from app.connector_errors import ConnectorError

        if not ID.fullmatch(channel_id) or channel_id[0] not in "CG":
            return False
        try:
            token = await self.bot_token(installed)
            result = await self.connectors.request(
                "GET", "https://slack.com/api/conversations.info",
                headers={"Authorization": "Bearer " + token}, params={"channel": channel_id},
            )
        except ConnectorError:
            logger.warning("Slack automation event withheld: conversation privacy could not be verified.")
            return False
        if not isinstance(result, dict):
            return False
        await self.require_installation(installed)
        value = result.get("channel")
        return bool(
            result.get("ok") is True
            and isinstance(value, dict) and value.get("id") == channel_id
            and value.get("is_im") is False and value.get("is_mpim") is False
            and value.get("is_ext_shared") is False
            and (value.get("is_channel") is True or value.get("is_group") is True)
        )

    async def source_review_notice(self, source, provenance, principal, bot):
        """Use the existing outbox FK for a historical-session review notice."""
        key = hashlib.sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()
        message = (
            "This existing conversation needs a continuation review in Taskonaut. "
            "Its saved history and computer have been kept. "
            "Open " + self.settings.public_url.rstrip("/") + "/#run=" + source["run_id"]
        )
        metadata = json.dumps({
            "actor_id": principal.id, "authority_version": principal.authority_version,
            "connection_authority": bot["authority"],
        })

        def queue():
            with self.store.connect() as conn:
                conn.begin_write()
                row = conn.execute(
                    """SELECT r.private_owner_id,r.deleted_at,r.deletion_requested_at,t.instance_id,t.connection_authority
                       FROM runs r JOIN slack_threads t ON t.run_id=r.id WHERE r.id=?""",
                    (source["run_id"],),
                ).fetchone()
                if (
                    row is None or row["private_owner_id"] or row["deleted_at"] or row["deletion_requested_at"]
                    or (row["instance_id"], row["connection_authority"]) != (bot["instance_id"], bot["authority"])
                ):
                    raise HTTPException(403, "This historical session cannot export to Slack.")
                conn.execute(
                    """INSERT INTO slack_outbox(run_id,dedupe_key,kind,text,metadata,status,created_at)
                       VALUES(?,?,'native_review',?,?,'pending',?) ON CONFLICT DO NOTHING""",
                    (source["run_id"], "native-review:" + key, message, metadata, now()),
                )
        await source_database(queue)

    async def set_paused(self, session_id: str, paused: bool) -> None:
        async with self.runtime.database.sessions.begin() as db:
            await db.execute(update(ProductSlackBinding).where(
                ProductSlackBinding.session_id == session_id,
            ).values(paused=paused, delivery_after=now()))
            # Neither wake nor deployment backfills answers completed asleep.
            # Control confirmations remain deliverable while paused, including
            # when Slack's message and app_mention events repeat one command.
            await db.execute(update(Delivery).where(
                Delivery.session_id == session_id, Delivery.status == "pending",
                Delivery.turn_id.in_(select(Turn.id).where(
                    Turn.session_id == session_id,
                    ~Turn.workflow_id.startswith("taskonaut-slack-control-"),
                )),
            ).values(status="suppressed"))

    async def command(self, actor: User, thread: SlackThread, binding: ProductSlackBinding, command: str, key: str):
        if command in {"stop", "sleep"}:
            await self.runtime.database.stop(actor, thread.session_id)
        if command in {"sleep", "wake"}:
            await self.set_paused(thread.session_id, command == "sleep")
        if command == "status":
            from .task_state import read as read_task_state
            from .task_state import text as task_state_text

            url = session_url(self.settings.public_url, thread.session_id, binding.source_run_id or "")
            message = task_state_text(await read_task_state(self.runtime.database, actor, thread.session_id))
            if url:
                message += "\n" + url
        else:
            message = {
                "sleep": "Paused this thread and requested a stop. Say wake or mention Taskonaut to continue.",
                "wake": "Listening again. Send your next message here.",
                "stop": "Requested a stop and cleared queued follow-ups.",
            }[command]
        await self.notice(actor, thread, "command:" + key, message)

    async def notice(self, actor: User, thread: SlackThread, key: str, message: str):
        # Control-plane responses are terminal evidence, never agent jobs.
        # Reserving a completed turn gives both web history and the outbox a
        # stable FK without invoking a model just to explain a control/refusal.
        turn = await control_turn(self.runtime, actor, thread.session_id, key, message)
        await self.queue(turn, thread, "control", {"text": message}, control=True)

    async def queue(
        self, turn: Turn, thread: SlackThread, key: str, content: dict[str, Any], *, control: bool = False,
    ):
        await self.queue_batch(turn, thread, [(key, content)], control=control)

    async def queue_batch(
        self, turn: Turn, thread: SlackThread, parts: list[tuple[str, dict[str, Any]]], *, control: bool = False,
    ):
        try:
            async with self.runtime.database.sessions.begin() as db:
                from .slack_progress import latest_segment
                binding = await db.get(ProductSlackBinding, thread.session_id)
                if binding is None or not binding.matches_thread(thread) or turn.session_id != thread.session_id:
                    return
                segment = await latest_segment(db, turn)
                suppressed = bool(not control and (
                    binding.paused or (turn.finished_at and turn.finished_at <= binding.delivery_after)
                ))
                for key, content in parts:
                    db.add(Delivery(
                        id=new_id(), identity=f"product-slack:{turn.id}:{key}",
                        session_id=thread.session_id, turn_id=turn.id,
                        destination=json.dumps({
                            "channel": thread.channel_id, "thread_ts": thread.thread_ts, "control": control,
                            **({"input": True, "input_message": key.removeprefix("web-input:").rsplit(":", 2)[0],
                                "input_revision": int(key.rsplit(":", 2)[1])} if key.startswith("web-input:") else {}),
                            "segment_id": turn.id if control else segment.id,
                        }),
                        content=self.runtime.security.seal(content),
                        status="suppressed" if suppressed else "pending",
                    ))
        except IntegrityError:
            pass

    async def stage(self):
        from app.slack_format import slack_text

        await self.stage_web_inputs()

        async with self.runtime.database.sessions() as db:
            pairs = (await db.execute(select(Turn, SlackThread, ProductSlackBinding).join(
                SlackThread, SlackThread.session_id == Turn.session_id,
            ).join(ProductSlackBinding, ProductSlackBinding.session_id == Turn.session_id).where(
                ~Turn.workflow_id.startswith("taskonaut-slack-control-"),
                Turn.status.in_(["waiting", "completed", "failed", "stopped"]),
                ~select(Delivery.id).where(
                    Delivery.identity == ("product-slack:" + Turn.id + ":" + Turn.status + ":0"),
                ).exists(),
            ).order_by(Turn.created_at).limit(100))).all()
        for turn, thread, binding in pairs:
            failure_report = (
                await FailureReport.for_turn(self.runtime, turn) if turn.status == "failed" else None
            )
            text_value = {
                "waiting": "Taskonaut needs your response.",
                "failed": failure_report.text if failure_report is not None else "",
                "stopped": "The task stopped.",
            }.get(turn.status, "")
            artifacts = []
            if turn.status == "completed":
                text_value = self.runtime.security.unseal(turn.result).decode() if turn.result else "Task completed."
                async with self.runtime.database.sessions() as db:
                    artifacts = list(await db.scalars(
                        select(Artifact).where(
                            Artifact.turn_id == turn.id, ~Artifact.name.startswith(SOURCE_CAPTURE_PREFIX),
                        ).order_by(
                            Artifact.created_at, Artifact.id,
                        ),
                    ))
                text_value = SlackFileDelivery.strip_links(
                    text_value, (artifact.id for artifact in artifacts), self.settings.public_url,
                )
                if not text_value.strip():
                    text_value = "Task completed."
            url = session_url(self.settings.public_url, turn.session_id, binding.source_run_id or "")
            cards = pr_cards(text_value, url) if turn.status == "completed" else []
            content: dict[str, Any] = {"text": slack_text(text_value)}
            controls = []
            question_blocks: list[dict[str, Any]] | None = None
            if turn.status == "waiting" and turn.conversation:
                conversation = ConversationTypeAdapter.validate_json(self.runtime.security.unseal(turn.conversation))
                pending = conversation.deferred_tool_requests
                requests = SlackQuestions.requests(pending)
                if pending and pending.approvals:
                    content["text"] += "\nRequested actions: " + ", ".join(
                        html.escape(call.tool_name, quote=False) for call in pending.approvals
                    ) + ". Review arguments in Taskonaut before approving."
                    controls = [
                            {"type": "button", "action_id": "taskonaut_native_approve", "value": turn.id,
                             "text": {"type": "plain_text", "text": "Approve"}},
                            {"type": "button", "action_id": "taskonaut_native_deny", "value": turn.id,
                             "text": {"type": "plain_text", "text": "Decline"}},
                    ]
                if pending and pending.calls:
                    for call in pending.calls:
                        if call.tool_name == "credentials_request":
                            content["text"] += "\nProvide organization access through the secure form in Taskonaut. Never post secret values in Slack."
                if requests:
                    question_blocks = SlackQuestions.blocks(requests)
                    controls.append(SlackQuestions.submit(turn.id))
            parts = [(
                f"{turn.status}:0",
                thread_message(content["text"], url, cards=cards, controls=controls, questions=question_blocks),
            )]
            parts.extend(
                (
                    f"completed:artifact:{artifact.id}",
                    SlackFileDelivery.artifact(
                        artifact, after=f"product-slack:{turn.id}:completed:0",
                    ),
                )
                for artifact in artifacts
            )
            if failure_report is not None:
                parts.append(("failed:debug", SlackFileDelivery.content(
                    failure_report.debug_log,
                    after=f"product-slack:{turn.id}:failed:0",
                )))
            await self.queue_batch(turn, thread, parts)

    async def stage_web_inputs(self):
        """Mirror only new, authored web input, with a durable per-message identity."""
        from app.slack_format import slack_text

        from .skill_mentions import display_text

        async with self.runtime.database.sessions() as db:
            rows = (await db.execute(select(Message, MessageSource, Turn, SlackThread, User).join(
                MessageSource, MessageSource.message_identity == Message.identity,
            ).join(Turn, Turn.id == Message.turn_id).join(SlackThread, SlackThread.session_id == Message.session_id).join(
                User, User.id == Message.author_id,
            ).where(Message.role == "user", MessageSource.mirror.is_(True), ~select(Delivery.id).where(
                Delivery.identity == "product-slack:" + Turn.id + ":web-input:" + Message.identity
                + ":" + cast(MessageSource.revision, String) + ":0",
            ).exists()).order_by(Message.id).limit(100))).all()
        if not rows:
            return
        for message, source, turn, thread, author in rows:
            origin = json.loads(self.runtime.security.unseal(source.data))
            if origin.get("kind") != "web" and origin.get("edited_in") != "web":
                continue
            async with self.runtime.database.sessions() as db:
                binding = await db.get(ProductSlackBinding, thread.session_id)
                try:
                    bot = await self.installation_in(db, thread.instance_id)
                except SlackInstallationUnavailable:
                    continue
                if binding is None or not binding.matches_thread(thread) or not binding.matches_installation(bot):
                    continue
            post_as_author = "chat:write.customize" in bot["scopes"]
            content = slack_text(display_text(self.runtime.security.unseal(message.content).decode()))
            from app.slack_format import split_reply
            async with self.runtime.database.sessions() as db:
                from .models import TurnImage, Upload
                for upload in await db.scalars(select(Upload).join(TurnImage, TurnImage.upload_id == Upload.id).where(
                    TurnImage.turn_id == turn.id,
                ).order_by(TurnImage.position)):
                    content += f"\n<{self.settings.public_url.rstrip('/')}/api/uploads/{upload.id}|{html.escape(upload.name).replace('|', '¦')}>"
            segments = split_reply(content, limit=2800) or ["Attached files"]
            avatar_url = await self._slack_avatar_url(author, bot) if post_as_author else None
            staged = []
            for index, part in enumerate(segments):
                if post_as_author:
                    value = {
                        "text": part + (" (edited)" if source.revision > 0 and index == 0 else ""),
                        "username": author.display_name,
                    }
                    if avatar_url is not None:
                        value["icon_url"] = avatar_url
                else:
                    value = {
                        "text": f"*{html.escape(author.display_name, quote=False)} "
                        f"({'edited in' if source.revision else 'from'} Taskonaut)*\n{part}",
                    }
                staged.append((f"web-input:{message.identity}:{source.revision}:{index}", value))
            await self.queue_batch(turn, thread, staged)

    async def _slack_avatar_url(self, author: User, bot: dict) -> str | None:
        if "users:read" not in bot["scopes"] or not author.id.startswith("slack:"):
            return None
        try:
            async with asyncio.timeout(8):
                rows = await source_database(self.store.rows, "SELECT * FROM users WHERE id=?", (author.id,))
                if len(rows) != 1 or (
                    rows[0]["slack_instance_id"], rows[0]["slack_team_id"]
                ) != (bot["instance_id"], bot["team_id"]):
                    return None
                user_id = rows[0]["slack_user_id"]
                token = await self.bot_token(bot)
                result = await self.connectors.request(
                    "GET",
                    "https://slack.com/api/users.info",
                    headers={"Authorization": "Bearer " + token},
                    params={"user": user_id},
                    allowed_errors=("user_not_found", "missing_scope", "ratelimited"),
                )
                await self.require_installation(bot)
        except Exception as error:  # noqa: BLE001 - Avatar failures must not block message staging.
            logger.debug("Slack sender avatar lookup failed (%s).", type(error).__name__)
            return None
        user = result.get("user") if isinstance(result, dict) else None
        profile = user.get("profile") if isinstance(user, dict) else None
        if (
            not isinstance(result, dict) or result.get("ok") is not True
            or not isinstance(user, dict) or user.get("id") != user_id
            or not isinstance(profile, dict)
        ):
            return None
        for value in (profile.get("image_192"), profile.get("image_72")):
            if not isinstance(value, str) or not value or len(value) > 2048 or any(char.isspace() for char in value):
                continue
            try:
                parsed = urlsplit(value)
                if (
                    parsed.scheme == "https" and parsed.hostname
                    and parsed.username is None and parsed.password is None
                ):
                    return value
            except ValueError:
                continue
        return None

    async def interact(self, payload: dict[str, Any], bot: dict):
        if any(payload.get(key) is not None and not isinstance(payload[key], dict)
               for key in ("team", "user", "channel", "message")):
            raise HTTPException(400, "Invalid Slack interaction fields.")
        team = (payload.get("team") or {}).get("id")
        user = (payload.get("user") or {}).get("id")
        channel = (payload.get("channel") or {}).get("id")
        actions = payload.get("actions")
        if not isinstance(team, str) or team != bot["team_id"] or not isinstance(user, str) or not ID.fullmatch(user):
            raise HTTPException(403, "Invalid Slack interaction identity.")
        if navigation_action(payload):
            return
        if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
            raise HTTPException(422, "Choose one current approval.")
        action, turn_id = actions[0].get("action_id"), actions[0].get("value")
        if action == CHOICE_ACTION:
            return
        if action not in {"taskonaut_native_approve", "taskonaut_native_deny", SUBMIT_ACTION} or not isinstance(turn_id, str):
            raise HTTPException(409, "This Slack action requires the Taskonaut session.")
        message_ts = (payload.get("message") or {}).get("ts")
        if not isinstance(message_ts, str) or not STAMP.fullmatch(message_ts):
            raise HTTPException(403, "This action has no confirmed Slack message.")
        actor, _ = await self.actor(bot, user)
        async with self.runtime.database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            thread = await db.scalar(select(SlackThread).where(SlackThread.session_id == turn.session_id)) if turn else None
            binding = await db.get(ProductSlackBinding, turn.session_id) if turn else None
            if (
                turn is None or turn.status != "waiting" or not turn.conversation
                or thread is None or thread.team_id != team or thread.channel_id != channel
                or (payload.get("message") or {}).get("thread_ts") != thread.thread_ts
                or binding is None or binding.paused or not binding.matches_thread(thread)
                or not binding.matches_installation(bot)
            ):
                raise HTTPException(403, "This approval is unavailable to this Slack sender.")
            delivery = await db.scalar(select(Delivery).where(
                Delivery.identity == f"product-slack:{turn.id}:waiting:0",
                Delivery.session_id == turn.session_id, Delivery.status == "sent",
            ))
            receipt = json.loads(self.runtime.security.unseal(delivery.receipt)) if delivery and delivery.receipt else {}
            destination = json.loads(delivery.destination) if delivery else {}
            delivered = json.loads(self.runtime.security.unseal(delivery.content)) if delivery else {}
            actions_sent = [
                element for block in delivered.get("blocks", []) if block.get("type") == "actions"
                for element in block.get("elements", [])
            ]
            if (
                receipt.get("ts") != message_ts or destination.get("channel") != channel
                or destination.get("thread_ts") != thread.thread_ts
                or not any(item.get("action_id") == action and item.get("value") == turn.id for item in actions_sent)
            ):
                raise HTTPException(403, "This action does not belong to the confirmed request message.")
            pending = ConversationTypeAdapter.validate_json(
                self.runtime.security.unseal(turn.conversation),
            ).deferred_tool_requests
            approval_calls = pending.approvals if pending is not None else []
            if action in {"taskonaut_native_approve", "taskonaut_native_deny"} and not approval_calls:
                raise HTTPException(409, "Answer the current request in Taskonaut.")
        await self.require_installation(bot)
        from .product_requester import answer_actor
        from .product_slack_controls import record_replies, resume_replies, submit_choices
        if action == SUBMIT_ACTION:
            text = await submit_choices(self.runtime, actor, turn, pending, payload.get("state") or {})
            if text:
                await self.notice(actor, thread, "answer:" + interaction_key(actions[0], message_ts), text)
            return
        resumed_actor = await answer_actor(self.runtime, actor, turn)
        await record_replies(self.runtime, resumed_actor, turn, approvals={
            call.tool_call_id: action == "taskonaut_native_approve" for call in approval_calls
        })
        await resume_replies(self.runtime, resumed_actor, turn)

    async def delivery_allowed(self, delivery: Delivery) -> bool:
        return await self.delivery_installation(delivery) is not None

    async def delivery_installation(self, delivery: Delivery) -> dict | None:
        destination = json.loads(delivery.destination)
        if not isinstance(destination, dict):
            return None
        async with self.runtime.database.sessions() as db:
            binding = await db.get(ProductSlackBinding, delivery.session_id)
            session = await db.get(Session, delivery.session_id)
            turn = await db.get(Turn, delivery.turn_id)
            if (
                binding is None or turn is None or turn.session_id != delivery.session_id
                or session is None or session.deleted or session.visibility != "shared" or session.surface != "slack"
                or (destination.get("channel"), destination.get("thread_ts")) != (binding.channel_id, binding.thread_ts)
            ):
                return None
            thread = await db.scalar(select(SlackThread).where(SlackThread.session_id == delivery.session_id))
            if thread is None or not binding.matches_thread(thread):
                return None
            try:
                bot = await self.installation_in(db, binding.instance_id)
            except SlackInstallationUnavailable:
                return None
            if not binding.matches_installation(bot):
                return None
            actor = await db.get(User, turn.actor_id) if turn else None
            admitted = await db.get(ProductTurnAuthority, delivery.turn_id)
            if admitted is not None:
                from .product_machine import require as require_admitted

                try:
                    await require_admitted(db, admitted, operation="notify")
                except HTTPException:
                    return None
            if destination.get("input"):
                source = await db.get(MessageSource, destination.get("input_message", ""))
                if (source is None or source.revision != destination.get("input_revision")
                        or not source.mirror or turn is None or turn.status == "stopped"):
                    return None
        control = destination.get("control") is True
        if (
            (binding.paused and not control)
            or actor is None or not actor.enabled or admitted is None
            or (not control and turn and turn.finished_at and turn.finished_at <= binding.delivery_after)
        ):
            return None
        try:
            await self.product.identity.require_current(ProductGrant(admitted.actor_id, admitted.authority_version))
        except HTTPException as error:
            if error.status_code >= 500:
                raise
            return None
        return bot

    async def _claim(self, delivery: Delivery) -> tuple[dict, str] | None:
        from .slack_progress import claim_delivery

        if self.stopping.is_set():
            return None
        bot = await self.delivery_installation(delivery)
        if bot is None:
            return None
        token = await self.bot_token(bot)
        if self.stopping.is_set():
            return None
        if not await claim_delivery(self.runtime, delivery, product=True):
            return None
        try:
            still_allowed = await self.delivery_installation(delivery)
        except BaseException:
            await self._settle(delivery.id, "pending")
            raise
        if not still_allowed or (still_allowed["instance_id"], still_allowed["authority"]) != (
            bot["instance_id"], bot["authority"],
        ):
            await self._settle(delivery.id, "suppressed")
            return None
        return bot, token

    async def deliver(self, client: httpx.AsyncClient, delivery: Delivery):
        if self.stopping.is_set():
            return
        if not await self.delivery_allowed(delivery):
            async with self.runtime.database.sessions.begin() as db:
                await db.execute(update(Delivery).where(
                    Delivery.id == delivery.id, Delivery.status == "pending",
                ).values(status="suppressed"))
            return

        destination = json.loads(delivery.destination)
        content = json.loads(self.runtime.security.unseal(delivery.content))
        if SlackFileDelivery.is_content(content):
            if not await SlackFileDelivery.ready(self.runtime, content):
                return
            claim = await self._claim(delivery)
            if claim is None:
                return
            bot, token = claim

            async def before_send():
                current = await self.delivery_installation(delivery)
                if current is None or (current["instance_id"], current["authority"]) != (
                    bot["instance_id"], bot["authority"],
                ):
                    raise PermissionError("Slack file delivery is no longer authorized.")

            try:
                receipt = await SlackFileDelivery.send(
                    client,
                    content,
                    destination,
                    read_artifact=partial(delivery_artifact_bytes, self.runtime, delivery),
                    headers={"Authorization": "Bearer " + token},
                    before_send=before_send,
                )
            except asyncio.CancelledError as exc:
                await self._settle(delivery.id, "rejected", {"error": str(exc)})
                raise
            except Exception as exc:  # noqa: BLE001  # [BLE001] Failed uploads must settle rejected.
                await self._settle(delivery.id, "rejected", {"error": str(exc)})
                return
            await self._settle(delivery.id, "sent", receipt)
            return

        from .slack_progress import reply_target
        ready, reply_ts = await reply_target(self.runtime, delivery, product=True)
        if not ready:
            return
        request = message_request(
            RichReply(
                text=content["text"], blocks=tuple(content.get("blocks") or ()),
                attachments=tuple(content.get("attachments") or ()),
            ),
            channel_id=destination["channel"], thread_ts=destination["thread_ts"], message_ts=reply_ts,
            metadata={"event_type": "taskonaut_delivery", "event_payload": {"id": delivery.id}},
            username=content.get("username"),
            icon_url=content.get("icon_url"),
            fallback_blocks=False,
        )
        # Refresh only the installation bot. Never use personal/shared user OAuth.
        claim = await self._claim(delivery)
        if claim is None:
            return
        _, token = claim
        try:
            # AgentChat owns provider rendering/routing; this durable host owns
            # the one-attempt effect and reconciliation after an uncertain send.
            response = await client.post(
                request["method"], headers={"Authorization": "Bearer " + token}, json=request["payload"],
            )
            if response.status_code == 429:
                await self._retry_rejected(delivery.id, response.headers.get("Retry-After", "30"))
                return
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                return
        except (httpx.HTTPError, ValueError):
            # Sending survives lost response/process death/cancellation. There
            # is no timeout-based replay; reconciliation reads Slack metadata.
            return
        status = (
            "sent" if result.get("ok") and result.get("ts")
            else "rejected" if result.get("ok") is False else "sending"
        )
        if result.get("ok") is False and result.get("error") == "ratelimited":
            await self._retry_rejected(delivery.id, result.get("retry_after", 30))
            return
        await self._settle(delivery.id, status, result)

    async def _schedule(self, identity: str, delay: float):
        async with self.runtime.database.sessions.begin() as db:
            row = await db.get(DeliverySchedule, identity)
            if row is None:
                row = DeliverySchedule(delivery_id=identity)
                db.add(row)
            row.checked_at = time.time()
            row.next_attempt = row.checked_at + delay

    async def _retry_rejected(self, identity: str, retry_after: Any):
        try:
            delay = max(5, min(3600, float(retry_after)))
        except (ValueError, TypeError):
            delay = 30
        await self._schedule(identity, delay)
        await self._settle(identity, "pending", {"ok": False, "error": "ratelimited", "retry_after": delay})

    async def _settle(self, identity: str, status: str, receipt: dict[str, Any] | None = None):
        async def write():
            async with self.runtime.database.sessions.begin() as db:
                values: dict[str, Any] = {"status": status}
                if receipt is not None:
                    values["receipt"] = self.runtime.security.seal(receipt)
                await db.execute(update(Delivery).where(
                    Delivery.id == identity, Delivery.status == "sending",
                ).values(**values))

        task = asyncio.create_task(write())
        cancelled = None
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError as error:
                if task.cancelled():
                    raise
                cancelled = error
        if cancelled is not None:
            raise cancelled

    async def pump(self, client: httpx.AsyncClient | None = None):
        await self.stage()
        from .slack_progress import stage_progress
        await stage_progress(self.runtime, product=True)
        async with self.runtime.database.sessions() as db:
            deliveries = []
            for status in ("pending", "sending"):
                deliveries.extend(await db.scalars(select(Delivery).outerjoin(
                    DeliverySchedule, DeliverySchedule.delivery_id == Delivery.id,
                ).where(
                    Delivery.identity.startswith("product-slack:"), Delivery.status == status,
                    func.coalesce(DeliverySchedule.next_attempt, 0) <= time.time(),
                ).order_by(func.coalesce(DeliverySchedule.checked_at, 0), Delivery.created_at).limit(10)))
        if client is None:
            async with httpx.AsyncClient(base_url="https://slack.com/api/", timeout=20) as own:
                channels = await self._deliver_batch(own, deliveries)
                await self.source_notices(own, channels)
        else:
            channels = await self._deliver_batch(client, deliveries)
            await self.source_notices(client, channels)

    async def _deliver_batch(self, client: httpx.AsyncClient, deliveries: list[Delivery]):
        from .slack import reconcile_one
        from .slack_progress import skip_obsolete

        async with self.runtime.database.sessions() as db:
            instances = dict((await db.execute(select(
                ProductSlackBinding.session_id, ProductSlackBinding.instance_id,
            ).where(ProductSlackBinding.session_id.in_({row.session_id for row in deliveries})))).tuples().all())
        channels: set[tuple[str, str]] = set()
        for delivery in deliveries:
            if self.stopping.is_set():
                break
            # Rotate even entries blocked behind another message in the same
            # channel. Unknown sends never occupy the entire pending-send lane.
            await self._schedule(delivery.id, 30 if delivery.status == "sending" else 3)
            if delivery.status == "pending":
                if await skip_obsolete(self.runtime, delivery, product=True):
                    continue
                channel = instances.get(delivery.session_id, ""), json.loads(delivery.destination)["channel"]
                if channel in channels:
                    continue
                channels.add(channel)
                await self.deliver(client, delivery)
            elif (bot := await self.delivery_installation(delivery)) is not None:
                token = await self.bot_token(bot)
                # Reconciliation is a read and may retry; never post again.
                async def authorize(delivery=delivery, bot=bot):
                    current = await self.delivery_installation(delivery)
                    return current is not None and (current["instance_id"], current["authority"]) == (
                        bot["instance_id"], bot["authority"],
                    )

                await reconcile_one(
                    self.runtime, client, delivery, headers={"Authorization": "Bearer " + token}, authorize=authorize,
                )
        return channels

    async def source_notices(self, client: httpx.AsyncClient, channels: set[tuple[str, str]]):
        """Only our review notices use the old run-bound outbox; no old answers."""
        rows = await source_database(
            self.store.rows,
            """SELECT o.*,t.channel,t.thread_ts,t.team_id,t.instance_id,t.connection_authority FROM slack_outbox o
               JOIN slack_threads t ON t.run_id=o.run_id JOIN runs r ON r.id=o.run_id
               WHERE o.kind='native_review' AND o.status='pending'
                 AND r.private_owner_id='' AND r.deleted_at='' AND r.deletion_requested_at=''
               ORDER BY o.id LIMIT 10""",
        )
        for row in rows:
            if self.stopping.is_set():
                break
            channel = (row["instance_id"], row["channel"])
            if channel in channels:
                continue
            channels.add(channel)
            metadata = json.loads(row["metadata"])

            async def authorized(row=row, metadata=metadata):
                try:
                    bot = await source_database(self.installation, row["instance_id"])
                except SlackInstallationUnavailable:
                    raise HTTPException(403, "The historical Slack installation is unavailable.") from None
                if bot["team_id"] != row["team_id"] or (
                    bot["authority"] != metadata["connection_authority"] or bot["authority"] != row["connection_authority"]
                ):
                    raise HTTPException(403, "The historical Slack destination changed.")
                await self.product.identity.require_current(ProductGrant(
                    metadata["actor_id"], metadata["authority_version"],
                ))
                return bot

            try:
                bot = await authorized()
            except HTTPException as error:
                if error.status_code >= 500:
                    raise
                await source_database(self.store.execute,
                                      "UPDATE slack_outbox SET status='skipped' WHERE id=? AND status='pending'", (row["id"],))
                continue
            request = message_request(
                RichReply(row["text"]), channel_id=row["channel"], thread_ts=row["thread_ts"],
                metadata={"event_type": "taskonaut_delivery", "event_payload": {"id": "source:" + str(row["id"])}},
                fallback_blocks=False,
            )
            token = await self.bot_token(bot)
            claim = {"owned": False}

            def reserve(row=row, claim=claim):
                claim["owned"] = bool(self.store.execute(
                    """UPDATE slack_outbox SET status='sending' WHERE id=? AND status='pending'
                       AND EXISTS(SELECT 1 FROM runs r WHERE r.id=slack_outbox.run_id
                         AND r.private_owner_id='' AND r.deleted_at='' AND r.deletion_requested_at='')""",
                    (row["id"],),
                ))

            if self.stopping.is_set():
                return
            try:
                await source_database(reserve)
            except asyncio.CancelledError:
                # database() drained the actual CAS. Only its successful owner
                # can return this proven-unsent row to pending.
                if claim["owned"]:
                    await source_database(self.store.execute,
                                          "UPDATE slack_outbox SET status='pending' WHERE id=? AND status='sending'", (row["id"],))
                raise
            if not claim["owned"]:
                continue
            try:
                await authorized()
            except BaseException:
                await source_database(self.store.execute,
                                      "UPDATE slack_outbox SET status='pending' WHERE id=? AND status='sending'", (row["id"],))
                raise
            try:
                response = await client.post(
                    request["method"], headers={"Authorization": "Bearer " + token}, json=request["payload"],
                )
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict) or not result.get("ok") or not result.get("ts"):
                    raise ValueError("Slack did not confirm the review notice.")
            except (httpx.HTTPError, ValueError, asyncio.CancelledError) as error:
                await source_database(self.store.execute,
                                      "UPDATE slack_outbox SET status='uncertain' WHERE id=? AND status='sending'", (row["id"],))
                if isinstance(error, asyncio.CancelledError):
                    raise
                continue
            # Confirmed receipt persistence is outside the ambiguous-send catch.
            await source_database(self.store.execute,
                                  "UPDATE slack_outbox SET status='sent',slack_ts=? WHERE id=? AND status='sending'",
                                  (result["ts"], row["id"]))

    def routes(self) -> APIRouter:
        from app.coordinator_handoff import MAX_EVENT_BYTES, bounded_body
        from app.db import database

        router = APIRouter()

        async def enqueue(kind: str, payload: dict, request_id: str):
            installed = await database(self.resolve_inbound, payload, interaction=kind == "interaction")
            identity = f"native-slack:{kind}:{installed['instance_id']}:{request_id}"
            await database(self.inbox.enqueue, identity, {
                "kind": kind, "instance_id": installed["instance_id"],
                "authority": installed["authority"], "signature_version": self.signature_version(), "payload": payload,
            })
            self.inbox.wake.set()

        @router.post("/hooks/slack")
        @router.post("/hooks/slack/events")
        async def event(request: Request):
            raw = await bounded_body(request, MAX_EVENT_BYTES)
            self.verify_signature(raw, request.headers)
            try:
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise TypeError()
            except (TypeError, ValueError, UnicodeDecodeError):
                raise HTTPException(400, "Invalid Slack event.") from None
            if payload.get("type") == "url_verification":
                challenge = payload.get("challenge")
                if not isinstance(challenge, str):
                    raise HTTPException(400, "Invalid Slack challenge.")
                return {"challenge": challenge}
            if payload.get("type") == "event_callback":
                event_id = payload.get("event_id")
                if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", event_id):
                    raise HTTPException(400, "Invalid Slack event identity.")
                await enqueue("event", payload, event_id)
            return {"ok": True}

        @router.post("/hooks/slack/interactions")
        async def interaction(request: Request):
            raw = await bounded_body(request, 65536)
            self.verify_signature(raw, request.headers)
            try:
                values = parse_qs(raw.decode(), strict_parsing=True)
                if len(values["payload"]) != 1:
                    raise ValueError()
                payload = json.loads(values["payload"][0])
                if not isinstance(payload, dict):
                    raise TypeError()
            except (ValueError, TypeError, KeyError, UnicodeDecodeError):
                raise HTTPException(400, "Invalid Slack interaction.") from None
            await enqueue("interaction", payload, hashlib.sha256(raw).hexdigest())
            return {"ok": True}

        return router
