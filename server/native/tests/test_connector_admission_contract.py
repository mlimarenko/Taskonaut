"""Default-all connector admission, per-connection exclusions and entry selection."""

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic_ai import RunContext
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConnectorToolRef,
    GraphAuthorityPolicy,
    GraphBinding,
    GraphCapabilityPin,
    GraphDefault,
    GraphReference,
    GraphSelectionRequest,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import AgentGraphDefault, AgentGraphDraft, AgentGraphPublication
from taskonaut.agent_graph_runtime import NodePolicy, permits
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.connection_catalog import ConnectionCatalog, connection_search
from taskonaut.connection_policy import ConnectionPolicy
from taskonaut.contracts import ExecutionContext, Grant, RunScope
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Connection, Session, Turn, User
from taskonaut.product_connections import ProductConnections
from taskonaut.security import Security
from taskonaut.settings import Settings


def tool(name, description="", *, read=True):
    return ToolDefinition(
        name=name,
        description=description,
        metadata={"annotations": {"readOnlyHint": read}},
    )


def default_graph(*, tools=(), connector_tools_default=True, connector_reads_only=False,
                  allow_entry_override=False):
    node = AgentNode(
        id="worker",
        label="Worker",
        outcomes=("done",),
        tools=tools,
        connector_tools_default=connector_tools_default,
        connector_reads_only=connector_reads_only,
        selection=ModelSelection(model="test"),
    )
    return AgentGraphDefinition(
        id="graph",
        name="Graph",
        entry_node_id=node.id,
        nodes=(node,),
        edges=(AgentEdge(id="end", source_node_id=node.id, on_outcome="done", target_node_id=None),),
        allow_entry_override=allow_entry_override,
    )


def draft_row(definition):
    """A draft row as the service reads it: ownership lives beside the definition."""
    serialized = definition.model_dump_json()
    return SimpleNamespace(
        definition=serialized,
        graph_id="graph",
        revision=1,
        document=AgentGraphDraft.encode(serialized, {
            "owner_id": "actor", "last_editor_id": "actor", "visibility": "shared",
        }),
    )


class PolicyAndSearchTests(unittest.TestCase):
    def test_catalog_key_tracks_authority_but_not_workflow_progress(self):
        grant = Grant(id="grant1234", kind="gitlab", revision=1, credential="first")
        ctx = RunContext(deps=RunScope("session", "turn", "actor", "model", grants=[grant]),
                         model=FunctionModel(lambda *_: None), usage=RunUsage())
        initial = ConnectionCatalog.key(ctx)
        ctx.deps.history_segment += 1
        ctx.deps.message_watches.append("watch")
        ctx.deps.workflow_public_events = True
        self.assertEqual(ConnectionCatalog.key(ctx), initial)
        grant.credential = "rotated"
        rotated = ConnectionCatalog.key(ctx)
        self.assertNotEqual(rotated, initial)
        grant.policy["excluded_tools"] = ["gitlab_projects"]
        self.assertNotEqual(ConnectionCatalog.key(ctx), rotated)

    def test_graph_picker_exposes_only_operations_permitted_by_each_account(self):
        from taskonaut.api_views import ConnectionView

        def view(identity, *, read_only=False, enabled=True, excluded=()):
            return ConnectionView.model_validate({
                "id": identity, "instance_id": identity, "name": identity, "kind": "linear", "owner_id": "", "shared": True,
                "read_only": read_only, "enabled": enabled, "revision": 1,
                "policy": {"excluded_tools": list(excluded)},
            }).model_dump(mode="json")

        reader = view("A", read_only=True)
        writer = view("B", excluded=["linear_search"])
        self.assertIn("linear_search", reader["available_operations"])
        self.assertNotIn("linear_search", writer["available_operations"])
        self.assertIn("linear_create_issue", writer["available_operations"])
        self.assertNotIn("linear_create_issue", reader["available_operations"])
        self.assertNotIn("gitlab_projects", writer["available_operations"])
        self.assertEqual(view("C", enabled=False)["available_operations"], [])
        self.assertEqual(writer["policy"]["excluded_tools"], ["linear_search"])

    def test_exclusion_wins_over_allow(self):
        policy = ConnectionPolicy(
            allowed_tools=["gitlab_projects"], excluded_tools=["gitlab_projects"],
        )
        self.assertFalse(policy.allows("gitlab_projects"))
        self.assertTrue(ConnectionPolicy().allows("gitlab_projects"))
        self.assertTrue(ConnectionPolicy(allowed_tools=["gitlab_projects"]).allows("gitlab_projects"))

    def test_duplicate_exclusion_is_refused(self):
        with self.assertRaises(ValueError):
            ConnectionPolicy(excluded_tools=["gitlab_projects", "gitlab_projects"])

    def test_cyrillic_query_browses_the_admitted_catalog(self):
        tools = [
            tool("gitlab_abcdef12_api_read", "Read a GitLab API path."),
            tool("gitlab_abcdef12_create_commit", "Create a GitLab commit.", read=False),
            tool("gitlab_abcdef12_merge_requests", "List GitLab merge requests."),
            tool("gitlab_abcdef12_projects", "List projects visible to the GitLab account."),
        ]
        ranked = connection_search(SimpleNamespace(), ["какие проекты в гитлабе у меня есть"], tools)
        self.assertIn("gitlab_abcdef12_projects", ranked[:6])

    def test_english_query_ranks_the_named_operation_first(self):
        tools = [
            tool("gitlab_abcdef12_api_read", "Read a GitLab API path."),
            tool("gitlab_abcdef12_projects", "List projects visible to the GitLab account."),
        ]
        ranked = connection_search(SimpleNamespace(), ["gitlab projects"], tools)
        self.assertEqual(ranked[0], "gitlab_abcdef12_projects")

    def test_zero_overlap_is_bounded(self):
        tools = [tool(f"gitlab_abcdef12_operation_{index}", "GitLab operation.") for index in range(100)]
        tools += [tool("gitlab_abcdef12_projects"), tool("youtrack_abcdef12_issues")]
        ranked = connection_search(SimpleNamespace(), ["zzz"], tools)
        self.assertEqual(len(ranked), 64)
        self.assertEqual(ranked[:2], ["gitlab_abcdef12_projects", "youtrack_abcdef12_issues"])

    def test_multi_query_preserves_first_matches_then_diversifies_operations(self):
        names = [
            "gitlab_abcdef12_projects", "gitlab_fedcba98_projects",
            "gitlab_abcdef12_issues", "gitlab_abcdef12_project_issues",
        ]
        tools = [tool(name) for name in reversed(names)]
        ranked = connection_search(SimpleNamespace(), ["issues", "projects", "issues"], tools)
        self.assertEqual(ranked, [names[2], names[0], names[3], names[1]])

    def test_exact_operation_preserves_repeated_words_and_grant(self):
        read = "gitlab_abcdef12_merge_request"
        write = "gitlab_abcdef12_merge_merge_request"
        other = "gitlab_fedcba98_merge_request"
        tools = [
            tool(write, "Merge a merge request.", read=False),
            tool(read, "Read a GitLab merge request."),
            tool(other, "Read a GitLab merge request."),
        ]
        for query, expected in (
            ("merge_request", read), ("gitlab merge request", read), (other, other),
            ("merge_merge_request", write), ("merge merge request", write),
        ):
            with self.subTest(query=query):
                ranked = connection_search(SimpleNamespace(), [query], tools)
                self.assertEqual(ranked[0], expected)
                self.assertCountEqual(ranked, [read, write, other])


