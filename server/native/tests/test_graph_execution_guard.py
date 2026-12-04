"""Unsupported graph execution is rejected before publication and dispatch."""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_graph_historical_integrity import OLD_GRAPH

from taskonaut.agent_graph_contracts import AgentGraphDefinition
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphDraft
from taskonaut.agent_graph_service import AgentGraphs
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
        actor = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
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
        actor = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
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
        self.assertIn("read-only", error.exception.detail)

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
