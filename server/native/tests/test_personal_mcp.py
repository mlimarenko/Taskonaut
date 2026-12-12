"""Use the SDK client against the application, not a second JSON-RPC dispatcher."""

import json
import secrets
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import httpx2
from mcp.client import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select
from test_graph_historical_integrity import OLD_GRAPH, historical_digest

from taskonaut.agent_graph_models import AgentGraphDraft, AgentGraphPublication
from taskonaut.api import COOKIE, create_app
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Session, User
from taskonaut.product_mcp_models import PersonalMcpToken
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings

ORIGIN = "http://localhost"
TOKENS = "/api/settings/mcp-tokens"


class PersonalMcpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = Settings(
            _env_file=None, data_dir=Path(directory.name), database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone", installation_id="fixture", public_url=ORIGIN,
            encryption_key=secrets.token_urlsafe(48), default_model="test",
            model_routes=[InferenceRoute(alias="test", model="test", transport="litellm")],
        )
        settings.provision_models(("test",))
        self.runtime = Runtime(settings)
        self.addAsyncCleanup(self.runtime.close)
        self.db = self.runtime.database
        async with self.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.db.sessions.begin() as db:
            for role in ("admin", "member"):
                db.add(User(id=role, username=role, display_name=role, password="", role=role))
            await db.flush()
            db.add(Session(id="shared", owner_id="admin", title="Shared", visibility="shared", model="test"))
            db.add(Session(id="private", owner_id="admin", title="Private", visibility="private", model="test"))
            db.add(AgentGraphDraft(id="example", version=1, definition=json.dumps(OLD_GRAPH), published_revision=1))
            db.add(AgentGraphPublication(graph_id="example", revision=1, definition=json.dumps(OLD_GRAPH),
                                         digest=historical_digest(OLD_GRAPH), author_id="admin"))
        self.app = create_app(self.runtime, run_dispatcher=False)

    def browser(self, user_id="admin"):
        cookie, csrf = self.runtime.security.issue_session(user_id, 1)
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN, cookies={COOKIE: cookie},
            headers={"origin": ORIGIN, "x-taskonaut-csrf": csrf},
        )

    async def issue(self, owner="admin"):
        async with self.browser(owner) as browser:
            response = await browser.post(TOKENS, json={"name": "Desktop"})
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.headers["cache-control"], "no-store")
            return response.json()

    @asynccontextmanager
    async def mcp(self, token):
        async with (
            self.app.router.lifespan_context(self.app),
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app),
                               headers={"Authorization": f"Bearer {token}"}) as client,
            streamable_http_client(ORIGIN + "/mcp", http_client=client) as streams,
            ClientSession(*streams, read_timeout_seconds=8) as session,
        ):
            await session.initialize()
            yield session

    async def test_real_client_reads_only_permitted_projections_and_rechecks_role(self):
        issued = await self.issue()
        async with self.mcp(issued["token"]) as session:
            self.assertEqual({tool.name for tool in (await session.list_tools()).tools}, {
                "list_processes", "get_process", "list_sessions", "get_session_summary", "get_analytics_summary",
            })
            processes = await session.call_tool("list_processes", {})
            self.assertFalse(processes.is_error)
            self.assertEqual(processes.structured_content["processes"][0]["graph"], {"id": "example", "revision": 1})
            graph = await session.call_tool("get_process", {"graph_id": "example", "revision": 1})
            self.assertFalse(graph.is_error)
            self.assertNotIn("instructions", graph.content[0].text)
            summary = await session.call_tool("get_analytics_summary", {})
            self.assertFalse(summary.is_error)
            self.assertIn("summary", summary.structured_content)
            async with self.db.sessions.begin() as db:
                (await db.get(User, "admin")).role = "member"
            self.assertNotIn("get_analytics_summary", {tool.name for tool in (await session.list_tools()).tools})
            self.assertTrue((await session.call_tool("get_analytics_summary", {})).is_error)

    async def test_session_audience_and_invalid_arguments(self):
        issued = await self.issue("member")
        async with self.mcp(issued["token"]) as session:
            listing = await session.call_tool("list_sessions", {})
            self.assertFalse(listing.is_error)
            self.assertEqual([row["id"] for row in listing.structured_content["sessions"]], ["shared"])
            shared = await session.call_tool("get_session_summary", {"session_id": "shared"})
            self.assertEqual(shared.structured_content["session"]["title"], "Shared")
            for name, args in (
                ("get_session_summary", {"session_id": "private"}),
                ("list_sessions", {"user_id": "admin"}),
                ("list_sessions", {"limit": 51}),
                ("get_process", {"graph_id": "example", "revision": 2}),
                ("run_process", {}),
            ):
                denied = await session.call_tool(name, args)
                self.assertTrue(denied.is_error)
                self.assertIsNone(denied.structured_content)

    async def test_browser_is_the_only_manager_and_revocation_is_owner_scoped(self):
        issued = await self.issue()
        key = issued["credential"]["id"]
        async with self.db.sessions() as db:
            record = await db.scalar(select(PersonalMcpToken))
            self.assertEqual(len(record.digest), 64)
            self.assertFalse(any(value == issued["token"] for value in vars(record).values()))
        async with self.browser() as owner, self.browser("member") as other:
            self.assertEqual([issued["credential"]], (await owner.get(TOKENS)).json())
            self.assertEqual([], (await other.get(TOKENS)).json())
            self.assertEqual((await other.delete(f"{TOKENS}/{key}")).status_code, 404)
            self.assertEqual((await owner.post("/mcp")).status_code, 401)
            self.assertEqual((await owner.get("/mcp")).status_code, 405)
            bearer = {"Authorization": f"Bearer {issued['token']}"}
            self.assertEqual((await owner.get(TOKENS, headers=bearer)).status_code, 403)
            self.assertEqual((await owner.post("/mcp", headers={**bearer, "x-taskonaut-delegation": "mixed"})).status_code, 401)
            self.assertEqual((await owner.delete(f"{TOKENS}/{key}", headers={"x-taskonaut-csrf": ""})).status_code, 403)
            self.assertEqual((await owner.delete(f"{TOKENS}/{key}")).status_code, 204)
            self.assertEqual((await owner.post("/mcp", headers=bearer)).status_code, 401)

    async def test_local_account_change_only_removes_the_edited_users_tokens(self):
        admin = await self.issue()
        member = await self.issue("member")
        async with self.browser() as client:
            response = await client.patch("/api/settings/users/member", json={"password": secrets.token_urlsafe(24)})
            self.assertEqual(response.status_code, 200)
            self.assertEqual((await client.get(TOKENS)).json(), [admin["credential"]])
        async with self.db.sessions() as db:
            self.assertIsNone(await db.get(PersonalMcpToken, member["credential"]["id"]))

    async def test_installation_expiry_and_account_disable(self):
        issued = await self.issue()
        bearer = {"Authorization": f"Bearer {issued['token']}"}
        async with self.browser() as client:
            with patch.object(self.runtime.settings, "installation_id", "another"):
                self.assertEqual((await client.post("/mcp", headers=bearer)).status_code, 401)
            async with self.db.sessions.begin() as db:
                (await db.get(User, "admin")).enabled = False
            self.assertEqual((await client.post("/mcp", headers=bearer)).status_code, 401)
            async with self.db.sessions.begin() as db:
                (await db.get(User, "admin")).enabled = True
                (await db.get(PersonalMcpToken, issued["credential"]["id"])).expires_at = datetime.now(UTC) - timedelta(days=1)
            self.assertEqual((await client.post("/mcp", headers=bearer)).status_code, 401)
