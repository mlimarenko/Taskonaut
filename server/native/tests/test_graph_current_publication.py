"""One current publication per graph; admitted runs retain their exact bytes."""

import copy
import json
import unittest
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_graph_evidence_gate import terminal_delivery_graph
from test_graph_historical_integrity import OLD_GRAPH, ROUTES, historical_digest

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphEntry,
    GraphReference,
    ModelSelection,
    SubworkflowNode,
    SubworkflowTerminalMap,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphClosure,
    AgentGraphDefault,
    AgentGraphDraft,
    AgentGraphPublication,
    AgentGraphRevision,
    AgentGraphRun,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import ExecutionContext
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_automation_models import ProductAutomationOccurrence


class CurrentPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert ProductAutomationOccurrence.__table__ is not None
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.actor = User(
            id="actor", username="actor", display_name="Actor", password="unused", role="admin", enabled=True,
        )
        route = InferenceRoute(alias="test", model="test", transport="litellm")
        settings = SimpleNamespace(model_request_limit=100, route_for=lambda alias: route)
        self.database = SimpleNamespace(
            sessions=self.sessions, settings=settings,
            security=SimpleNamespace(seal=json.dumps, unseal=lambda value: value.encode()),
        )
        self.graphs = AgentGraphs(self.database)
        async with self.sessions.begin() as db:
            db.add(self.actor)
            db.add(AgentGraphDraft(id="example", version=1, definition=json.dumps(OLD_GRAPH)))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def publish(self, expected):
        return await self.graphs.publish("example", expected, self.actor)

    async def save(self, graph, expected):
        return await self.graphs.save(AgentGraphDefinition.model_validate(graph), expected, self.actor)

    async def test_publish_replaces_one_row_and_rejects_a_stale_cas(self):
        first = await self.publish(1)
        self.assertEqual(first.graph.revision, 1)
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        second = await self.publish(draft.version)
        self.assertEqual(second.graph.revision, 2)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphPublication)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 0)
            publication = await db.get(AgentGraphPublication, "example")
            self.assertEqual((publication.revision, json.loads(publication.definition)["name"]), (2, "Second"))
            self.assertEqual((await db.get(AgentGraphDraft, "example")).published_revision, 2)
        with self.assertRaises(HTTPException) as stale:
            await self.publish(draft.version)
        self.assertEqual(stale.exception.status_code, 409)
        async with self.sessions() as db:
            publication = await db.get(AgentGraphPublication, "example")
            self.assertEqual(publication.revision, 2)
            self.assertEqual(json.loads(publication.definition)["name"], "Second")
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphPublication)), 1)

    async def test_unselectable_model_preserves_old_graph_and_blocks_new_choices(self):
        publication = await self.publish(1)
        route = self.database.settings.route_for("test")
        hidden = route.model_copy(update={"selectable": False})
        self.database.settings.route_for = lambda alias: hidden
        self.assertEqual(hidden.authority_identity, route.authority_identity)

        old = copy.deepcopy(OLD_GRAPH)
        old["name"] = "Read the existing draft"
        draft = await self.save(old, 2)
        self.assertEqual(draft.version, 3)
        with self.assertRaisesRegex(HTTPException, "not offered for new selections"):
            await self.publish(draft.version)
        new = copy.deepcopy(old)
        new["id"] = "new-graph"
        with self.assertRaisesRegex(HTTPException, "not offered for new selections"):
            await self.save(new, 0)

        async with self.sessions() as db:
            retained = await self.graphs.executable(db, publication.graph)
            self.assertEqual(retained.digest, publication.digest)
            self.graphs.validate_pinned(publication.definition, self.actor)
            await self.graphs.confirm_models(publication.definition, self.actor)

    async def test_publish_retains_a_fixed_delivery_target(self):
        first = await self.publish(1)
        value = terminal_delivery_graph()
        value["id"] = "delivery-parent"
        value["name"] = "Delivery parent"
        for node in value["nodes"]:
            if node.get("selection") is not None:
                node["selection"]["model"] = "test"
        gate = next(node for node in value["nodes"] if node["id"] == "gate")
        gate["delivery"]["process_id"] = "example"
        gate["delivery"]["process_revision"] = 1
        parent = AgentGraphDefinition.model_validate(value)
        await self.graphs.save(parent, 0, self.actor)
        await self.graphs.publish("delivery-parent", 1, self.actor)
        async with self.sessions() as db:
            retained = await db.get(AgentGraphRevision, ("example", 1))
            self.assertIsNotNone(retained)
            self.assertEqual(retained.digest, first.digest)
            self.assertIsNone(await db.get(AgentGraphRevision, ("delivery-parent", 1)))
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        self.assertEqual((await self.publish(draft.version)).graph.revision, 2)
        async with self.sessions() as db:
            pinned = await self.graphs.retained(db, GraphReference(id="example", revision=1))
            self.assertEqual(pinned.digest, first.digest)

    async def test_admitted_run_keeps_old_bytes_while_a_new_run_reads_the_new_head(self):
        first = await self.publish(1)
        self.assertEqual(first.graph.revision, 1)
        async with self.sessions.begin() as db:
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="f", prompt="fixture", model="test", status="running",
                workflow_id="workflow",
            ))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="example", revision=1,
                revision_digest=historical_digest(OLD_GRAPH), manifest=json.dumps(OLD_GRAPH),
                routes=ROUTES,
                manifest_digest=historical_digest([OLD_GRAPH, json.loads(ROUTES)]),
                deadline="2099-01-01T00:00:00+00:00",
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="worker", visit=1, transitions=0, state="active"))
        async with self.sessions() as db:
            before, _ = await self.graphs.binding(db, "turn")
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        second = await self.publish(draft.version)
        self.assertEqual(second.graph.revision, 2)
        async with self.sessions.begin() as db:
            db.add(AgentGraphDefault(id="workspace", graph_id="example", revision=0))
        async with self.sessions() as db:
            after, _ = await self.graphs.binding(db, "turn")
            self.assertEqual(after, before)
            admitted, definition, _entry = await self.graphs.resolve(db, self.actor, "fresh-session", None, None)
            self.assertEqual(admitted.revision, 2)
            self.assertEqual(definition.name, "Second")
            self.assertEqual((await self.graphs.selected(db)), GraphReference(id="example", revision=2))

    async def test_retained_revision_serves_an_exact_pin_and_never_the_new_head(self):
        self.assertEqual((await self.publish(1)).graph.revision, 1)
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        self.assertEqual((await self.publish(draft.version)).graph.revision, 2)
        async with self.sessions.begin() as db:
            db.add(AgentGraphRevision(
                graph_id="example", revision=1, definition=json.dumps(OLD_GRAPH),
                digest=historical_digest(OLD_GRAPH), author_id="actor",
            ))
        async with self.sessions() as db:
            pinned = await self.graphs.retained(db, GraphReference(id="example", revision=1))
            current = await self.graphs.retained(db, GraphReference(id="example", revision=2))
            self.assertEqual(json.loads(pinned.definition)["name"], "Example")
            self.assertEqual(json.loads(current.definition)["name"], "Second")
            with self.assertRaises(HTTPException):
                await self.graphs.retained(db, GraphReference(id="example", revision=99))

    async def test_latest_admission_retains_original_bytes_for_inherited_and_pending_reads(self):
        first = await self.publish(1)
        async with self.sessions.begin() as db:
            db.add(AgentGraphDefault(id="workspace", graph_id="example", revision=0))
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private", surface="web"))
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="f", prompt="fixture", model="test", status="running",
                workflow_id="workflow", connections="[]",
            ))
        async with self.sessions.begin() as db:
            revision, manifest, _entry = await self.graphs.resolve(db, self.actor, "session", None, None)
            await self.graphs.admit(
                db, await db.get(Turn, "turn"), revision, manifest, grants=[],
                context=ExecutionContext("private", "web"),
            )
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        self.assertEqual((await self.publish(draft.version)).graph.revision, 2)
        async with self.sessions() as db:
            reference, selection, parameters = await self.graphs.inherited(db, "turn")
            self.assertEqual(reference, GraphReference(id="example", revision=1))
            self.assertIsNone(selection)
            self.assertEqual(parameters, {})
            admission = await db.get(AgentGraphAdmission, "turn")
            self.assertIsNotNone(admission)
            exact = await self.graphs.retained(db, GraphReference(id=admission.graph_id, revision=admission.revision))
            self.assertEqual(exact.digest, first.digest)
            self.assertEqual(json.loads(exact.definition)["name"], "Example")
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 1)

    async def test_selected_entry_keeps_a_retained_pinned_selection_after_overwrite(self):
        override = copy.deepcopy(OLD_GRAPH)
        override["allow_entry_override"] = True
        draft = await self.save(override, 1)
        self.assertEqual((await self.publish(draft.version)).graph.revision, 1)
        selection = ModelSelection(model="test")
        async with self.sessions.begin() as db:
            await self.graphs.select(db, GraphReference(id="example", revision=1), "session", selection)
        changed = copy.deepcopy(override)
        changed["name"] = "Second"
        draft = await self.save(changed, 3)
        self.assertEqual((await self.publish(draft.version)).graph.revision, 2)
        async with self.sessions() as db:
            reference, restored, pinned = await self.graphs.selected_entry(db, self.actor, "session")
            self.assertEqual(reference, GraphReference(id="example", revision=1))
            self.assertEqual(restored, selection)
            self.assertEqual(pinned.graph, reference)
            self.assertTrue(pinned.allow_entry_override)
        async with self.sessions.begin() as db:
            await self.graphs.persist_selection(db, None, GraphReference(id="example", revision=2), None, latest=True)
        async with self.sessions() as db:
            reference, restored, pinned = await self.graphs.selected_entry(db, self.actor, "fresh")
            self.assertEqual(reference, GraphReference(id="example", revision=2))
            self.assertIsNone(restored)
            self.assertEqual(pinned.graph, reference)

    async def test_admin_export_reads_retained_evidence(self):
        first = await self.publish(1)
        async with self.sessions.begin() as db:
            await self.graphs.select(db, GraphReference(id="example", revision=1), "session")
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        self.assertEqual((await self.publish(draft.version)).graph.revision, 2)
        async with self.sessions() as db:
            exported = await self.graphs.export_document(db, GraphReference(id="example", revision=1))
            self.assertEqual(exported.digest, first.digest)
            self.assertEqual(exported.definition["name"], "Example")
            with self.assertRaises(HTTPException):
                await self.graphs.published(db, GraphReference(id="example", revision=1))

    async def test_publish_retains_a_fixed_dependency_before_the_first_admission(self):
        first = await self.publish(1)
        child = SubworkflowNode(
            id="child", label="Child", graph_id="example", revision=1,
            terminal_maps={"end": SubworkflowTerminalMap(outcome="success")},
            outcomes=("done", "failed"), success_outcome="done", failure_outcome="failed",
        )
        parent = AgentGraphDefinition(
            id="parent", name="Parent", entry_node_id="child", nodes=(child,),
            edges=tuple(
                AgentEdge(id=outcome, source_node_id="child", on_outcome=outcome, target_node_id=None)
                for outcome in child.outcomes
            ),
        )
        await self.graphs.save(parent, 0, self.actor)
        await self.graphs.publish("parent", 1, self.actor)
        async with self.sessions() as db:
            # Publish retains the exact target, not the parent's own revision.
            retained = await db.get(AgentGraphRevision, ("example", 1))
            self.assertIsNotNone(retained)
            self.assertEqual(retained.digest, first.digest)
            self.assertIsNone(await db.get(AgentGraphRevision, ("parent", 1)))
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        self.assertEqual((await self.publish(draft.version)).graph.revision, 2)
        async with self.sessions.begin() as db:
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private", surface="web"))
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="f", prompt="fixture", model="test", status="running",
                workflow_id="workflow", connections="[]",
            ))
        async with self.sessions.begin() as db:
            revision, manifest, _entry = await self.graphs.resolve(
                db, self.actor, "session", GraphReference(id="parent", revision=1), None,
            )
            await self.graphs.admit(
                db, await db.get(Turn, "turn"), revision, manifest, grants=[],
                context=ExecutionContext("private", "web"),
            )
        async with self.sessions() as db:
            pinned = await self.graphs.retained(db, GraphReference(id="example", revision=1))
            self.assertEqual(json.loads(pinned.definition)["name"], "Example")
            self.assertEqual(pinned.digest, first.digest)
            # Admission retains the parent's own original publication too.
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 2)

    async def test_unreachable_subworkflow_does_not_block_the_dialog_admission(self):
        dialog = AgentNode(
            id="first", label="First", selection=ModelSelection(model="test"),
            tools=(), outcomes=("done",),
        )
        unreachable = SubworkflowNode(
            id="api_child", label="API child", graph_id="missing", revision=99,
            terminal_maps={"end": SubworkflowTerminalMap(outcome="success")},
            outcomes=("done", "failed"), success_outcome="done", failure_outcome="failed",
        )
        parent = AgentGraphDefinition(
            id="unreachable", name="Unreachable", entry_node_id="first",
            entries=(GraphEntry.model_validate({"id": "api", "kind": "api", "target_node_id": "api_child"}),),
            nodes=(dialog, unreachable),
            edges=(
                AgentEdge(id="first-end", source_node_id="first", on_outcome="done", target_node_id=None),
                AgentEdge(id="api-end", source_node_id="api_child", on_outcome="done", target_node_id=None),
                AgentEdge(id="api-failed", source_node_id="api_child", on_outcome="failed", target_node_id=None),
            ),
        )
        serialized = parent.model_dump_json()
        async with self.sessions.begin() as db:
            db.add(AgentGraphDraft(id="unreachable", version=1, definition=serialized, published_revision=1))
            db.add(AgentGraphPublication(
                graph_id="unreachable", revision=1, definition=serialized,
                digest=persisted_content_digest(serialized), author_id="actor",
            ))
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private", surface="web"))
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="f", prompt="fixture", model="test", status="running",
                workflow_id="workflow", connections="[]",
            ))
        async with self.sessions.begin() as db:
            revision, manifest, entry = await self.graphs.resolve(
                db, self.actor, "session", GraphReference(id="unreachable", revision=1), None,
            )
            self.assertEqual(entry, "first")
            await self.graphs.admit(
                db, await db.get(Turn, "turn"), revision, manifest, grants=[],
                context=ExecutionContext("private", "web"),
            )
            self.assertIsNotNone(await db.get(AgentGraphAdmission, "turn"))
            self.assertIsNone(await db.get(AgentGraphClosure, ("turn", "missing", 99)))

    async def test_stale_default_cannot_be_repointed_at_the_current_head(self):
        self.assertEqual((await self.publish(1)).graph.revision, 1)
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        self.assertEqual((await self.publish(draft.version)).graph.revision, 2)
        async with self.sessions() as db:
            with self.assertRaises(HTTPException):
                await self.graphs.executable(db, GraphReference(id="example", revision=1))

    async def test_fixed_session_pin_retains_its_exact_bytes_when_the_head_changes(self):
        first = await self.publish(1)
        async with self.sessions.begin() as db:
            await self.graphs.select(db, GraphReference(id="example", revision=1), "session")
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 1)
        changed = copy.deepcopy(OLD_GRAPH)
        changed["name"] = "Second"
        draft = await self.save(changed, 2)
        second = await self.publish(draft.version)
        self.assertEqual(second.graph.revision, 2)
        async with self.sessions() as db:
            # Publish replaced the head without appending its own revision.
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 1)
            reference, _selection, scoped = await self.graphs.stored_entry(db, "session")
            self.assertTrue(scoped)
            self.assertEqual(reference, GraphReference(id="example", revision=1))
            pinned = await self.graphs.executable(db, reference)
            self.assertEqual(json.loads(pinned.definition)["name"], "Example")
            self.assertEqual(pinned.digest, first.digest)
        async with self.sessions.begin() as db:
            await self.graphs.persist_selection(db, None, GraphReference(id="example", revision=2), None, latest=True)
        async with self.sessions() as db:
            reference, _selection, _scoped = await self.graphs.stored_entry(db)
            self.assertEqual(reference, GraphReference(id="example", revision=2))
            latest = await self.graphs.executable(db, reference)
            self.assertEqual(json.loads(latest.definition)["name"], "Second")
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphRevision)), 1)