class ContractTests(unittest.TestCase):
    def test_toolbox_never_grants_a_whole_source(self):
        ref = ConnectorToolRef(operation="toolbox_mcp", grant_id="grant")
        with self.assertRaisesRegex(ValueError, "Choose the MCP tools"):
            default_graph(connector_tools_default=False, tools=(ref,))

    def test_default_all_rejects_explicit_connector_refs(self):
        with self.assertRaises(ValueError):
            default_graph(tools=(ConnectorToolRef(operation="gitlab_projects"),))

    def test_read_only_catalog_requires_the_default_all_catalog(self):
        with self.assertRaises(ValueError):
            default_graph(
                tools=(ConnectorToolRef(operation="gitlab_projects"),),
                connector_tools_default=False, connector_reads_only=True,
            )

    def test_historical_node_keeps_the_writable_catalog(self):
        raw = json.loads(default_graph(connector_reads_only=True).model_dump_json())
        del raw["nodes"][0]["connector_reads_only"]
        parsed = AgentGraphDefinition.model_validate(raw)
        node = parsed.node("worker")
        self.assertIsInstance(node, AgentNode)
        self.assertFalse(node.connector_reads_only)

    def test_historical_node_without_flag_stays_explicit(self):
        raw = json.loads(default_graph().model_dump_json())
        del raw["nodes"][0]["connector_tools_default"]
        parsed = AgentGraphDefinition.model_validate(raw)
        node = parsed.node("worker")
        assert isinstance(node, AgentNode)
        self.assertFalse(node.connector_tools_default)

    def test_selection_contract_round_trips_effort(self):
        request = GraphSelectionRequest(
            graph=GraphReference(id="graph", revision=1),
            selection=ModelSelection(model="test", effort="high"),
        )
        self.assertEqual(request.selection.effort, "high")
        default = GraphDefault(graph=request.graph, selection=request.selection)
        self.assertEqual(default.selection.model, "test")

    def test_changed_policy_invalidates_the_captured_grant(self):
        scope = SimpleNamespace(grants=[Grant(
            id="grant", kind="gitlab", revision=2, credential="",
            policy={"excluded_tools": ["gitlab_projects"]},
        )])
        current = [Grant(
            id="grant", kind="gitlab", revision=3, credential="",
            policy={"excluded_tools": []},
        )]
        with self.assertRaises(PermissionError):
            ProductConnections.check_grants(scope, current)

    def test_baseline_registers_the_selection_column(self):
        from taskonaut.product_schema import application_metadata

        current = application_metadata("native")
        table = "native.taskonaut_agent_graph_defaults"
        self.assertIn("selection", current.tables[table].columns)


class AdmissionDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="connector-admission-")
        self.addCleanup(self.directory.cleanup)
        self.token = Path(self.directory.name) / "runner-token"
        self.token.write_text("test-runner-token\n")
        self.security = Security(Fernet.generate_key())

    def settings(self):
        settings = Settings(
            _env_file=None,
            data_dir=Path(self.directory.name),
            database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone",
            database_schema="",
            default_model="test",
            model_routes=[InferenceRoute(alias="test", model="test", transport="litellm")],
            runner_bindings=[],
            runner_capacity=[],
            runner_identity_token_file=self.token,
        )
        settings.provision_models(("test",))
        return settings

    async def database(self, *, read_only=True, policy=None):
        database = Database(self.settings(), self.security)
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Session(
                id="session", owner_id="actor", model="test", visibility="private", surface="web",
                status="running",
            ))
            db.add(Connection(
                id="grant", owner_id="actor", kind="gitlab", name="GitLab", credential="sealed",
                revision=1, enabled=True,
            ))
            await db.flush()
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", model="test", status="running",
                request_key="turn", request_fingerprint="turn", prompt=self.security.seal(""),
                workflow_id="turn", connections='["grant"]',
            ))
            await db.flush()
            session = await db.get(Session, "session")
            assert session is not None
            session.active_turn = "turn"
        self.addAsyncCleanup(database.engine.dispose)
        self.grant = Grant(
            id="grant", kind="gitlab", revision=1, credential="sealed", read_only=read_only,
            policy=policy or {},
        )
        return database

    async def admit(self, database, definition, grant):
        async with database.sessions.begin() as db:
            if await db.get(AgentGraphDraft, definition.id) is None:
                db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json(), published_revision=1))
                db.add(AgentGraphPublication(
                    graph_id=definition.id, revision=1, definition=definition.model_dump_json(),
                    digest="d" * 64, author_id="actor",
                ))
                await db.flush()
            revision = await db.get(AgentGraphPublication, definition.id)
            assert revision is not None
            return await database.graphs.admit(
                db, await db.get(Turn, "turn"), revision,
                definition, grants=[grant], context=ExecutionContext("private", "web"),
            )

    async def toolbox_scope(self, config, operation, selected):
        from dataclasses import replace

        from app.toolbox import envelope, resolve

        from taskonaut.agent_graph_models import AgentGraphAdmission

        database = await self.database()
        graphs = database.graphs
        graph = default_graph(connector_tools_default=False, tools=(
            ConnectorToolRef(operation=operation, grant_id="grant", mcp_tools=selected, required=True),
        ))
        async with database.sessions.begin() as db:
            row = await db.get(Connection, "grant")
            row.kind, row.shared, row.read_only = "toolbox", True, config.read_only
            row.credential = self.security.seal(envelope(config, resolve(config.source)))
            row.policy = ConnectionPolicy(allowed_tools=[operation], require_approval=False).model_dump_json()
            turn = await db.get(Turn, "turn")
            turn.status = "queued"
            db.add(AgentGraphDraft(id=graph.id, version=1, definition=graph.model_dump_json(), published_revision=1))
            await db.flush()
            grants = await database.resolve_grants(db, "actor", [row.id])
            revision = AgentGraphPublication(
                graph_id=graph.id, revision=1, definition=graph.model_dump_json(),
                digest=persisted_content_digest(graph.model_dump_json()), author_id="actor",
            )
            await graphs.admit(db, turn, revision, graph, grants=grants, context=ExecutionContext("private", "web"))
            binding, _ = await graphs.binding(db, turn.id)
            scope = RunScope("session", turn.id, "actor", "test", grants=grants, graph=binding, visibility="private")
            authority = await graphs.admit_root_authority(
                db, await db.get(AgentGraphAdmission, turn.id), scope, GraphAuthorityPolicy(
                    models=("test",), tools=(operation,), capability_pins=graphs.capability_pins((operation,)),
                    grants=("grant",), deadline=datetime.now(UTC) + timedelta(minutes=5), visits=32,
                    transitions=32, model_steps=3, inference_requests=3, tool_calls=3, output_bytes=10000,
                ),
            )
            scope = replace(scope, authority_id=authority.id)
            turn.status = "running"
        return database, scope

    async def test_previous_remote_grant_keeps_step_selection_but_cannot_dispatch_without_a_receipt(self):
        from app.toolbox_models import ToolboxPublish
        from pydantic_ai.exceptions import ToolFailed
        from pydantic_ai.models.test import TestModel

        from taskonaut.connections import connection_tools

        config = ToolboxPublish.model_validate({
            "source": {"kind": "remote", "base_url": "https://data.example.com", "toolset": "reports",
                       "token": "synthetic-remote-credential"},
            "tools": [{"name": name, "description": name, "input_schema": {"type": "object"}}
                      for name in ("orders", "other")],
            "generation": 1,
        })
        database, scope = await self.toolbox_scope(config, "toolbox_mcp", ("orders",))

        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage())
        with (patch("taskonaut.runtime.current", return_value=SimpleNamespace(database=database)),
              patch("app.toolbox_remote.invoke") as send):
            dynamic = await connection_tools(self.security).get_toolset().for_run(ctx)
            dynamic = await dynamic.for_run_step(ctx)
            name = "toolbox_grant_mcp"
            exposed = await dynamic.get_tools(ctx)

            async def call(**args):
                return await dynamic.call_tool(name, args, ctx, exposed[name])

            catalog = await call(method="tools/list")
            self.assertEqual([item["name"] for item in catalog["tools"]], ["orders"])
            self.assertNotIn("synthetic-remote-credential", repr(catalog))
            with self.assertRaisesRegex(ToolFailed, "Republish"):
                await call(method="tools/call", name="orders", arguments={})
            with self.assertRaises(PermissionError):
                await call(method="tools/call", name="other", arguments={})
            async with database.sessions.begin() as db:
                (await db.get(Connection, "grant")).revision += 1
            with self.assertRaises(PermissionError):
                await call(method="tools/call", name="orders", arguments={})
            send.assert_not_awaited()

    async def test_toolbox_execution_requires_one_effect_and_never_resends_on_replay(self):
        from app.toolbox_models import ToolboxPublish
        from pydantic_ai.exceptions import ToolFailed
        from pydantic_ai.models.test import TestModel

        from taskonaut.agent import Authority
        from taskonaut.connections import connection_tools
        from taskonaut.effects import EffectReceipts, effect_id

        config = ToolboxPublish.model_validate({
            "source": {"kind": "remote", "base_url": "https://data.example.com", "toolset": "orders",
                       "token": "synthetic-remote-credential"},
            "tools": [{"name": "dispatch", "description": "Dispatch", "input_schema": {"type": "object"},
                       "read_only": False}],
            "generation": 1,
        })
        database, scope = await self.toolbox_scope(config, "toolbox_execute_mcp", ("dispatch",))
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id="run", tool_call_id="call")
        name = "toolbox_grant_execute_mcp"
        args = {"method": "tools/call", "name": "dispatch", "arguments": {}}
        call = ToolCallPart(name, args, tool_call_id="call")
        effects = EffectReceipts(database)

        async def send(source, tool, arguments, *, before_call):
            await before_call()
            return {"structuredContent": {"count": 1}}

        with (patch("taskonaut.runtime.current", return_value=SimpleNamespace(database=database)),
              patch("app.toolbox_remote.invoke", side_effect=send) as sent):
            dynamic = await connection_tools(self.security).get_toolset().for_run(ctx)
            dynamic = await dynamic.for_run_step(ctx)
            exposed = await dynamic.get_tools(ctx)
            self.assertNotIn("toolbox_grant_mcp", exposed)
            definition = exposed[name].tool_def
            self.assertEqual(definition.metadata["taskonaut_connection"]["approval"], "never")
            with self.assertRaises(ToolFailed):
                await dynamic.call_tool(name, args, ctx, exposed[name])
            await Authority(database).before_tool_execute(ctx, call=call, tool_def=definition, args=args)
            await effects.before_tool_execute(ctx, call=call, tool_def=definition, args=args)
            result = await dynamic.call_tool(name, args, ctx, exposed[name])
            self.assertEqual(result["structuredContent"], {"count": 1})
            self.assertEqual(await effects.connector_state(effect_id(ctx, call)), "confirmed")
            with self.assertRaises(ToolFailed):
                await dynamic.call_tool(name, args, ctx, exposed[name])
            sent.assert_awaited_once()

    async def test_standalone_rename_keeps_the_admitted_account(self):
        import httpx

        from taskonaut.api import COOKIE, create_app
        from taskonaut.runtime import Runtime

        runtime = Runtime(self.settings())
        self.addAsyncCleanup(runtime.close)
        async with runtime.database.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with runtime.database.sessions.begin() as db:
            user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
            db.add(user)
            await db.flush()
            cookie, csrf = runtime.security.issue_session(user.id, user.auth_version)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(runtime, run_dispatcher=False)),
            base_url="http://test", cookies={COOKIE: cookie}, headers={"x-taskonaut-csrf": csrf},
        ) as client:
            ids, instances = [], []
            for name in ("Research", "Publishing"):
                created = await client.post("/api/connections", json={
                    "name": name, "kind": "notion", "credential": "synthetic",
                })
                self.assertEqual(created.status_code, 200)
                ids.append(created.json()["id"])
                instances.append(created.json()["instance_id"])
            async with runtime.database.sessions() as db:
                before = await runtime.database.resolve_grants(db, "actor", ids)
            path = f"/api/connections/{instances[0]}"
            rename = {"name": "Research notes", "kind": "notion", "credential": ""}
            self.assertEqual((await client.put(path, json=rename)).status_code, 200)
            async with runtime.database.sessions() as db:
                self.assertTrue(await runtime.database.resolve_grants(db, "actor", ids) == before,
                                "Renaming invalidated an existing grant.")
            replacement = await client.put(path, json={**rename, "credential": "replacement"})
            self.assertEqual(replacement.status_code, 200)
            rotated_id = replacement.json()["id"]
            self.assertNotEqual(rotated_id, ids[0])
            async with runtime.database.sessions() as db:
                changed, sibling = await runtime.database.resolve_grants(
                    db, "actor", [rotated_id, ids[1]],
                )
                with self.assertRaises(HTTPException):
                    await runtime.database.resolve_grants(db, "actor", [ids[0]])
            self.assertGreater(changed.revision, before[0].revision)
            self.assertEqual(sibling, before[1])

    async def test_default_all_admits_the_read_catalog_of_the_selected_grant(self):
        database = await self.database(read_only=True)
        report = await self.admit(database, default_graph(), self.grant)
        operations = {state.operation for state in report.capabilities}
        self.assertIn("gitlab_projects", operations)
        self.assertIn("gitlab_repository_commits", operations)
        self.assertIn("gitlab_job", operations)
        self.assertNotIn("gitlab_context_read", operations)
        self.assertNotIn("gitlab_create_commit", operations)
        self.assertTrue(all(not state.required for state in report.capabilities))
        self.assertEqual(report.blocked_operations, ())

    async def test_read_only_catalog_admits_the_reads_of_a_writable_grant(self):
        database = await self.database(read_only=False)
        report = await self.admit(database, default_graph(connector_reads_only=True), self.grant)
        operations = {state.operation for state in report.capabilities}
        required = {
            "gitlab_project", "gitlab_projects", "gitlab_repository_branch",
            "gitlab_repository_tree", "gitlab_repository_file", "gitlab_merge_requests",
            "gitlab_pipelines", "gitlab_pipeline", "gitlab_pipeline_jobs", "gitlab_job",
            "gitlab_job_logs",
        }
        self.assertFalse(required - operations, required - operations)
        self.assertFalse({
            "gitlab_create_commit", "gitlab_create_merge_request", "gitlab_update_merge_request",
            "gitlab_comment_merge_request", "gitlab_merge_merge_request",
        } & operations)
        self.assertEqual(report.blocked_operations, ())

    async def test_writable_catalog_control_keeps_a_mutation(self):
        database = await self.database(read_only=False)
        report = await self.admit(database, default_graph(), self.grant)
        operations = {state.operation for state in report.capabilities}
        self.assertIn("gitlab_projects", operations)
        self.assertIn("gitlab_create_commit", operations)
        self.assertIn("gitlab_merge_merge_request", operations)

    async def test_read_only_catalog_still_honours_an_exclusion(self):
        database = await self.database(
            read_only=False, policy={"excluded_tools": ["gitlab_projects"]},
        )
        report = await self.admit(database, default_graph(connector_reads_only=True), self.grant)
        operations = {state.operation for state in report.capabilities}
        self.assertNotIn("gitlab_projects", operations)
        self.assertIn("gitlab_merge_requests", operations)

    async def test_default_all_honours_a_connection_exclusion(self):
        database = await self.database(
            read_only=False, policy={"excluded_tools": ["gitlab_projects"]},
        )
        report = await self.admit(database, default_graph(), self.grant)
        operations = {state.operation for state in report.capabilities}
        self.assertNotIn("gitlab_projects", operations)
        self.assertIn("gitlab_merge_requests", operations)

    async def test_explicit_subset_is_unchanged(self):
        database = await self.database(read_only=False)
        definition = default_graph(
            tools=(ConnectorToolRef(operation="gitlab_projects"),), connector_tools_default=False,
        )
        report = await self.admit(database, definition, self.grant)
        self.assertEqual([state.operation for state in report.capabilities], ["gitlab_projects"])

    @staticmethod
    async def publish_selection_fixture(db, *identities):
        for identity in identities:
            serialized = default_graph(allow_entry_override=True).model_copy(update={"id": identity}).model_dump_json()
            db.add(AgentGraphDraft(id=identity, version=1, definition=serialized, published_revision=1))
            db.add(AgentGraphPublication(
                graph_id=identity, revision=1, definition=serialized,
                digest=persisted_content_digest(serialized), author_id="actor",
            ))
        await db.flush()

    async def test_selection_persists_and_reloads_model_and_effort(self):
        database = await self.database()
        service = AgentGraphs(database)
        async with database.sessions.begin() as db:
            db.add(AgentGraphDefault(id="workspace", graph_id="graph", revision=1))
            await self.publish_selection_fixture(db, "graph")
            await service.persist_selection(
                db, "session", GraphReference(id="graph", revision=1),
                ModelSelection(model="test", effort="high"),
            )
        async with database.sessions() as db:
            reference, selection, scoped = await service.stored_entry(db, "session")
        self.assertEqual((reference.id, reference.revision), ("graph", 1))
        self.assertTrue(scoped)
        assert selection is not None
        self.assertEqual((selection.model, selection.effort), ("test", "high"))

    async def test_workspace_default_carries_no_selection(self):
        database = await self.database()
        service = AgentGraphs(database)
        async with database.sessions.begin() as db:
            db.add(AgentGraphDefault(id="workspace", graph_id="graph", revision=1))
        async with database.sessions() as db:
            reference, selection, scoped = await service.stored_entry(db, "other")
        self.assertEqual((reference.id, reference.revision), ("graph", 1))
        self.assertIsNone(selection)
        self.assertFalse(scoped)

    async def test_effective_get_hides_an_unusable_stored_selection(self):
        database = await self.database()
        service = AgentGraphs(database)
        definition = default_graph(allow_entry_override=False)
        row = draft_row(definition)
        actor = SimpleNamespace(role="admin", enabled=True)
        with (
            patch.object(service, "retained", AsyncMock(return_value=row)),
            patch.object(service, "executable_pinned_revision", AsyncMock(return_value=None)),
            patch.object(service, "stored_entry", AsyncMock(return_value=(
                GraphReference(id="graph", revision=1), ModelSelection(model="test"), True,
            ))),
        ):
            reference, selection, _pin = await service.selected_entry(
                AsyncMock(get=AsyncMock(return_value=row)), actor, "session",
            )
        self.assertEqual((reference.id, reference.revision), ("graph", 1))
        self.assertIsNone(selection)

    async def test_effective_get_uses_a_valid_stored_selection(self):
        database = await self.database()
        service = AgentGraphs(database)
        definition = default_graph(allow_entry_override=True)
        row = draft_row(definition)
        actor = SimpleNamespace(role="admin", enabled=True)
        with (
            patch.object(service, "retained", AsyncMock(return_value=row)),
            patch.object(service, "executable_pinned_revision", AsyncMock(return_value=None)),
            patch.object(service, "stored_entry", AsyncMock(return_value=(
                GraphReference(id="graph", revision=1), ModelSelection(model="test"), True,
            ))),
        ):
            _reference, selection, _pin = await service.selected_entry(
                AsyncMock(get=AsyncMock(return_value=row)), actor, "session",
            )
        assert selection is not None
        self.assertEqual(selection.model, "test")

    async def test_explicit_switch_clears_the_previous_choice(self):
        database = await self.database()
        service = AgentGraphs(database)
        async with database.sessions.begin() as db:
            db.add(AgentGraphDefault(id="workspace", graph_id="graph", revision=1))
            await self.publish_selection_fixture(db, "graph", "other")
            await service.persist_selection(
                db, "session", GraphReference(id="graph", revision=1),
                ModelSelection(model="test", effort="high"),
            )
        async with database.sessions.begin() as db:
            await service.select(db, GraphReference(id="other", revision=1), "session", None)
        async with database.sessions() as db:
            reference, selection, scoped = await service.stored_entry(db, "session")
        self.assertEqual((reference.id, reference.revision), ("other", 1))
        self.assertTrue(scoped)
        self.assertIsNone(selection)

    async def test_omitted_selection_prefers_the_persisted_choice(self):
        database = await self.database()
        service = AgentGraphs(database)
        definition = default_graph(allow_entry_override=True)
        stored = ModelSelection(model="test")
        row = draft_row(definition)
        with (
            patch.object(service, "executable", AsyncMock(return_value=row)),
            patch.object(service, "stored_entry", AsyncMock(return_value=(
                GraphReference(id="graph", revision=1), stored, True,
            ))),
        ):
            _, resolved, _target = await service.resolve(
                AsyncMock(get=AsyncMock(return_value=row)), SimpleNamespace(role="admin", enabled=True),
                "session", None, None,
            )
        entry = resolved.node("worker")
        assert isinstance(entry, AgentNode)
        self.assertEqual(entry.selection.model, "test")

    async def test_invalid_explicit_selection_is_refused(self):
        database = await self.database()
        service = AgentGraphs(database)
        definition = default_graph(allow_entry_override=True)
        row = draft_row(definition)
        with (
            patch.object(service, "executable", AsyncMock(return_value=row)),
            patch.object(service, "stored_entry", AsyncMock(return_value=(
                GraphReference(id="graph", revision=1), None, False,
            ))),
            self.assertRaises(HTTPException),
        ):
            await service.resolve(
                AsyncMock(get=AsyncMock(return_value=row)), SimpleNamespace(role="admin", enabled=True),
                "session", None, ModelSelection(model="not-a-route"),
            )


