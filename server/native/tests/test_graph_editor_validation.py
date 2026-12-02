"""The editor's preflight uses publication validation without writing or dispatching."""

import copy
import unittest
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from test_graph_historical_integrity import BASE_GRAPH

from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.models import User


class EditorValidationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        def no_database_access(*args, **kwargs):
            raise AssertionError("Validation must not open a database transaction")

        route = SimpleNamespace(alias="test", authority_identity="route", authorize=lambda role: None)
        settings = SimpleNamespace(model_request_limit=100, route_for=lambda alias: route)
        database = SimpleNamespace(settings=settings, sessions=no_database_access)
        database.graphs = AgentGraphs(database)
        self.actor = User(id="editor", username="editor", display_name="Editor", password="unused", role="admin", enabled=True)

        async def actor():
            return self.actor

        app = FastAPI()
        app.include_router(routes(SimpleNamespace(database=database, settings=settings), actor))
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_preflight_is_non_mutating_and_reports_installation_bound(self):
        response = await self.client.post("/api/settings/agent-graphs/validate", json=BASE_GRAPH)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"valid": True, "installation_model_steps": 100})

    async def test_preflight_preserves_field_location_and_refuses_unknown_fields(self):
        definition = copy.deepcopy(BASE_GRAPH)
        definition["nodes"][0]["limits"]["inference_requests"] = -1
        response = await self.client.post("/api/settings/agent-graphs/validate", json=definition)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"][0]["loc"], ["body", "nodes", 0, "agent", "limits", "inference_requests"])
        definition = {**BASE_GRAPH, "unknown_policy": {"retain": True}}
        response = await self.client.post("/api/settings/agent-graphs/validate", json=definition)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"][0]["loc"], ["body", "unknown_policy"])

    async def test_preflight_bounds_subworkflow_contracts(self):
        definition = copy.deepcopy(BASE_GRAPH)
        node = {key: value for key, value in definition["nodes"][0].items() if key not in {"selection", "instructions", "tools"}}
        node.update(kind="subworkflow", graph_id="child", revision=1, outputs=["results"],
                    outcomes=["done", "failed"], success_outcome="done", failure_outcome="failed",
                    terminal_maps={"finish": {"outcome": "success", "outputs": []}})
        definition["nodes"][0] = node
        definition["edges"] = [
            {"id": "done", "source_node_id": "worker", "on_outcome": "done", "target_node_id": None},
            {"id": "failed", "source_node_id": "worker", "on_outcome": "failed", "target_node_id": None},
        ]
        response = await self.client.post("/api/settings/agent-graphs/validate", json=definition)
        self.assertEqual(response.status_code, 200, response.text)

        implicit = copy.deepcopy(definition)
        implicit["nodes"][0]["inputs"] = {"context": {"kind": "input", "key": "instruction"}}
        response = await self.client.post("/api/settings/agent-graphs/validate", json=implicit)
        self.assertEqual(response.status_code, 422)
        self.assertIn("implicit root inputs", str(response.json()["detail"]))

        colliding = copy.deepcopy(definition)
        colliding["nodes"][0]["fan_out"] = {
            "items": {"kind": "literal", "value": ["a"]}, "item_key": "context",
        }
        colliding["nodes"][0]["inputs"] = {"context": {"kind": "literal", "value": "fixed"}}
        response = await self.client.post("/api/settings/agent-graphs/validate", json=colliding)
        self.assertEqual(response.status_code, 422)
        self.assertIn("cannot collide", str(response.json()["detail"]))

        definition = copy.deepcopy(BASE_GRAPH)
        definition["limits"]["model_steps"] = 101
        response = await self.client.post("/api/settings/agent-graphs/validate", json=definition)
        self.assertEqual(response.status_code, 422)

    async def test_preflight_is_admin_only(self):
        self.actor.role = "member"
        response = await self.client.post("/api/settings/agent-graphs/validate", json=BASE_GRAPH)
        self.assertEqual(response.status_code, 403)
