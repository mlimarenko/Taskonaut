"""Portable authored graphs retain identity and require current admission policy."""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_graph_historical_integrity import OLD_GRAPH, ROUTES, historical_digest

from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import AgentGraphDefinition, GraphReference, persisted_content_digest
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDefault,
    AgentGraphDraft,
    AgentGraphRevision,
    AgentGraphRun,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Turn, User
from taskonaut.product_automation_models import ProductAutomationOccurrence


def document(graph):
    return {"definition": graph, "digest": persisted_content_digest(json.dumps(graph))}


def branch_graph(bypass=False, cycle=False):
    graph = copy.deepcopy(OLD_GRAPH)
    graph["nodes"] = [
        {**graph["nodes"][0], "id": "start", "outcomes": ["left", "right"]},
        {**graph["nodes"][0], "id": "provider", "outcomes": ["done"], "outputs": ["value"]},
        {**graph["nodes"][0], "id": "consumer", "outcomes": ["done"], "inputs": {
            "input": {"kind": "reference", "node_id": "provider", "field": "value"}}},
    ]
    graph["entry_node_id"] = "start"
    graph["edges"] = [
        {"id": "left", "source_node_id": "start", "on_outcome": "left", "target_node_id": "provider"},
        {"id": "right", "source_node_id": "start", "on_outcome": "right", "target_node_id": "consumer" if bypass else "provider"},
        {"id": "next", "source_node_id": "provider", "on_outcome": "done", "target_node_id": "consumer"},
        {"id": "end", "source_node_id": "consumer", "on_outcome": "done", "target_node_id": "start" if cycle else None},
    ]
    if cycle:
        graph["nodes"][2]["outcomes"].append("finish")
        graph["edges"].append({"id": "finish", "source_node_id": "consumer", "on_outcome": "finish", "target_node_id": None})
    return graph


def dominated_branch_graph():
    graph = branch_graph()
    start, provider = graph["nodes"][:2]
    start["outcomes"] = ["done"]
    provider["outcomes"] = ["left", "right"]
    graph["nodes"].append({**start, "id": "side"})
    graph["edges"] = [
        {"id": "start", "source_node_id": "start", "on_outcome": "done", "target_node_id": "provider"},
        {"id": "left", "source_node_id": "provider", "on_outcome": "left", "target_node_id": "side"},
        {"id": "right", "source_node_id": "provider", "on_outcome": "right", "target_node_id": "consumer"},
        {"id": "side", "source_node_id": "side", "on_outcome": "done", "target_node_id": "consumer"},
        {"id": "end", "source_node_id": "consumer", "on_outcome": "done", "target_node_id": None},
    ]
    return graph


class PortablePublicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert ProductAutomationOccurrence.__table__ is not None
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.actor = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin", enabled=True)
        route = InferenceRoute(alias="test", model="test", transport="litellm")
        settings = SimpleNamespace(model_request_limit=100, route_for=lambda alias: route)
        database = SimpleNamespace(sessions=self.sessions, settings=settings)
        database.graphs = AgentGraphs(database)
        self.graphs = database.graphs
        async with self.sessions.begin() as db:
            db.add(self.actor)
            db.add(AgentGraphDraft(id="example", version=1, definition=json.dumps(OLD_GRAPH), published_revision=1))
            db.add(AgentGraphRevision(graph_id="example", revision=1, definition=json.dumps(OLD_GRAPH),
                                      digest=historical_digest(OLD_GRAPH), author_id="original"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn", request_fingerprint="f",
                        prompt="fixture", model="test", status="running", workflow_id="workflow"))
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id="example", revision=1,
                                       revision_digest=historical_digest(OLD_GRAPH), manifest=json.dumps(OLD_GRAPH),
                                       routes=ROUTES, manifest_digest=historical_digest([OLD_GRAPH, json.loads(ROUTES)]),
                                       deadline="2099-01-01T00:00:00+00:00"))
            db.add(AgentGraphRun(turn_id="turn", node_id="worker", visit=1, transitions=0, state="active"))
        async def actor():
            return self.actor
        app = FastAPI()
        app.include_router(routes(SimpleNamespace(database=database, settings=settings), actor))
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def test_creation_acquires_selection_fence(self):
        graph = copy.deepcopy(OLD_GRAPH)
        graph["id"] = "another"
        with patch.object(self.graphs, "lock_selection", wraps=self.graphs.lock_selection) as lock:
            response = await self.client.post(
                "/api/settings/agent-graphs", json={"expected_version": 0, "definition": graph},
            )
        self.assertEqual(response.status_code, 200, response.text)
        lock.assert_awaited_once()

    async def test_raw_import_rejects_duplicate_members_without_mutation(self):
        payload = json.dumps({"expected_version": 1, "document": document(OLD_GRAPH)})
        duplicate_envelope = payload.replace('"expected_version": 1', '"expected_version": 99, "expected_version": 1')
        duplicate_document = payload.replace('"digest":', '"digest": "' + "0" * 64 + '", "digest":')
        duplicate_definition = payload.replace('"name": "Example"', '"name": "discarded", "name": "Example"')
        duplicate_nested = payload.replace('"model": "test"', '"model": "discarded", "model": "test"')
        headers = {"Content-Type": "application/json"}
        for raw in (duplicate_envelope, duplicate_document, duplicate_definition, duplicate_nested):
            self.assertNotEqual(raw, payload)
            response = await self.client.post("/api/settings/agent-graphs/import", content=raw, headers=headers)
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("unambiguous", response.text)
        oversized = await self.client.post(
            "/api/settings/agent-graphs/import", content=b" " * 4_100_001, headers=headers,
        )
        self.assertEqual(oversized.status_code, 413)
        deep = '{"x":' * 40 + 'null' + '}' * 40
        response = await self.client.post("/api/settings/agent-graphs/import", content=deep, headers=headers)
        self.assertEqual(response.status_code, 422)
        async with self.sessions() as db:
            draft = await db.get(AgentGraphDraft, "example")
            self.assertEqual((draft.version, json.loads(draft.definition)), (1, OLD_GRAPH))
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphDefault)), 0)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphAdmission)), 1)
        valid = await self.client.post("/api/settings/agent-graphs/import", content=payload, headers=headers)
        self.assertEqual(valid.status_code, 200, valid.text)
        async with self.sessions() as db:
            draft = await db.get(AgentGraphDraft, "example")
            self.assertEqual((draft.version, json.loads(draft.definition)), (2, OLD_GRAPH))

    async def test_roundtrip_cas_and_pinned_run(self):
        exported = await self.client.get("/api/settings/agent-graphs/example/revisions/1/export")
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.json(), document(OLD_GRAPH))
        self.assertNotIn("kind", exported.json()["definition"]["nodes"][0])
        async with self.sessions() as db:
            before, _ = await self.graphs.binding(db, "turn")
        response = await self.client.post("/api/settings/agent-graphs/import", json={"expected_version": 1, "document": exported.json()})
        self.assertEqual(response.status_code, 200, response.text)
        stale = await self.client.post("/api/settings/agent-graphs/import", json={"expected_version": 1, "document": exported.json()})
        self.assertEqual(stale.status_code, 409)
        async with self.sessions() as db:
            draft = await db.get(AgentGraphDraft, "example")
            self.assertEqual((draft.version, json.loads(draft.definition)), (2, OLD_GRAPH))
            self.assertIsNone(await db.get(AgentGraphDefault, "workspace"))
            original = await db.get(AgentGraphRevision, ("example", 1))
            self.assertEqual(original.author_id, "original")
        publication = await self.graphs.publish("example", 2, self.actor)
        self.assertEqual(publication.digest, historical_digest(OLD_GRAPH))
        async with self.sessions.begin() as db:
            await self.graphs.select(db, GraphReference(id="example", revision=2))
        async with self.sessions() as db:
            original = await self.graphs.published(db, GraphReference(id="example", revision=1))
            latest = await self.graphs.published(db, GraphReference(id="example", revision=2))
            after, _ = await self.graphs.binding(db, "turn")
            self.assertEqual((json.loads(latest.definition), latest.author_id), (OLD_GRAPH, "actor"))
            self.assertEqual((original.digest, before, after), (historical_digest(OLD_GRAPH), before, before))
            self.assertEqual((await self.graphs.selected(db)).revision, 2)
            admitted, _, _entry = await self.graphs.resolve(db, self.actor, "other-session", None, None)
            self.assertEqual(admitted.revision, 2)
        async with self.sessions.begin() as db:
            await self.graphs.select(db, GraphReference(id="example", revision=1))
        async with self.sessions() as db:
            after_rollback, _ = await self.graphs.binding(db, "turn")
            self.assertEqual(after_rollback, before)
            self.assertEqual((await self.graphs.selected(db)).revision, 1)
            admitted, _, _entry = await self.graphs.resolve(db, self.actor, "other-session", None, None)
            self.assertEqual(admitted.revision, 1)

    async def test_unpublish_preserves_history_and_blocks_new_selection(self):
        url = "/api/settings/agent-graphs/example/unpublish"
        ref = GraphReference(id="example", revision=1)
        async with self.sessions.begin() as db:
            await self.graphs.select(db, ref)
        self.assertEqual((await self.client.post(url, json={"expected_version": 1})).status_code, 409)
        async with self.sessions.begin() as db:
            await db.delete(await db.get(AgentGraphDefault, "workspace"))
        self.actor.role = "user"
        self.assertEqual((await self.client.post(url, json={"expected_version": 1})).status_code, 403)
        self.actor.role = "admin"
        self.assertEqual((await self.client.post(url, json={"expected_version": 2})).status_code, 409)
        self.assertEqual((await self.client.post(url, json={"expected_version": 1})).status_code, 200)
        self.assertEqual((await self.client.get("/api/agent-graphs")).json(), [])
        self.assertEqual((await self.client.get("/api/settings/agent-graphs/example/revisions/1/export")).json(), document(OLD_GRAPH))
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException):
                await self.graphs.select(db, ref)
            with self.assertRaises(HTTPException):
                await self.graphs.resolve(db, self.actor, "session", ref, None)
            binding, _ = await self.graphs.binding(db, "turn")
            self.assertEqual(binding.graph.revision, 1)
        response = await self.client.post("/api/settings/agent-graphs/example/publish", json={"expected_version": 2})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["graph"]["revision"], 2)

    async def test_rejections_and_dominance(self):
        url = "/api/settings/agent-graphs/import"
        async def attempt(doc):
            return await self.client.post(url, json={"expected_version": 1, "document": doc})
        bad = document(OLD_GRAPH)
        bad["digest"] = "0" * 64
        self.assertEqual((await attempt(bad)).status_code, 422)
        malformed = copy.deepcopy(OLD_GRAPH)
        malformed["nodes"][0]["kind"] = "unknown"
        self.assertEqual((await attempt(document(malformed))).status_code, 422)
        oversized = copy.deepcopy(OLD_GRAPH)
        oversized["name"] = "x" * 65537
        self.assertEqual((await attempt(document(oversized))).status_code, 422)
        missing_output = branch_graph()
        missing_output["nodes"][2]["inputs"]["input"]["field"] = "absent"
        self.assertEqual((await attempt(document(missing_output))).status_code, 422)
        unknown_tool = copy.deepcopy(OLD_GRAPH)
        unknown_tool["nodes"][0]["tools"] = [{"kind": "connector", "operation": "missing_tool"}]
        self.assertEqual((await attempt(document(unknown_tool))).status_code, 422)
        unknown_capability = copy.deepcopy(OLD_GRAPH)
        unknown_capability["nodes"][0] = {
            "id": "worker", "label": "Worker", "kind": "deterministic", "operation": "missing_operation",
            "grant_id": "grant", "outcomes": ["success"],
        }
        unknown_capability["edges"][0]["on_outcome"] = "success"
        self.assertEqual((await attempt(document(unknown_capability))).status_code, 422)
        for cycle in (False, True):
            denied = await attempt(document(branch_graph(bypass=True, cycle=cycle)))
            self.assertEqual(denied.status_code, 422)
            self.assertIn("must precede", denied.text)
        # An existing pin may still recheck authority without applying new topology policy.
        self.graphs.validate_pinned(AgentGraphDefinition.model_validate(branch_graph(bypass=True)), self.actor)
        valid = await attempt(document(branch_graph(cycle=True)))
        self.assertEqual(valid.status_code, 200, valid.text)
        serial = await self.client.post(url, json={"expected_version": 2, "document": document(branch_graph())})
        self.assertEqual(serial.status_code, 200, serial.text)
        branch = await self.client.post(url, json={"expected_version": 3, "document": document(dominated_branch_graph())})
        self.assertEqual(branch.status_code, 200, branch.text)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(AgentGraphDefault, "workspace"))
            self.assertEqual((await db.get(AgentGraphDraft, "example")).version, 4)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphAdmission)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 1)

    async def test_export_requires_admin_and_verifies_immutable_digest(self):
        self.actor.role = "user"
        denied = await self.client.get("/api/settings/agent-graphs/example/revisions/1/export")
        self.assertEqual(denied.status_code, 403)
        denied_import = await self.client.post("/api/settings/agent-graphs/import", json={
            "expected_version": 1, "document": document(OLD_GRAPH),
        })
        self.assertEqual(denied_import.status_code, 403)
        self.actor.role = "admin"
        async with self.sessions.begin() as db:
            db.add(AgentGraphRevision(graph_id="example", revision=2, definition=json.dumps(OLD_GRAPH),
                                      digest="0" * 64, author_id="original"))
        async with self.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.export_document(db, GraphReference(id="example", revision=2))
