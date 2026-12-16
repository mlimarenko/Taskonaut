"""Unsupported graph execution is rejected before publication and dispatch."""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.capabilities import descriptor_for
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic_ai.tools import ToolDefinition
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_graph_historical_integrity import OLD_GRAPH

from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import AgentGraphDefinition, GraphAuthorityPolicy
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphDraft
from taskonaut.agent_graph_plan import build_plan
from taskonaut.agent_graph_runtime import permits, permits_wire_tool
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.connections import scoped_operation_name
from taskonaut.contracts import Grant, RunScope
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, User
from taskonaut.product_automation_models import ProductAutomationOccurrence


def branching():
    graph = copy.deepcopy(OLD_GRAPH)
    graph["nodes"] = [
        {**graph["nodes"][0], "id": name} for name in ("start", "left", "right")
    ]
    graph["entry_node_id"] = "start"
    graph["edges"] = [
        {"id": "left", "source_node_id": "start", "on_outcome": "done", "target_node_id": "left"},
        {"id": "right", "source_node_id": "start", "on_outcome": "done", "target_node_id": "right"},
        {"id": "end-left", "source_node_id": "left", "on_outcome": "done", "target_node_id": None},
        {"id": "end-right", "source_node_id": "right", "on_outcome": "done", "target_node_id": None},
    ]
    return AgentGraphDefinition.model_validate(graph)


class GraphExecutionGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_authoring_check_reports_rule_errors_and_rejects_unsupported_execution(self):
        route = InferenceRoute(alias="test", model="test", transport="litellm")
        settings = SimpleNamespace(model_request_limit=100, route_for=lambda alias: route)
        database = SimpleNamespace(settings=settings)
        database.graphs = AgentGraphs(database)
        app = FastAPI()

        async def actor():
            return User(id="actor", username="actor", display_name="Actor", password="unused", role="admin", enabled=True)

        app.include_router(routes(SimpleNamespace(database=database, settings=settings), actor))
        endpoint = "/api/settings/agent-graphs/validate"
        graph = branching().model_dump(mode="json")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(endpoint, json=graph)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"valid": True, "installation_model_steps": 100})

            for broken, reason in (
                ({**graph, "limits": {**graph["limits"], "model_steps": 101}},
                 "Graph model steps may only narrow the installation's model call ceiling."),
                ({**graph, "result_contract": {
                    "version": 1, "terminal_edges": ["end-left"], "inputs": [{"name": "prompt", "type": "string"}],
                 }}, "DAG result contracts are not supported."),
            ):
                with self.subTest(reason=reason):
                    response = await client.post(endpoint, json=broken)
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(response.json()["detail"], [
                        {"loc": ["body"], "msg": reason, "type": "graph_authoring_rule"},
                    ])

    async def test_publish_accepts_supported_branch_with_cas(self):
        assert ProductAutomationOccurrence.__table__ is not None
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        definition = branching()
        async with sessions.begin() as db:
            db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json()))
        route = InferenceRoute(alias="test", model="test", transport="litellm")
        settings = SimpleNamespace(model_request_limit=100, route_for=lambda alias: route)
        graphs = AgentGraphs(SimpleNamespace(sessions=sessions, settings=settings))
        actor = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin", enabled=True)
        published = await graphs.publish(definition.id, 1, actor)
        self.assertEqual(published.graph.revision, 1)
        with self.assertRaises(HTTPException) as error:
            await graphs.publish(definition.id, 1, actor)
        self.assertEqual(error.exception.status_code, 409)
        async with sessions() as db:
            draft = await db.get(AgentGraphDraft, definition.id)
            self.assertEqual(draft.version, 2)
            self.assertEqual(draft.published_revision, 1)

    async def test_publish_refuses_unimplemented_dag_result_contract(self):
        assert ProductAutomationOccurrence.__table__ is not None
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        graph = branching().model_dump(mode="json")
        graph["result_contract"] = {
            "version": 1, "terminal_edges": ["end-left"],
            "inputs": [{"name": "prompt", "type": "string"}],
        }
        definition = AgentGraphDefinition.model_validate(graph)
        async with sessions.begin() as db:
            db.add(AgentGraphDraft(id=definition.id, version=1, definition=definition.model_dump_json()))
        graphs = AgentGraphs(SimpleNamespace(sessions=sessions))
        actor = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin", enabled=True)
        with self.assertRaises(HTTPException) as error:
            await graphs.publish(definition.id, 1, actor)
        self.assertIn("result contracts", error.exception.detail)
        async with sessions() as db:
            self.assertEqual((await db.get(AgentGraphDraft, definition.id)).version, 1)

    async def test_dispatch_resolves_admitted_supported_branch(self):
        definition = branching()
        serialized = definition.model_dump_json()
        routes = "{}"
        admission = AgentGraphAdmission(
            turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
            revision_digest="x", manifest=serialized, routes=routes,
            manifest_digest=AgentGraphs.manifest_digest(definition, routes, serialized=serialized),
            deadline="2099-01-01T00:00:00+00:00",
        )
        graphs = AgentGraphs(SimpleNamespace())
        db = SimpleNamespace(get=AsyncMock(return_value=admission))
        _, retained, _ = await graphs.definition_for(db, "turn")
        self.assertEqual(retained, definition)

    async def test_admission_refuses_unsupported_before_database_access(self):
        graphs = AgentGraphs(SimpleNamespace())
        db = SimpleNamespace()
        graph = branching().model_dump(mode="json")
        graph["nodes"][0]["tools"] = [{"kind": "builtin", "name": "write_file"}]
        with self.assertRaises(HTTPException) as error:
            await graphs.admit(db, SimpleNamespace(), SimpleNamespace(), AgentGraphDefinition.model_validate(graph))
        self.assertEqual(error.exception.status_code, 422)

    async def test_explicit_needs_supported_without_fan_out(self):
        graph = copy.deepcopy(OLD_GRAPH)
        graph["nodes"] = [{**graph["nodes"][0], "id": name} for name in ("start", "end")]
        graph["entry_node_id"] = "start"
        graph["edges"] = [
            {"id": "next", "source_node_id": "start", "on_outcome": "done", "target_node_id": "end"},
            {"id": "end", "source_node_id": "end", "on_outcome": "done", "target_node_id": None},
        ]
        graph["needs"] = [{"node_id": "end", "source_node_id": "start", "artifact_ids": []}]
        AgentGraphs.validate_execution_support(AgentGraphDefinition.model_validate(graph))

    def test_dag_search_exposes_only_the_declared_read_on_the_pinned_account(self):
        graph = branching().model_dump(mode="json")
        searched = "gitlab_projects"
        graph["nodes"][0]["tools"] = [
            {"kind": "builtin", "name": "search_tools"},
            {"kind": "connector", "operation": searched, "grant_id": "gitlab-read"},
        ]
        definition = AgentGraphDefinition.model_validate(graph)
        AgentGraphs.validate_execution_support(definition)
        planned = next(step for step in build_plan(definition, "start").nodes if step.node_id == "start")
        self.assertEqual(planned.tool_gaps, ())
        scope = RunScope("session", "turn", "actor", "test", grants=[
            Grant(
                id=identity, kind="gitlab", revision=1, credential="", read_only=read_only,
                policy={"product": {"account_scope": "full", "access": "organization"}},
            )
            for identity, read_only in (("gitlab-read", True), ("gitlab-write", False))
        ])
        operations = (searched, "gitlab_repository_file", "gitlab_create_commit")
        policy = GraphAuthorityPolicy.model_validate({
            "models": ["test"], "tools": ["search_tools", *operations],
            "capability_pins": [
                {"operation": operation, "digest": descriptor_for(operation).authority_digest()}
                for operation in operations
            ],
            "grants": ["gitlab-read", "gitlab-write"], "deadline": "2099-01-01T00:00:00Z",
            "visits": 3, "transitions": 3, "model_steps": 8, "inference_requests": 8, "tool_calls": 8, "output_bytes": 2048,
        })
        node = definition.node("start")
        self.assertTrue(permits_wire_tool(node, scope, policy, "search_tools"))
        for grant, operation, allowed in (
            ("gitlab-read", searched, True), ("gitlab-write", searched, False),
            ("gitlab-read", "gitlab_repository_file", False), ("gitlab-read", "gitlab_create_commit", False),
        ):
            with self.subTest(grant=grant, operation=operation):
                tool = scoped_operation_name("gitlab", grant, operation)
                self.assertEqual(permits_wire_tool(node, scope, policy, tool), allowed)
        graph["nodes"][0]["tools"].append(
            {"kind": "connector", "operation": "gitlab_create_commit", "grant_id": "gitlab-write"},
        )
        definition = AgentGraphDefinition.model_validate(graph)
        AgentGraphs.validate_execution_support(definition)
        node = definition.node("start")
        for grant, allowed in (("gitlab-write", True), ("gitlab-read", False)):
            name = scoped_operation_name("gitlab", grant, "gitlab_create_commit")
            self.assertEqual(permits_wire_tool(node, scope, policy, name), allowed)
            tool = ToolDefinition(name=name, parameters_json_schema={"type": "object", "properties": {}},
                                  metadata={"taskonaut_connection": {
                                      "operation": "gitlab_create_commit", "grant_id": grant,
                                  }})
            self.assertEqual(permits(node, scope, tool), allowed)

        missing_pin = policy.model_copy(update={"capability_pins": ()})
        self.assertFalse(permits_wire_tool(node, scope, missing_pin,
                                           scoped_operation_name("gitlab", "gitlab-write", "gitlab_create_commit")))

    def test_dag_explicit_remote_operations_are_supported(self):
        from app.mcp_tools import MCP_NAMES, MCP_OPERATIONS

        graph = branching().model_dump(mode="json")
        for operation in ("ironrag_search_documents", "ironrag_read_document",
                          "ironrag_read_text_revision", *MCP_NAMES):
            with self.subTest(operation=operation):
                graph["nodes"][0]["tools"] = [
                    {"kind": "connector", "operation": operation, "grant_id": "selected"},
                ]
                explicit_mcp = (
                    operation in MCP_NAMES and operation != MCP_OPERATIONS["piping"]
                )
                if explicit_mcp:
                    with self.assertRaisesRegex(ValueError, "Choose the MCP tools"):
                        AgentGraphDefinition.model_validate(graph)
                    graph["nodes"][0]["tools"][0]["mcp_tools"] = ["server_tool"]
                definition = AgentGraphDefinition.model_validate(graph)
                AgentGraphs.validate_execution_support(definition)
                node = definition.node("start")
                descriptor = descriptor_for(operation)
                product = {"access": "organization"}
                if operation == "ironrag_mcp":
                    product["account_scope"] = "full"
                grant = Grant(id="selected", kind=descriptor.provider, revision=1, credential="",
                              read_only=operation == MCP_OPERATIONS["toolbox"], policy={"product": product})
                scope = RunScope("session", "turn", "actor", "test", grants=[grant])
                state, _ = AgentGraphs(SimpleNamespace())._tool_capability(
                    definition, 1, node, node.tools[0], [grant],
                )
                self.assertTrue(state.admissible)
                name = scoped_operation_name(descriptor.provider, grant.id, operation)
                policy = GraphAuthorityPolicy.model_validate({
                    "models": ["test"], "tools": [operation], "grants": [grant.id],
                    "capability_pins": [{"operation": operation, "digest": descriptor.authority_digest()}],
                    "deadline": "2099-01-01T00:00:00Z", "visits": 3, "transitions": 3,
                    "model_steps": 8, "inference_requests": 8, "tool_calls": 8, "output_bytes": 2048,
                })
                self.assertTrue(permits_wire_tool(node, scope, policy, name))
                tool = ToolDefinition(name=name, parameters_json_schema={"type": "object", "properties": {}},
                                      metadata={"taskonaut_connection": {
                                          "operation": operation, "grant_id": grant.id,
                                      }})
                self.assertTrue(permits(node, scope, tool))
                graph["nodes"][0]["tools"][0]["grant_id"] = None
                if explicit_mcp:
                    with self.assertRaisesRegex(ValueError, "MCP tools require an explicit connection"):
                        AgentGraphDefinition.model_validate(graph)
                    continue
                with self.assertRaisesRegex(HTTPException, "explicitly pinned"):
                    AgentGraphs.validate_execution_support(AgentGraphDefinition.model_validate(graph))

    async def test_specific_unsupported_dag_modes_are_rejected(self):
        graph = branching().model_dump(mode="json")
        graph["result_contract"] = {
            "version": 1, "terminal_edges": ["end-left"],
            "inputs": [{"name": "prompt", "type": "string"}],
        }
        with self.assertRaises(HTTPException) as error:
            AgentGraphs.validate_execution_support(AgentGraphDefinition.model_validate(graph))
        self.assertIn("result contracts", error.exception.detail)
        graph["result_contract"] = None
        graph["nodes"][0]["connector_tools_default"] = True
        with self.assertRaises(HTTPException) as error:
            AgentGraphs.validate_execution_support(AgentGraphDefinition.model_validate(graph))
        self.assertIn("explicitly named", error.exception.detail)
        graph["nodes"][0]["connector_tools_default"] = False
        graph["nodes"][0]["tools"] = [{"kind": "builtin", "name": "write_file"}]
        with self.assertRaises(HTTPException) as error:
            AgentGraphs.validate_execution_support(AgentGraphDefinition.model_validate(graph))
        self.assertIn("builtin", error.exception.detail)
        graph["nodes"][0]["tools"] = [{"kind": "connector", "operation": "unknown_operation", "grant_id": "g"}]
        with self.assertRaises(HTTPException) as error:
            AgentGraphs.validate_execution_support(AgentGraphDefinition.model_validate(graph))
        self.assertIn("explicitly pinned", error.exception.detail)

    async def test_supported_shape_and_nested_refusal(self):
        definition = branching()
        AgentGraphs.validate_execution_support(definition)
        with self.assertRaises(HTTPException) as error:
            AgentGraphs.validate_execution_support(definition, nested=True)
        self.assertIn("nested", error.exception.detail)

    async def test_legacy_reference_in_dag_refused(self):
        graph = branching().model_dump(mode="json")
        graph["nodes"][0]["outputs"] = ["value"]
        graph["nodes"][1]["inputs"] = {
            "value": {"kind": "reference", "node_id": "start", "field": "value"},
        }
        with self.assertRaises(HTTPException) as error:
            AgentGraphs.validate_execution_support(AgentGraphDefinition.model_validate(graph))
        self.assertIn("legacy", error.exception.detail)

    async def test_reuse_rejects_unsupported_admitted_definition(self):
        graph = branching().model_dump(mode="json")
        graph["nodes"][0]["tools"] = [{"kind": "builtin", "name": "write_file"}]
        definition = AgentGraphDefinition.model_validate(graph)
        serialized = definition.model_dump_json()
        admission = AgentGraphAdmission(
            turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
            revision_digest="x", manifest=serialized, routes="{}",
            manifest_digest=AgentGraphs.manifest_digest(definition, "{}", serialized=serialized),
            deadline="2099-01-01T00:00:00+00:00",
        )
        graphs = AgentGraphs(SimpleNamespace())
        with self.assertRaises(HTTPException):
            await graphs.definition_for(SimpleNamespace(get=AsyncMock(return_value=admission)), "turn")

    async def test_historical_serial_definition_still_resolves(self):
        definition = AgentGraphDefinition.model_validate(OLD_GRAPH)
        serialized = json.dumps(OLD_GRAPH)
        routes = "{}"
        admission = AgentGraphAdmission(
            turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
            revision_digest="x", manifest=serialized, routes=routes,
            manifest_digest=AgentGraphs.manifest_digest(definition, routes, serialized=serialized),
            deadline="2099-01-01T00:00:00+00:00",
        )
        graphs = AgentGraphs(SimpleNamespace())
        db = SimpleNamespace(get=AsyncMock(return_value=admission))
        _, retained, _ = await graphs.definition_for(db, "turn")
        self.assertEqual(retained, definition)
