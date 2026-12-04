import asyncio
import json
import os
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import psycopg
from app.config import Settings as ProductSettings
from app.db import Store
from app.schema_initializers import (
    initialize_authentication_policy,
    initialize_external_identities,
    initialize_user_roles,
)
from cryptography.fernet import Fernet
from fastapi import FastAPI, Response
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import func, select

from taskonaut.agent_graph_contracts import AgentEdge, AgentGraphDefinition, ConditionNode
from taskonaut.agent_graph_models import AgentGraphAdmission
from taskonaut.api import create_app
from taskonaut.contracts import NewSession
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import ProductTurnAuthority, Turn, User
from taskonaut.product_botron_telegram import BotronTelegramSettings, routes
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.product_lifecycle import ProductRoleMiddleware
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings

HOOK = "/hooks/botron/telegram"
POSTGRES = os.environ.get("TASKONAUT_TEST_POSTGRES")
ADDRESS = {"instance_id": "test-flow", "bot_id": 11001, "chat_id": -1000012, "topic_id": 17, "sender_id": 42001}
ORIGIN = {"address": ADDRESS, "message_id": 54}
MESSAGE = {"origin": ORIGIN, "text": "Verify this conversation."}


class TelegramBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_unavailable_binding_and_untrusted_inputs_never_resolve_an_actor(self):
        identity = SimpleNamespace(current=AsyncMock())
        runtime = SimpleNamespace(product_identity=identity)
        settings = BotronTelegramSettings(
            binding={"address": ADDRESS, "session_id": str(uuid4()), "user_id": "member", "graph": {"id": "test", "revision": 1}},
            token=token_urlsafe(32),
        )
        app = FastAPI()
        app.include_router(routes(runtime, settings))
        auth = {"Authorization": f"Bearer {settings.token.get_secret_value()}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test.invalid") as client:
            response = await client.post(f"{HOOK}/messages", content=b"not JSON")
            self.assertEqual(response.status_code, 401)
            for name, value in {"instance_id": "other", "bot_id": 77, "chat_id": -900, "topic_id": None, "sender_id": 999}.items():
                event = {**ORIGIN, "address": {**ADDRESS, name: value}}
                response = await client.post(f"{HOOK}/messages", headers=auth, json={**MESSAGE, "origin": event})
                self.assertEqual(response.status_code, 404, name)
            response = await client.post(f"{HOOK}/messages", headers=auth, json={**MESSAGE, "graph": "other"})
            self.assertEqual(response.status_code, 422)
            response = await client.post(f"{HOOK}/messages", headers=auth, content=b"x" * 65_537)
            self.assertEqual(response.status_code, 413)
            response = await client.get(f"{HOOK}/replies/{uuid4()}")
            self.assertEqual(response.status_code, 401)
        identity.current.assert_not_awaited()

        disabled = FastAPI()
        disabled.include_router(routes(runtime, BotronTelegramSettings(binding=None, token=None)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=disabled), base_url="https://test.invalid") as client:
            response = await client.post(f"{HOOK}/messages", headers=auth, json=MESSAGE)
            self.assertEqual(response.status_code, 404)