class SourceInstancePolicyTests(unittest.TestCase):
    def test_reopened_store_reads_each_instances_policy_and_refuses_a_damaged_one(self):
        from app.connection_authority import connection_row, create_instance, policy_record, set_policy
        from app.connector_errors import ConnectorError
        from app.db import Store

        with tempfile.TemporaryDirectory(prefix="instance-policy-") as directory:
            store = Store(Path(directory))
            try:
                first, second = (create_instance(store, "gitlab", name) for name in ("Work", "Review"))
                set_policy(store, None, first["instance_id"], True, False, ["gitlab_projects"],
                           expected_generation=first["generation"])
            finally:
                store.close()
            reopened = Store(Path(directory))
            try:
                selected = connection_row(reopened, first["instance_id"])
                other = connection_row(reopened, second["instance_id"])
                self.assertEqual(policy_record(reopened, selected)["excluded_tools"], ["gitlab_projects"])
                reopened.execute("UPDATE connection_policies SET excluded_tools=? WHERE instance_id=?",
                                 ("not valid JSON", first["instance_id"]))
                with self.assertRaises(ConnectorError):
                    policy_record(reopened, selected)
                self.assertEqual(policy_record(reopened, other)["excluded_tools"], [])
            finally:
                reopened.close()


class CompatibilityGuardTests(unittest.TestCase):
    def test_schema_support_is_the_exact_baseline(self):
        from app.schema_migrations import schema_support

        self.assertEqual(schema_support(), {"protocol": 1, "required": 2, "compatibility": 2})


