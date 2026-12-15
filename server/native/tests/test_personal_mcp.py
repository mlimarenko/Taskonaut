"""Use the SDK client against the application, not a second JSON-RPC dispatcher."""

import copy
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
from taskonaut.models import Base, Session, Turn, User
from taskonaut.openapi_dump import schema_app
from taskonaut.product_mcp import PersonalMcp
from taskonaut.product_mcp_library import PRODUCT_ACTIONS
from taskonaut.product_mcp_models import PersonalMcpToken
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings

ORIGIN = "http://localhost"
TOKENS = "/api/settings/mcp-tokens"


@asynccontextmanager
async def mcp_client(app, token):
    async with (
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                           headers={"Authorization": f"Bearer {token}"}) as client,
        streamable_http_client(ORIGIN + "/mcp", http_client=client) as streams,
        ClientSession(*streams, read_timeout_seconds=8) as session,
    ):
        await session.initialize()
        yield session


class ProductCatalogTests(unittest.TestCase):
    def test_product_routes_bind_without_exposing_identity_or_secrets(self):
        with schema_app() as app:
            mcp = next(route.endpoint for route in app.routes if isinstance(getattr(route, "endpoint", None), PersonalMcp))
            actions = mcp.portal.actions
            self.assertTrue({name for name, _ in PRODUCT_ACTIONS.values()} <= actions.keys())
            for action in actions.values():
                self.assertFalse({"user", "request", "response", "principal"} & action.arguments.model_fields.keys())
                self.assertNotIn(action.route.operation_id, {
                    "issuePersonalMcpToken", "createSettingsSecret", "createSessionAnswer",
                    "updateProductUserRole", "configureProductAutomationWebhook",
                })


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

    async def issue(self, owner="admin", **options):
        async with self.browser(owner) as browser:
            response = await browser.post(TOKENS, json={"name": "Desktop", **options})
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.headers["cache-control"], "no-store")
            return response.json()

    @asynccontextmanager
    async def mcp(self, token):
        async with self.app.router.lifespan_context(self.app), self.client(token) as session:
            yield session

    def client(self, token):
        return mcp_client(self.app, token)

    async def test_annual_lifetime_requires_admin_and_does_not_change_default_or_scope(self):
        async with self.browser("member") as browser:
            response = await browser.post(TOKENS, json={"name": "Annual", "lifetime_days": 365})
            self.assertEqual(response.status_code, 403)
            self.assertEqual((await browser.get(TOKENS)).json(), [])
        async with self.browser() as browser:
            response = await browser.post(TOKENS, json={"name": "Invalid", "lifetime_days": 366})
            self.assertEqual(response.status_code, 422)
            annual = (await self.issue(lifetime_days=365))["credential"]
            default = (await self.issue())["credential"]
            for token, days in ((annual, 365), (default, 30)):
                self.assertEqual(
                    datetime.fromisoformat(token["expires_at"]) - datetime.fromisoformat(token["created_at"]),
                    timedelta(days=days),
                )
                self.assertFalse(token["portal_access"])
            self.assertEqual((await browser.delete(f"{TOKENS}/{annual['id']}")).status_code, 204)
            self.assertEqual((await browser.get(TOKENS)).json(), [default])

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

    async def test_personal_workspace_changes_are_scoped_to_the_owner(self):
        issued = await self.issue("member", portal_access=True)
        async with self.mcp(issued["token"]) as session:
            async def call(name, **args):
                reply = await session.call_tool(name, args)
                self.assertFalse(reply.is_error, (name, reply))
                return reply.structured_content["result"]

            for name in ("get_session", "delete_session", "list_session_files", "get_session_plan"):
                self.assertTrue((await session.call_tool(name, {"session_id": "private"})).is_error, name)
            self.assertTrue((await session.call_tool("update_session", {
                "session_id": "shared", "body": {"title": "Foreign"},
            })).is_error)
            await call("update_preferences", body={"locale": "ru", "hidden_graph_ids": ["example"]})
            self.assertEqual((await call("get_preferences"))["hidden_graph_ids"], ["example"])
            folder = await call("create_folder", body={"name": "Inbox"})
            self.assertIn(folder, await call("list_folders"))
            sid = (await call("create_session", body={"visibility": "private"}))["id"]
            await call("update_session", session_id=sid, body={"folder": "Inbox", "title": "My chat"})
            await call("delete_folder", folder_id=folder["id"])
            self.assertEqual(await call("list_session_files", session_id=sid), [])
            await call("get_session", session_id=sid)
            await call("delete_session", session_id=sid)
            self.assertTrue((await session.call_tool("get_session", {"session_id": sid})).is_error)
            await call("restore_session", session_id=sid)
            await call("get_session", session_id=sid)

    async def test_portal_client_cannot_inherit_admin_actions_on_promotion(self):
        body = {"name": "client", "portal_access": True, "admin_access": True}
        async with self.browser("member") as browser:
            self.assertEqual((await browser.post(TOKENS, json=body)).status_code, 403)
        async with self.browser() as browser:
            invalid = await browser.post(TOKENS, json={**body, "portal_access": False})
            self.assertEqual(invalid.status_code, 422)
            self.assertEqual((await browser.post(TOKENS, json={**body, "admin_access": False})).status_code, 403)
        issued = await self.issue("member", portal_access=True)
        self.assertFalse(issued["credential"]["admin_access"])
        stop = {"session_id": "shared"}
        async with self.app.router.lifespan_context(self.app):
            async with self.client(issued["token"]) as session:
                self.assertTrue((await session.call_tool("stop_session", stop)).is_error)
            async with self.db.sessions.begin() as db:
                (await db.get(User, "member")).role = "admin"
            async with self.browser("member") as browser:
                for name, args in (
                    ("stop_session", stop),
                    ("publish_process", {"graph_id": "example", "body": {"expected_version": 1}}),
                ):
                    response = await browser.post("/mcp", headers={
                        "Authorization": f"Bearer {issued['token']}", "Accept": "application/json, text/event-stream",
                    }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": args}})
                    self.assertEqual(response.status_code, 401)
            async with self.db.sessions() as db:
                self.assertNotEqual((await db.get(Session, "shared")).status, "stopped")
            fresh = await self.issue("member", portal_access=True, admin_access=True)
            async with self.client(fresh["token"]) as session:
                self.assertIn("publish_process", {tool.name for tool in (await session.list_tools()).tools})
                self.assertFalse((await session.call_tool("stop_session", stop)).is_error)

    async def test_portal_client_authors_and_queues_without_inference(self):
        await self.runtime.stores.start()
        async with self.app.router.lifespan_context(self.app):
            with patch.object(self.runtime, "_gateway_model_ids", return_value=("test",)):
                await self.exercise_portal()

    async def exercise_portal(self):
        portal = await self.issue(portal_access=True, admin_access=True)
        self.assertTrue(portal["credential"]["admin_access"])
        other = await self.issue()
        member = await self.issue("member", portal_access=True)
        async with self.browser() as browser:
            listed = (await browser.get(TOKENS)).json()
            self.assertEqual({row["id"]: row["portal_access"] for row in listed}, {
                portal["credential"]["id"]: True, other["credential"]["id"]: False,
            })
            invalid = await browser.post(TOKENS, json={"name": "client", "portal_access": "true"})
            self.assertEqual(invalid.status_code, 422)
        definition = {**copy.deepcopy(OLD_GRAPH), "id": "portal", "name": "Portal"}
        create = {"body": {"expected_version": 0, "definition": definition}}

        async with self.client(other["token"]) as session:
            self.assertNotIn("run_process", {tool.name for tool in (await session.list_tools()).tools})
            self.assertTrue((await session.call_tool("create_process", create)).is_error)

        async with self.client(member["token"]) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
            self.assertIn("run_process", names)
            self.assertNotIn("save_process", names)
            for name, args in (
                ("get_input_schema", {"tool": "save_process"}),
                ("create_process", create),
                ("get_process_draft", {"graph_id": "example"}),
                ("save_process", {"graph_id": "example", "body": {
                    "expected_version": 1, "definition": OLD_GRAPH,
                }}),
                ("publish_process", {"graph_id": "example", "body": {"expected_version": 1}}),
                ("list_process_revisions", {"graph_id": "example"}),
                ("export_process", {"graph_id": "example", "revision": 1}),
                ("set_default_process", {"body": {"id": "example", "revision": 1}}),
                ("list_messages", {"session_id": "private"}),
                ("get_chat_history", {"session_id": "private"}),
                ("run_process", {"session_id": "private", "body": {
                    "prompt": "Not mine", "request_key": "foreign", "graph": {"id": "example", "revision": 1},
                }}),
            ):
                self.assertTrue((await session.call_tool(name, args)).is_error, name)

        async with self.client(portal["token"]) as session:
            async def result(name, args):
                response = await session.call_tool(name, args)
                self.assertFalse(response.is_error, response)
                self.assertIsInstance(response.structured_content, dict)
                self.assertIn("result", response.structured_content)
                return response.structured_content["result"]

            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            self.assertFalse(tools["run_process"].annotations.read_only_hint)
            self.assertFalse(tools["save_process"].annotations.read_only_hint)
            self.assertTrue(tools["get_process_draft"].annotations.read_only_hint)
            chat_schema = await result("get_input_schema", {"tool": "create_session", "definition": "McpNewSession"})
            self.assertIn("visibility", chat_schema["required"])
            self.assertTrue((await session.call_tool("create_session", {"body": {}})).is_error)
            schema = await result("get_input_schema", {"tool": "save_process", "definition": "GraphSave"})
            self.assertEqual(set(schema["required"]), {"expected_version", "definition"})
            large = copy.deepcopy(definition)
            large["nodes"][0]["instructions"] = "а" * 32768
            self.assertTrue((await result("validate_process", {"body": large}))["valid"])
            created = await result("create_process", create)
            self.assertEqual(created["version"], 1)
            rows = await result("list_process_drafts", {})
            self.assertIn({"id": "portal", "name": "Portal", "version": 1, "published_revision": None}, rows)
            async with self.browser() as browser:
                draft_url = "/api/settings/agent-graphs/portal"
                self.assertEqual(created, (await browser.get(draft_url)).json())

                definition["name"] = "Updated portal"
                save = {"graph_id": "portal", "body": {"expected_version": 1, "definition": definition}}
                saved = await result("save_process", save)
                self.assertEqual(saved["version"], 2)
                self.assertEqual(saved, (await browser.get(draft_url)).json())
                self.assertTrue((await session.call_tool("save_process", save)).is_error)
                self.assertEqual(await result("get_process_draft", {"graph_id": "portal"}), saved)
                self.assertTrue((await session.call_tool("publish_process", {
                    "graph_id": "portal", "body": {"expected_version": 1},
                })).is_error)
                published = await result("publish_process", {
                    "graph_id": "portal", "body": {"expected_version": 2},
                })
                graph = published["graph"]
                selected = await session.call_tool("get_process", {"graph_id": graph["id"], "revision": graph["revision"]})
                self.assertEqual(selected.structured_content["process"]["definition"], published["definition"])
                self.assertEqual(published, await result("get_process_revision", {
                    "graph_id": graph["id"], "revision": graph["revision"],
                }))
                self.assertEqual(published, (await browser.get(
                    f"{draft_url}/revisions/{graph['revision']}",
                )).json())
                revisions = await result("list_process_revisions", {"graph_id": "portal"})
                self.assertEqual([item["graph"]["revision"] for item in revisions], [1])
                portable = await result("export_process", {"graph_id": "portal", "revision": 1})
                imported = await result("import_process", {"body": {
                    "document": portable, "as_copy": True, "expected_version": 0,
                }})
                self.assertNotEqual(imported["definition"]["id"], "portal")
                self.assertTrue((await session.call_tool("unpublish_process", {
                    "graph_id": "portal", "body": {"expected_version": 2},
                })).is_error)
                unpublished = await result("unpublish_process", {
                    "graph_id": "portal", "body": {"expected_version": 3},
                })
                self.assertIsNone(unpublished["published_revision"])
                self.assertEqual(await result("get_process_revision", {"graph_id": "portal", "revision": 1}), published)
                published2 = await result("publish_process", {
                    "graph_id": "portal", "body": {"expected_version": 4},
                })
                self.assertEqual(published2["graph"]["revision"], 2)
                revisions = await result("list_process_revisions", {"graph_id": "portal"})
                self.assertEqual([item["graph"]["revision"] for item in revisions], [2, 1])
                self.assertNotIn("definition", revisions[0])
                self.assertEqual(await result("list_process_revisions", {
                    "graph_id": "portal", "before": 2, "limit": 1,
                }), revisions[1:])
                self.assertEqual(await result("set_process_catalog_presence", {
                    "graph_id": "portal", "body": {"revision": 2, "listed": False},
                }), None)
                self.assertEqual(await result("set_process_catalog_presence", {
                    "graph_id": "portal", "body": {"revision": 2, "listed": True},
                }), None)
                self.assertEqual(await result("archive_process", {
                    "graph_id": imported["definition"]["id"],
                }), None)
                graph = published2["graph"]

                chat = await result("create_session", {"body": {
                    "title": "Portal chat", "visibility": "private", "model": "test",
                }})
                session_id = chat["id"]
                self.assertEqual(chat["owner_id"], "admin")
                self.assertEqual(chat["visibility"], "private")
                self.assertIn(graph, [item["graph"] for item in await result("list_process_catalog", {})])
                selection = await result("select_session_process", {"session_id": session_id, "body": {"graph": graph}})
                self.assertEqual(selection["graph"], graph)
                self.assertEqual((await result("get_session_process", {"session_id": session_id}))["graph"], graph)
                message = {"prompt": "Prepare a report", "request_key": "portal-request", "graph": graph}
                args = {"session_id": session_id, "body": message}
                run = await result("run_process", args)
                self.assertEqual(run["session_id"], session_id)
                self.assertEqual(run["status"], "queued")
                duplicate = await result("run_process", args)
                self.assertEqual(duplicate["id"], run["id"])
                self.assertTrue((await session.call_tool("run_process", {
                    "session_id": session_id, "body": {**message, "prompt": "Different request"},
                })).is_error)
                async with self.db.sessions() as db:
                    turns = list(await db.scalars(select(Turn).where(Turn.session_id == session_id)))
                    self.assertEqual([turn.id for turn in turns], [run["id"]])

                observed = await result("get_run", {"run_id": run["id"]})
                status = await browser.get(f"/api/product/runs/{run['id']}")
                self.assertEqual(status.status_code, 200, status.text)
                self.assertEqual(observed, status.json())
                self.assertEqual(await result("list_messages", {"session_id": session_id, "after": 0}),
                                 (await browser.get(f"/api/sessions/{session_id}/messages?after=0")).json())
                history = await result("get_chat_history", {"session_id": session_id, "source": "native"})
                self.assertEqual(history, (await browser.get(
                    f"/api/history/sessions/{session_id}/messages?source=native",
                )).json())
                for name in ("list_run_artifacts", "list_run_events"):
                    await result(name, {"run_id": run["id"]})
                await result("get_turn_progress", {"session_id": session_id, "turn_id": run["id"]})
                await result("list_run_steps", {"turn_id": run["id"]})
                path = f"/api/turns/{run['id']}"
                edit = {"prompt": "Edited in browser", "expected_prompt": message["prompt"]}
                self.assertEqual((await browser.patch(path, json=edit)).status_code, 200)
                stale = await session.call_tool("edit_queued_task", {
                    "turn_id": run["id"], "body": {**edit, "prompt": "Stale edit"},
                })
                self.assertTrue(stale.is_error)
                self.assertNotIn(edit["prompt"], stale.content[0].text)
                changed = await result("edit_queued_task", {
                    "turn_id": run["id"], "body": {"expected_prompt": edit["prompt"], "prompt": "Edited by MCP"},
                })
                self.assertTrue(changed["updated"])
                self.assertEqual((await browser.patch(path, json=edit)).status_code, 409)
                await result("cancel_queued_task", {"turn_id": run["id"]})
                self.assertEqual((await result("get_run", {"run_id": run["id"]}))["status"], "stopped")
                for name, args in (
                    ("create_session", {"body": {"visibility": "private"}, "user_id": "member"}),
                    ("create_session", {"body": {"visibility": "private", "owner_id": "member"}}),
                    ("run_process", {**args, "role": "admin"}),
                    ("create_process", {"expected_version": 0, "definition": definition}),
                ):
                    self.assertTrue((await session.call_tool(name, args)).is_error, name)
                async with self.db.sessions.begin() as db:
                    (await db.get(User, "admin")).role = "member"
                self.assertEqual((await browser.post("/mcp", headers={
                    "Authorization": f"Bearer {portal['token']}",
                })).status_code, 401)
                self.assertEqual((await browser.delete(f"{TOKENS}/{portal['credential']['id']}")).status_code, 204)
                self.assertEqual((await browser.post("/mcp", headers={
                    "Authorization": f"Bearer {portal['token']}",
                })).status_code, 401)

        async with self.client(member["token"]) as session:
            self.assertTrue((await session.call_tool("get_run", {"run_id": run["id"]})).is_error)
            self.assertTrue((await session.call_tool("list_messages", {"session_id": session_id})).is_error)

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
