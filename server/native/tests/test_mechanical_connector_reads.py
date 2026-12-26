"""Confirmed mechanical connector reads reach admission and canonical dispatch.

The default read-only catalog must admit the fixed REST/GraphQL reads of the
selected linear, notion and slack accounts, and refuse writes, inference-bearing
operations and identity changes. Dispatch then proves the same classification
through the real canonical helpers on a synthetic transport.
"""

import json
import secrets
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import test_gitlab_account_authority
from app.db import Store
from cryptography.fernet import Fernet
from pydantic_ai import RunContext
from pydantic_ai.durable_exec.temporal._toolset import CallToolParams
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from sqlalchemy import select
from temporalio.worker import ExecuteActivityInput

from taskonaut.agent import Authority, HarnessActivityContext
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConnectorToolRef,
    GraphReference,
)
from taskonaut.agent_graph_models import AgentGraphReservation
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import Grant, NewMessage, RunScope
from taskonaut.database import Database
from taskonaut.default_workflow import build_default_workflow
from taskonaut.execution import AuthorizedActivity
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_connections import ProductConnections
from taskonaut.security import Security
from taskonaut.settings import Settings

LINEAR_READS = {
    "linear_issue", "linear_my_issues", "linear_options", "linear_search", "linear_teams",
}
NOTION_READS = {
    "notion_discover", "notion_object", "notion_page", "notion_property", "notion_query",
    "notion_search",
}
SLACK_READS = {"slack_channel", "slack_search", "slack_thread"}
SLACK_BOT_READS = {"slack_channel", "slack_thread"}


def product_grant(kind, *, access="organization", excluded=(), suffix=""):
    return Grant(
        id=f"{kind}-{access}{suffix}", kind=kind, revision=1, credential="",
        read_only=False,
        policy={"require_approval": False, "excluded_tools": list(excluded),
                "product": {"provider": kind, "personal_owner": None, "access": access,
                            "repository_id": None, "authority": "synthetic"}},
    )


def research_node():
    definition = build_default_workflow("primary")
    node = definition.node("research")
    assert isinstance(node, AgentNode)
    return definition, node


class DefaultResearchCatalogTests(unittest.TestCase):
    """The real default research node expands only the mechanical read catalog."""

    def graphs(self):
        settings = SimpleNamespace(model_request_limit=100, route_for=lambda _alias: None)
        return AgentGraphs(SimpleNamespace(settings=settings))

    def states(self, grants):
        definition, node = research_node()
        return self.graphs()._default_connector_states(definition, 1, node, grants)

    def test_selected_accounts_admit_their_mechanical_reads(self):
        grants = [product_grant("linear"), product_grant("notion"), product_grant("slack")]
        states = self.states(grants)
        operations = {state.operation for state in states}

        self.assertEqual({name for name in operations if name.startswith("linear_")},
                         LINEAR_READS)
        self.assertEqual({name for name in operations if name.startswith("notion_")},
                         NOTION_READS)
        self.assertEqual({name for name in operations if name.startswith("slack_")},
                         SLACK_READS)
        for state in states:
            self.assertTrue(state.admissible, state.operation)
            self.assertEqual(state.kind, "connector")
            self.assertIn(state.grant_id, {grant.id for grant in grants})
            self.assertEqual(state.grant_revision, 1)

    def test_writes_inference_reads_and_identity_operations_stay_out(self):
        grants = [product_grant("linear"), product_grant("notion"), product_grant("slack")]
        operations = {state.operation for state in self.states(grants)}
        for refused in (
            "linear_comment", "linear_create_issue", "linear_update_issue",
            "notion_append", "notion_create_page", "notion_update_page",
            "notion_append_blocks", "notion_update_block",
            "slack_me", "slack_message", "slack_send",
            "github_search", "gitlab_api_read", "api_read",
        ):
            self.assertNotIn(refused, operations)

    def test_selected_ironrag_grant_admits_only_stored_text(self):
        grant = replace(product_grant("ironrag"), read_only=True)
        self.assertEqual({state.operation for state in self.states([grant])}, {"ironrag_read_text_revision"})

    def test_selected_monitoring_and_documentation_reads_respect_exclusions(self):
        from app.connectors import READ_SERVICES

        for provider, service in READ_SERVICES.items():
            with self.subTest(provider=provider):
                operations = set(service.tools())
                self.assertGreaterEqual(len(operations), 2)
                excluded = next(iter(operations))
                grant = replace(product_grant(provider, excluded=[excluded]), read_only=True)
                states = self.states([grant])
                self.assertEqual({state.operation for state in states}, operations - {excluded})
                self.assertTrue(all(state.admissible and state.grant_id == grant.id for state in states))

    def test_empty_selection_admits_nothing(self):
        self.assertEqual(self.states([]), [])

    def test_excluded_operation_is_not_admitted(self):
        grants = [product_grant("linear", excluded=["linear_issue"])]
        operations = {state.operation for state in self.states(grants)}
        self.assertNotIn("linear_issue", operations)
        self.assertIn("linear_search", operations)

    def test_unselected_provider_grant_contributes_nothing_else(self):
        operations = {state.operation for state in self.states([product_grant("notion")])}
        self.assertEqual(operations, NOTION_READS)

    def test_bot_account_admits_only_its_bot_reads(self):
        operations = {
            state.operation
            for state in self.states([product_grant("slack", access="bot")])
        }
        self.assertEqual(operations, SLACK_BOT_READS)


