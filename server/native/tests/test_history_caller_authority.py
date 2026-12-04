"""Foreign Temporal callers must not mutate prepare or history state.

The authoritative workflow identity is checked before Session.revision and
before a history segment is written. Real Database.prepare and the canonical
load_history_checkpoint activity are exercised; only the activity context is
patched.
"""

from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_graph_evidence_gate as evidence_module
from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import func, select
from temporalio.exceptions import ApplicationError

from taskonaut.activities import prepare_turn
from taskonaut.history_handoff import AgentCheckpoint, load_history_checkpoint, save_history_checkpoint
from taskonaut.models import Event, Session, Turn


class CallerAuthorityTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.harness = evidence_module.EvidenceGateTests(methodName="runTest")
        await self.harness.asyncSetUp()
        self.addAsyncCleanup(self.harness.asyncTearDown)
        self.database = self.harness.database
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
        return saved.reference

    async def test_foreign_prepare_does_not_touch_session_revision(self):
        await self.harness.admitted()
        async with self.database.sessions() as db:
            before = (await db.get(Session, "session")).revision
        info = SimpleNamespace(workflow_id="taskonaut-root-visit:run:999", workflow_run_id="run")
        with patch("temporalio.activity.info", return_value=info), self.assertRaises(PermissionError):
            await self.database.prepare("run", root_visit=2)
        async with self.database.sessions() as db:
            after = (await db.get(Session, "session")).revision
        self.assertEqual(after, before)

    async def test_wrong_parent_with_correct_workflow_does_not_touch_session_revision(self):
        await self.harness.admitted()
        async with self.database.sessions() as db:
            before = (await db.get(Session, "session")).revision
        correct = SimpleNamespace(workflow_id="taskonaut-root-visit:run:2", workflow_run_id="run")
        with patch("temporalio.activity.info", return_value=correct), \
                self.assertRaises(PermissionError):
            await self.database.prepare(
                "run", root_visit=2, parent_workflow_id="foreign-parent", check_caller=True,
            )
        async with self.database.sessions() as db:
            after = (await db.get(Session, "session")).revision
        self.assertEqual(after, before)

    async def test_wrong_parent_with_correct_workflow_does_not_write_segment(self):
        await self.harness.admitted()
        _start, review_a, _review_b = await self.harness.reviews_ready(None)
        reference = await self.save(review_a)
        child_turn = review_a.scope.turn_id
        async with self.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == child_turn,
            ))
        correct = SimpleNamespace(workflow_id="taskonaut-root-visit:run:2", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=self.runtime()), \
                patch("temporalio.activity.info", return_value=correct), self.assertRaises(PermissionError):
            await load_history_checkpoint(
                "run", reference, parent_workflow_id="foreign-parent", check_caller=True,
            )
        async with self.database.sessions() as db:
            after = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == child_turn,
            ))
        self.assertEqual(after, before)

    async def test_root_workflow_cannot_load_a_nested_invocation_checkpoint(self):
        await self.harness.admitted()
        start = await self.harness.prepare(1)
        async with self.database.sessions() as db:
            root = await db.get(Turn, "run")
        forged = AgentCheckpoint(
            prepared=replace(
                start,
                scope=replace(
                    start.scope,
                    graph=start.scope.graph.model_copy(update={"invocation_id": "a" * 64}),
                ),
            ),
            conversation=ConversationTypeAdapter.dump_json(
                Conversation(conversation_id=start.scope.conversation_id),
            ).decode(),
            workspace=None, run_step=0, output_retries_used=0,
        )
        reference = await self.objects.put(TypeAdapter(AgentCheckpoint).dump_json(forged))
        async with self.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == "run",
            ))
        root_info = SimpleNamespace(workflow_id=root.workflow_id, workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=self.runtime()), \
                patch("temporalio.activity.info", return_value=root_info), self.assertRaises(PermissionError):
            await load_history_checkpoint(
                "run", reference, parent_workflow_id=None, check_caller=True,
            )
        async with self.database.sessions() as db:
            after = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == "run",
            ))
        self.assertEqual(after, before)

    async def test_old_form_prepare_activity_does_not_touch_session_revision(self):
        await self.harness.admitted()
        async with self.database.sessions() as db:
            before = (await db.get(Session, "session")).revision
        foreign = SimpleNamespace(workflow_id="foreign-workflow", workflow_run_id="run")
        with patch("temporalio.activity.info", return_value=foreign), \
                patch("taskonaut.activities.current", return_value=self.runtime()), \
                self.assertRaises((PermissionError, ApplicationError)):
            await prepare_turn("run")
        async with self.database.sessions() as db:
            after = (await db.get(Session, "session")).revision
        self.assertEqual(after, before)

    async def test_old_form_prepare_with_correct_child_id_and_no_parent_refuses(self):
        await self.harness.admitted()
        async with self.database.sessions() as db:
            before = (await db.get(Session, "session")).revision
        own_child = SimpleNamespace(workflow_id="taskonaut-root-visit:run:2", workflow_run_id="run")
        with patch("temporalio.activity.info", return_value=own_child), \
                patch("taskonaut.activities.current", return_value=self.runtime()), \
                self.assertRaises((PermissionError, ApplicationError)):
            await prepare_turn("run")
        async with self.database.sessions() as db:
            after = (await db.get(Session, "session")).revision
        self.assertEqual(after, before)

    async def test_old_root_visit_checkpoint_resumes_with_saved_binding(self):
        await self.harness.admitted()
        start = await self.harness.prepare(1)
        async with self.database.sessions() as db:
            root = await db.get(Turn, "run")
        old = replace(start, scope=replace(start.scope, caller_workflow_id=None))
        reference = await self.save(old)
        child_turn = old.scope.turn_id
        async with self.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == child_turn,
            ))
        visited = SimpleNamespace(workflow_id="taskonaut-root-visit:run:1", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=self.runtime()), \
                patch("temporalio.activity.info", return_value=visited):
            loaded = await load_history_checkpoint(
                "run", reference, parent_workflow_id=root.workflow_id, check_caller=True,
            )
            with self.assertRaises(PermissionError):
                await load_history_checkpoint(
                    "run", reference, parent_workflow_id="foreign-parent", check_caller=True,
                )
        self.assertEqual(loaded.prepared.scope.graph, old.scope.graph)
        async with self.database.sessions() as db:
            after = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == child_turn,
            ))
        self.assertEqual(after, before + 1)

    async def test_foreign_load_does_not_write_history_segment(self):
        await self.harness.admitted()
        _start, review_a, _review_b = await self.harness.reviews_ready(None)
        reference = await self.save(review_a)
        child_turn = review_a.scope.turn_id
        async with self.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == child_turn,
            ))

        foreign = SimpleNamespace(workflow_id="taskonaut-root-visit:run:999", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=self.runtime()), \
                patch("temporalio.activity.info", return_value=foreign), self.assertRaises(PermissionError):
            await load_history_checkpoint("run", reference)
        async with self.database.sessions() as db:
            after = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == child_turn,
            ))
        self.assertEqual(after, before)

        correct = SimpleNamespace(workflow_id="taskonaut-root-visit:run:2", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=self.runtime()), \
                patch("temporalio.activity.info", return_value=correct):
            loaded = await load_history_checkpoint("run", reference)
        self.assertEqual((loaded.prepared.scope.session_id, loaded.prepared.scope.turn_id),
                         (review_a.scope.session_id, review_a.scope.turn_id))
        async with self.database.sessions() as db:
            after_valid = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == child_turn,
            ))
        self.assertEqual(after_valid, before + 1)

    async def test_foreign_invocation_load_does_not_write_history_segment(self):
        await self.harness.admitted()
        start = await self.harness.prepare(1)
        forged = AgentCheckpoint(
            prepared=replace(
                start,
                scope=replace(
                    start.scope,
                    graph=start.scope.graph.model_copy(update={"invocation_id": "a" * 64}),
                ),
            ),
            conversation=ConversationTypeAdapter.dump_json(
                Conversation(conversation_id=start.scope.conversation_id),
            ).decode(),
            workspace=None, run_step=0, output_retries_used=0,
        )
        reference = await self.objects.put(TypeAdapter(AgentCheckpoint).dump_json(forged))
        async with self.database.sessions() as db:
            before = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == "run",
            ))
        foreign = SimpleNamespace(workflow_id="taskonaut-subworkflow:run:" + "b" * 64, workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=self.runtime()), \
                patch("temporalio.activity.info", return_value=foreign), self.assertRaises(PermissionError):
            await load_history_checkpoint("run", reference)
        async with self.database.sessions() as db:
            after = await db.scalar(select(func.count()).select_from(Event).where(
                Event.kind == "history_segment", Event.turn_id == "run",
            ))
        self.assertEqual(after, before)
