import asyncio
import hashlib
import hmac
import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from app.config import Settings
from app.connection_authority import AUTHORITY, save_if_unchanged, set_policy
from app.connector_errors import ConnectorError
from app.connectors import Connectors
from app.coordinator_handoff import HookInbox
from app.db import Store, now
from app.schema_initializers import initialize_coordinator_handoff
from app.security import Security
from app.slack_files import SlackFileError, SlackFiles
from app.slack_origin import verify_organization_installation
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.models import (
    STANDALONE_SLACK_INSTANCE,
    Base,
    Delivery,
    ProductTurnAuthority,
    Session,
    SlackThread,
    Turn,
    User,
)
from taskonaut.product_connections import ProductConnections
from taskonaut.product_slack import ProductSlack
from taskonaut.product_slack_conversations import SlackConversations
from taskonaut.product_slack_events import SlackEvents, SlackMessage
from taskonaut.product_slack_models import ProductSlackBinding
from taskonaut.security import Security as NativeSecurity
from taskonaut.slack import deliver_one, stage_deliveries
from taskonaut.slack_progress import skip_obsolete

TEAM, CHANNEL, STAMP = "T00000001", "C00000001", "1700000000.000001"
APP_A, APP_B = "A00000001", "A00000002"
BOT_A, BOT_B = "U00000001", "U00000002"
AUTHOR = "U00000003"


