"""A persisted evidence child turn may cross the root-visit maintenance boundary.

The root visit is executed in a child Turn/Session, while the maintenance
activity is invoked with the original root turn id. The boundary must accept
that exact persisted child ownership and reject a foreign or forged child
scope. The production fix belongs to the TSK-850 executor; this file is the
test-only regression.
"""

from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_graph_evidence_gate as evidence_module

from taskonaut.maintenance_workspace import maintenance_boundary
from taskonaut.models import Turn
from taskonaut.product_drain import ProductDrainService
from taskonaut.product_drain_models import ProductDrainState


class EvidenceChildMaintenanceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.harness = evidence_module.EvidenceGateTests(methodName="runTest")
        await self.harness.asyncSetUp()
        self.addAsyncCleanup(self.harness.asyncTearDown)
        self.database = self.harness.database
        self.graphs = self.harness.graphs
        self.security = self.harness.security
        self.objects = self.harness.objects

    async def boundary(self, scope, info):
        service = ProductDrainService(
            sessions=lambda: self.database.sessions, authority=lambda: None,
            native_schema="native", task_queue="queue", graphs=self.graphs,
        )
        runtime = SimpleNamespace(product_drain=service, database=self.database, security=self.security)
        with patch("taskonaut.runtime.current", return_value=runtime), \
                patch("temporalio.activity.info", return_value=info):
            return await maintenance_boundary("run", "node", scope)

    async def test_persisted_evidence_child_passes_and_foreign_scope_is_refused(self):
        await self.harness.admitted()
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, "run")
            root.workflow_id = "taskonaut-turn-run"
            db.add(ProductDrainState(id=1, generation=1, paused=False))
        _start, review_a, review_b = await self.harness.reviews_ready(None)
        self.assertNotEqual(review_a.scope.turn_id, "run")
        self.assertNotEqual(review_a.scope.session_id, "run")
        info = SimpleNamespace(workflow_id="taskonaut-root-visit:run:2", workflow_run_id="run")

        decision = await self.boundary(review_a.scope, info)
        self.assertFalse(decision.paused)

        # Another review's persisted child is not the owner of visit 2.
        with self.assertRaises(PermissionError):
            await self.boundary(review_b.scope, info)

        # A forged child session with the right turn id is not authorized.
        with self.assertRaises(PermissionError):
            await self.boundary(replace(review_a.scope, session_id=review_b.scope.session_id), info)

        # A foreign turn id with the valid child session is also refused.
        with self.assertRaises(PermissionError):
            await self.boundary(replace(review_a.scope, turn_id=review_b.scope.turn_id), info)