def connect_instance(service, provider, credentials, label):
    from app.connection_authority import save_if_unchanged

    connectors = service.connectors
    instance_id = connectors.create_instance(provider, label)["instance_id"]
    save_if_unchanged(service.store, service.security, instance_id, credentials, label,
                      connectors.connection_revision(instance_id),
                      expected_generation=connectors.instance(instance_id)["generation"])
    return instance_id


class MechanicalReadDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="mechanical-reads-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        security = Security(Fernet.generate_key())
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

        source_security = SimpleNamespace(
            encrypt=security.seal, decrypt=lambda value: security.unseal(value).decode(),
            require=require,
        )
        source_settings = SimpleNamespace(
            public_url="https://taskonaut.example.test",
            cloudflare_access_login=False,
            organization_identity_allowed=lambda email: email == "actor@example.test",
            **{f"{provider}_{field}": "" for provider in ("linear", "notion", "slack")
               for field in ("client_id", "client_secret")},
        )
        product = SimpleNamespace(
            store_proxy=self.store, security=source_security, settings=source_settings,
            identity=SimpleNamespace(schema=None),
        )
        self.service = ProductConnections(product, self.database)
        self.database.product_connections = self.service

        self.linear_token = secrets.token_urlsafe(24)
        self.notion_token = secrets.token_urlsafe(24)
        self.slack_token = secrets.token_urlsafe(24)
        self.bot_token = secrets.token_urlsafe(24)
        self.linear_instance = connect_instance(self.service,
            "linear", {"access_token": self.linear_token, "kind": "personal"}, "Linear")
        self.notion_instance = connect_instance(self.service, "notion", {"access_token": self.notion_token}, "Notion")
        self.slack_instance = connect_instance(self.service,
            "slack", {"access_token": self.slack_token, "kind": "oauth",
                      "bot": {"access_token": self.bot_token,
                              "scope": "chat:write,reactions:read",
                              "bot_user_id": "U0BOT", "team": {"id": "T0TEAM"}}},
            "Slack")

        # The requester's verified identity lives in the source user directory.
        self.store.execute(
            "CREATE TABLE IF NOT EXISTS authentication_policy "
            "(id INTEGER PRIMARY KEY, login_policy TEXT, revision INTEGER)")
        self.store.execute("INSERT INTO authentication_policy VALUES(1,'sso',1)")
        self.store.execute(
            "INSERT INTO users(id,kind,email,name,created_at,updated_at) "
            "VALUES('actor','google','actor@example.test','Actor',?,?)",
            ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        from connection_instances import catalog_grants

        self.grants = []
        for instance_id in (self.linear_instance, self.notion_instance, self.slack_instance):
            self.grants.extend(await catalog_grants(self.service, "actor", instance_id, surface="web"))
        self.grants.sort(key=lambda grant: grant.id)
        self.scope = RunScope("session", "turn", "actor", "test", grants=self.grants)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused",
                        role="admin"))
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private",
                           surface="web", status="running", active_turn="turn",
                           workspace_scope=self.scope.workspace_key))
            await db.flush()
            db.add(Turn(id="turn", session_id="session", actor_id="actor", model="test",
                        status="running", request_key="turn", request_fingerprint="turn",
                        prompt=security.seal(""), workflow_id="turn",
                        connections=json.dumps([grant.id for grant in self.grants])))

        self.calls = []
        original = httpx.AsyncClient

        def respond(request):
            self.calls.append((request.method, request.url.host, request.url.path))
            token = request.headers.get("Authorization", "")
            if request.url.host == "api.linear.app":
                self.assertEqual(token, self.linear_token)
                body = json.loads(request.content)
                if "assignee:{email" in body["query"]:
                    self.assertEqual(body["variables"]["email"], "actor@example.test")
                    return httpx.Response(200, json={"data": {"issues": {
                        "nodes": [{"id": "i2", "identifier": "LIT-2", "title": "My ticket",
                                   "url": "https://linear.app/i2", "state": {"name": "Todo"}}],
                        "pageInfo": {"hasNextPage": False, "endCursor": None}}}})
                if "issues(filter" in body["query"]:
                    return httpx.Response(200, json={"data": {"issues": {
                        "nodes": [{"id": "i1", "identifier": "LIT-1", "title": "Search hit",
                                   "url": "https://linear.app/i1", "state": {"name": "Todo"}}],
                        "pageInfo": {"hasNextPage": False, "endCursor": None}}}})
                return httpx.Response(200, json={"data": {"issue": {
                    "id": "i1", "identifier": "LIT-1", "title": "Read issue",
                    "description": "Body", "url": "https://linear.app/i1", "priority": 2,
                    "state": {"id": "s1", "name": "Todo", "type": "unstarted"},
                    "team": {"id": "t1", "key": "LIT", "name": "Lit"},
                    "labels": {"nodes": [], "pageInfo": {"hasNextPage": False,
                                                         "endCursor": None}},
                    "comments": {"nodes": [{"id": "c1", "body": "Comment"}],
                                 "pageInfo": {"hasNextPage": False,
                                              "endCursor": None}}}}})
            if request.url.host == "api.notion.com":
                self.assertEqual(token, f"Bearer {self.notion_token}")
                if request.url.path == "/v1/search":
                    return httpx.Response(200, json={"object": "list", "results": [
                        {"object": "page", "id": "5f2a0c4e8b1d4397a6c2e0d9b7f31a68", "properties": {}}],
                        "has_more": False, "next_cursor": None})
                if request.url.path == "/v1/pages/5f2a0c4e8b1d4397a6c2e0d9b7f31a68":
                    return httpx.Response(200, json={"object": "page", "id": "5f2a0c4e8b1d4397a6c2e0d9b7f31a68"})
                if request.url.path == "/v1/blocks/5f2a0c4e8b1d4397a6c2e0d9b7f31a68/children":
                    return httpx.Response(200, json={"object": "list", "results": [
                        {"id": "b1", "type": "paragraph", "has_children": False}],
                        "has_more": False, "next_cursor": None})
                raise AssertionError(request.url.path)
            if request.url.host == "slack.com":
                self.assertEqual(token, f"Bearer {self.slack_token}")
                if request.url.path == "/api/search.messages":
                    return httpx.Response(200, json={"ok": True, "messages": {
                        "matches": [{"ts": "1700000000.000100", "text": "Search hit"}],
                        "paging": {"page": 1, "pages": 1}}})
                return httpx.Response(200, json={"ok": True, "has_more": False,
                    "messages": [{"ts": "1700000000.000100", "text": "Channel root"}]})
            raise AssertionError(f"Unexpected host {request.url.host}")

        self.transport = httpx.MockTransport(respond)
        client = patch("app.connectors.httpx.AsyncClient",
                       side_effect=lambda **kw: original(transport=self.transport, **kw))
        client.start()
        self.addCleanup(client.stop)

    def grant(self, kind):
        return next(grant for grant in self.grants
                    if grant.kind == kind and grant.policy["product"]["access"] == "organization")

    def ctx(self, call_id="call", *, scope=None):
        return SimpleNamespace(deps=scope or self.scope, run_id="run", tool_call_id=call_id,
                               metadata={"taskonaut_input_id": "turn"})

    async def dispatch(self, kind, operation, arguments, call_id="call"):
        return await self.service.execution.tool(
            self.scope, self.grant(kind), operation, arguments, ctx=self.ctx(call_id))

    async def test_metric_read_uses_the_admitted_instance_not_a_sibling_or_a_compatible_provider(self):
        from connection_instances import catalog_grants

        selected = secrets.token_urlsafe(24)
        for tenant in ("first", "second"):
            instance = connect_instance(self.service, "victoriametrics", {
                "base_url": f"https://metrics.example.test/select/{tenant}/prometheus",
                "account_scope": "full", "token": selected if tenant == "second" else secrets.token_urlsafe(24),
            }, tenant)
        grant, = await catalog_grants(self.service, "actor", instance)
        self.assertTrue(grant.read_only)
        self.grants = [grant]
        self.scope = replace(self.scope, grants=self.grants)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, self.scope.turn_id)
            turn.connections = json.dumps([grant.id])

        def metrics(request):
            self.calls.append(request.url.path)
            self.assertTrue(request.headers["Authorization"] == f"Bearer {selected}")
            self.assertEqual(request.url.params["query"], "up")
            return httpx.Response(200, json={"status": "success", "data": {
                "resultType": "vector", "result": [{"metric": {"job": "web"}, "value": [10, "1"]}],
            }})

        self.transport = httpx.MockTransport(metrics)
        with self.assertRaises((ToolFailed, PermissionError)):
            await self.dispatch("victoriametrics", "prometheus_query", {"query": "up"}, "wrong-provider")
        result = await self.dispatch("victoriametrics", "victoriametrics_query", {"query": "up"})
        self.assertEqual(result["result"][0]["value"], [10, "1"])
        self.assertEqual(self.calls, ["/select/second/prometheus/api/v1/query"])

    async def test_default_research_admission_uses_the_selected_product_grants(self):
        definition, node = research_node()
        graphs = AgentGraphs(SimpleNamespace(
            settings=SimpleNamespace(model_request_limit=100, route_for=lambda _alias: None)))
        operations = {
            state.operation
            for state in graphs._default_connector_states(definition, 1, node, self.grants)
        }
        self.assertEqual(operations, LINEAR_READS | NOTION_READS | SLACK_READS)

    async def test_linear_reads_dispatch_through_the_canonical_helper(self):
        issue = await self.dispatch("linear", "linear_issue", {"issue_id": "LIT-1"})
        self.assertEqual(issue["issue"]["identifier"], "LIT-1")
        self.assertIsNone(issue["next_arguments"])
        hits = await self.dispatch("linear", "linear_search", {"query": "Search"})
        self.assertEqual(hits["issues"]["nodes"][0]["identifier"], "LIT-1")
        # The requester's verified work email selects the assignee, never the
        # shared connection owner.
        mine = await self.dispatch("linear", "linear_my_issues", {})
        self.assertEqual(mine["issues"]["nodes"][0]["identifier"], "LIT-2")
        self.assertEqual([(method, host) for method, host, _ in self.calls],
                         [("POST", "api.linear.app")] * 3)

    async def test_notion_reads_dispatch_through_the_canonical_helper(self):
        search = await self.dispatch("notion", "notion_search", {"query": "Page"})
        self.assertEqual(search["results"][0]["id"], "5f2a0c4e8b1d4397a6c2e0d9b7f31a68")
        page = await self.dispatch("notion", "notion_page", {"page_id": "5f2a0c4e8b1d4397a6c2e0d9b7f31a68"})
        self.assertEqual(page["results"][0]["id"], "b1")
        self.assertEqual(page["child_collections"], [])
        obj = await self.dispatch("notion", "notion_object",
                                  {"kind": "page", "object_id": "5f2a0c4e8b1d4397a6c2e0d9b7f31a68"})
        self.assertEqual(obj["object"], "page")

    async def test_slack_reads_dispatch_through_the_canonical_helper(self):
        channel = await self.dispatch("slack", "slack_channel", {"channel": "C0123456789"})
        self.assertEqual(channel["messages"][0]["text"], "Channel root")
        search = await self.dispatch("slack", "slack_search", {"query": "in:C0123456789"})
        self.assertEqual(search["messages"]["matches"][0]["text"], "Search hit")
        self.assertEqual(search["next_arguments"], None)
        self.assertEqual(self.calls, [
            ("GET", "slack.com", "/api/conversations.history"),
            ("GET", "slack.com", "/api/search.messages"),
        ])

    async def test_slack_identity_and_bot_message_tools_never_dispatch(self):
        for operation in ("slack_me", "slack_message", "slack_send"):
            with self.subTest(operation=operation), self.assertRaisesRegex(
                    ToolFailed, "not confirmed mechanical"):
                await self.dispatch("slack", operation, {})
        self.assertEqual(self.calls, [])

    async def test_unclassified_and_write_operations_never_dispatch(self):
        for kind, operation, arguments in (
            ("linear", "linear_comment", {"issue_id": "LIT-1", "body": "Hello"}),
            ("linear", "linear_create_issue",
             {"team_id": "00000000-0000-0000-0000-000000000000", "title": "T",
              "description": "D"}),
            ("notion", "notion_append",
             {"page_id": "5f2a0c4e8b1d4397a6c2e0d9b7f31a68", "text": "Hello"}),
        ):
            with self.subTest(operation=operation), self.assertRaisesRegex(
                    ToolFailed, "not confirmed mechanical"):
                await self.dispatch(kind, operation, arguments)
        self.assertEqual(self.calls, [])

    async def test_canonical_toolset_exposes_only_the_admitted_slack_operations(self):
        bot = product_grant("slack", access="bot")
        scope = RunScope("session", "turn", "actor", "test", grants=[bot])
        ctx = RunContext(deps=scope, model=FunctionModel(lambda *_: None), usage=RunUsage())
        bot_tools = set((await self.service._canonical_tools(scope, bot).get_tools(ctx)).keys())
        self.assertEqual(bot_tools, {"channel", "thread", "me", "send"})
        organization = set(
            (await self.service._canonical_tools(
                self.scope, self.grant("slack")).get_tools(ctx)).keys())
        self.assertEqual(organization, {"search", "channel", "thread", "me", "send"})

    async def test_bot_grant_search_is_refused_before_any_dispatch(self):
        bot = product_grant("slack", access="bot")
        scope = RunScope("session", "turn", "actor", "test", grants=[bot])
        with self.assertRaisesRegex(PermissionError, "policy does not permit"):
            await self.service.execution.tool(
                scope, bot, "slack_search", {"query": "secret"}, ctx=self.ctx(scope=scope))
        self.assertEqual(self.calls, [])

    async def test_excluded_operation_is_refused_before_dispatch(self):
        from app.connection_authority import set_policy

        instance_id = self.linear_instance
        set_policy(self.store, self.service.security, instance_id, True, False, ["linear_issue"])
        catalog = await self.service.catalog("actor", surface="web")
        grants = await self.service.resolve_grants(
            "actor", [row["id"] for row in catalog if row["instance_id"] == instance_id], surface="web")
        grant = next(item for item in grants if item.kind == "linear")
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            assert turn is not None
            turn.connections = json.dumps([grant.id])
        scope = RunScope("session", "turn", "actor", "test", grants=[grant])
        with self.assertRaisesRegex(PermissionError, "policy does not permit"):
            await self.service.execution.tool(
                scope, grant, "linear_issue", {"issue_id": "LIT-1"}, ctx=self.ctx(scope=scope))
        self.assertEqual(self.calls, [])