class SlackInstances(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory(prefix="slack-instance-delivery-")))
        self.settings = Settings.model_construct(
            data_dir=directory, public_url="http://localhost", slack_bot_enabled=True, slack_session_users="*",
            slack_signing_secret="synthetic signer for isolated tests",
        )
        self.store = Store(directory)
        self.addCleanup(self.store.close)
        initialize_coordinator_handoff(self.store)
        self.security = Security(self.settings)
        self.connectors = Connectors(self.store, self.security, self.settings)
        self.slack = self.product_slack()

    def product_slack(self):
        slack = object.__new__(ProductSlack)
        slack.settings, slack.store, slack.connectors = self.settings, self.store, self.connectors
        slack.product = SimpleNamespace(security=self.security, identity=SimpleNamespace(
            schema=None, require_current=AsyncMock(),
        ))
        slack.inbox = HookInbox(self.store, slack, list, security=self.security)
        slack.events = SimpleNamespace(receive=AsyncMock(return_value={"ok": True}))
        slack.interact = AsyncMock()
        slack.stopping = asyncio.Event()
        return slack

    def draft(self, name):
        return self.connectors.create_instance("slack", name)["instance_id"]

    def connect(self, instance_id, app, bot, *, ingress=True):
        row = self.connectors.instance(instance_id)
        save_if_unchanged(
            self.store, self.security, instance_id,
            {"bot": {"access_token": instance_id, "app_id": app, "bot_user_id": bot, "team": {"id": TEAM},
                     "scope": "chat:write,channels:history", "slack_ingress": ingress}},
            row["label"], self.connectors.connection_revision(instance_id), expected_generation=row["generation"],
        )

    def install(self, instance_id, *, app, bot, expires_at=0, refresh_token=""):
        row = self.connectors.instance(instance_id)
        save_if_unchanged(
            self.store, self.security, instance_id,
            {"bot": {"access_token": "token-" + instance_id, "refresh_token": refresh_token,
                     "expires_at": expires_at, "app_id": app, "bot_user_id": bot,
                     "team": {"id": TEAM}, "scope": "chat:write,channels:history", "slack_ingress": True}},
            row["label"], self.connectors.connection_revision(instance_id), expected_generation=row["generation"],
        )
        return self.slack.installation(instance_id)

    def expire_current(self, instance_id):
        row = self.store.rows("SELECT * FROM connections WHERE instance_id=?", (instance_id,))[0]
        credentials = json.loads(self.security.decrypt(row["encrypted"]))
        credentials["bot"].update(expires_at=1, refresh_token="current-refresh")
        self.store.execute(
            "UPDATE connections SET encrypted=? WHERE instance_id=?",
            (self.security.encrypt(json.dumps(credentials)), instance_id),
        )

    def seed_account(self, instance_id, provider, name, credentials):
        self.store.execute(
            "INSERT INTO connections(instance_id,provider,name,encrypted,label,generation,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (instance_id, provider, name, self.security.encrypt(json.dumps(credentials)), name, 1, now()),
        )

    def connections_service(self):
        return ProductConnections(
            SimpleNamespace(
                store_proxy=self.store, security=self.security, settings=self.settings,
                identity=SimpleNamespace(schema=None),
            ),
            SimpleNamespace(execution_schema=None),
        )

    def slack_bot_grant(self, service, instance_id):
        pairs = service._grant_pairs("actor", shared_session=True, surface="web")
        grant, = [
            grant for pair_instance, grant in pairs
            if pair_instance == instance_id and grant.policy["product"]["access"] == "bot"
        ]
        return grant

    def slack_message(self):
        return SlackMessage(
            event={}, source=None, origin={
                "instance_id": "", "team_id": TEAM, "channel_id": CHANNEL, "thread_ts": STAMP,
                "user_id": AUTHOR, "message_ts": STAMP, "event_id": "EvFOLLOWUP",
            },
            prompt="Continue the review.", mentioned=True, direct=False, key="follow-up-key", command=None,
        )

    async def native_sessions(self):
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.store.path}")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        return async_sessionmaker(engine, expire_on_commit=False)

    async def prepared_thread(self, session_id, instance_id, saved):
        """A thread whose last prepared turn saved the given exact selection."""
        sessions = await self.native_sessions()
        async with sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            db.add(Session(id=session_id, owner_id="actor", model="test", visibility="shared",
                           surface="slack", workspace="{}"))
            await db.flush()
            db.add(Turn(
                id="turn-" + session_id, session_id=session_id, actor_id="actor", model="test",
                prompt="First message", request_key="first-message", request_fingerprint="synthetic",
                workflow_id="workflow-" + session_id, preparation="{}", connections=json.dumps(saved),
            ))
        thread = SlackThread(session_id=session_id, instance_id=instance_id, team_id=TEAM,
                             channel_id=CHANNEL, thread_ts=STAMP)
        events = SlackEvents(SimpleNamespace(
            connections=self.connections_service(),
            runtime=SimpleNamespace(database=SimpleNamespace(sessions=sessions)),
        ))
        return events, thread

    def event(self, app=APP_A, bot=BOT_A):
        return {
            "type": "event_callback", "api_app_id": app, "team_id": TEAM, "event_id": "EvSAME",
            "authorizations": [{"team_id": TEAM, "user_id": bot, "is_bot": True, "is_enterprise_install": False}],
        }

    def sign(self, raw):
        stamp = str(int(time.time()))
        return {
            "x-slack-request-timestamp": stamp,
            "x-slack-signature": "v0=" + hmac.new(
                self.settings.slack_signing_secret.encode(), b"v0:" + stamp.encode() + b":" + raw, hashlib.sha256,
            ).hexdigest(),
        }

    def client(self):
        app = FastAPI()
        app.include_router(self.slack.routes())
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def post_event(self, client, payload):
        raw = json.dumps(payload).encode()
        return await client.post("/hooks/slack/events", content=raw, headers=self.sign(raw))

    async def test_signed_requests_survive_restart_without_switching_installations(self):
        a, b = self.draft("A"), self.draft("B")
        self.connect(a, APP_A, BOT_A)
        self.connect(b, APP_B, BOT_B)
        async with self.client() as client:
            for event in (self.event(), self.event(APP_B, BOT_B), self.event()):
                response = await self.post_event(client, event)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"ok": True})
        restart = self.product_slack()
        inbox = [restart.inbox.decode(row["payload"])
                 for row in self.store.rows("SELECT payload FROM coordinator_hooks")]
        self.assertEqual({row["instance_id"] for row in inbox}, {a, b})
        self.assertEqual(len(inbox), 2)
        self.connect(a, APP_A, BOT_A)
        for row in inbox:
            if row["instance_id"] == a:
                with self.assertRaises(HTTPException) as error:
                    await restart.receive_payload(row)
                self.assertEqual(error.exception.status_code, 403)
            else:
                await restart.receive_payload(row)
        payload, installed = restart.events.receive.call_args.args
        self.assertEqual((payload["api_app_id"], installed["instance_id"]), (APP_B, b))
        restart.events.receive.assert_awaited_once()

    async def test_unproved_and_ambiguous_requests_do_not_enter_inbox(self):
        a, b = self.draft("A"), self.draft("B")
        self.connect(a, APP_A, BOT_A)
        self.connect(b, APP_B, BOT_B, ingress=False)
        async with self.client() as client:
            raw = json.dumps(self.event()).encode()
            response = await client.post("/hooks/slack/events", content=raw + b" ", headers=self.sign(raw))
            self.assertEqual(response.status_code, 401)
            response = await self.post_event(client, self.event(APP_B, BOT_B))
            self.assertEqual(response.status_code, 403)
            response = await self.post_event(client, self.event(APP_A, BOT_B))
            self.assertEqual(response.status_code, 403)
            self.connect(b, APP_A, BOT_A, ingress=False)
            set_policy(self.store, self.security, b, False, False)
            response = await self.post_event(client, self.event())
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.store.rows("SELECT id FROM coordinator_hooks"), [])

    def save_bot(self, instance_id, bot):
        self.store.execute(
            "UPDATE connections SET encrypted=? WHERE instance_id=?",
            (self.security.encrypt(json.dumps({"bot": bot})), instance_id),
        )

    def test_input_channel_needs_the_signed_intake_rules(self):
        bot = {"access_token": "token-a", "app_id": APP_A, "bot_user_id": BOT_A,
               "team": {"id": TEAM}, "scope": "chat:write", "slack_ingress": True}
        a = self.draft("A")
        self.assertFalse(self.slack.ingress_ready())
        self.connect(a, APP_A, BOT_A, ingress=False)
        self.assertFalse(self.slack.ingress_ready())
        self.save_bot(a, bot)
        self.assertTrue(self.slack.ingress_ready())
        # The intake cannot verify a bot without the app its event names.
        self.save_bot(a, {**bot, "app_id": None})
        self.assertFalse(self.slack.ingress_ready())
        # An enterprise installation is never addressed by one verified bot.
        self.save_bot(a, {**bot, "is_enterprise_install": True})
        self.assertFalse(self.slack.ingress_ready())
        self.save_bot(a, bot)
        self.settings.slack_session_users = " , "
        self.assertFalse(self.slack.ingress_ready())
        self.settings.slack_session_users = "*"
        set_policy(self.store, self.security, a, False, False)
        self.assertFalse(self.slack.ingress_ready())
        set_policy(self.store, self.security, a, True, False)
        self.assertTrue(self.slack.ingress_ready())
        # Two rows claiming one selector can never be resolved to a single bot.
        self.save_bot(self.draft("B"), {**bot, "access_token": "token-b"})
        self.assertFalse(self.slack.ingress_ready())

    async def test_malformed_matching_policy_never_relabels_to_a_sibling(self):
        a, b = self.draft("A"), self.draft("B")
        self.connect(a, APP_A, BOT_A)
        self.connect(b, APP_A, BOT_A)
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools) VALUES(?,?,?,?)",
            (a, 1, 0, "not-json"),
        )
        self.connectors.request = AsyncMock()
        async with self.client() as client:
            response = await self.post_event(client, self.event())
            self.assertEqual(response.status_code, 403)
        self.connectors.request.assert_not_awaited()
        self.assertEqual(self.store.rows("SELECT id FROM coordinator_hooks"), [])
        # An unambiguously different signed app still resolves.
        c = self.draft("C")
        self.connect(c, APP_B, BOT_B)
        async with self.client() as client:
            response = await self.post_event(client, self.event(APP_B, BOT_B))
            self.assertEqual(response.status_code, 200)
        rows = self.store.rows("SELECT payload FROM coordinator_hooks")
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.slack.inbox.decode(rows[0]["payload"])["instance_id"], c)
        self.connectors.request.assert_not_awaited()

    async def test_bot_token_never_refreshes_a_replacement_epoch(self):
        a = self.draft("A")
        installed = self.install(a, app=APP_A, bot=BOT_A, expires_at=1, refresh_token="stale-refresh")
        self.connect(a, APP_A, BOT_B)
        self.expire_current(a)
        self.connectors.request = AsyncMock()
        with self.assertRaises(HTTPException) as error:
            await self.slack.bot_token(installed)
        self.assertEqual(error.exception.status_code, 403)
        self.connectors.request.assert_not_awaited()

    async def test_bot_token_refreshes_the_captured_epoch(self):
        a = self.draft("A")
        installed = self.install(a, app=APP_A, bot=BOT_A, expires_at=1, refresh_token="refresh")

        async def exchange(provider, *, refresh_token):
            self.assertEqual((provider, refresh_token), ("slack", "refresh"))
            return {"access_token": "fresh-token", "expires_at": time.time() + 3600}

        self.connectors.exchange = exchange
        self.assertEqual(await self.slack.bot_token(installed), "fresh-token")

    async def test_interaction_can_never_select_first_same_app_and_team(self):
        a, b = self.draft("A"), self.draft("B")
        self.connect(a, APP_A, BOT_A)
        self.connect(b, APP_A, BOT_B)
        self.assertEqual(self.slack.resolve_inbound(self.event(), interaction=False)["instance_id"], a)
        self.assertEqual(self.slack.resolve_inbound(self.event(APP_A, BOT_B), interaction=False)["instance_id"], b)
        with self.assertRaises(HTTPException) as error:
            self.slack.resolve_inbound({"api_app_id": APP_A, "team": {"id": TEAM}}, interaction=True)
        self.assertEqual(error.exception.status_code, 403)

    async def test_automation_receives_verified_authority_and_not_an_insufficient_bot(self):
        receive = AsyncMock()
        classify = AsyncMock(return_value=True)
        runtime = SimpleNamespace(
            database=SimpleNamespace(), product_automation_events=SimpleNamespace(receive_verified=receive),
        )
        events = SlackEvents(SimpleNamespace(runtime=runtime, automation_channel_allowed=classify))
        event = {"type": "message", "channel": CHANNEL}
        payload = {**self.event(), "event": event}
        permitted = {"instance_id": "one", "authority": "revision-one",
                     "scopes": ["channels:read", "channels:history"]}
        lacking_history = {**permitted, "instance_id": "other", "authority": "other-revision",
                           "scopes": ["channels:read"]}
        await events._automation(payload, event, lacking_history)
        receive.assert_not_awaited()
        classify.assert_not_awaited()
        await events._automation(payload, event, permitted)
        receive.assert_awaited_once_with(payload, authority="revision-one")
        classify.assert_awaited_once_with(CHANNEL, permitted)

    async def test_organization_oauth_bot_must_match_verified_user_workspace(self):
        auth = {"ok": True, "team_id": TEAM, "user_id": BOT_A, "bot_id": "B00000001"}
        self.connectors.request = AsyncMock(return_value=auth)
        credentials = {
            "kind": "oauth", "id": AUTHOR,
            "bot": {"access_token": "synthetic", "team": {"id": TEAM}, "bot_user_id": BOT_A,
                    "app_id": APP_A, "is_enterprise_install": False},
        }
        user_auth = {"ok": True, "team_id": TEAM, "user_id": AUTHOR}
        await verify_organization_installation(self.connectors, credentials, user_auth)
        self.assertTrue(credentials["bot"]["slack_ingress"])
        self.connectors.request.return_value = {**auth, "team_id": "T00000002"}
        with self.assertRaises(ConnectorError):
            await verify_organization_installation(self.connectors, credentials, user_auth)
        self.assertNotIn("slack_ingress", credentials["bot"])

    async def test_file_metadata_uses_only_the_verified_bot_and_never_after_revocation(self):
        a, b = self.draft("A"), self.draft("B")
        self.connect(a, APP_A, BOT_A)
        self.connect(b, APP_B, BOT_B)
        request = AsyncMock(return_value={"ok": True, "file": {"id": "F00000001", "is_external": True}})
        reader = SlackFiles(
            self.settings, request=request, bot_token=self.slack.bot_token,
            require_installation=self.slack.require_installation,
        )
        installed = self.slack.installation(b)
        with self.assertRaises(SlackFileError):
            await reader.read("F00000001", installed)
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer " + b)
        self.connect(b, APP_B, BOT_B)
        with self.assertRaises(HTTPException) as error:
            await reader.read("F00000001", installed)
        self.assertEqual(error.exception.status_code, 403)
        request.assert_awaited_once()

    async def test_verified_user_only_account_does_not_block_the_signed_bot(self):
        bot = self.draft("Bot")
        self.connect(bot, APP_A, BOT_A)
        search = self.draft("Search")
        row = self.connectors.instance(search)
        save_if_unchanged(
            self.store, self.security, search,
            {"kind": "oauth", "id": AUTHOR, "access_token": "xoxp-demo",
             "team_id": TEAM, "scope": "search:read"},
            row["label"], self.connectors.connection_revision(search), expected_generation=row["generation"],
        )
        async with self.client() as client:
            response = await self.post_event(client, self.event())
        self.assertEqual(response.status_code, 200, response.text)
        rows = self.store.rows("SELECT payload FROM coordinator_hooks")
        self.assertEqual([self.slack.inbox.decode(row["payload"])["instance_id"] for row in rows], [bot])

    async def test_unreadable_bot_candidate_still_blocks_a_signed_sibling(self):
        bot = self.draft("Bot")
        self.connect(bot, APP_B, BOT_B)
        broken = self.draft("Broken")
        row = self.connectors.instance(broken)
        save_if_unchanged(
            self.store, self.security, broken,
            {"team_id": TEAM, "bot": {"access_token": "xoxb-demo", "team": {"id": TEAM}}},
            row["label"], self.connectors.connection_revision(broken), expected_generation=row["generation"],
        )
        async with self.client() as client:
            response = await self.post_event(client, self.event())
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.store.rows("SELECT id FROM coordinator_hooks"), [])

    async def test_a_bot_named_without_a_token_stays_an_ambiguous_candidate(self):
        cleared = self.draft("Cleared")
        self.connect(cleared, APP_A, BOT_A)
        live = self.draft("Live")
        self.connect(live, APP_A, BOT_A)
        row = self.connectors.instance(cleared)
        save_if_unchanged(
            self.store, self.security, cleared,
            {"kind": "oauth", "access_token": "xoxp-demo", "team_id": TEAM,
             "bot": {"app_id": APP_A, "bot_user_id": BOT_A, "team": {"id": TEAM}}},
            row["label"], self.connectors.connection_revision(cleared), expected_generation=row["generation"],
        )
        async with self.client() as client:
            response = await self.post_event(client, self.event())
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.store.rows("SELECT id FROM coordinator_hooks"), [])

    async def test_user_only_enrollment_alone_never_receives_a_signed_event(self):
        search = self.draft("Search")
        row = self.connectors.instance(search)
        save_if_unchanged(
            self.store, self.security, search,
            {"kind": "oauth", "id": AUTHOR, "access_token": "xoxp-demo", "team_id": TEAM},
            row["label"], self.connectors.connection_revision(search), expected_generation=row["generation"],
        )
        async with self.client() as client:
            response = await self.post_event(client, self.event())
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.store.rows("SELECT id FROM coordinator_hooks"), [])

    async def test_saved_selection_resolves_the_installation_of_a_slack_grant(self):
        a = self.draft("Slack A")
        self.connect(a, APP_A, BOT_A)
        b = self.draft("Slack B")
        self.connect(b, APP_B, BOT_B)
        self.seed_account("00000000-1111-4111-8111-111111111111", "gitlab", "GitLab", {
            "base_url": "https://git.example.test/installation", "token": "synthetic-token",
            "account_scope": "full", "kind": "personal", AUTHORITY: "synthetic-authority",
        })
        service = self.connections_service()
        own = self.slack_bot_grant(service, a)
        sibling = self.slack_bot_grant(service, b)
        gitlab, = [
            grant for instance_id, grant in service._grant_pairs("actor", shared_session=True, surface="web")
            if instance_id == "00000000-1111-4111-8111-111111111111"
        ]
        events = SlackEvents(SimpleNamespace(connections=service, runtime=SimpleNamespace(database=None)))
        kept = await events._selections("actor", [own.id, sibling.id, gitlab.id], a)
        self.assertEqual(sorted(kept), sorted([own.id, gitlab.id]))

    async def test_crowded_catalog_keeps_the_saved_exact_selection(self):
        a = self.draft("Slack A")
        self.connect(a, APP_A, BOT_A)
        installed = self.slack.installation(a)
        for index in range(30):
            instance_id = f"{index:08d}-1111-4111-8111-111111111111"
            self.seed_account(instance_id, "gitlab", f"GitLab {index}", {
                "base_url": "https://git.example.test/installation", "token": f"synthetic-token-{index}",
                "account_scope": "full", "kind": "personal", AUTHORITY: f"synthetic-authority-{index}",
            })
        service = self.connections_service()
        pairs = service._grant_pairs("actor", shared_session=True, surface="web")
        gitlab, = [
            grant for instance_id, grant in pairs
            if instance_id == "00000000-1111-4111-8111-111111111111"
        ]
        slack = self.slack_bot_grant(service, a)
        events, thread = await self.prepared_thread("session-crowded", a, [gitlab.id, slack.id])
        submission = await events._prepare(
            self.slack_message(), SimpleNamespace(id="actor"), None, installed, thread=thread,
        )
        self.assertEqual(submission.body.connections, sorted([gitlab.id, slack.id]))

    async def test_new_thread_selects_only_this_installation_and_never_the_catalog(self):
        a = self.draft("Slack A")
        self.connect(a, APP_A, BOT_A)
        installed = self.slack.installation(a)
        for index in range(30):
            self.seed_account(f"{index:08d}-1111-4111-8111-111111111111", "gitlab", f"GitLab {index}", {
                "base_url": "https://git.example.test/installation", "token": f"synthetic-token-{index}",
                "account_scope": "full", "kind": "personal", AUTHORITY: f"synthetic-authority-{index}",
            })
        service = self.connections_service()
        own = [
            row["id"] for row in await service.catalog("actor", shared_session=True, surface="slack")
            if row["instance_id"] == a
        ]
        self.assertEqual(len(own), 1)
        events = SlackEvents(SimpleNamespace(
            connections=service,
            runtime=SimpleNamespace(database=SimpleNamespace(sessions=None)),
        ))
        submission = await events._prepare(
            self.slack_message(), SimpleNamespace(id="actor"), None, installed,
        )
        self.assertEqual(submission.body.connections, own)

    async def test_failed_threads_link_to_the_session_without_exporting_private_history(self):
        sessions = await self.native_sessions()
        runtime = self.slack.runtime = SimpleNamespace(
            database=SimpleNamespace(sessions=sessions), security=NativeSecurity(Fernet.generate_key()),
            settings=SimpleNamespace(public_url=self.settings.public_url, slack_team_id=TEAM),
        )
        instance = self.draft("Slack")
        self.connect(instance, APP_A, BOT_A)
        async with sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            for key in (instance, STANDALONE_SLACK_INSTANCE):
                db.add(Session(id=key, owner_id="actor", model="test", surface="slack",
                               visibility="shared" if key == instance else "private"))
                await db.flush()
                db.add(Turn(id=key, session_id=key, actor_id="actor", model="test", prompt="private prompt",
                            request_key="message", request_fingerprint="test", workflow_id=key,
                            status="failed", error="private diagnostic"))
                db.add(SlackThread(session_id=key, instance_id=key, team_id=TEAM, channel_id=CHANNEL, thread_ts=STAMP))
            db.add(ProductSlackBinding(session_id=instance, instance_id=instance, requester_id="actor",
                                       team_id=TEAM, channel_id=CHANNEL, thread_ts=STAMP, started_ts=STAMP,
                                       connection_authority=self.slack.installation(instance)["authority"]))
        await stage_deliveries(runtime)
        await self.slack.stage()
        async with sessions() as db:
            rows = list(await db.scalars(select(Delivery)))
        self.assertCountEqual([row.turn_id for row in rows], [instance, STANDALONE_SLACK_INSTANCE])
        for row in rows:
            notice = json.loads(runtime.security.unseal(row.content))
            self.assertIn(f"/#{row.session_id}", notice["text"])
            self.assertNotIn("private", json.dumps(notice))
            self.assertNotIn("upload", notice)
            product = row.turn_id == instance
            identity = f"product-slack:{instance}:failed:debug" if product else f"slack-answer:{row.turn_id}:debug"
            async with sessions.begin() as db:
                pending = Delivery(id=identity, identity=identity, turn_id=row.turn_id, session_id=row.session_id,
                                   destination=row.destination, content=runtime.security.seal({"upload": {}}))
                db.add(pending)
            self.assertTrue(await skip_obsolete(runtime, pending, product=product))
            async with sessions.begin() as db:
                queued = await db.get(Delivery, row.id)
                queued.content = runtime.security.seal({"text": "private exception", "blocks": [{"text": "private"}]})
                if product:
                    db.add(ProductTurnAuthority(turn_id=row.turn_id, actor_id="actor", authority_version="a" * 64))

            sent = []

            def provider(request, sent=sent):
                sent.append(json.loads(request.content))
                return httpx.Response(200, json={"ok": True, "ts": STAMP, "channel": CHANNEL})

            async with httpx.AsyncClient(base_url="http://slack.test/", transport=httpx.MockTransport(provider)) as client:
                for _ in range(2):
                    if product:
                        await self.slack.deliver(client, queued)
                    else:
                        await deliver_one(runtime, client, queued)
            self.assertEqual(len(sent), 1)
            self.assertIn(f"/#{row.session_id}", sent[0]["text"])
            self.assertNotIn("private", json.dumps(sent))

    async def test_delivery_uses_saved_instance_and_does_not_send_after_reauth(self):
        a, b = self.draft("A"), self.draft("B")
        self.connect(a, APP_A, BOT_A)
        self.connect(b, APP_B, BOT_B)
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.store.path}")
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        security = NativeSecurity(Fernet.generate_key())
        self.slack.runtime = SimpleNamespace(database=SimpleNamespace(sessions=sessions), security=security)
        async with sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            for instance_id in (a, b):
                db.add(Session(id=instance_id, owner_id="actor", model="test", visibility="shared", surface="slack"))
                await db.flush()
                db.add(Turn(id=instance_id, session_id=instance_id, actor_id="actor", model="test", prompt="test",
                            request_key="message", request_fingerprint="test", workflow_id=instance_id))
                await db.flush()
                db.add_all([
                    SlackThread(session_id=instance_id, instance_id=instance_id,
                                team_id=TEAM, channel_id=CHANNEL, thread_ts=STAMP),
                    ProductSlackBinding(session_id=instance_id, instance_id=instance_id, requester_id="actor",
                                        team_id=TEAM, channel_id=CHANNEL, thread_ts=STAMP, started_ts=STAMP,
                                        connection_authority=self.slack.installation(instance_id)["authority"]),
                    ProductTurnAuthority(turn_id=instance_id, actor_id="actor", authority_version="a" * 64),
                    Delivery(id=instance_id, identity="product-slack:" + instance_id + ":control", session_id=instance_id,
                             turn_id=instance_id, destination=json.dumps({"channel": CHANNEL, "thread_ts": STAMP}),
                             content=security.seal({"text": instance_id})),
                ])
        conversations = SlackConversations(self.slack)
        target = {"team_id": TEAM, "channel_id": CHANNEL, "thread_ts": STAMP}
        for instance_id in (a, b):
            thread = await conversations.find({**target, "instance_id": instance_id})
            self.assertEqual(thread.session_id, instance_id)
        async with sessions.begin() as db:
            turn = await db.get(Turn, a)
            turn.status, turn.conversation = "waiting", "not accessed by foreign installation"
        self.slack.actor = AsyncMock(return_value=(SimpleNamespace(id="actor"), None))
        with self.assertRaises(HTTPException) as error:
            await ProductSlack.interact(self.slack, {
                "team": {"id": TEAM}, "user": {"id": AUTHOR}, "channel": {"id": CHANNEL},
                "message": {"thread_ts": STAMP, "ts": STAMP},
                "actions": [{"action_id": "taskonaut_native_approve", "value": a}],
            }, self.slack.installation(b))
        self.assertEqual(error.exception.status_code, 403)
        self.connect(a, APP_A, BOT_A)
        sent = []

        def provider(request):
            sent.append((request.headers["Authorization"], json.loads(request.content)["text"]))
            return httpx.Response(200, json={"ok": True, "ts": "1700000001.000001", "channel": CHANNEL})

        async with sessions() as db:
            deliveries = [await db.get(Delivery, instance_id) for instance_id in (a, b)]
        async with httpx.AsyncClient(
            base_url="http://slack.test/", transport=httpx.MockTransport(provider),
        ) as client:
            for delivery in deliveries:
                await self.slack.deliver(client, delivery)
        self.assertEqual(sent, [("Bearer " + b, b)])
        async with sessions() as db:
            self.assertEqual((await db.get(Delivery, a)).status, "suppressed")
            self.assertEqual((await db.get(Delivery, b)).status, "sent")
