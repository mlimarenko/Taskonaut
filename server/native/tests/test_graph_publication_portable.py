"""Portable authored graphs retain identity and require current admission policy."""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_graph_evidence_gate import terminal_delivery_graph
from test_graph_historical_integrity import OLD_GRAPH, ROUTES, historical_digest

from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import AgentGraphDefinition, GraphReference, persisted_content_digest
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDefault,
    AgentGraphDraft,
    AgentGraphInvocation,
    AgentGraphPublication,
    AgentGraphRevision,
    AgentGraphRun,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Session, Turn, User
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
        database = SimpleNamespace(
            sessions=self.sessions, settings=settings, allowed_session=AsyncMock(),
            swarms=SimpleNamespace(member=AsyncMock(return_value=None)),
        )
        database.graphs = AgentGraphs(database)
        self.database = database
        self.graphs = database.graphs
        async with self.sessions.begin() as db:
            db.add(self.actor)
            db.add(AgentGraphDraft(id="example", version=1, definition=json.dumps(OLD_GRAPH), published_revision=1))
            db.add(AgentGraphPublication(graph_id="example", revision=1, definition=json.dumps(OLD_GRAPH),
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

    async def test_process_access_transfer_and_revocation_on_retained_pin(self):
        admin = self.actor
        owner, editor, viewer = [
            User(id=name, username=name, display_name=name, password="unused", role="member", enabled=True)
            for name in ("owner", "editor", "viewer")
        ]
        async with self.sessions.begin() as db:
            db.add_all([owner, editor, viewer])
        self.actor = owner
        path = "/api/settings/agent-graphs"
        graph = {**OLD_GRAPH, "id": "mine"}
        created = await self.client.post(path, json={"definition": graph, "expected_version": 0})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["access"]["visibility"], "private")
        path += "/mine"
        published = await self.client.post(path + "/publish", json={"expected_version": 1})
        self.assertEqual(published.status_code, 200, published.text)
        self.assertNotIn("_access", published.text)
        ref = GraphReference(id="mine", revision=1)
        self.actor = viewer
        self.assertEqual((await self.client.get(path)).status_code, 404)
        self.assertNotIn("mine", [v["graph"]["id"] for v in (await self.client.get("/api/agent-graphs")).json()])
        self.actor = admin
        self.assertEqual((await self.client.put("/api/agent-graphs/default", json=ref.model_dump())).status_code, 409)
        self.actor = owner
        permissions = {"expected_version": 2, "owner_id": "owner", "visibility": "selected",
                           "viewer_ids": ["viewer"], "editor_ids": ["editor"]}
        shared = await self.client.patch(path + "/access", json=permissions)
        self.assertEqual(shared.status_code, 200, shared.text)
        self.assertEqual((await self.client.patch(path + "/access", json=permissions)).status_code, 409)
        self.actor = viewer
        self.assertIn("mine", [v["graph"]["id"] for v in (await self.client.get("/api/agent-graphs")).json()])
        self.assertEqual((await self.client.get(path + "/revisions/1")).status_code, 403)
        self.assertEqual((await self.client.put(path, json={"expected_version": 3, "definition": graph})).status_code, 403)
        self.actor = editor
        saved = await self.client.put(path, json={"expected_version": 3, "definition": graph})
        self.assertEqual(saved.json()["access"]["last_editor_id"], "editor")
        self.assertEqual((await self.client.post(path + "/publish", json={"expected_version": 4})).status_code, 403)
        transfer = {"expected_version": 4, "owner_id": "editor", "visibility": "private"}
        self.assertEqual((await self.client.patch(path + "/access", json=transfer)).status_code, 403)
        self.actor = owner
        self.assertEqual((await self.client.patch(path + "/access", json=transfer)).status_code, 200)
        self.assertEqual((await self.client.get(path)).status_code, 404)
        async with self.sessions() as db:
            with self.assertRaises(HTTPException) as denied:
                await self.graphs.effective_entry(db, viewer, None, ref, None, for_admission=True,
                                                  selection_source="retained")
            self.assertEqual(denied.exception.status_code, 404)

    async def test_creation_acquires_selection_fence(self):
        graph = copy.deepcopy(OLD_GRAPH)
        graph["id"] = "another"
        with patch.object(self.graphs, "lock_selection", wraps=self.graphs.lock_selection) as lock:
            response = await self.client.post(
                "/api/settings/agent-graphs", json={"expected_version": 0, "definition": graph},
            )
        self.assertEqual(response.status_code, 200, response.text)
        lock.assert_awaited_once()

    async def test_latest_default_and_current_publication_list(self):
        async with self.sessions.begin() as db:
            publication = await db.get(AgentGraphPublication, "example")
            publication.revision = 2
            (await db.get(AgentGraphDraft, "example")).published_revision = 2
        response = await self.client.get("/api/agent-graphs")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["graph"]["revision"] for item in response.json()], [2])
        response = await self.client.put(
            "/api/agent-graphs/default", json={"id": "example", "revision": 2, "latest": True},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["latest"])
        async with self.sessions.begin() as db:
            self.assertEqual((await db.get(AgentGraphDefault, "workspace")).revision, 0)
            publication = await db.get(AgentGraphPublication, "example")
            publication.revision = 3
            (await db.get(AgentGraphDraft, "example")).published_revision = 3
        with patch.object(self.graphs, "lock_selection", wraps=self.graphs.lock_selection) as lock:
            response = await self.client.get("/api/agent-graphs/default")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["latest"])
        self.assertEqual(response.json()["graph"]["revision"], 3)
        lock.assert_not_awaited()

    async def test_default_read_preserves_a_fixed_pin_after_publication_changes(self):
        response = await self.client.put(
            "/api/agent-graphs/default", json={"id": "example", "revision": 1, "latest": False},
        )
        self.assertEqual(response.status_code, 200, response.text)
        async with self.sessions.begin() as db:
            (await db.get(AgentGraphPublication, "example")).revision = 2
        response = await self.client.get("/api/agent-graphs/default")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["graph"], {"id": "example", "revision": 1})
        self.assertFalse(response.json()["latest"])

    async def test_publishing_twice_replaces_one_current_publication(self):
        first = await self.client.post("/api/settings/agent-graphs/example/publish", json={"expected_version": 1})
        second = await self.client.post("/api/settings/agent-graphs/example/publish", json={"expected_version": 2})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual((first.json()["graph"]["revision"], second.json()["graph"]["revision"]), (2, 3))
        response = await self.client.get("/api/agent-graphs")
        self.assertEqual([item["graph"]["revision"] for item in response.json()], [3])
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphPublication)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 2)
            self.assertEqual((await db.get(AgentGraphDraft, "example")).published_revision, 3)

    async def test_unlisting_hides_a_published_process_without_changing_a_live_pin(self):
        definition = {**copy.deepcopy(OLD_GRAPH), "id": "secondary", "name": "Secondary"}
        digest = historical_digest(definition)
        async with self.sessions.begin() as db:
            db.add(AgentGraphDraft(id="secondary", version=1, definition=json.dumps(definition), published_revision=1))
            db.add(AgentGraphPublication(graph_id="secondary", revision=1, definition=json.dumps(definition),
                                         digest=digest, author_id=self.actor.id))
            db.add(Session(id="saved", owner_id=self.actor.id, model="test", visibility="private"))
            await db.flush()
            await self.graphs.select(db, GraphReference(id="secondary", revision=1), session_id="saved")
        default = await self.client.put(
            "/api/agent-graphs/default", json={"id": "example", "revision": 1, "latest": True},
        )
        self.assertEqual(default.status_code, 200, default.text)
        catalog = "/api/settings/agent-graphs/secondary/catalog"
        self.assertEqual((await self.client.put(catalog, json={"revision": 2, "listed": False})).status_code, 409)
        self.actor.role = "member"
        self.assertEqual((await self.client.put(catalog, json={"revision": 1, "listed": False})).status_code, 403)
        self.actor.role = "admin"
        self.assertEqual((await self.client.put(catalog, json={"revision": 1, "listed": False})).status_code, 204)
        response = await self.client.get("/api/agent-graphs")
        self.assertEqual([row["graph"]["id"] for row in response.json()], ["example"])
        async with self.sessions() as db:
            row, visible, _ = await self.graphs.resolve(db, self.actor, "saved", None, None)
            self.assertEqual((row.graph_id, row.revision, row.digest, visible.name), ("secondary", 1, digest, "Secondary"))
            original = await db.get(AgentGraphDraft, "secondary")
            self.assertEqual((original.version, original.published_revision), (1, 1))
        refused = await self.client.put("/api/agent-graphs/default", json={"id": "secondary", "revision": 1})
        self.assertEqual(refused.status_code, 422)
        self.assertEqual(
            (await self.client.put("/api/settings/agent-graphs/example/catalog", json={
                "revision": 1, "listed": False,
            })).status_code, 409,
        )
        self.assertEqual((await self.client.post("/api/settings/agent-graphs/secondary/retire")).status_code, 409)
        self.assertEqual((await self.client.put(catalog, json={"revision": 1, "listed": True})).status_code, 204)
        self.assertEqual(
            [row["graph"]["id"] for row in (await self.client.get("/api/agent-graphs")).json()],
            ["example", "secondary"],
        )

    async def test_hidden_pin_projects_only_through_its_authorized_session_context(self):
        definition = {**copy.deepcopy(OLD_GRAPH), "id": "secondary", "name": "Secondary"}
        digest = historical_digest(definition)
        async with self.sessions.begin() as db:
            db.add(AgentGraphDraft(id="secondary", version=1, definition=json.dumps(definition), published_revision=1))
            db.add(AgentGraphPublication(graph_id="secondary", revision=1, definition=json.dumps(definition),
                                         digest=digest, author_id=self.actor.id))
            db.add(Session(id="saved", owner_id=self.actor.id, model="test", visibility="private"))
            await db.flush()
            await self.graphs.select(db, GraphReference(id="secondary", revision=1), session_id="saved")
        self.assertEqual((await self.client.put("/api/settings/agent-graphs/secondary/catalog", json={
            "revision": 1, "listed": False,
        })).status_code, 204)
        # The discovery catalog stays current-and-listed only.
        self.assertEqual([row["graph"]["id"] for row in (await self.client.get("/api/agent-graphs")).json()], ["example"])
        configuration = await self.client.get("/api/sessions/saved/agent-graph")
        self.assertEqual(configuration.status_code, 200, configuration.text)
        body = configuration.json()
        self.assertEqual(body["graph"], {"id": "secondary", "revision": 1})
        self.assertEqual(body["pinned_graph"]["graph"], {"id": "secondary", "revision": 1})
        self.assertEqual(body["pinned_graph"]["name"], "Secondary")
        self.assertEqual(body["pinned_graph"]["entry"]["id"], "worker")
        self.assertEqual(body["pinned_graph"]["entry"]["kind"], "agent")
        self.assertFalse(body["pinned_graph"]["allow_entry_override"])
        # The projection is not an arbitrary fetch: an unauthorized session read
        # fails before any graph metadata is returned.
        self.database.allowed_session.side_effect = HTTPException(404, "Session not found.")
        self.assertEqual((await self.client.get("/api/sessions/saved/agent-graph")).status_code, 404)
        self.database.allowed_session.side_effect = None
        # A member cannot open the admin revision read for the hidden ID either.
        self.actor.role = "member"
        self.assertEqual((await self.client.get("/api/settings/agent-graphs/secondary/revisions/1")).status_code, 403)
        self.actor.role = "admin"

    async def test_retire_ignores_archived_and_deleted_session_defaults(self):
        graph = copy.deepcopy(OLD_GRAPH)
        graph["id"] = "free"
        async with self.sessions.begin() as db:
            db.add(AgentGraphDraft(id="free", version=1, definition=json.dumps(graph), published_revision=1))
            db.add(AgentGraphPublication(graph_id="free", revision=1, definition=json.dumps(graph),
                                         digest=historical_digest(graph), author_id="actor"))
            db.add(AgentGraphRevision(graph_id="free", revision=1, definition=json.dumps(graph),
                                      digest=historical_digest(graph), author_id="actor"))
            db.add_all([
                Session(id="deleted", owner_id="actor", model="test", deleted=True),
                Session(id="archived", owner_id="actor", model="test", archived=True),
                Session(id="live", owner_id="actor", model="test"),
            ])
            db.add_all([
                AgentGraphDefault(id=f"session:{name}", graph_id="free", revision=1)
                for name in ("deleted", "archived", "live")
            ])
        self.assertEqual((await self.client.post("/api/settings/agent-graphs/free/retire")).status_code, 409)
        async with self.sessions.begin() as db:
            (await db.get(Session, "live")).archived = True
        response = await self.client.post("/api/settings/agent-graphs/free/retire")
        self.assertEqual(response.status_code, 204, response.text)
        async with self.sessions() as db:
            draft = await db.get(AgentGraphDraft, "free")
            self.assertTrue(json.loads(draft.definition)["retired"])
            self.assertIsNone(draft.published_revision)
            self.assertFalse((await db.get(AgentGraphPublication, "free")).published)

    async def test_internal_graph_requires_trusted_resolution_and_retired_always_refused(self):
        graph = {**copy.deepcopy(OLD_GRAPH), "id": "internal", "internal": True}
        async with self.sessions.begin() as db:
            db.add(AgentGraphDraft(id="internal", version=1, definition=json.dumps(graph), published_revision=1))
            db.add(AgentGraphPublication(graph_id="internal", revision=1, definition=json.dumps(graph),
                                         digest=historical_digest(graph), author_id="actor"))
        for path in ("/api/settings/agent-graphs", "/api/agent-graphs"):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual("internal" in [item["definition"]["id"] for item in response.json()],
                             path == "/api/settings/agent-graphs")
        response = await self.client.get("/api/settings/agent-graphs/internal/revisions/1")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["definition"]["internal"])
        self.assertEqual((await self.client.get("/api/settings/agent-graphs/internal/revisions/1/export")).status_code, 200)
        response = await self.client.put(
            "/api/agent-graphs/default", json={"id": "internal", "revision": 1, "latest": True},
        )
        self.assertEqual(response.status_code, 422)
        reference = GraphReference(id="internal", revision=1)
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException):
                await self.graphs.resolve(db, self.actor, None, reference, None)
            row, _, _ = await self.graphs.resolve(db, self.actor, None, reference, None, trusted=True)
            self.assertEqual(row.graph_id, "internal")
            draft = await db.get(AgentGraphDraft, "internal")
            draft.definition = json.dumps({**graph, "retired": True})
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException):
                await self.graphs.resolve(db, self.actor, None, reference, None, trusted=True)
            with self.assertRaises(HTTPException):
                await self.graphs.resolve(db, self.actor, None, reference, None)

    async def test_return_preserves_the_original_pin_after_republication(self):
        reference = GraphReference(id="example", revision=1)
        published = await self.graphs.publish("example", 1, self.actor)
        self.assertEqual(published.graph.revision, 2)
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException) as rejected:
                await self.graphs.persist_selection(db, "fresh", reference, None)
            self.assertEqual(rejected.exception.status_code, 422)
            await self.graphs.persist_selection(db, "returned", reference, None, retained=True)
            self.assertEqual(await self.graphs.selected(db, "returned"), reference)

    async def test_archive_cannot_skip_a_running_subworkflow(self):
        graph = {**OLD_GRAPH, "id": "sub"}
        path = "/api/settings/agent-graphs"
        self.assertEqual((await self.client.post(path, json={"definition": graph, "expected_version": 0})).status_code, 200)
        path += "/sub"
        async with self.sessions.begin() as db:
            db.add(AgentGraphInvocation(
                id="subcall", root_turn_id="turn", parent_visit=1, node_id="embedded", item_ordinal=0,
                graph_id="sub", revision=1, authority_id="authority", inputs="{}", input_fingerprint="f",
                deadline="2099-01-01T00:00:00Z", cursor=1, state="active",
            ))
        self.assertEqual((await self.client.put(path, json={
            "expected_version": 1, "definition": {**graph, "retired": True},
        })).status_code, 409)
        self.assertEqual((await self.client.post(path + "/retire")).status_code, 409)
        async with self.sessions.begin() as db:
            (await db.get(AgentGraphInvocation, "subcall")).state = "completed"
        self.assertEqual((await self.client.post(path + "/retire")).status_code, 204)

    async def test_retire_settles_only_deleted_unclaimed_terminal_runs(self):
        url = "/api/settings/agent-graphs/example/retire"
        async with self.sessions.begin() as db:
            db.add(Session(id="session", owner_id=self.actor.id, model="test", deleted=True, active_turn="turn"))
            (await db.get(Turn, "turn")).status = "stopped"
        self.assertEqual((await self.client.post(url)).status_code, 409)
        async with self.sessions.begin() as db:
            (await db.get(Session, "session")).active_turn = None
            db.add(Turn(id="resume", session_id="session", actor_id="actor", request_key="resume",
                        request_fingerprint="r", prompt="resume", model="test", status="queued", workflow_id="next"))
            db.add(AgentGraphAdmission(turn_id="resume", root_turn_id="turn", graph_id="example", revision=1,
                                       revision_digest=historical_digest(OLD_GRAPH), manifest=json.dumps(OLD_GRAPH),
                                       routes=ROUTES, manifest_digest=historical_digest([OLD_GRAPH, json.loads(ROUTES)]),
                                       deadline="2099-01-01T00:00:00+00:00"))
        self.assertEqual((await self.client.post(url)).status_code, 409)
        async with self.sessions.begin() as db:
            (await db.get(Turn, "resume")).status = "failed"
        self.assertEqual((await self.client.post(url)).status_code, 204)
        async with self.sessions() as db:
            self.assertEqual((await db.get(AgentGraphRun, "turn")).state, "stopped")

    async def test_retire_rejects_default_active_and_pinned(self):
        async with self.sessions.begin() as db:
            db.add(AgentGraphDefault(id="workspace", graph_id="example", revision=1))
        self.assertEqual((await self.client.post("/api/settings/agent-graphs/example/retire")).status_code, 409)
        async with self.sessions.begin() as db:
            await db.delete(await db.get(AgentGraphDefault, "workspace"))
        self.assertEqual((await self.client.post("/api/settings/agent-graphs/example/retire")).status_code, 409)
        async with self.sessions.begin() as db:
            (await db.get(AgentGraphRun, "turn")).state = "completed"
            source = terminal_delivery_graph()
            source["id"] = "dependent"
            next(node for node in source["nodes"] if node["id"] == "gate")["delivery"]["process_id"] = "example"
            serialized = json.dumps(source)
            db.add(AgentGraphDraft(id="dependent", version=1, definition=serialized, published_revision=1))
            db.add(AgentGraphPublication(graph_id="dependent", revision=1, definition=serialized,
                                         digest=persisted_content_digest(serialized), author_id="actor"))
        self.assertEqual((await self.client.post("/api/settings/agent-graphs/example/retire")).status_code, 409)
        async with self.sessions.begin() as db:
            (await db.get(AgentGraphDraft, "dependent")).published_revision = None
            source = terminal_delivery_graph()
            source["id"] = "return-dependent"
            gate = next(node for node in source["nodes"] if node["id"] == "gate")
            gate["rework"] = {
                "from_nodes": ["author"], "max_attempts": 2,
                "return_process": {"id": "example", "revision": 1},
            }
            serialized = json.dumps(source)
            db.add(AgentGraphDraft(id="return-dependent", version=1, definition=serialized, published_revision=1))
            db.add(AgentGraphPublication(graph_id="return-dependent", revision=1, definition=serialized,
                                         digest=persisted_content_digest(serialized), author_id="actor"))
        self.assertEqual((await self.client.post("/api/settings/agent-graphs/example/retire")).status_code, 409)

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
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 0)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphDefault)), 0)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphAdmission)), 1)
        valid = await self.client.post("/api/settings/agent-graphs/import", content=payload, headers=headers)
        self.assertEqual(valid.status_code, 200, valid.text)
        async with self.sessions() as db:
            draft = await db.get(AgentGraphDraft, "example")
            self.assertEqual((draft.version, json.loads(draft.definition)), (2, OLD_GRAPH))

    async def test_explicit_export_reads_retained_revision_without_opening_catalog(self):
        async with self.sessions.begin() as db:
            await self.graphs.select(db, GraphReference(id="example", revision=1), "session")
        published = await self.client.post(
            "/api/settings/agent-graphs/example/publish", json={"expected_version": 1},
        )
        self.assertEqual(published.status_code, 200, published.text)
        self.assertEqual(published.json()["graph"]["revision"], 2)
        exported = await self.client.get("/api/settings/agent-graphs/example/revisions/1/export")
        self.assertEqual(exported.status_code, 200, exported.text)
        self.assertEqual(exported.json(), document(OLD_GRAPH))
        retained = await self.client.get("/api/settings/agent-graphs/example/revisions/1")
        self.assertEqual(retained.status_code, 200, retained.text)
        self.assertEqual(retained.json()["graph"]["revision"], 1)
        catalog = await self.client.get("/api/agent-graphs")
        self.assertEqual([item["graph"]["revision"] for item in catalog.json()], [2])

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
            self.assertEqual((await db.get(AgentGraphPublication, "example")).author_id, "original")
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 0)
        publication = await self.graphs.publish("example", 2, self.actor)
        self.assertEqual(publication.digest, historical_digest(OLD_GRAPH))
        async with self.sessions.begin() as db:
            await self.graphs.select(db, GraphReference(id="example", revision=2))
        async with self.sessions() as db:
            latest = await self.graphs.published(db, GraphReference(id="example", revision=2))
            after, _ = await self.graphs.binding(db, "turn")
            self.assertEqual((json.loads(latest.definition), latest.author_id), (OLD_GRAPH, "actor"))
            # The admitted run keeps its exact bytes; the superseded revision
            # is no longer exposed as a current publication.
            self.assertEqual((before, after), (before, before))
            self.assertEqual((await self.graphs.selected(db)).revision, 2)
            admitted, _, _entry = await self.graphs.resolve(db, self.actor, "other-session", None, None)
            self.assertEqual(admitted.revision, 2)
            with self.assertRaises(HTTPException):
                await self.graphs.published(db, GraphReference(id="example", revision=1))
            previous = await self.graphs.retained(db, GraphReference(id="example", revision=1))
            self.assertEqual((previous.author_id, json.loads(previous.definition)), ("original", OLD_GRAPH))
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException):
                await self.graphs.select(db, GraphReference(id="example", revision=1))

    async def test_import_copy_preserves_authored_bytes_and_leaves_existing_graph_unchanged(self):
        authored = copy.deepcopy(OLD_GRAPH)
        authored["nodes"][0]["inputs"] = {"precise": {"kind": "literal", "value": 9007199254740993}}
        exported = document(authored)
        publication_bytes = json.dumps(authored)
        async with self.sessions.begin() as db:
            publication = await db.get(AgentGraphPublication, "example")
            publication.definition = publication_bytes
            publication.digest = exported["digest"]
            await self.graphs.select(db, GraphReference(id="example", revision=1))
        url = "/api/settings/agent-graphs/import"
        same_id = await self.client.post(url, json={"expected_version": 0, "document": exported})
        self.assertEqual(same_id.status_code, 409)
        response = await self.client.post(url, json={"expected_version": 0, "as_copy": True, "document": exported})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        copy_id = result["definition"]["id"]
        self.assertNotEqual(copy_id, "example")
        self.assertEqual((result["version"], result["published_revision"]), (1, None))
        async with self.sessions() as db:
            added = await db.get(AgentGraphDraft, copy_id)
            self.assertEqual(added.definition, json.dumps({**authored, "id": copy_id}, sort_keys=True, separators=(",", ":")))
            draft = await db.get(AgentGraphDraft, "example")
            self.assertEqual((draft.version, draft.definition, draft.published_revision), (1, json.dumps(OLD_GRAPH), 1))
            publication = await db.get(AgentGraphPublication, "example")
            self.assertEqual((publication.revision, publication.definition, publication.digest, publication.author_id),
                             (1, publication_bytes, exported["digest"], "original"))
            self.assertEqual(await self.graphs.selected(db), GraphReference(id="example", revision=1))
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphPublication)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphAdmission)), 1)

    async def test_import_copy_rejects_replacement_versions_and_bad_digests(self):
        url = "/api/settings/agent-graphs/import"
        payload = {"expected_version": 0, "as_copy": True, "document": document(OLD_GRAPH)}
        invalid = (
            {**payload, "expected_version": 1},
            {**payload, "as_copy": "true"},
            {**payload, "document": {**payload["document"], "digest": "0" * 64}},
        )
        for body in invalid:
            self.assertEqual((await self.client.post(url, json=body)).status_code, 422)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphDraft)), 1)
            self.assertEqual((await db.get(AgentGraphDraft, "example")).version, 1)

    async def test_unpublish_removes_current_publication_and_blocks_new_selection(self):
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
        self.assertEqual((await self.client.post(url, json={"expected_version": 1})).status_code, 200)
        self.assertEqual((await self.client.get("/api/agent-graphs")).json(), [])
        # The explicit admin export still reads the retained pin; the public
        # catalog above stays empty and no new selection is allowed.
        exported = await self.client.get("/api/settings/agent-graphs/example/revisions/1/export")
        self.assertEqual(exported.status_code, 200, exported.text)
        self.assertEqual(exported.json(), document(OLD_GRAPH))
        async with self.sessions() as db:
            self.assertFalse((await db.get(AgentGraphPublication, "example")).published)
            # The earlier fixed selection retained its exact revision before unpublish.
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 1)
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
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 0)

    async def test_export_requires_editor_and_verifies_immutable_digest(self):
        self.actor.role = "user"
        denied = await self.client.get("/api/settings/agent-graphs/example/revisions/1/export")
        self.assertEqual(denied.status_code, 403)
        denied_import = await self.client.post("/api/settings/agent-graphs/import", json={
            "expected_version": 1, "document": document(OLD_GRAPH),
        })
        self.assertEqual(denied_import.status_code, 403)
        self.actor.role = "admin"
        async with self.sessions.begin() as db:
            publication = await db.get(AgentGraphPublication, "example")
            publication.revision = 2
            publication.digest = "0" * 64
        async with self.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.export_document(db, GraphReference(id="example", revision=2))
