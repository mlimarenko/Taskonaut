from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_graph_evidence_gate as evidence_module
from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import select, text
from temporalio.exceptions import ApplicationError
from test_graph_root_visit_preparation import (
    OVERRIDE_MODEL,
    PEER_MODEL,
    RootVisitFixture,
)
from test_subworkflows import SubworkflowFixture, agent_graph, root_graph, subworkflow_node

from taskonaut.agent_graph_models import AgentGraphVisit
from taskonaut.agent_graph_service import GraphBudgetExceeded
from taskonaut.contracts import PreparedTurn
from taskonaut.history_handoff import AgentCheckpoint
from taskonaut.maintenance_workspace import (
    CAPTURE_BEGIN,
    CHECKPOINT_KIND,
    maintenance_boundary,
    preserve,
    resume,
)
from taskonaut.models import Event, Turn
from taskonaut.product_drain import PLANNED_PREFIX, ProductDrainError, ProductDrainService, drain_checkpoint
from taskonaut.product_drain_models import ProductDrainReceipt, ProductDrainState


class RootVisitMaintenanceTests(RootVisitFixture):
    async def test_planned_drain_rejects_admission_without_parking_active_turn(self):
        await self.admit()
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.workflow_id = "taskonaut-turn-root"
            db.add(ProductDrainState(id=1, generation=4, paused=True, request_key=PLANNED_PREFIX + "intent"))
        service = ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )
        async with self.database.sessions.begin() as db:
            self.assertFalse(await service.admit(db))
        decision = await service.checkpoint(
            "root", workflow_id="taskonaut-turn-root", workflow_run_id="run", boundary="before_prepare",
        )
        self.assertFalse(decision.paused)
        async with self.database.sessions() as db:
            state = await db.get(ProductDrainState, 1)
            counts = await service._counts(db, state)
            self.assertEqual((counts["parked"], counts["unsafe_turns"]), (0, 1))
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])

    async def test_planned_drain_allows_only_verified_deferred_waiting_park(self):
        await self.admit()
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.workflow_id = "taskonaut-turn-root"
            turn.status = "waiting"
            turn.result_accepted = True
            turn.conversation = "saved conversation"
            db.add(ProductDrainState(id=1, generation=5, paused=True, request_key=PLANNED_PREFIX + "intent"))
        service = ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )
        async with self.database.engine.begin() as connection:
            await connection.execute(text("CREATE TABLE pg_stat_activity (pid INTEGER, backend_start TEXT)"))
        status = await service.status()
        self.assertEqual((status["state"], status["counts"]["unsafe_turns"]), ("draining", 1))
        await service.park_deferred(
            "root", 5, workflow_id="taskonaut-turn-root", workflow_run_id="run",
        )
        status = await service.status()
        self.assertEqual(
            (status["state"], status["counts"]["parked"], status["counts"]["deferred"],
             status["counts"]["unsafe_turns"]),
            ("drained", 1, 1, 0),
        )
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "root")).status = "running"
        status = await service.status()
        self.assertEqual((status["state"], status["counts"]["parked"], status["counts"]["deferred"]),
                         ("draining", 1, 0))

    async def test_real_graph_next_visit_maintenance_boundaries(self):
        await self.admit()
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.workflow_id = "taskonaut-turn-root"
            db.add(ProductDrainState(id=1, generation=1, paused=False))
        entry = await self.prepare(1)
        self.assertEqual(entry.scope.model, OVERRIDE_MODEL)
        self.assertFalse(await self.settle(entry, outcome="fan"))
        frontier = await self.graphs.frontier("root", self.objects)
        self.assertIn(2, frontier.ready_visits)
        peer = await self.prepare(2)
        self.assertEqual(peer.scope.model, PEER_MODEL)
        await self.database.authorize_scope(peer.scope)
        service = ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )
        runtime = SimpleNamespace(product_drain=service, database=self.database, security=self.security)
        info = SimpleNamespace(workflow_id="taskonaut-root-visit:root:2", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            self.assertFalse((await drain_checkpoint("root", "before_prepare")).paused)
            self.assertFalse((await maintenance_boundary("root", "node", peer.scope)).paused)
            for scope in (entry.scope, replace(peer.scope, model=OVERRIDE_MODEL)):
                with self.assertRaises(PermissionError):
                    await maintenance_boundary("root", "node", scope)
            info.workflow_id = "taskonaut-root-visit:root:1"
            with self.assertRaises(ProductDrainError):
                await drain_checkpoint("root", "before_prepare")
            with self.assertRaises(ApplicationError):
                await maintenance_boundary("root", "node", entry.scope)
            info.workflow_id = "taskonaut-root-visit:root:999"
            with self.assertRaises(ProductDrainError):
                await drain_checkpoint("root", "before_prepare")
            info.workflow_id = "taskonaut-root-visit:root:2"
            async with self.database.sessions.begin() as db:
                state = await db.get(ProductDrainState, 1)
                state.generation, state.paused = 2, True
            self.assertTrue((await drain_checkpoint("root", "before_prepare")).paused)
            self.assertTrue((await maintenance_boundary("root", "node", peer.scope)).paused)
            async with self.database.sessions() as db:
                self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])
            info.workflow_id = "taskonaut-turn-root"
            self.assertTrue((await drain_checkpoint("root", "root_frontier")).paused)
            async with self.database.sessions() as db:
                receipt = await db.get(ProductDrainReceipt, ("root", 2))
                self.assertEqual(receipt.phase, "parked")
            info.workflow_id = "taskonaut-root-visit:root:2"
            with self.assertRaises(ProductDrainError):
                await drain_checkpoint("root", "before_prepare")
            with self.assertRaises(ApplicationError):
                await maintenance_boundary("root", "node", peer.scope)

    async def test_parent_observation_does_not_create_receipt(self):
        await self.admit()
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.workflow_id = "taskonaut-turn-root"
            db.add(ProductDrainState(id=1, generation=4, paused=True))
        service = ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )
        runtime = SimpleNamespace(product_drain=service, database=self.database, security=self.security)
        info = SimpleNamespace(workflow_id="taskonaut-turn-root", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            decision = await drain_checkpoint("root", "root_frontier", True)
            self.assertTrue(decision.paused)
            async with self.database.sessions() as db:
                state = await db.get(ProductDrainState, 1)
                counts = await service._counts(db, state)
                self.assertEqual((counts["parked"], counts["unsafe_turns"]), (0, 1))
                self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])
            await drain_checkpoint("root", "root_frontier")
            async with self.database.sessions() as db:
                state = await db.get(ProductDrainState, 1)
                counts = await service._counts(db, state)
                self.assertEqual((counts["parked"], counts["unsafe_turns"]), (1, 0))
                receipt = await db.get(ProductDrainReceipt, ("root", 4))
                self.assertEqual((receipt.workflow_id, receipt.boundary, receipt.phase),
                                 ("taskonaut-turn-root", "root_frontier", "parked"))

    def service(self):
        return ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )

    def runtime(self, service):
        return SimpleNamespace(
            product_drain=service, database=self.database, security=self.security,
            objects=self.objects, product=None, product_inference=None, settings=self.settings,
        )

    async def test_planned_pause_parent_boundary_does_not_park_but_keeps_authorization(self):
        await self.admit()
        entry = await self.prepare(1)
        await self.database.authorize_scope(entry.scope)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.workflow_id = "taskonaut-turn-root"
            turn.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(entry))
            db.add(ProductDrainState(id=1, generation=7, paused=True, request_key=PLANNED_PREFIX + "intent"))
        service = self.service()
        info = SimpleNamespace(workflow_id="taskonaut-turn-root", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=self.runtime(service)), \
                patch("temporalio.activity.info", return_value=info):
            # The prepared scope must still pass the live authorization check.
            async with self.database.sessions.begin() as db:
                turn = await db.get(Turn, "root")
                stored = turn.preparation
                turn.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(
                    replace(entry, scope=replace(entry.scope, model=PEER_MODEL)),
                ))
            try:
                with self.assertRaises(PermissionError):
                    await maintenance_boundary("root", "native_node:9")
            finally:
                async with self.database.sessions.begin() as db:
                    (await db.get(Turn, "root")).preparation = stored
            decision = await maintenance_boundary("root", "native_node:9")
            self.assertEqual((decision.generation, decision.paused), (7, False))
            async with self.database.sessions() as db:
                self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])
            async with self.database.sessions.begin() as db:
                state = await db.get(ProductDrainState, 1)
                state.generation, state.request_key = 8, "maintenance"
            decision = await maintenance_boundary("root", "native_node:9")
            self.assertEqual((decision.generation, decision.paused), (8, True))
            async with self.database.sessions() as db:
                receipt = await db.get(ProductDrainReceipt, ("root", 8))
                self.assertEqual(
                    (receipt.workflow_id, receipt.workflow_run_id, receipt.boundary, receipt.phase),
                    ("taskonaut-turn-root", "run", "native_node:9", "blocked"),
                )

    async def test_planned_pause_parent_boundary_does_not_extend_deadline(self):
        await self.admit()
        entry = await self.prepare(1)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.workflow_id = "taskonaut-turn-root"
            turn.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(entry))
            visit = await db.get(AgentGraphVisit, ("root", 1))
            visit.started_at = "2000-01-01T00:00:00+00:00"
            db.add(ProductDrainState(id=1, generation=3, paused=True, request_key=PLANNED_PREFIX + "intent"))
        service = self.service()
        info = SimpleNamespace(workflow_id="taskonaut-turn-root", workflow_run_id="run")
        with (patch("taskonaut.runtime.current", return_value=self.runtime(service)),
              patch("temporalio.activity.info", return_value=info),
              self.assertRaises(GraphBudgetExceeded)):
            await maintenance_boundary("root", "native_node:9")
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])

    async def test_planned_pause_root_visit_boundary_does_not_park(self):
        await self.admit()
        async with self.database.sessions.begin() as db:
            db.add(ProductDrainState(id=1, generation=1, paused=False))
        entry = await self.prepare(1)
        self.assertFalse(await self.settle(entry, outcome="fan"))
        frontier = await self.graphs.frontier("root", self.objects)
        self.assertIn(2, frontier.ready_visits)
        peer = await self.prepare(2)
        await self.database.authorize_scope(peer.scope)
        async with self.database.sessions.begin() as db:
            state = await db.get(ProductDrainState, 1)
            state.generation, state.paused = 6, True
            state.request_key = PLANNED_PREFIX + "intent"
        service = self.service()
        info = SimpleNamespace(workflow_id="taskonaut-root-visit:root:2", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=self.runtime(service)), \
                patch("temporalio.activity.info", return_value=info):
            decision = await maintenance_boundary("root", "node", peer.scope)
            self.assertEqual((decision.generation, decision.paused), (6, False))
            with self.assertRaises(PermissionError):
                await maintenance_boundary("root", "node", replace(peer.scope, model=OVERRIDE_MODEL))
            async with self.database.sessions() as db:
                self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])
            async with self.database.sessions.begin() as db:
                state = await db.get(ProductDrainState, 1)
                state.generation, state.request_key = 7, "maintenance"
            decision = await maintenance_boundary("root", "node", peer.scope)
            self.assertEqual((decision.generation, decision.paused), (7, True))
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])

    async def test_planned_pause_preserve_race_does_not_park_and_ordinary_pause_still_parks(self):
        await self.admit()
        entry = await self.prepare(1)
        await self.database.authorize_scope(entry.scope)
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=entry.scope.conversation_id),
        ).decode()
        checkpoint = AgentCheckpoint(
            prepared=entry, conversation=conversation, workspace=None,
            run_step=0, output_retries_used=0,
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.workflow_id = "taskonaut-turn-root"
            turn.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(entry))
            db.add(ProductDrainState(id=1, generation=9, paused=True, request_key=PLANNED_PREFIX + "intent"))
        service = self.service()
        with patch("taskonaut.runtime.current", return_value=self.runtime(service)):
            saved = await preserve(
                self.runtime(service), checkpoint,
                workflow_id="taskonaut-turn-root", workflow_run_id="run", boundary="native_node:9",
            )
        self.assertIsNone(saved.reference)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.scalar(select(Event.id).where(
                Event.kind.in_([CAPTURE_BEGIN, CHECKPOINT_KIND]),
            )))
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])
        async with self.database.sessions.begin() as db:
            state = await db.get(ProductDrainState, 1)
            state.generation, state.request_key = 10, "maintenance"
        with patch("taskonaut.runtime.current", return_value=self.runtime(service)):
            saved = await preserve(
                self.runtime(service), checkpoint,
                workflow_id="taskonaut-turn-root", workflow_run_id="run", boundary="native_node:9",
            )
        self.assertIsNotNone(saved.reference)
        async with self.database.sessions() as db:
            receipt = await db.get(ProductDrainReceipt, ("root", 10))
            self.assertEqual(
                (receipt.workflow_id, receipt.boundary, receipt.phase),
                ("taskonaut-turn-root", "native_node:9", "parked"),
            )
            self.assertIsNotNone(await db.scalar(select(Event.id).where(Event.kind == CHECKPOINT_KIND)))

    async def test_planned_pause_resume_restores_without_parking_again(self):
        await self.admit()
        entry = await self.prepare(1)
        await self.database.authorize_scope(entry.scope)
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=entry.scope.conversation_id),
        ).decode()
        checkpoint = AgentCheckpoint(
            prepared=entry, conversation=conversation, workspace=None,
            run_step=0, output_retries_used=0,
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "root")
            turn.workflow_id = "taskonaut-turn-root"
            turn.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(entry))
            db.add(ProductDrainState(id=1, generation=1, paused=True, request_key="maintenance"))
        service = self.service()
        runtime = self.runtime(service)
        with patch("taskonaut.runtime.current", return_value=runtime):
            saved = await preserve(
                runtime, checkpoint,
                workflow_id="taskonaut-turn-root", workflow_run_id="run", boundary="native_node:9",
            )
        self.assertIsNotNone(saved.reference)
        async with self.database.sessions.begin() as db:
            state = await db.get(ProductDrainState, 1)
            state.generation, state.request_key = 2, PLANNED_PREFIX + "intent"
        with patch("taskonaut.runtime.current", return_value=runtime):
            resumed = await resume(
                runtime, "root", saved.reference,
                workflow_id="taskonaut-turn-root", workflow_run_id="run2", previous_run_id="run",
            )
            repeated = await resume(
                runtime, "root", saved.reference,
                workflow_id="taskonaut-turn-root", workflow_run_id="run2", previous_run_id="run",
            )
        self.assertEqual((resumed.generation, resumed.paused), (2, False))
        self.assertIsNotNone(resumed.checkpoint)
        self.assertEqual((repeated.generation, repeated.paused), (2, False))
        async with self.database.sessions() as db:
            receipt = await db.get(ProductDrainReceipt, ("root", 1))
            self.assertEqual((receipt.phase, receipt.workflow_run_id, receipt.resumed_generation),
                             ("parked", "run2", 2))
            self.assertIsNone(await db.get(ProductDrainReceipt, ("root", 2)))


class EvidencePlannedPauseMaintenanceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.harness = evidence_module.EvidenceGateTests(methodName="runTest")
        await self.harness.asyncSetUp()
        self.addAsyncCleanup(self.harness.asyncTearDown)
        self.database = self.harness.database
        self.graphs = self.harness.graphs
        self.security = self.harness.security

    async def boundary(self, service, scope, info):
        runtime = SimpleNamespace(
            product_drain=service, database=self.database, security=self.security,
            objects=self.harness.objects, product=None, product_inference=None,
            settings=self.harness.settings,
        )
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            return await maintenance_boundary("run", "node", scope)

    async def test_planned_pause_evidence_boundary_does_not_park_or_bypass_authority(self):
        await self.harness.admitted()
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, "run")
            root.workflow_id = "taskonaut-turn-run"
            db.add(ProductDrainState(id=1, generation=4, paused=True, request_key=PLANNED_PREFIX + "intent"))
        _start, review, other = await self.harness.reviews_ready(None)
        service = ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )
        info = SimpleNamespace(workflow_id="taskonaut-root-visit:run:2", workflow_run_id="run")
        decision = await self.boundary(service, review.scope, info)
        self.assertEqual((decision.generation, decision.paused), (4, False))
        with self.assertRaises(PermissionError):
            await self.boundary(service, replace(review.scope, session_id=other.scope.session_id), info)
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])
        async with self.database.sessions.begin() as db:
            state = await db.get(ProductDrainState, 1)
            state.generation, state.request_key = 5, "maintenance"
        decision = await self.boundary(service, review.scope, info)
        self.assertEqual((decision.generation, decision.paused), (5, True))
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])


class SubworkflowPlannedPauseMaintenanceTests(SubworkflowFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.database.sessions.begin() as db:
            db.add(ProductDrainState(
                id=1, generation=3, paused=True, request_key=PLANNED_PREFIX + "intent",
            ))

    async def test_planned_pause_subworkflow_child_boundary_does_not_park(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2,
            )),
        )
        await self.plan(scope)
        invocation, = await self.invocations()
        service = ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )
        runtime = SimpleNamespace(
            product_drain=service, database=self.database, security=self.security,
        )
        info = SimpleNamespace(workflow_id=f"taskonaut-subworkflow:root:{invocation.id}", workflow_run_id="run")
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            decision = await maintenance_boundary("root", "native_node:boundary")
            self.assertEqual((decision.generation, decision.paused), (3, False))
            async with self.database.sessions() as db:
                self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])
            async with self.database.sessions.begin() as db:
                state = await db.get(ProductDrainState, 1)
                state.generation, state.request_key = 4, "maintenance"
            decision = await maintenance_boundary("root", "native_node:boundary")
            self.assertEqual((decision.generation, decision.paused), (4, True))
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])
