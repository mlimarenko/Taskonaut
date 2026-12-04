"""A transitioned graph run prepares its current visit before authority checks."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from cryptography.fernet import Fernet
from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import func, select

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    DecisionNode,
    GraphAuthorityPolicy,
    ModelSelection,
    NodeLimits,
    NodeResult,
    ReferenceBinding,
)
from taskonaut.agent_graph_models import AgentGraphAdmission
from taskonaut.contracts import PreparedTurn, RunScope
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import InferenceUsage
from taskonaut.models import Event, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.storage import ObjectStore

ENTRY_MODEL = "entry-model"
ANSWER_MODEL = "answer-model"
OVERRIDE_MODEL = "override-model"


def two_node_graph():
    """Entry triage and downstream answer keep their own authored selections."""
    triage = AgentNode(
        id="triage", label="Triage",
        selection=ModelSelection(model=ENTRY_MODEL, effort=None),
        instructions="Triage the request.", outputs=("note",), outcomes=("done",),
        limits=NodeLimits(visits=2, inference_requests=2, deadline_seconds=600),
    )
    answer = AgentNode(
        id="answer", label="Answer",
        selection=ModelSelection(model=ANSWER_MODEL, effort=None),
        instructions="Answer from the triage note.",
        inputs={"note": ReferenceBinding(node_id="triage", field="note")},
        outputs=("note",), outcomes=("done",),
        limits=NodeLimits(visits=2, inference_requests=2, deadline_seconds=600),
    )
    return AgentGraphDefinition(
        id="two-node", name="Two node", entry_node_id="triage",
        allow_entry_override=True, nodes=(triage, answer),
        edges=(
            AgentEdge(id="next", source_node_id="triage", on_outcome="done",
                      target_node_id="answer"),
            AgentEdge(id="finish", source_node_id="answer", on_outcome="done",
                      target_node_id=None),
        ),
        limits={"visits": 8, "transitions": 8, "model_steps": 8, "inference_requests": 8,
                "tool_calls": 8, "deadline_seconds": 600},
    )


class GraphVisitPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="graph-visit-preparation-")
        self.addCleanup(self.directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone", database_schema="", default_model=ANSWER_MODEL,
            model_routes=[
                InferenceRoute(alias=ENTRY_MODEL, model=ENTRY_MODEL, transport="litellm"),
                InferenceRoute(alias=ANSWER_MODEL, model=ANSWER_MODEL, transport="litellm"),
                InferenceRoute(alias=OVERRIDE_MODEL, model=OVERRIDE_MODEL, transport="litellm"),
            ],
        )
        self.settings.provision_models((ENTRY_MODEL, ANSWER_MODEL, OVERRIDE_MODEL))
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

    async def publish(self, definition):
        from taskonaut.agent_graph_models import AgentGraphDraft

        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            draft = await db.get(AgentGraphDraft, definition.id)
            expected = draft.version if draft is not None else 0
            draft = await self.graphs.save(definition, expected, actor, transaction=db)
            return await self.graphs.publish(definition.id, draft.version, actor, transaction=db)

    async def admit(self, definition, *, turn_id="root", entry_override=OVERRIDE_MODEL):
        publication = await self.publish(definition)
        async with self.database.sessions.begin() as db:
            turn = Turn(
                id=turn_id, session_id="session", actor_id="actor", model=entry_override,
                status="queued", request_key=turn_id, request_fingerprint=turn_id,
                prompt=self.security.seal("root prompt sentinel"), workflow_id=f"turn-{turn_id}",
                connections="[]",
            )
            db.add(turn)
            await db.flush()
            session = await db.get(Session, "session")
            session.active_turn = turn_id
            actor = await db.get(User, "actor")
            revision, effective, entry = await self.graphs.resolve(
                db, actor, "session", publication.graph,
                ModelSelection(model=entry_override),
            )
            await self.graphs.admit(db, turn, revision, effective, entry_node_id=entry)
            binding, _ = await self.graphs.binding(db, turn_id)
            scope = RunScope("session", turn_id, "actor", entry_override,
                             visibility="private", surface="web", graph=binding)
            admission = await db.get(AgentGraphAdmission, turn_id)
            policy = GraphAuthorityPolicy(
                models=(OVERRIDE_MODEL, ANSWER_MODEL), tools=(), grants=(),
                capability_pins=self.graphs.capability_pins(()),
                deadline=min(datetime.fromisoformat(admission.deadline),
                             datetime.now(UTC) + timedelta(minutes=30)),
                visits=8, transitions=8, model_steps=8, inference_requests=8,
                tool_calls=8, output_bytes=262144,
            )
            authority = await self.graphs.admit_root_authority(db, admission, scope, policy)
            turn.status = "running"
        return replace(scope, authority_id=authority.id), publication

    async def prepare(self):
        return await self.database.prepare("root")

    async def settle(self, prepared):
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=prepared.scope.conversation_id),
        ).decode()
        return await self.graphs.complete(
            prepared.scope,
            NodeResult(outcome="done", summary="Triage complete.", data={"note": "one"}),
            conversation, self.objects,
        )

    async def stored_preparation(self):
        async with self.database.sessions() as db:
            turn = await db.get(Turn, "root")
        return TypeAdapter(PreparedTurn).validate_json(self.security.unseal(turn.preparation))

    async def event_count(self):
        async with self.database.sessions() as db:
            return await db.scalar(select(func.count()).select_from(Event).where(
                Event.turn_id == "root",
            ))

    async def test_transition_prepares_the_current_visit_model_and_binding(self):
        _scope, publication = await self.admit(two_node_graph())
        first = await self.prepare()
        self.assertEqual((first.scope.graph.visit, first.scope.graph.node_id), (1, "triage"))
        self.assertEqual(first.scope.model, OVERRIDE_MODEL)
        self.assertEqual(first.graph_node.id, "triage")
        self.assertEqual(publication.definition.node("triage").selection.model, ENTRY_MODEL)
        self.assertFalse(await self.settle(first))

        # The reported failure: a previous visit's scope cannot authorize a
        # cursor that already advanced.
        async with self.database.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.authorize(db, first.scope)

        advanced = await self.prepare()
        self.assertEqual((advanced.scope.graph.visit, advanced.scope.graph.node_id), (2, "answer"))
        self.assertEqual(advanced.scope.model, ANSWER_MODEL)
        self.assertEqual(advanced.graph_node.id, "answer")
        async with self.database.sessions() as db:
            node = await self.graphs.authorize(db, advanced.scope)
        self.assertEqual(node.id, "answer")

        async with self.database.sessions() as db:
            admission = await db.get(AgentGraphAdmission, "root")
        manifest = AgentGraphDefinition.model_validate_json(admission.manifest)
        self.assertEqual(manifest.node("triage").selection.model, OVERRIDE_MODEL)
        self.assertEqual(manifest.node("answer").selection.model, ANSWER_MODEL)
        routes = json.loads(admission.routes)
        self.assertEqual(routes["triage"], json.loads(json.dumps(
            self.settings.route_for(OVERRIDE_MODEL).authority_identity)))
        self.assertEqual(routes["answer"], json.loads(json.dumps(
            self.settings.route_for(ANSWER_MODEL).authority_identity)))
        self.assertEqual(advanced.scope.graph.selection.model, ANSWER_MODEL)

    async def test_same_visit_preparation_is_replayed_unchanged(self):
        await self.admit(two_node_graph())
        first = await self.prepare()
        stored = await self.stored_preparation()
        events = await self.event_count()
        again = await self.prepare()
        self.assertEqual(again, first)
        self.assertEqual(await self.stored_preparation(), stored)
        self.assertEqual(await self.event_count(), events)

    async def test_decision_visit_sends_only_the_original_request_after_an_agent_handoff(self):
        self.settings.model_routes = [
            InferenceRoute(alias=alias, model=alias, transport="litellm",
                           protocol="decisions" if alias == ANSWER_MODEL else "responses")
            for alias in (ENTRY_MODEL, ANSWER_MODEL, OVERRIDE_MODEL)
        ]
        self.settings.provision_models((ENTRY_MODEL, ANSWER_MODEL, OVERRIDE_MODEL))
        self.database.product_inference = SimpleNamespace(decision_bound=lambda route: route.decision_bound)
        first = two_node_graph()
        choice = DecisionNode(
            id="answer", label="Classify", selection=ModelSelection(model=ANSWER_MODEL),
            choices={"billing": "Invoices", "technical": "Failures"}, outcomes=("billing", "technical"),
            limits=first.node("answer").limits,
        )
        definition = AgentGraphDefinition.model_validate({
            **first.model_dump(), "nodes": (first.node("triage"), choice),
            "edges": (
                first.edges[0],
                *(AgentEdge(id=outcome, source_node_id=choice.id, on_outcome=outcome, target_node_id=None)
                  for outcome in choice.outcomes),
            ),
        })
        await self.admit(definition)
        self.assertFalse(await self.settle(await self.prepare()))
        prepared = await self.graphs.begin(await self.prepare(), self.objects)
        self.assertEqual(prepared.graph_node, choice)
        self.assertEqual(prepared.prompt, "root prompt sentinel")

    async def test_transitioned_visit_preparation_is_replayed_unchanged(self):
        await self.admit(two_node_graph())
        self.assertFalse(await self.settle(await self.prepare()))
        advanced = await self.prepare()
        stored = await self.stored_preparation()
        events = await self.event_count()

        # The rebuilt visit-2 preparation is what a retry returns, byte for
        # byte, and the reader still leaves the persisted visit-1 checkpoint to
        # begin's dispatch activity.
        again = await self.prepare()
        self.assertEqual((again.scope.graph.visit, again.scope.graph.node_id), (2, "answer"))
        self.assertEqual(again, advanced)
        self.assertEqual((stored.scope.graph.visit, stored.scope.model), (1, OVERRIDE_MODEL))
        self.assertEqual(await self.stored_preparation(), stored)
        self.assertEqual(await self.event_count(), events)

    async def test_transition_does_not_replay_the_previous_deferred_result(self):
        await self.admit(two_node_graph())
        pending = {"calls": {}, "approvals": {}}
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.deferred_results = self.security.seal(json.dumps(pending))
        first = await self.prepare()
        self.assertEqual(first.deferred_results, pending)
        self.assertFalse(await self.settle(first))

        advanced = await self.prepare()
        self.assertIsNone(advanced.deferred_results)
        async with self.database.sessions() as db:
            turn = await db.get(Turn, "root")
            self.assertIsNone(turn.deferred_results)

        resumed = await self.graphs.begin(advanced, self.objects)
        self.assertIsNone(resumed.deferred_results)
        self.assertEqual(resumed.graph_node.id, "answer")
        self.assertEqual((resumed.scope.graph.visit, resumed.scope.model), (2, ANSWER_MODEL))
        # Only begin's dispatch activity persists the dispatched preparation; the
        # preparation reader must not rewrite the saved checkpoint first.
        persisted = await self.stored_preparation()
        self.assertEqual((persisted.scope.graph.visit, persisted.scope.model), (1, OVERRIDE_MODEL))

    async def test_mutated_or_stale_scope_still_fails_authority(self):
        await self.admit(two_node_graph())
        first = await self.prepare()
        await self.settle(first)
        advanced = await self.prepare()
        async with self.database.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.authorize(db, replace(advanced.scope, model=OVERRIDE_MODEL))
            with self.assertRaises(PermissionError):
                await self.graphs.authorize(db, replace(advanced.scope, graph=first.scope.graph))
            with self.assertRaises(PermissionError):
                await self.graphs.authorize(db, replace(
                    advanced.scope,
                    graph=advanced.scope.graph.model_copy(update={"node_id": "triage"}),
                ))


if __name__ == "__main__":
    unittest.main()
