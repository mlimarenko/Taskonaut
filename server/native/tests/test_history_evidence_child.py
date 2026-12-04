"""Continue-as-new must carry the persisted evidence child scope, not the root id.

The canonical history save stores the child PreparedTurn of a review visit. The
coordinator restarts with the original root turn id and the saved handoff; the
load activity must return that exact child scope, receipt and budget lineage.
A foreign root, visit or identity is refused.
"""

from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_graph_evidence_gate as evidence_module
from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import select

from taskonaut.agent_graph_evidence_session import evidence_session
from taskonaut.agent_graph_models import AgentGraphVisit
from taskonaut.history_handoff import AgentCheckpoint, load_history_checkpoint, save_history_checkpoint
from taskonaut.models import Event


class EvidenceChildHistoryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.harness = evidence_module.EvidenceGateTests(methodName="runTest")
        await self.harness.asyncSetUp()
        self.addAsyncCleanup(self.harness.asyncTearDown)
        self.database = self.harness.database
        self.graphs = self.harness.graphs
        self.security = self.harness.security
        self.objects = self.harness.objects

    def runtime(self):
        return SimpleNamespace(
            database=self.database, security=self.security, objects=self.objects,
            product_inference=None,
        )

    async def save(self, prepared):
        checkpoint = AgentCheckpoint(
            prepared=prepared,
            conversation=ConversationTypeAdapter.dump_json(
                Conversation(conversation_id=prepared.scope.conversation_id),
            ).decode(),
            workspace=None, run_step=0, output_retries_used=0,
        )
        with patch("taskonaut.runtime.current", return_value=self.runtime()):
            saved = await save_history_checkpoint(checkpoint)
        self.assertIsNotNone(saved.reference)
        return checkpoint, saved.reference

    async def load(self, turn_id, reference, workflow_id=None):
        info = SimpleNamespace(
            workflow_id=workflow_id or f"taskonaut-root-visit:{turn_id}:1",
            workflow_run_id="run",
        )
        with patch("taskonaut.runtime.current", return_value=self.runtime()), \
                patch("temporalio.activity.info", return_value=info):
            return await load_history_checkpoint(turn_id, reference)

    async def test_evidence_child_survives_continue_as_new_and_forgeries_are_refused(self):
        await self.harness.admitted()
        _start, review_a, _review_b = await self.harness.reviews_ready(None)
        checkpoint, reference = await self.save(review_a)
        workflow_id = f"taskonaut-root-visit:run:{review_a.scope.graph.visit}"

        loaded = await self.load("run", reference, workflow_id)
        self.assertEqual(loaded.prepared.scope, replace(review_a.scope, history_segment=1))
        self.assertEqual(loaded.prepared.scope.turn_id, review_a.scope.turn_id)
        self.assertNotEqual(loaded.prepared.scope.turn_id, "run")
        self.assertEqual(loaded.prepared.scope.graph, review_a.scope.graph)
        self.assertEqual(loaded.prepared.scope.authority_id, review_a.scope.authority_id)
        self.assertEqual((loaded.run_step, loaded.output_retries_used), (0, 0))
        async with self.database.sessions() as db:
            visit = await db.get(AgentGraphVisit, ("run", review_a.scope.graph.visit))
            receipt = await evidence_session(db, self.database, visit)
        self.assertEqual(
            (receipt.child_session_id, receipt.child_turn_id),
            (loaded.prepared.scope.session_id, loaded.prepared.scope.turn_id),
        )

        # A real second rollover advances again and records a distinct segment.
        _checkpoint, second_reference = await self.save(loaded.prepared)
        loaded_again = await self.load("run", second_reference, workflow_id)
        self.assertEqual(loaded_again.prepared.scope.history_segment, 2)
        self.assertEqual(
            replace(loaded_again.prepared.scope, history_segment=1), loaded.prepared.scope,
        )
        async with self.database.sessions() as db:
            identities = list(await db.scalars(select(Event.identity).where(
                Event.kind == "history_segment", Event.turn_id == review_a.scope.turn_id,
            )))
        self.assertEqual(len(set(identities)), 2)

        # A valid checkpoint for another root is refused.
        with self.assertRaises(PermissionError):
            await self.load("other-root", reference, workflow_id)

        # A foreign visit on the same persisted child identity is refused.
        forged_visit = replace(
            checkpoint,
            prepared=replace(
                checkpoint.prepared,
                scope=replace(
                    checkpoint.prepared.scope,
                    graph=checkpoint.prepared.scope.graph.model_copy(
                        update={"visit": checkpoint.prepared.scope.graph.visit + 1},
                    ),
                ),
            ),
        )
        forged_reference = await self.objects.put(TypeAdapter(AgentCheckpoint).dump_json(forged_visit))
        with self.assertRaises(PermissionError):
            await self.load("run", forged_reference, workflow_id)

        # A foreign child session on the same turn id is refused.
        forged_session = replace(
            checkpoint,
            prepared=replace(
                checkpoint.prepared,
                scope=replace(checkpoint.prepared.scope, session_id="foreign-session"),
            ),
        )
        forged_reference = await self.objects.put(TypeAdapter(AgentCheckpoint).dump_json(forged_session))
        with self.assertRaises(PermissionError):
            await self.load("run", forged_reference, workflow_id)
