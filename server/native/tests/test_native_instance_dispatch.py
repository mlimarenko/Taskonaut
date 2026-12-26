"""Exact Slack installation transport, bot-token guard and DM binding.

Two named Slack installations share their external workspace and bot
identifiers. Every grant must still resolve and dispatch through its own
instance: the sibling's bot token is never minted or sent, a DM read needs the
persisted thread/binding of the selected installation, and a revocation or a
handoff while a worker waits stops before the first provider request.
"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app.connectors import Connectors
from app.db import Store
from cryptography.fernet import Fernet
from fastapi import HTTPException
from native.tests.connection_instances import catalog_grants, connect, seed_instance
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select

from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.models import Base, Session, SlackThread, Turn, User
from taskonaut.product_connections import ProductConnections
from taskonaut.product_slack_models import ProductSlackBinding
from taskonaut.security import Security
from taskonaut.settings import Settings

INSTANCE_ONE = "30000000-0000-4000-8000-000000000001"
INSTANCE_TWO = "30000000-0000-4000-8000-000000000002"
TEAM = "T0OVERLAP"
BOT_USER = "U0OVERLAP"
DM = "D0OVERLAP"
THREAD_TS = "1700000000.000100"
SCOPE = "chat:write,reactions:read,im:history"


def slack_credentials(bot_token, user_token):
    """One installation's pair; the external workspace and bot IDs are shared."""
    return {
        "access_token": user_token, "kind": "oauth", "team": {"id": TEAM},
        "bot": {"access_token": bot_token, "scope": SCOPE, "bot_user_id": BOT_USER,
                "bot_id": "B0OVERLAP", "app_id": "A0OVERLAP", "team": {"id": TEAM}},
    }


class NativeInstanceDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        directory = tempfile.TemporaryDirectory(prefix="native-instance-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        security = Security(Fernet.generate_key())
        self.security = security
        self.store = Store(self.directory)
        self.database = Database(
            Settings(_env_file=None, data_dir=self.directory,
                     database_url=f"sqlite+aiosqlite:///{self.store.path}",
                     product_mode="standalone", database_schema=""),
            security,
        )
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        def require(_request, *, mutation=False, admin=False):
            return {"id": "operator", "role": "admin"}

        self.source_security = SimpleNamespace(
            encrypt=security.seal, decrypt=lambda value: security.unseal(value).decode(),
            require=require,
        )
        self.source_settings = SimpleNamespace(
            public_url="https://taskonaut.example.test",
            cloudflare_access_login=False,
            organization_identity_allowed=lambda email: email == "actor@example.test",
            **{f"{provider}_{field}": "" for provider in ("linear", "notion", "slack")
               for field in ("client_id", "client_secret")},
        )
        product = SimpleNamespace(
            store_proxy=self.store, security=self.source_security,
            settings=self.source_settings, identity=SimpleNamespace(schema=None),
        )
        self.service = ProductConnections(product, self.database)
        self.database.product_connections = self.service

        seed_instance(self.store, "slack", INSTANCE_ONE, "One")
        seed_instance(self.store, "slack", INSTANCE_TWO, "Two")
        connect(self.store, self.source_security, INSTANCE_ONE,
                slack_credentials("xoxb-one", "xoxp-one"), "One")
        connect(self.store, self.source_security, INSTANCE_TWO,
                slack_credentials("xoxb-two", "xoxp-two"), "Two")

        # The requester's verified identity lives in the source user directory.
        self.store.execute(
            "CREATE TABLE IF NOT EXISTS authentication_policy "
            "(id INTEGER PRIMARY KEY, login_policy TEXT, revision INTEGER)")
        self.store.execute("INSERT INTO authentication_policy VALUES(1,'sso',1)")
        self.store.execute(
            "INSERT INTO users(id,kind,email,name,created_at,updated_at) "
            "VALUES('actor','google','actor@example.test','Actor',?,?)",
            ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused",
                        role="admin"))

        self.requests = []
        self.mints = []
        self.during_mint = None
        self.after_token = None

        def respond(request):
            self.requests.append(
                (request.method, request.url.path, request.headers.get("Authorization", "")))
            assert request.url.host == "slack.com", request.url.host
            if request.url.path == "/api/oauth.v2.access":
                return httpx.Response(200, json={
                    "ok": True, "access_token": "xoxb-refreshed", "token_type": "bot",
                    "expires_in": 3600, "team": {"id": TEAM}})
            return httpx.Response(200, json={"ok": True, "has_more": False, "messages": [
                {"ts": THREAD_TS, "text": "Bound history"}]})

        transport = httpx.MockTransport(respond)
        client = patch("app.connectors.httpx.AsyncClient",
                       side_effect=lambda **kw: self.original_client(transport=transport, **kw))
        self.original_client = httpx.AsyncClient
        client.start()
        self.addCleanup(client.stop)

        original = Connectors.slack_bot_token

        async def slack_bot_token(connectors, instance_id):
            self.mints.append(instance_id)
            if self.during_mint is not None:
                pending, self.during_mint = self.during_mint, None
                await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(pending(), self.loop))
            return await original(connectors, instance_id)

        supplier = patch.object(Connectors, "slack_bot_token", new=slack_bot_token)
        supplier.start()
        self.addCleanup(supplier.stop)

        original_token = ProductConnections.bot_token

        async def bot_token(service, scope, grant, *, authorize=None):
            token = await original_token(service, scope, grant, authorize=authorize)
            if self.after_token is not None:
                pending, self.after_token = self.after_token, None
                await pending()
            return token

        between = patch.object(ProductConnections, "bot_token", new=bot_token)
        between.start()
        self.addCleanup(between.stop)

    async def bot_grant(self, instance, *, surface="web"):
        candidates = await catalog_grants(self.service, "actor", instance)
        grant = next(item for item in candidates
                     if item.kind == "slack" and item.policy["product"]["access"] == "bot")
        if surface == "web":
            return grant
        resolved, = await self.service.resolve_grants("actor", [grant.id], surface=surface)
        return resolved

    async def open_scope(self, grant, *, surface, name):
        session_id, turn_id = name, name + "-turn"
        scope = RunScope(session_id, turn_id, "actor", "test", grants=[grant], surface=surface)
        async with self.database.sessions.begin() as db:
            db.add(Session(id=session_id, owner_id="actor", model="test", visibility="private",
                           surface=surface, status="running", active_turn=turn_id,
                           workspace_scope=scope.workspace_key))
            await db.flush()
            db.add(Turn(id=turn_id, session_id=session_id, actor_id="actor", model="test",
                        status="running", request_key=turn_id, request_fingerprint=turn_id,
                        prompt=self.security.seal(""), workflow_id=turn_id,
                        connections=json.dumps([grant.id])))
        return scope

    def ctx(self, scope):
        return SimpleNamespace(deps=scope, run_id="run", tool_call_id="call",
                               metadata={"taskonaut_input_id": scope.turn_id})

    async def bind_dm(self, session_id, instance, authority, *, requester="actor", channel=DM):
        async with self.database.sessions.begin() as db:
            db.add(SlackThread(instance_id=instance, team_id=TEAM, channel_id=channel,
                               thread_ts=THREAD_TS, session_id=session_id))
            await db.flush()
            db.add(ProductSlackBinding(
                session_id=session_id, requester_id=requester, instance_id=instance,
                team_id=TEAM, channel_id=channel, thread_ts=THREAD_TS, started_ts=THREAD_TS,
                connection_authority=authority,
            ))

    async def move_dm(self, session_id, instance, authority):
        """A sibling installation takes over the stored conversation."""
        async with self.database.sessions.begin() as db:
            thread = await db.scalar(select(SlackThread).where(
                SlackThread.session_id == session_id))
            binding = await db.get(ProductSlackBinding, session_id)
            assert thread is not None and binding is not None
            thread.instance_id = instance
            binding.instance_id = instance
            binding.connection_authority = authority

    async def dispatch(self, scope, grant, operation, arguments):
        return await self.service.execution.tool(
            scope, grant, operation, arguments, ctx=self.ctx(scope))

    async def dm_scope(self, instance, *, name):
        grant = await self.bot_grant(instance, surface="slack")
        scope = await self.open_scope(grant, surface="slack", name=name)
        installed = await self.service.slack_installation_for_grant(grant)
        await self.bind_dm(scope.session_id, instance, installed["authority"])
        return grant, scope

    async def test_bot_history_uses_the_selected_installation(self):
        grant, scope = await self.dm_scope(INSTANCE_ONE, name="dm-one")
        result = await self.dispatch(scope, grant, "slack_channel", {"channel": DM})
        self.assertEqual(result["messages"][0]["text"], "Bound history")
        self.assertEqual(self.mints, [INSTANCE_ONE])
        self.assertEqual(self.requests,
                         [("GET", "/api/conversations.history", "Bearer xoxb-one")])

    async def test_sibling_installation_keeps_its_own_bot(self):
        grant, scope = await self.dm_scope(INSTANCE_TWO, name="dm-two")
        await self.dispatch(scope, grant, "slack_channel", {"channel": DM})
        self.assertEqual(self.mints, [INSTANCE_TWO])
        self.assertEqual([token for _, _, token in self.requests], ["Bearer xoxb-two"])

    async def test_binding_of_a_sibling_installation_mints_and_sends_nothing(self):
        grant, scope = await self.dm_scope(INSTANCE_ONE, name="dm-moved")
        moved = await self.service.slack_installation_for_grant(
            await self.bot_grant(INSTANCE_TWO, surface="slack"))
        await self.move_dm(scope.session_id, INSTANCE_TWO, moved["authority"])
        with self.assertRaisesRegex(ToolFailed, "bound installation"):
            await self.dispatch(scope, grant, "slack_channel", {"channel": DM})
        self.assertEqual(self.mints, [])
        self.assertEqual(self.requests, [])

    async def test_handoff_during_the_bot_token_wait_sends_no_request(self):
        grant, scope = await self.dm_scope(INSTANCE_ONE, name="dm-mint-wait")
        moved = await self.service.slack_installation_for_grant(
            await self.bot_grant(INSTANCE_TWO, surface="slack"))

        async def handoff():
            await self.move_dm(scope.session_id, INSTANCE_TWO, moved["authority"])

        self.during_mint = handoff
        with self.assertRaisesRegex(ToolFailed, "bound installation"):
            await self.dispatch(scope, grant, "slack_channel", {"channel": DM})
        # The token was minted under the live grant, but the conversation no
        # longer belongs to it, so the read never reached Slack.
        self.assertEqual(self.mints, [INSTANCE_ONE])
        self.assertEqual(self.requests, [])

    async def test_handoff_after_the_token_release_sends_no_request(self):
        grant, scope = await self.dm_scope(INSTANCE_ONE, name="dm-token-wait")
        moved = await self.service.slack_installation_for_grant(
            await self.bot_grant(INSTANCE_TWO, surface="slack"))

        async def handoff():
            await self.move_dm(scope.session_id, INSTANCE_TWO, moved["authority"])

        self.after_token = handoff
        with self.assertRaisesRegex(ToolFailed, "bound installation"):
            await self.dispatch(scope, grant, "slack_channel", {"channel": DM})
        self.assertEqual(self.mints, [INSTANCE_ONE])
        self.assertEqual(self.requests, [])

    async def test_revoked_installation_mints_and_sends_nothing(self):
        grant, scope = await self.dm_scope(INSTANCE_ONE, name="dm-revoked")
        connect(self.store, self.source_security, INSTANCE_ONE,
                slack_credentials("xoxb-rotated", "xoxp-rotated"), "Reconnected")
        with self.assertRaises((HTTPException, PermissionError, ToolFailed)):
            await self.dispatch(scope, grant, "slack_channel", {"channel": DM})
        self.assertEqual(self.mints, [])
        self.assertEqual(self.requests, [])
        # The unchanged sibling still dispatches through its own bot.
        sibling, sibling_scope = await self.dm_scope(INSTANCE_TWO, name="dm-sibling")
        await self.dispatch(sibling_scope, sibling, "slack_channel", {"channel": DM})
        self.assertEqual(self.mints, [INSTANCE_TWO])
        self.assertEqual([token for _, _, token in self.requests], ["Bearer xoxb-two"])

    async def test_wrong_requester_mints_and_sends_nothing(self):
        grant = await self.bot_grant(INSTANCE_ONE, surface="slack")
        scope = await self.open_scope(grant, surface="slack", name="dm-other")
        installed = await self.service.slack_installation_for_grant(grant)
        await self.bind_dm(scope.session_id, INSTANCE_ONE, installed["authority"],
                           requester="someone-else")
        with self.assertRaisesRegex(ToolFailed, "verified requester"):
            await self.dispatch(scope, grant, "slack_channel", {"channel": DM})
        self.assertEqual(self.mints, [])
        self.assertEqual(self.requests, [])

    async def test_bot_grant_as_bot_false_never_borrows_a_user_token(self):
        grant = await self.bot_grant(INSTANCE_ONE)
        scope = await self.open_scope(grant, surface="web", name="bot-channel")
        await self.dispatch(scope, grant, "slack_channel",
                            {"channel": "C0OVERLAP", "as_bot": False})
        self.assertEqual(self.mints, [INSTANCE_ONE])
        self.assertEqual([token for _, _, token in self.requests], ["Bearer xoxb-one"])
        self.assertNotIn("Bearer xoxp-one", " ".join(token for _, _, token in self.requests))

    async def test_bot_token_refresh_is_guarded_against_revocation(self):
        import time

        from app.connection_authority import set_policy

        expiring = slack_credentials("xoxb-expiring", "xoxp-expiring")
        expiring["bot"].update(expires_at=time.time() - 3600, refresh_token="xoxe-rotating")
        connect(self.store, self.source_security, INSTANCE_ONE, expiring, "Expiring")
        grant, scope = await self.dm_scope(INSTANCE_ONE, name="dm-refresh")

        async def revoke():
            set_policy(self.store, self.source_security, INSTANCE_ONE, False, False, [])

        self.during_mint = revoke
        with self.assertRaises((HTTPException, PermissionError, ToolFailed)):
            await self.dispatch(scope, grant, "slack_channel", {"channel": DM})
        # The rotating refresh is a provider request: revocation during the
        # wait stops it before Slack sees the refresh.
        self.assertEqual(self.mints, [INSTANCE_ONE])
        self.assertEqual(self.requests, [])

    async def test_personal_owner_read_uses_only_the_personal_token(self):
        personal = self.service.connectors.personal_slack
        instance = personal.create("actor", "Personal")
        personal.save("actor", instance["instance_id"],
                      {"access_token": "xoxp-personal", "kind": "oauth"}, "Personal",
                      personal.grant("actor", instance["instance_id"])["revision"])
        grant, = await catalog_grants(self.service, "actor", instance["instance_id"])
        scope = await self.open_scope(grant, surface="web", name="personal-read")
        await self.dispatch(scope, grant, "slack_channel", {"channel": "C0OVERLAP"})
        self.assertEqual(self.mints, [])
        self.assertEqual([token for _, _, token in self.requests], ["Bearer xoxp-personal"])

    async def test_personal_grant_binding_and_credentials_need_no_connection_row(self):
        from dataclasses import replace
        from unittest.mock import AsyncMock

        from taskonaut.product_connections import instance_binding_for_grant, reuse_grant_binding

        personal = self.service.connectors.personal_slack
        instance = personal.create("actor", "Personal binding")
        personal.save("actor", instance["instance_id"],
                      {"access_token": "xoxp-personal-binding", "kind": "oauth"}, "Personal",
                      personal.grant("actor", instance["instance_id"])["revision"])
        grant, = await catalog_grants(self.service, "actor", instance["instance_id"])
        self.assertEqual(self.store.rows(
            "SELECT * FROM connections WHERE instance_id=?", (instance["instance_id"],),
        ), [])

        instance_id, binding = await instance_binding_for_grant(self.service, grant)
        self.assertEqual(instance_id, instance["instance_id"])
        self.assertIsNotNone(binding)
        self.assertEqual(binding.grant, grant)
        self.assertIsNone(binding.connection)
        with reuse_grant_binding(binding):
            reused = await self.service.credentials_for_grant(grant, authorize=AsyncMock())
        self.assertEqual(reused["access_token"], "xoxp-personal-binding")
        direct = await self.service.credentials_for_grant(grant, authorize=AsyncMock())
        self.assertEqual(direct["access_token"], "xoxp-personal-binding")

        tampered = replace(grant, policy={**grant.policy, "require_approval": True})
        with reuse_grant_binding(binding), self.assertRaises(PermissionError):
            await self.service.credentials_for_grant(tampered, authorize=AsyncMock())

        scope = await self.open_scope(grant, surface="web", name="personal-binding")
        await self.dispatch(scope, grant, "slack_channel", {"channel": "C0OVERLAP"})
        self.assertEqual(self.mints, [])
        self.assertEqual([token for _, _, token in self.requests], ["Bearer xoxp-personal-binding"])


if __name__ == "__main__":
    unittest.main()