@unittest.skipUnless(POSTGRES, "isolated PostgreSQL fixture not configured")
class TelegramConversationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        suffix = uuid4().hex[:12]
        self.source_schema, self.native_schema = f"taskonaut_tsk836_{suffix}", f"taskonaut_tsk836_{suffix}_native"
        with psycopg.connect(POSTGRES, autocommit=True) as db:
            db.execute(f'CREATE SCHEMA "{self.source_schema}"')
            db.execute(f'CREATE SCHEMA "{self.native_schema}"')
        self.addCleanup(self.drop_schemas)
        directory = TemporaryDirectory(prefix="botron-channel-")
        self.addCleanup(directory.cleanup)
        data_dir = Path(directory.name)
        issuer = "https://id.test.invalid"
        origin = "https://taskonaut.test.invalid"
        product = ProductSettings(
            _env_file=None, data_dir=data_dir, public_url=origin, session_secret=token_urlsafe(32),
            encryption_key=Fernet.generate_key().decode(), taskonaut_database_url=POSTGRES,
            taskonaut_database_schema=self.source_schema, taskonaut_native_schema=self.native_schema,
            oidc_issuer=issuer, oidc_client_id="fixture", oidc_client_secret=token_urlsafe(32),
            oidc_allowed_endpoint_origins=[issuer], organization_allowed_domains="test.invalid",
            organization_admin_emails="admin@test.invalid",
        )
        store = Store(data_dir, database_url=POSTGRES, database_schema=self.source_schema, database_initialize=True)
        self.addCleanup(store.database.close)
        self.store = store
        initialize_authentication_policy(store)
        initialize_external_identities(store)
        initialize_user_roles(store)
        store.execute("INSERT INTO authentication_policy VALUES (1,'sso',1,'setup','now')")
        claims = {"issuer": issuer, "domain": "test.invalid", "sub": "member", "email": "member@test.invalid"}
        self.member_id = store.external_identity(claims, method="oidc")
        admin_id = store.external_identity({**claims, "sub": "admin", "email": "admin@test.invalid"}, method="oidc")
        runtime = Runtime(Settings(
            _env_file=None, data_dir=data_dir, public_url=origin, database_url=POSTGRES,
            database_schema=self.native_schema, product_mode="standalone", native_schema_mode="auto",
            encryption_key=Fernet.generate_key().decode(),
            default_model="test",
            model_routes=[InferenceRoute(alias="test", model="test", transport="litellm")],
        ))
        runtime.settings.provision_models(("test",))
        self.database = runtime.database
        self.addAsyncCleanup(self.database.engine.dispose)
        await self.database.start()
        identity = ProductIdentityAdapter(product, self.database.engine, schema=self.source_schema)
        self.database.product_identity = runtime.product_identity = identity
        member, administrator = await identity.current(self.member_id), await identity.current(admin_id)
        async with self.database.sessions.begin() as db:
            member_user = await identity.project_native_user(db, member)
            admin_user = await identity.project_native_user(db, administrator)
        self.member = member_user
        self.channel = await self.database.create_session(member_user, NewSession(title="Telegram", visibility="private"))
        self.web = await self.database.create_session(member_user, NewSession(title="Web", visibility="private"))
        outcomes = ("yes", "no", "missing", "error")
        node = ConditionNode(
            id="checked", label="Check", predicate="True", outcomes=outcomes,
            true_outcome="yes", false_outcome="no", missing_outcome="missing", error_outcome="error",
        )
        graph = AgentGraphDefinition(
            id="channel-check", name="Channel check", entry_node_id=node.id, nodes=(node,),
            edges=tuple(AgentEdge(id=outcome, source_node_id=node.id, on_outcome=outcome, target_node_id=None)
                        for outcome in outcomes),
        )
        draft = await self.database.graphs.save(graph, 0, admin_user)
        publication = await self.database.graphs.publish(graph.id, draft.version, admin_user)
        self.graph = publication.graph
        self.objects = runtime.objects
        self.runtime = runtime
        self.token = token_urlsafe(32)
        self.coordinator = self.channel_client(self.channel.id)
        self.api = self.channel_client(self.channel.id, role="api")
        self.botron = {"Authorization": f"Bearer {self.token}"}
        browser = Response()
        sid = identity.legacy_security.new_session(browser, role="member", identity=claims)
        cookie = SimpleCookie(browser.headers["set-cookie"])["workspace_session"].value
        self.browser = {
            "Origin": origin, "Cookie": f"workspace_session={cookie}", "X-CSRF-Token": identity.legacy_security.csrf(sid),
        }

    def app_client(self, app):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=self.runtime.settings.public_url,
        )
        self.addAsyncCleanup(client.aclose)
        return client

    def channel_client(self, session_id, *, role="coordinator"):
        binding = {
            "address": ADDRESS, "user_id": self.member_id,
            "session_id": session_id, "graph": self.graph.model_dump(),
        }
        with patch.object(self.runtime, "product_config", SimpleNamespace(role=role)), patch.dict(os.environ, {
            "TASKONAUT_BOTRON_TELEGRAM_BINDING": json.dumps(binding),
            "TASKONAUT_BOTRON_TELEGRAM_TOKEN": self.token,
        }):
            app = create_app(self.runtime, run_dispatcher=False)
        app.add_middleware(ProductRoleMiddleware, lifecycle=SimpleNamespace(
            role=role, healthy=True, headers=dict,
            quiescence=SimpleNamespace(requests=set(), reconnect=asyncio.Event(), requests_changed=asyncio.Event()),
        ))
        return self.app_client(app)

    def drop_schemas(self):
        with psycopg.connect(POSTGRES, autocommit=True) as db:
            db.execute(f'DROP SCHEMA "{self.native_schema}" CASCADE')
            db.execute(f'DROP SCHEMA "{self.source_schema}" CASCADE')

    async def settle_next(self, turn_id):
        claimed = await self.database.claim_next()
        self.assertEqual(claimed.id, turn_id)
        prepared = await self.database.prepare(turn_id)
        self.assertEqual(prepared.graph_node.id, "checked")
        self.assertEqual(prepared.scope.grants, [])
        output = await self.database.graphs.execute_condition(prepared.scope, turn_id)
        conversation = prepared.conversation or ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=turn_id),
        ).decode()
        self.assertTrue(await self.database.graphs.complete(prepared.scope, output, conversation, self.objects))
        saved = await self.database.save_result(
            prepared.scope, conversation=conversation, output=output.summary, workspace=None, usage={},
        )
        self.assertTrue(saved)
        await self.database.settle(turn_id)
        return output.summary

    async def test_addressed_reply_and_web_on_one_revision_without_duplicate_admission(self):
        async def submit(payload=MESSAGE):
            return await self.coordinator.post(f"{HOOK}/messages", headers=self.botron, json=payload)

        self.assertEqual((await self.api.post(f"{HOOK}/messages", headers=self.botron, json=MESSAGE)).status_code, 404)
        self.assertEqual((await submit()).status_code, 409)  # No session selection, so no default fallback.
        for session in (self.channel, self.web):
            selected = await self.api.put(
                f"/api/sessions/{session.id}/agent-graph", headers=self.browser, json={"graph": self.graph.model_dump()},
            )
            self.assertEqual(selected.status_code, 200, selected.text)
        wrong = {**ORIGIN, "address": {**ADDRESS, "chat_id": -12345}}
        self.assertEqual((await submit({**MESSAGE, "origin": wrong})).status_code, 404)

        one, two = await asyncio.gather(submit(), submit())
        self.assertEqual({one.status_code, two.status_code}, {200, 202})
        self.assertEqual({one.json()["status"], two.json()["status"]}, {"accepted", "duplicate"})
        turn_id = one.json()["turn_id"]
        self.assertEqual(two.json()["turn_id"], turn_id)
        self.assertEqual((await submit({**MESSAGE, "text": "Changed."})).status_code, 409)
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Turn)), 1)
            pin = await db.get(AgentGraphAdmission, turn_id)
            self.assertEqual((pin.graph_id, pin.revision), (self.graph.id, self.graph.revision))
            self.assertEqual((await db.get(ProductTurnAuthority, turn_id)).actor_id, self.member_id)
            self.assertIsNone(await self.database.graphs.selected(db))
        reply_path = f"{HOOK}/replies/{turn_id}"
        waiting = await self.coordinator.get(reply_path, headers=self.botron)
        self.assertEqual((waiting.json()["status"], waiting.json()["text"]), ("pending", None))
        answer = await self.settle_next(turn_id)
        delivered = await self.coordinator.get(reply_path, headers=self.botron)
        self.assertEqual(delivered.json(), {"status": "ready", "turn_id": turn_id, "text": answer, "origin": ORIGIN})
        self.assertEqual((await self.coordinator.get(f"{HOOK}/replies/{uuid4()}", headers=self.botron)).status_code, 404)
        rebound = self.channel_client(self.web.id)
        self.assertEqual((await rebound.post(f"{HOOK}/messages", headers=self.botron, json=MESSAGE)).status_code, 409)
        self.assertEqual((await rebound.get(reply_path, headers=self.botron)).status_code, 404)

        web_send = await self.api.post(
            f"/api/sessions/{self.web.id}/messages", headers=self.browser,
            json={"prompt": "Web message.", "request_key": "web-message"},
        )
        self.assertEqual(web_send.status_code, 202, web_send.text)
        web_turn = web_send.json()["id"]
        async with self.database.sessions() as db:
            pin = await db.get(AgentGraphAdmission, web_turn)
            self.assertEqual((pin.graph_id, pin.revision), (self.graph.id, self.graph.revision))
        web_answer = await self.settle_next(web_turn)
        messages = await self.api.get(f"/api/sessions/{self.web.id}/messages", headers=self.browser)
        self.assertEqual([row["content"] for row in messages.json()], ["Web message.", web_answer])
        self.assertEqual((await self.coordinator.get(f"{HOOK}/replies/{web_turn}", headers=self.botron)).status_code, 404)
        self.assertEqual((await self.coordinator.get(reply_path, headers=self.botron)).json()["turn_id"], turn_id)

        async with self.database.sessions.begin() as db:
            member = await db.get(User, self.member_id)
            member.enabled = False
        self.assertEqual((await self.coordinator.get(reply_path, headers=self.botron)).status_code, 401)
        self.assertEqual((await submit()).status_code, 401)
        async with self.database.sessions.begin() as db:
            member = await db.get(User, self.member_id)
            member.enabled = True
        self.store.execute("INSERT INTO user_roles VALUES ('member@test.invalid','admin',1,'setup','now')")
        self.assertEqual((await self.coordinator.get(reply_path, headers=self.botron)).status_code, 403)
        self.assertEqual((await submit()).status_code, 403)

    async def test_resume_keeps_the_original_telegram_reply_address(self):
        async with self.database.sessions.begin() as db:
            await self.database.graphs.select(db, self.graph, self.channel.id)
        admitted = await self.coordinator.post(f"{HOOK}/messages", headers=self.botron, json=MESSAGE)
        self.assertEqual(admitted.status_code, 202, admitted.text)
        turn_id = admitted.json()["turn_id"]
        self.assertEqual((await self.database.claim_next()).id, turn_id)
        prepared = await self.database.prepare(turn_id)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=turn_id)).decode()
        self.assertTrue(await self.database.save_result(
            prepared.scope, conversation=conversation, output="", workspace=None, usage={}, deferred=True,
        ))
        reply_path = f"{HOOK}/replies/{turn_id}"
        waiting = await self.coordinator.get(reply_path, headers=self.botron)
        self.assertEqual((waiting.json()["status"], waiting.json()["text"]), ("pending", None))
        resumed = await self.database.resume(self.member, self.channel.id, turn_id, "review", {})
        self.assertEqual((await self.coordinator.get(reply_path, headers=self.botron)).json()["status"], "pending")
        answer = await self.settle_next(resumed.id)
        reply = await self.coordinator.get(reply_path, headers=self.botron)
        self.assertEqual(reply.json(), {"status": "ready", "turn_id": turn_id, "text": answer, "origin": ORIGIN})
        self.assertEqual((await self.coordinator.get(f"{HOOK}/replies/{resumed.id}", headers=self.botron)).status_code, 404)
