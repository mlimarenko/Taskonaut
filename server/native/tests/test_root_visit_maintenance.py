from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select, text
from temporalio.exceptions import ApplicationError
from test_graph_root_visit_preparation import (
    OVERRIDE_MODEL,
    PEER_MODEL,
    RootVisitFixture,
)

from taskonaut.maintenance_workspace import maintenance_boundary
from taskonaut.models import Turn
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