class BotHistoryInvocationTests(unittest.IsolatedAsyncioTestCase):
    """A bot-only history read keeps its original receipt and bot transport."""

    CHANNEL = "C0123456789"

    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.database.settings.artifact_bucket = ""
        self.shared_token = secrets.token_urlsafe(24)
        self.bot_token = secrets.token_urlsafe(24)
        self.slack_instance = connect_instance(self.service,
            "slack", {"access_token": self.shared_token, "kind": "oauth",
                      "bot": {"access_token": self.bot_token,
                              "scope": "chat:write,reactions:read",
                              "bot_user_id": "U0BOT", "team": {"id": "T0TEAM"}}},
            "Slack")
        self.service.settings.cloudflare_access_login = False
        self.service.settings.organization_identity_allowed = (
            lambda email: email == "actor@example.test")
        self.store.execute(
            "CREATE TABLE IF NOT EXISTS authentication_policy "
            "(id INTEGER PRIMARY KEY, login_policy TEXT, revision INTEGER)")
        self.store.execute("INSERT INTO authentication_policy VALUES(1,'sso',1)")
        self.store.execute(
            "INSERT INTO users(id,kind,email,name,created_at,updated_at) "
            "VALUES('actor','google','actor@example.test','Actor',?,?)",
            ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        personal = self.service.connectors.personal_slack
        instance = personal.create("actor", "Personal")
        personal.save("actor", instance["instance_id"], {"access_token": self.shared_token, "kind": "oauth"},
                      "Personal", personal.grant("actor", instance["instance_id"])["revision"])
        from connection_instances import catalog_grants

        grants = await catalog_grants(self.service, "actor", self.slack_instance, surface="web")
        self.bot_grant = next(
            grant for grant in grants
            if grant.kind == "slack" and grant.policy["product"]["access"] == "bot"
        )

        self.slack_calls = []
        self.authorization = []

        def respond(request):
            self.slack_calls.append((request.method, request.url.path))
            self.authorization.append(request.headers.get("Authorization", ""))
            assert request.url.host == "slack.com", request.url.host
            return httpx.Response(200, json={"ok": True, "has_more": False, "messages": [
                {"ts": "1700000000.000100", "text": "Bot history"}]})

        transport = httpx.MockTransport(respond)
        client = patch("app.connectors.httpx.AsyncClient",
                       side_effect=lambda **kw: self.original_client(transport=transport, **kw))
        client.start()
        self.addCleanup(client.stop)

    async def test_bot_history_dispatch_keeps_the_original_receipt(self):
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(
            id="agent", label="Agent", selection=ModelSelection(model=route.alias),
            tools=(ConnectorToolRef(operation="slack_channel"),), outcomes=("done",),
        )
        graph = AgentGraphDefinition(
            id="bot-history", name="Bot history", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done",
                             target_node_id=None),),
        )
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="bot-history-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "bot-history-session", NewMessage(
            prompt="Read the bot history", request_key="bot-history",
            connections=[self.bot_grant.id], graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "bot-history-session")
            assert session is not None
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, prepared.scope)
            child = await self.database.graphs.narrow_authority(db, prepared.scope, "child", policy)
        scope = replace(prepared.scope, authority_id=child.id)
        self.assertEqual([grant.id for grant in scope.grants], [self.bot_grant.id])

        toolset = self.service._canonical_tools(scope, self.bot_grant)
        name = f"slack_{self.bot_grant.id[:8]}_channel"
        definition = replace(toolset.tools["channel"].tool_def, name=name)
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(),
                         run_id=scope.root_run_id, tool_call_id="call-1", metadata={})
        arguments = {"channel": self.CHANNEL}
        call = ToolCallPart(name, arguments, tool_call_id="call-1")
        authority = Authority(self.database)
        args = await authority.before_tool_execute(
            ctx, call=call, tool_def=definition, args=arguments)
        receipt = ctx.metadata["taskonaut_tool_invocation"]
        self.assertEqual(json.loads(receipt["arguments_json"]), arguments)

        async def handler(received):
            wire = CallToolParams(
                name=name, tool_args=received, tool_def=definition,
                serialized_run_context=HarnessActivityContext.serialize_run_context(ctx),
            )

            async def execute_activity(_input):
                return await self.service.execution.tool(
                    scope, self.bot_grant, "slack_channel", received, ctx=ctx)

            downstream = SimpleNamespace(execute_activity=execute_activity)
            activity_input = ExecuteActivityInput(
                fn=execute_activity, args=[wire, scope], executor=None, headers={})
            info = SimpleNamespace(
                activity_type="agent__taskonaut__toolset__taskonaut_connections__call_tool",
                workflow_namespace="test", workflow_id="workflow", workflow_run_id="run",
                activity_id="activity", attempt=1,
            )
            with patch("taskonaut.execution.activity.info", return_value=info):
                return await AuthorizedActivity(downstream, self.database).execute_activity(
                    activity_input)

        result = await authority.wrap_tool_execute(
            ctx, call=call, tool_def=definition, args=args, handler=handler)
        self.assertEqual(result["messages"][0]["text"], "Bot history")
        self.assertEqual(self.slack_calls, [("GET", "/api/conversations.history")])
        self.assertEqual(self.authorization, [f"Bearer {self.bot_token}"])
        self.assertNotIn(self.shared_token, " ".join(self.authorization))
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == turn.id))).all()
        self.assertEqual({row.kind for row in rows}, {"tool", "output"})


if __name__ == "__main__":
    unittest.main()
