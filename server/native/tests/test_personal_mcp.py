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
from sqlalchemy import event as sql_event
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
            bundle = {
                "export_process_bundle": "exportAgentGraphBundle",
                "preview_process_import": "previewAgentGraphImport",
                "import_process_bundle": "importAgentGraphBundle",
            }
            for name, operation in bundle.items():
                self.assertEqual(actions[name].route.operation_id, operation)
            wave3_bindings = {
                "answer_questions": "answerSessionQuestions",
                "start_session_run": "startSessionRun",
                "replay_from_node": "forkAgentGraphRun",
                "get_repo_knowledge": "getRepoKnowledge",
                "upsert_repo_knowledge": "upsertRepoKnowledge",
                "run_process_eval": "runProcessEval",
                "get_operator_inbox": "getOperatorInbox",
                "rollback_process_revision": "rollbackAgentGraphRevision",
            }
            for name, operation in wave3_bindings.items():
                self.assertEqual(actions[name].route.operation_id, operation)
            for action in actions.values():
                self.assertFalse({"user", "request", "response", "principal"} & action.arguments.model_fields.keys())
                self.assertNotIn(action.route.operation_id, {
                    "issuePersonalMcpToken", "createSettingsSecret", "createSessionAnswer",
                    "resumeProductRun", "updateProductUserRole", "configureProductAutomationWebhook",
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
                "list_processes", "get_process", "list_sessions", "get_session_summary",
                "get_analytics_summary", "get_operational_status",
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
            bad_limit = await session.call_tool("list_sessions", {"limit": 51})
            self.assertIn("Invalid tool arguments:", bad_limit.content[0].text)
            self.assertIn("limit", bad_limit.content[0].text)
            self.assertNotIn("51", bad_limit.content[0].text)
            extra = await session.call_tool("list_sessions", {"user_id": "secret-val"})
            self.assertIn("user_id", extra.content[0].text)
            self.assertNotIn("secret-val", extra.content[0].text)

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
            bundle_calls = {
                "export_process_bundle": {"body": {"graph_ids": ["example"]}},
                "preview_process_import": {"body": {"document": {}}},
                "import_process_bundle": {"body": {"document": {}}},
            }
            for name, args in bundle_calls.items():
                self.assertNotIn(name, names)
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
            self.assertTrue(tools["export_process_bundle"].annotations.read_only_hint)
            self.assertTrue(tools["preview_process_import"].annotations.read_only_hint)
            self.assertFalse(tools["import_process_bundle"].annotations.read_only_hint)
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
                for name, invalid_args in (
                    ("create_session", {"body": {"visibility": "private"}, "user_id": "member"}),
                    ("create_session", {"body": {"visibility": "private", "owner_id": "member"}}),
                    ("run_process", {**args, "role": "admin"}),
                    ("create_process", {"expected_version": 0, "definition": definition}),
                ):
                    self.assertTrue((await session.call_tool(name, invalid_args)).is_error, name)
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

    async def test_run_overview_recent_messages_batch_sources_and_handle_invalid_content(self):
        from taskonaut.models import Message, MessageSource

        created = datetime.now(UTC).isoformat()
        async with self.db.sessions.begin() as db:
            db.add(Turn(
                id="overview-run", session_id="shared", actor_id="admin",
                request_key="overview-key", request_fingerprint="c" * 64,
                prompt="test", model="test", status="completed",
                workflow_id="overview-workflow", created_at=created,
            ))
            await db.flush()
            rows = []
            for index, content in enumerate(("excluded", "short", "x" * 4001, b"\xff", "last")):
                row = Message(
                    session_id="shared", turn_id="overview-run", author_id="admin",
                    role="user" if index % 2 else "assistant",
                    content=self.runtime.security.seal(content), created_at=created,
                    identity=f"overview-{index}",
                )
                db.add(row)
                rows.append(row)
            await db.flush()
            ids = [row.id for row in rows]
            db.add_all([
                MessageSource(message_identity=row.identity, kind="web", mirror=True,
                              data=self.runtime.security.seal({"kind": "web"}))
                for row in rows
            ])

        issued = await self.issue(portal_access=True, admin_access=True)
        reads = []

        def capture(_conn, _cursor, statement, _params, _context, _many):
            if "taskonaut_message_sources" in statement.lower():
                reads.append(statement)

        engine = self.db.engine.sync_engine
        sql_event.listen(engine, "before_cursor_execute", capture)
        self.addCleanup(sql_event.remove, engine, "before_cursor_execute", capture)
        async with self.mcp(issued["token"]) as session:
            args = {"session_id": "shared", "run_id": "overview-run"}
            hidden = await session.call_tool("get_run_overview", {**args, "include_messages": False})
            self.assertFalse(hidden.is_error)
            self.assertEqual(hidden.structured_content["recent_messages"], [])
            self.assertEqual(len(reads), 0)

            result = await session.call_tool("get_run_overview", {**args, "message_limit": 4})
            self.assertFalse(result.is_error)
            messages = result.structured_content["recent_messages"]
            self.assertEqual([message["id"] for message in messages], ids[1:])
            self.assertEqual([message["role"] for message in messages],
                             ["user", "assistant", "user", "assistant"])
            self.assertEqual([message["content"] for message in messages], ["short", "x" * 4000, "", "last"])
            self.assertEqual([message["content_truncated"] for message in messages], [False, True, True, False])

            # Use two valid messages for the SQL-count assertion, independent of the malformed row.
            reads.clear()
            async with self.db.sessions.begin() as db:
                (await db.get(Message, ids[-2])).content = self.runtime.security.seal("repaired")
            valid = await session.call_tool("get_run_overview", {**args, "message_limit": 2})
            self.assertFalse(valid.is_error)
            self.assertEqual([message["content"] for message in valid.structured_content["recent_messages"]],
                             ["repaired", "last"])
            self.assertEqual(len(reads), 1)

    async def test_orchestration_tools_overview_wait_and_operational_status(self):
        from taskonaut.models import Message
        from taskonaut.product_inference import ProductInferenceRequest
        now_iso = datetime.now(UTC).isoformat()
        finished_iso = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
        async with self.db.sessions.begin() as db:
            db.add(Turn(
                id="turn-done", session_id="shared", actor_id="admin",
                request_key="rk-done", request_fingerprint="a" * 64,
                prompt="ping", model="test", status="completed",
                workflow_id="wf-done", created_at=now_iso, finished_at=finished_iso,
                usage='{"requests": 1}',
            ))
            db.add(Turn(
                id="turn-private", session_id="private", actor_id="admin",
                request_key="rk-priv", request_fingerprint="b" * 64,
                prompt="secret", model="test", status="running",
                workflow_id="wf-priv", created_at=now_iso,
            ))
            await db.flush()
            db.add(Message(
                session_id="shared", turn_id="turn-done", author_id="admin",
                role="assistant", content=self.runtime.security.seal(b"pong"),
                created_at=finished_iso, identity="msg-done-1",
            ))
            for index, (status, cost) in enumerate((
                ("completed", "0.000000000000000001"),
                ("failed", "0.000000000000000002"),
                ("not_dispatched", None),
            )):
                db.add(ProductInferenceRequest(
                    id=f"req-{index}", request_key=f"request-{index}", logical_key=f"logical-{index}",
                    session_id="shared", turn_id="turn-done", actor_id="admin",
                    authority_version="1", model="test-model", gateway_scope="scope", key_hash="hash",
                    status=status, created_at=now_iso, finished_at=finished_iso if index != 2 else None,
                    cost_usd=cost, owner_pid=1, owner_started=now_iso,
                ))

        admin_portal = await self.issue(portal_access=True, admin_access=True)
        member_portal = await self.issue("member", portal_access=True)
        async with self.app.router.lifespan_context(self.app):
            async with self.client(admin_portal["token"]) as session:
                ops = await session.call_tool("get_operational_status", {"window_hours": 24})
                self.assertFalse(ops.is_error)
                self.assertEqual(ops.structured_content["active_runs"], 1)
                self.assertEqual(ops.structured_content["window_hours"], 24)
                self.assertEqual(ops.structured_content["model_health"], [{
                    "model": "test-model", "total": 3, "completed": 1, "failed": 1,
                    "not_dispatched": 1, "avg_latency_ms": 2000,
                    "cost_usd": "3E-18",
                }])

                waited = await session.call_tool("wait_for_run", {
                    "session_id": "shared", "run_id": "turn-done", "timeout_seconds": 3,
                })
                self.assertFalse(waited.is_error)
                self.assertTrue(waited.structured_content["reached_terminal"])
                overview = waited.structured_content["overview"]
                self.assertEqual(overview["status"], "completed")
                self.assertEqual(overview["inference"], {
                    "requests": 3, "completed": 1, "failed": 1, "not_dispatched": 1,
                    "models": ["test-model"], "total_cost_usd": "3E-18",
                })
                self.assertEqual(overview["elapsed_ms"], 2000)
                self.assertEqual(overview["recent_messages"][0]["content"], "pong")

                mismatch = await session.call_tool("get_run_overview", {
                    "session_id": "shared", "run_id": "turn-private",
                })
                self.assertTrue(mismatch.is_error)

            async with self.client(member_portal["token"]) as session:
                denied = await session.call_tool("get_operational_status", {})
                self.assertTrue(denied.is_error)
                private_denied = await session.call_tool("get_run_overview", {
                    "session_id": "private", "run_id": "turn-private",
                })
                self.assertTrue(private_denied.is_error)
