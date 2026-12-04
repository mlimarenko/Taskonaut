"""Maintenance ownership for durable subworkflow children and evidence bounds."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from temporalio.exceptions import ApplicationError
from test_subworkflows import SubworkflowFixture, agent_graph, root_graph, subworkflow_node

from taskonaut.agent_graph_contracts import GraphBinding, NodeResult
from taskonaut.agent_graph_models import AgentGraphInvocation
from taskonaut.maintenance_workspace import maintenance_boundary
from taskonaut.models import Turn
from taskonaut.product_drain import (
    DrainDecision,
    ProductDrainService,
    checkpoint_owner,
    drain_checkpoint,
)
from taskonaut.product_drain_models import ProductDrainReceipt, ProductDrainState
from taskonaut.workflow import TurnWorkflow


class SubworkflowMaintenanceTests(SubworkflowFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with self.database.sessions.begin() as db:
            db.add(ProductDrainState(id=1, generation=1, paused=False))

    async def prepare_subworkflow(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2,
            )),
        )
        await self.plan(scope)
        invocation, = await self.invocations()
        return scope, invocation

    def service(self):
        return ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )

    async def owner(self, invocation_id: str):
        async with self.database.sessions() as db:
            turn = await db.get(Turn, "root")
            state = await db.get(ProductDrainState, 1)
            return await checkpoint_owner(
                db, turn, f"taskonaut-subworkflow:root:{invocation_id}", self.graphs, state,
            )

    async def test_owner_accepts_exact_active_invocation(self):
        _, invocation = await self.prepare_subworkflow()
        async with self.database.sessions.begin() as db:
            row = await db.get(AgentGraphInvocation, invocation.id)
            row.state = "active"
        owner = await self.owner(invocation.id)
        self.assertIsInstance(owner, GraphBinding)
        self.assertEqual(owner.invocation_id, invocation.id)
        self.assertEqual(owner.visit, invocation.cursor)
        self.assertEqual(owner.run_id, "root")

    async def test_owner_rejects_foreign_missing_malformed_and_settled(self):
        _, invocation = await self.prepare_subworkflow()
        self.assertIsNone(await self.owner("0" * 64))
        self.assertIsNone(await self.owner("f" * 63))
        async with self.database.sessions() as db:
            turn = await db.get(Turn, "root")
            state = await db.get(ProductDrainState, 1)
            self.assertIsNone(await checkpoint_owner(
                db, turn, f"taskonaut-subworkflow:other:{invocation.id}", self.graphs, state,
            ))
        await self.settle(invocation, NodeResult(outcome="done", summary="done", data={"draft": "A"}))
        self.assertIsNone(await self.owner(invocation.id))

    async def test_owner_paused_generation_allows_observation_but_not_parked_receipt(self):
        _, invocation = await self.prepare_subworkflow()
        async with self.database.sessions.begin() as db:
            state = await db.get(ProductDrainState, 1)
            state.paused, state.generation = True, 2
        owner = await self.owner(invocation.id)
        self.assertIsInstance(owner, GraphBinding)
        async with self.database.sessions.begin() as db:
            db.add(ProductDrainReceipt(
                turn_id="root", generation=2,
                workflow_id=f"taskonaut-subworkflow:root:{invocation.id}",
                workflow_run_id="run", boundary="before_prepare", phase="parked",
            ))
        self.assertIsNone(await self.owner(invocation.id))
        async with self.database.sessions.begin() as db:
            state = await db.get(ProductDrainState, 1)
            state.generation = 0
        self.assertIsNone(await self.owner(invocation.id))

    async def test_control_activity_accepts_subworkflow_identity_without_receipt(self):
        _, invocation = await self.prepare_subworkflow()
        runtime = SimpleNamespace(
            product_drain=self.service(), database=self.database, security=self.security,
        )
        info = SimpleNamespace(
            workflow_id=f"taskonaut-subworkflow:root:{invocation.id}", workflow_run_id="run",
        )
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            decision = await drain_checkpoint("root", "before_prepare")
            self.assertFalse(decision.paused)
            async with self.database.sessions.begin() as db:
                state = await db.get(ProductDrainState, 1)
                state.paused, state.generation = True, 2
            paused = await drain_checkpoint("root", "before_prepare")
        self.assertTrue(paused.paused)
        self.assertEqual(paused.generation, 2)
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])

    async def test_maintenance_boundary_accepts_subworkflow_child_without_parent_preparation(self):
        _, invocation = await self.prepare_subworkflow()
        runtime = SimpleNamespace(
            product_drain=self.service(), database=self.database, security=self.security,
        )
        info = SimpleNamespace(
            workflow_id=f"taskonaut-subworkflow:root:{invocation.id}", workflow_run_id="run",
        )
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            decision = await maintenance_boundary("root", "native_node:boundary")
        self.assertFalse(decision.paused)
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])

    def workflow(self, invocation: str):
        with patch("taskonaut.workflow.AgentEventStream"), patch(
            "taskonaut.workflow.current", return_value=SimpleNamespace(agent=SimpleNamespace()),
        ):
            return TurnWorkflow("root", invocation=invocation)

    async def test_paused_subworkflow_child_finishes_without_parking_root(self):
        instance = self.workflow("a" * 64)
        with (
            patch(
                "taskonaut.workflow.workflow.execute_activity",
                new=AsyncMock(return_value=DrainDecision(2, True)),
            ),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock) as waiting,
        ):
            await instance.maintenance_checkpoint("root", "before_prepare")
        waiting.assert_not_awaited()
        async with self.database.sessions() as db:
            self.assertEqual(list(await db.scalars(select(ProductDrainReceipt))), [])

    async def test_missing_control_row_fails_closed(self):
        async with self.database.sessions.begin() as db:
            state = await db.get(ProductDrainState, 1)
            await db.delete(state)
        instance = self.workflow("b" * 64)
        with (
            patch(
                "taskonaut.workflow.workflow.execute_activity",
                new=AsyncMock(return_value=DrainDecision(-1, True)),
            ),
            self.assertRaises(ApplicationError),
        ):
            await instance.maintenance_checkpoint("root", "before_prepare")