class _Sessions:
    def __call__(self):
        return self

    async def __aenter__(self):
        return None

    async def __aexit__(self, *_exc):
        return False


class _Graphs:
    def __init__(self, node, policy):
        self.node, self.policy, self.calls = node, policy, []

    async def authorize(self, _db, _scope):
        return self.node

    async def authorize_authority(self, _db, _scope):
        return self.policy

    async def check_operation(self, _db, _scope, node, policy, operation, grant_id, _definition):
        if node is not self.node or policy is not self.policy:
            raise PermissionError("The catalog must use the authorized node and policy.")
        if operation not in policy.tools or grant_id not in policy.grants:
            raise PermissionError("The operation is outside the admitted authority.")
        self.calls.append((operation, grant_id))


class _Database:
    def __init__(self, node, policy):
        self.sessions = _Sessions()
        self.graphs = _Graphs(node, policy)

    async def authorize_scope(self, *_args, **_kwargs):
        return None

    async def _authorize_scope(self, scope, **_kwargs):
        return [], self.graphs.node, self.graphs.policy if scope.authority_id is not None else None


def _connector_definition(grant, operation):
    name = f"{grant.kind}_{grant.id[:8]}_{operation.removeprefix(grant.kind + '_')}"
    return ToolDefinition(
        name=name,
        metadata={"taskonaut_connection": {"operation": operation, "grant_id": grant.id}},
    )


class NodePolicyDefaultAllTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.grant = Grant(
            id="grant", kind="gitlab", revision=1, credential="sealed", read_only=False,
            policy={"product": {"provider": "gitlab"}},
        )
        self.node = AgentNode(
            id="worker", label="Worker", outcomes=("done",), tools=(),
            connector_tools_default=True, selection=ModelSelection(model="test"),
        )
        self.policy = GraphAuthorityPolicy(
            models=("test",), tools=("gitlab_projects",),
            capability_pins=(GraphCapabilityPin(operation="gitlab_projects", digest="a" * 64),),
            grants=("grant",), deadline=datetime.now(UTC) + timedelta(hours=1),
            visits=1, transitions=1, model_steps=1, inference_requests=1, tool_calls=1,
            output_bytes=1,
        )

    def scope(self, *, grants=None, authority_id="authority"):
        return RunScope(
            "session", "turn", "actor", "test", grants if grants is not None else [self.grant],
            "private", "web",
            graph=GraphBinding(
                run_id="turn", graph=GraphReference(id="graph", revision=1),
                revision_digest="a" * 64, manifest_digest="b" * 64, node_id="worker",
                selection=ModelSelection(model="test"), visit=1, policy_digest="c" * 64,
            ),
            authority_id=authority_id,
        )

    def ctx(self, scope):
        return RunContext(deps=scope, model=FunctionModel(lambda *_: None), usage=RunUsage())

    async def test_default_all_keeps_the_selected_project_operation(self):
        database = _Database(self.node, self.policy)
        definition = _connector_definition(self.grant, "gitlab_projects")
        tools = await NodePolicy(database).filter_definitions(self.ctx(self.scope()), [definition])
        self.assertEqual(tools, [definition])
        self.assertEqual(database.graphs.calls, [("gitlab_projects", "grant")])

    async def test_batch_is_fresh_and_empty_batch_still_authorizes_scope(self):
        database = _Database(self.node, self.policy)
        database._authorize_scope = AsyncMock(wraps=database._authorize_scope)
        policy = NodePolicy(database)
        selected = _connector_definition(self.grant, "gitlab_projects")
        denied = _connector_definition(self.grant, "gitlab_create_commit")
        ctx = self.ctx(self.scope())
        with patch.object(policy, "permitted_tools", wraps=policy.permitted_tools) as batch:
            self.assertEqual(await policy.filter_definitions(ctx, [selected, denied]), [selected])
            self.assertEqual(await policy.filter_definitions(ctx, [selected, denied]), [selected])
            self.assertEqual(batch.await_count, 2)
        self.assertEqual(database._authorize_scope.await_count, 2)
        database._authorize_scope.side_effect = PermissionError("revoked")
        with self.assertRaises(PermissionError):
            await policy.filter_definitions(ctx, [])

    async def test_explicit_piping_reference_exposes_only_its_selected_connection(self):
        from app.capabilities import descriptor_for
        from app.piping_mcp import MCP_OPERATION

        chosen = Grant(id="piping-one", kind="piping", revision=1, credential="", read_only=False,
                       policy={"product": {"provider": "piping"}})
        sibling = Grant(id="piping-two", kind="piping", revision=1, credential="", read_only=False,
                        policy={"product": {"provider": "piping"}})
        node = AgentNode(
            id="worker", label="Worker", outcomes=("done",),
            tools=(ConnectorToolRef(operation=MCP_OPERATION, grant_id=chosen.id),),
            selection=ModelSelection(model="test"), connector_tools_default=False,
        )
        descriptor = descriptor_for(MCP_OPERATION)
        assert descriptor is not None
        policy = self.policy.model_copy(update={
            "tools": (MCP_OPERATION,), "grants": (chosen.id, sibling.id),
            "capability_pins": (GraphCapabilityPin(operation=MCP_OPERATION, digest=descriptor.authority_digest()),),
        })
        database = _Database(node, policy)
        selected = _connector_definition(chosen, MCP_OPERATION)
        others = [_connector_definition(sibling, MCP_OPERATION), _connector_definition(chosen, "piping_get_device")]
        admitted = await NodePolicy(database).filter_definitions(self.ctx(self.scope(grants=[chosen, sibling])),
                                                           [selected, *others])
        self.assertEqual(admitted, [selected])
        self.assertEqual(database.graphs.calls, [(MCP_OPERATION, chosen.id)])

        node = AgentNode.model_validate({**node.model_dump(), "tools": (
            ConnectorToolRef(operation=MCP_OPERATION, grant_id=chosen.id),
            ConnectorToolRef(operation=MCP_OPERATION, grant_id=sibling.id),
        )})
        database = _Database(node, policy)
        admitted = await NodePolicy(database).filter_definitions(
            self.ctx(self.scope(grants=[chosen, sibling])), [selected, *others],
        )
        self.assertEqual(admitted, [selected, others[0]])
        self.assertEqual(database.graphs.calls, [(MCP_OPERATION, chosen.id), (MCP_OPERATION, sibling.id)])

    async def test_default_all_and_unbound_piping_do_not_expose_a_connection(self):
        from app.piping_mcp import MCP_OPERATION

        from taskonaut.agent_graph_runtime import permits_wire_tool

        piping = Grant(id="piping-one", kind="piping", revision=1, credential="", read_only=False,
                       policy={"product": {"provider": "piping"}})
        scope = self.scope(grants=[piping])
        definition = _connector_definition(piping, MCP_OPERATION)
        unbound = default_graph(tools=(ConnectorToolRef(operation=MCP_OPERATION),), connector_tools_default=False)
        for node in (self.node, unbound.nodes[0]):
            database = _Database(node, self.policy)
            self.assertEqual(await NodePolicy(database).filter_definitions(self.ctx(scope), [definition]), [])
            self.assertFalse(permits_wire_tool(node, scope, self.policy, definition.name))
            self.assertEqual(database.graphs.calls, [])
        self.assertEqual(AgentGraphs(SimpleNamespace())._default_connector_states(
            default_graph(), None, self.node, [piping],
        ), [])
        with self.assertRaises(HTTPException):
            AgentGraphs._validate_connector_bindings([unbound])

    def test_piping_bindings_can_differ_across_subflows(self):
        from app.piping_mcp import MCP_OPERATION

        def flow(grant_id, **kwargs):
            return default_graph(
                tools=(ConnectorToolRef(operation=MCP_OPERATION, grant_id=grant_id, **kwargs),),
                connector_tools_default=False,
            )

        main = flow("piping-one")
        AgentGraphs._validate_connector_bindings([main, flow("piping-one")])
        AgentGraphs._validate_connector_bindings([main, flow("piping-two")])
        with self.assertRaisesRegex(HTTPException, "Choose the MCP tools"):
            AgentGraphs._validate_connector_bindings([main], authoring=True)
        AgentGraphs._validate_connector_bindings([flow("piping-one", mcp_tools=("one",))], authoring=True)

    def test_metered_library_tools_must_pin_the_grant_even_with_one_account(self):
        grant = Grant(id="library", kind="ironrag", revision=1, credential="", read_only=False,
                      policy={"product": {"provider": "ironrag", "library_ref": "team/docs"}})
        for operation in ("ironrag_search_documents", "ironrag_read_document"):
            ref = ConnectorToolRef(operation=operation)
            graph = default_graph(tools=(ref,), connector_tools_default=False)
            with self.assertRaisesRegex(HTTPException, "Choose a connection"):
                AgentGraphs._validate_connector_bindings([graph])
            state, _ = AgentGraphs(SimpleNamespace())._tool_capability(graph, 1, graph.nodes[0], ref, [grant])
            self.assertEqual(state.reason, "missing_grant")
            self.assertFalse(permits(graph.nodes[0], self.scope(grants=[grant]), _connector_definition(grant, operation)))

    async def test_default_all_denies_an_unselected_provider(self):
        database = _Database(self.node, self.policy)
        other = Grant(
            id="other", kind="github", revision=1, credential="sealed",
            policy={"product": {"provider": "github"}},
        )
        definition = _connector_definition(other, "github_repositories")
        tools = await NodePolicy(database).filter_definitions(self.ctx(self.scope()), [definition])
        self.assertEqual(tools, [])

    async def test_default_all_denies_a_fabricated_operation(self):
        database = _Database(self.node, self.policy)
        definition = _connector_definition(self.grant, "gitlab_create_commit")
        tools = await NodePolicy(database).filter_definitions(self.ctx(self.scope()), [definition])
        self.assertEqual(tools, [])

    async def test_default_all_denies_without_retained_authority(self):
        database = _Database(self.node, self.policy)
        definition = _connector_definition(self.grant, "gitlab_projects")
        tools = await NodePolicy(database).filter_definitions(
            self.ctx(self.scope(authority_id=None)), [definition],
        )
        self.assertEqual(tools, [])

    async def test_default_all_denies_a_read_only_write(self):
        read_only = Grant(
            id="grant", kind="gitlab", revision=1, credential="sealed", read_only=True,
            policy={"product": {"provider": "gitlab"}},
        )
        database = _Database(self.node, self.policy)
        definition = _connector_definition(read_only, "gitlab_create_commit")
        tools = await NodePolicy(database).filter_definitions(
            self.ctx(self.scope(grants=[read_only])), [definition],
        )
        self.assertEqual(tools, [])

    async def test_explicit_subset_is_unchanged(self):
        node = AgentNode(
            id="worker", label="Worker", outcomes=("done",),
            tools=(ConnectorToolRef(operation="gitlab_projects"),),
            connector_tools_default=False, selection=ModelSelection(model="test"),
        )
        database = _Database(node, self.policy)
        selected = _connector_definition(self.grant, "gitlab_projects")
        other = _connector_definition(self.grant, "gitlab_merge_requests")
        policy = NodePolicy(database)
        self.assertEqual(await policy.filter_definitions(self.ctx(self.scope()), [selected]), [selected])
        self.assertEqual(await policy.filter_definitions(self.ctx(self.scope()), [other]), [])

    async def test_before_tool_execute_denies_before_io(self):
        from pydantic_ai.exceptions import ToolFailed

        database = _Database(self.node, self.policy)
        definition = _connector_definition(self.grant, "gitlab_create_commit")
        with self.assertRaises(ToolFailed):
            await NodePolicy(database).before_tool_execute(
                self.ctx(self.scope()), call=ToolCallPart(definition.name, {}),
                tool_def=definition, args={},
            )


class NodePolicyReadOnlyCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.grant = Grant(
            id="grant", kind="gitlab", revision=1, credential="sealed", read_only=False,
            policy={"product": {"provider": "gitlab"}},
        )
        self.node = AgentNode(
            id="answer", label="Answer", outcomes=("done",), tools=(),
            connector_tools_default=True, connector_reads_only=True,
            selection=ModelSelection(model="test"),
        )
        self.policy = GraphAuthorityPolicy(
            models=("test",), tools=("gitlab_projects",),
            capability_pins=(GraphCapabilityPin(operation="gitlab_projects", digest="a" * 64),),
            grants=("grant",), deadline=datetime.now(UTC) + timedelta(hours=1),
            visits=1, transitions=1, model_steps=1, inference_requests=1, tool_calls=1,
            output_bytes=1,
        )

    def policy_for(self, *operations):
        return self.policy.model_copy(update={
            "tools": tuple(operations),
            "capability_pins": tuple(
                GraphCapabilityPin(operation=name, digest="a" * 64) for name in operations
            ),
        })

    def scope(self, *, grants=None, authority_id="authority"):
        return RunScope(
            "session", "turn", "actor", "test", grants if grants is not None else [self.grant],
            "private", "web",
            graph=GraphBinding(
                run_id="turn", graph=GraphReference(id="graph", revision=1),
                revision_digest="a" * 64, manifest_digest="b" * 64, node_id="answer",
                selection=ModelSelection(model="test"), visit=1, policy_digest="c" * 64,
            ),
            authority_id=authority_id,
        )

    def ctx(self, scope):
        return RunContext(deps=scope, model=FunctionModel(lambda *_: None), usage=RunUsage())

    async def test_read_operation_survives_the_read_only_catalog(self):
        database = _Database(self.node, self.policy)
        definition = _connector_definition(self.grant, "gitlab_projects")
        self.assertEqual(
            await NodePolicy(database).filter_definitions(self.ctx(self.scope()), [definition]), [definition],
        )

    async def test_mutation_is_denied_even_when_the_authority_lists_it(self):
        policy = self.policy_for("gitlab_projects", "gitlab_create_commit")
        database = _Database(self.node, policy)
        definition = _connector_definition(self.grant, "gitlab_create_commit")
        node_policy = NodePolicy(database)
        self.assertEqual(await node_policy.filter_definitions(self.ctx(self.scope()), [definition]), [])
        from pydantic_ai.exceptions import ToolFailed
        with self.assertRaises(ToolFailed):
            await node_policy.before_tool_execute(
                self.ctx(self.scope()), call=ToolCallPart(definition.name, {}),
                tool_def=definition, args={},
            )

    async def test_writable_catalog_control_keeps_the_mutation(self):
        node = AgentNode(
            id="source", label="Source", outcomes=("done",), tools=(),
            connector_tools_default=True, connector_reads_only=False,
            selection=ModelSelection(model="test"),
        )
        policy = self.policy_for("gitlab_create_commit")
        definition = _connector_definition(self.grant, "gitlab_create_commit")
        self.assertEqual(
            await NodePolicy(_Database(node, policy)).filter_definitions(self.ctx(self.scope()), [definition]),
            [definition],
        )

    async def test_unknown_descriptor_is_refused(self):
        database = _Database(self.node, self.policy)
        definition = _connector_definition(self.grant, "gitlab_not_a_capability")
        self.assertEqual(await NodePolicy(database).filter_definitions(self.ctx(self.scope()), [definition]), [])
