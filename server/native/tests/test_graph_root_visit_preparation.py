"""Concurrent root graph visits keep their own prepared scope and authority."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter

from taskonaut import activities
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphAuthorityPolicy,
    ModelSelection,
    NodeLimits,
    NodeResult,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphVisit
from taskonaut.agent_graph_runtime import _begin_graph_visit
from taskonaut.contracts import PreparedTurn, RunScope
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import InferenceUsage
from taskonaut.models import Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.storage import ObjectStore

ENTRY_MODEL = "visit-entry-model"
PEER_MODEL = "visit-peer-model"
SPARE_MODEL = "visit-spare-model"
OVERRIDE_MODEL = "visit-override-model"


def forked_graph():
    """A real DAG fans one entry outcome out to independently selected nodes."""
    entry = AgentNode(
        id="entry", label="Entry",
        selection=ModelSelection(model=ENTRY_MODEL, effort=None),
        instructions="Handle the entry visit.", outcomes=("fan",),
        limits=NodeLimits(visits=2, inference_requests=2, deadline_seconds=600),
    )
    peer = AgentNode(
        id="peer", label="Peer",
        selection=ModelSelection(model=PEER_MODEL, effort=None),
        instructions="Handle the peer visit.", outcomes=("done",),
        limits=NodeLimits(visits=3, inference_requests=3, deadline_seconds=600),
    )
    spare = AgentNode(
        id="spare", label="Spare",
        selection=ModelSelection(model=SPARE_MODEL, effort=None),
        instructions="Handle the spare visit.", outcomes=("done",),
        limits=NodeLimits(visits=2, inference_requests=2, deadline_seconds=600),
    )
    return AgentGraphDefinition(
        id="forked", name="Forked", entry_node_id="entry",
        allow_entry_override=True, nodes=(entry, peer, spare),
        edges=(
            AgentEdge(id="fan-peer", source_node_id="entry", on_outcome="fan", target_node_id="peer"),
            AgentEdge(id="fan-spare", source_node_id="entry", on_outcome="fan", target_node_id="spare"),
            AgentEdge(id="finish-peer", source_node_id="peer", on_outcome="done", target_node_id=None),
            AgentEdge(id="finish-spare", source_node_id="spare", on_outcome="done", target_node_id=None),
        ),
        limits={"visits": 8, "transitions": 8, "model_steps": 8, "inference_requests": 8,
                "tool_calls": 8, "deadline_seconds": 600},
    )


def serial_graph():
    """The historical serial shape keeps one edge per source outcome."""
    entry = AgentNode(
        id="entry", label="Entry",
        selection=ModelSelection(model=ENTRY_MODEL, effort=None),
        instructions="Handle the entry visit.", outcomes=("next",),
        limits=NodeLimits(visits=2, inference_requests=2, deadline_seconds=600),
    )
    peer = AgentNode(
        id="peer", label="Peer",
        selection=ModelSelection(model=PEER_MODEL, effort=None),
        instructions="Handle the peer visit.", outcomes=("done",),
        limits=NodeLimits(visits=2, inference_requests=2, deadline_seconds=600),
    )
    return AgentGraphDefinition(
        id="serial-visits", name="Serial visits", entry_node_id="entry",
        allow_entry_override=True, nodes=(entry, peer),
        edges=(
            AgentEdge(id="next", source_node_id="entry", on_outcome="next", target_node_id="peer"),
            AgentEdge(id="finish", source_node_id="peer", on_outcome="done", target_node_id=None),
        ),
        limits={"visits": 8, "transitions": 8, "model_steps": 8, "inference_requests": 8,
                "tool_calls": 8, "deadline_seconds": 600},
    )


class RootVisitPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="graph-root-visit-")
        self.addCleanup(self.directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone", database_schema="", default_model=PEER_MODEL,
            model_routes=[
                InferenceRoute(alias=ENTRY_MODEL, model=ENTRY_MODEL, transport="litellm"),
                InferenceRoute(alias=PEER_MODEL, model=PEER_MODEL, transport="litellm"),
                InferenceRoute(alias=SPARE_MODEL, model=SPARE_MODEL, transport="litellm"),
                InferenceRoute(alias=OVERRIDE_MODEL, model=OVERRIDE_MODEL, transport="litellm"),
            ],
        )
        self.settings.provision_models((ENTRY_MODEL, PEER_MODEL, SPARE_MODEL, OVERRIDE_MODEL))
        self.database = Database(self.settings, self.security)
        self.graphs = self.database.graphs
        self.objects = ObjectStore(self.settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused",
                        role="admin", enabled=True, auth_version=1))
        async with self.database.sessions.begin() as db:
            db.add(Session(id="session", owner_id="actor", model=OVERRIDE_MODEL,
                           visibility="private", surface="web", status="running"))

    async def asyncTearDown(self):
        await self.database.engine.dispose()

    async def admit(self, turn_id="root", entry_override=OVERRIDE_MODEL, definition=None):
        definition = definition or forked_graph()
        async with self.database.sessions.begin() as db:
            from taskonaut.agent_graph_models import AgentGraphDraft

            actor = await db.get(User, "actor")
            draft = await db.get(AgentGraphDraft, definition.id)
            expected = draft.version if draft is not None else 0
            draft = await self.graphs.save(definition, expected, actor, transaction=db)
            publication = await self.graphs.publish(definition.id, draft.version, actor, transaction=db)
            turn = Turn(
                id=turn_id, session_id="session", actor_id="actor", model=entry_override,
                status="queued", request_key=turn_id, request_fingerprint=turn_id,
                prompt=self.security.seal(f"{turn_id} prompt"), workflow_id=f"turn-{turn_id}",
                connections="[]",
            )
            db.add(turn)
            await db.flush()
            session = await db.get(Session, "session")
            session.active_turn = turn_id
            revision, effective, target = await self.graphs.resolve(
                db, actor, "session", publication.graph,
                ModelSelection(model=entry_override),
            )
            await self.graphs.admit(db, turn, revision, effective, entry_node_id=target)
            binding, _ = await self.graphs.binding(db, turn_id)
            scope = RunScope(
                session.id, turn_id, "actor", entry_override,
                visibility="private", surface="web", graph=binding,
            )
            admission = await db.get(AgentGraphAdmission, turn_id)
            policy = GraphAuthorityPolicy(
                models=(entry_override, PEER_MODEL), tools=(), grants=(),
                capability_pins=self.graphs.capability_pins(()),
                deadline=min(datetime.fromisoformat(admission.deadline),
                             datetime.now(UTC) + timedelta(minutes=30)),
                visits=8, transitions=8, model_steps=8, inference_requests=8,
                tool_calls=8, output_bytes=262144,
            )
            await self.graphs.admit_root_authority(db, admission, scope, policy)
            turn.status = "running"
        return publication

    async def dispatch_peer_visit(self, turn_id="root", ordinal=2):
        """Create a second open root visit through the service's dispatch path."""
        async with self.database.sessions.begin() as db:
            await self.graphs._new_visit(db, turn_id, "peer", ordinal)

    async def activate(self, turn_id):
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.active_turn = turn_id
            turn = await db.get(Turn, turn_id)
            turn.status = "running"

    async def prepare(self, visit, turn_id="root"):
        return await self.database.prepare(turn_id, root_visit=visit)

    async def settle(self, prepared, outcome="next"):
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=prepared.scope.conversation_id),
        ).decode()
        return await self.graphs.complete(
            prepared.scope,
            NodeResult(outcome=outcome, summary="Visit complete."),
            conversation, self.objects,
        )

    async def begin(self, prepared):
        runtime = SimpleNamespace(
            database=self.database, objects=self.objects, security=self.security,
            product_connections=None,
        )
        return await _begin_graph_visit(runtime, prepared)

    async def test_two_open_root_visits_prepare_and_authorize_their_own_scope(self):
        self.assertTrue(forked_graph().uses_dag)
        self.assertFalse(serial_graph().uses_dag)
        await self.admit()
        await self.dispatch_peer_visit()

        entry = await self.prepare(1)
        peer = await self.prepare(2)

        self.assertEqual((entry.scope.graph.visit, entry.scope.graph.node_id), (1, "entry"))
        self.assertEqual(entry.scope.model, OVERRIDE_MODEL)
        self.assertEqual(entry.graph_node.id, "entry")
        self.assertEqual((peer.scope.graph.visit, peer.scope.graph.node_id), (2, "peer"))
        self.assertEqual(peer.scope.model, PEER_MODEL)
        self.assertEqual(peer.graph_node.id, "peer")
        self.assertNotEqual(entry.scope.graph, peer.scope.graph)
        async with self.database.sessions() as db:
            # A concurrent visit never claims the single serial preparation slot.
            self.assertIsNone((await db.get(Turn, "root")).preparation)

        async with self.database.sessions() as db:
            await self.database.authorize_scope(entry.scope, db=db)
            await self.database.authorize_scope(peer.scope, db=db)
            entry_node = await self.graphs.authorize(db, entry.scope)
            peer_node = await self.graphs.authorize(db, peer.scope)
            await self.graphs.authorize_authority(db, entry.scope)
            await self.graphs.authorize_authority(db, peer.scope)
            for substituted in (
                replace(entry.scope, graph=peer.scope.graph),
                replace(peer.scope, graph=entry.scope.graph),
                replace(peer.scope, model=OVERRIDE_MODEL),
                replace(peer.scope, model=ENTRY_MODEL),
                replace(peer.scope, graph=peer.scope.graph.model_copy(update={"node_id": "entry"})),
                replace(peer.scope, graph=peer.scope.graph.model_copy(update={"visit": 1})),
            ):
                with self.subTest(scope=substituted.graph), self.assertRaises(PermissionError):
                    await self.graphs.authorize(db, substituted)
        self.assertEqual((entry_node.id, peer_node.id), ("entry", "peer"))

    async def test_closed_and_unknown_root_visits_are_refused(self):
        await self.admit()
        await self.dispatch_peer_visit()
        entry = await self.prepare(1)
        self.assertFalse(await self.settle(entry, outcome="fan"))

        with self.assertRaises(PermissionError):
            await self.prepare(1)
        with self.assertRaises(PermissionError):
            await self.prepare(7)

        advanced = await self.prepare(2)
        self.assertEqual((advanced.scope.graph.visit, advanced.scope.model), (2, PEER_MODEL))

    async def test_visit_from_another_run_is_refused(self):
        await self.admit("root")
        await self.admit("other")
        async with self.database.sessions.begin() as db:
            await self.graphs._new_visit(db, "other", "peer", 2)
        await self.activate("root")

        async with self.database.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.binding(db, "root", root_visit=2)
            with self.assertRaises(PermissionError):
                await self.graphs.binding(db, "root", root_visit=1, invocation_id="0" * 64)
        with self.assertRaises(PermissionError):
            await self.prepare(2)

    async def test_sibling_visit_never_inherits_the_shared_preparation_slot(self):
        await self.admit()
        await self.dispatch_peer_visit()
        entry = await self.prepare(1)
        sentinel = replace(
            entry,
            conversation="foreign conversation sentinel",
            workspace={"provider": "sentinel"},
            deferred_results={"calls": {"sentinel": {}}, "approvals": {}},
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(sentinel))
            turn.deferred_results = self.security.seal(json.dumps(sentinel.deferred_results))
            session = await db.get(Session, "session")
            session.conversation = self.security.seal("foreign session sentinel")
            session.last_actor_id = "actor"
            session.last_model = PEER_MODEL
            session.last_grants = "sentinel"

        peer = await self.prepare(2)
        self.assertIsNone(peer.conversation)
        self.assertIsNone(peer.workspace)
        self.assertIsNone(peer.deferred_results)
        self.assertEqual(peer.scope.background_agents, [])
        async with self.database.sessions() as db:
            turn = await db.get(Turn, "root")
            stored = TypeAdapter(PreparedTurn).validate_json(self.security.unseal(turn.preparation))
            self.assertEqual(stored.conversation, "foreign conversation sentinel")
            self.assertIsNotNone(turn.deferred_results)
        # The same visit's own saved preparation still replays unchanged.
        self.assertEqual((await self.prepare(1)).conversation, "foreign conversation sentinel")

    async def test_parallel_root_begins_leave_singleton_and_sibling_state_alone(self):
        await self.admit()
        await self.dispatch_peer_visit()
        prior = await self.objects.put(
            ConversationTypeAdapter.dump_json(Conversation(conversation_id="prior")),
        )
        async with self.database.sessions.begin() as db:
            await self.graphs._new_visit(db, "root", "peer", 3)
            previous = await db.get(AgentGraphVisit, ("root", 2))
            previous.conversation_ref = prior

        entry = await self.prepare(1)
        peer = await self.prepare(3)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(entry))
            turn.deferred_results = self.security.seal(json.dumps(
                {"calls": {"sibling": {}}, "approvals": {}},
            ))
            session = await db.get(Session, "session")
            session.workspace = json.dumps({"provider": "local"})
            session.workspace_scope = peer.scope.workspace_key
            stored_preparation = turn.preparation
            stored_deferred = turn.deferred_results

        # begin would carry the earlier same-node conversation, the session
        # computer and the caller-supplied deferred answer into the visit.
        peer_input = replace(
            peer, deferred_results={"calls": {"sibling": {}}, "approvals": {}},
        )
        begun_entry = await self.begin(entry)
        begun_peer = await self.begin(peer_input)
        for begun in (begun_entry, begun_peer):
            self.assertIsNone(begun.conversation)
            self.assertIsNone(begun.workspace)
            self.assertIsNone(begun.deferred_results)

        async with self.database.sessions() as db:
            turn = await db.get(Turn, "root")
            self.assertEqual(turn.preparation, stored_preparation)
            self.assertEqual(turn.deferred_results, stored_deferred)

    async def test_serial_begin_still_persists_the_single_preparation(self):
        await self.admit(turn_id="serial", definition=serial_graph())
        prepared = await self.database.prepare("serial")
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.workspace = json.dumps({"provider": "local"})
            session.workspace_scope = prepared.scope.workspace_key

        begun = await self.begin(prepared)
        self.assertEqual(begun.workspace, {"provider": "local"})
        async with self.database.sessions() as db:
            turn = await db.get(Turn, "serial")
            self.assertIsNotNone(turn.preparation)
            stored = TypeAdapter(PreparedTurn).validate_json(self.security.unseal(turn.preparation))
        self.assertEqual(stored, begun)

    async def test_prepare_activity_forwards_the_explicit_root_visit(self):
        scope = RunScope("session", "root", "actor", PEER_MODEL)
        prepared = PreparedTurn(scope=scope, prompt="prompt")
        runtime = SimpleNamespace(
            database=SimpleNamespace(
                prepare=AsyncMock(return_value=prepared),
                input_images=AsyncMock(return_value=[]),
            ),
            product=None,
            skill_invocations=SimpleNamespace(expand=AsyncMock(return_value="expanded")),
        )
        with patch.object(activities, "current", return_value=runtime), \
                patch.object(activities, "hydrate", AsyncMock()):
            result = await activities.prepare_turn("root", False, None, 2, "taskonaut-turn-root", True)

        runtime.database.prepare.assert_awaited_once_with(
            "root", invocation_id=None, root_visit=2, parent_workflow_id="taskonaut-turn-root", check_caller=True,
        )
        self.assertEqual(result.prompt, "expanded")


if __name__ == "__main__":
    unittest.main()
