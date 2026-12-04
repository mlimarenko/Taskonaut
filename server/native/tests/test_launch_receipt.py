"""A launch receipt reflects the admission rows, including trigger provenance."""

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import AgentEdge, AgentGraphDefinition, AgentNode, content_digest
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Turn
from taskonaut.product_automation_models import ProductAutomationOccurrence


def definition():
    return AgentGraphDefinition(
        id="graph", name="Graph", entry_node_id="agent",
        nodes=(AgentNode(
            id="agent", label="Agent", selection=ModelSelection(model="test", effort=None),
            outcomes=("done",),
        ),),
        edges=(AgentEdge(id="edge", source_node_id="agent", on_outcome="done", target_node_id=None),),
    )


class LaunchReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            for table in (Turn.__table__, AgentGraphAdmission.__table__, AgentGraphRun.__table__, AgentGraphVisit.__table__,
                          ProductAutomationOccurrence.__table__):
                await connection.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.route = SimpleNamespace(
            authority_identity=("test", "test", "litellm", None, ("admin", "member")),
            protocol="responses", decision_bound=None,
        )
        self.graphs = AgentGraphs(SimpleNamespace(settings=SimpleNamespace(route_for=lambda _alias: self.route)))
        manifest = definition()
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="request-1",
                        request_fingerprint="f" * 64, prompt="sealed", model="test", status="queued",
                        mode="when_idle", connections='["grant-1"]', workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="graph", revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="agent", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="agent"))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_automation_trigger_and_admission_facts_are_projected(self):
        async with self.sessions.begin() as db:
            db.add(ProductAutomationOccurrence(
                occurrence="occurrence-1", automation_id="automation-1", generation=1, source_revision=4,
                trigger_id="trigger-1", owner_id="actor", session_id="session", turn_id="turn",
                status="admitted",
            ))
        async with self.sessions() as db:
            receipt = await self.graphs.launch(db, "turn")
        self.assertEqual((receipt.turn_id, receipt.actor_id, receipt.request_key, receipt.mode),
                         ("turn", "actor", "request-1", "when_idle"))
        self.assertEqual(receipt.connections, ("grant-1",))
        self.assertEqual((receipt.graph.id, receipt.graph.revision, receipt.revision_digest),
                         ("graph", 1, "a" * 64))
        self.assertEqual((receipt.entry_node_id, receipt.entry_selection.model), ("agent", "test"))
        self.assertEqual(receipt.policy_digest, content_digest(definition().node("agent")))
        self.assertEqual((receipt.trigger, receipt.automation_id, receipt.occurrence, receipt.trigger_id),
                         ("automation", "automation-1", "occurrence-1", "trigger-1"))
        self.assertEqual(receipt.gaps, ())

    async def test_chat_launch_reports_absent_automation_provenance(self):
        async with self.sessions() as db:
            receipt = await self.graphs.launch(db, "turn")
        self.assertEqual((receipt.trigger, receipt.automation_id), ("chat", None))
        self.assertIn("automation_trigger_absent", receipt.gaps)

    async def test_resumed_turn_reports_the_root_first_visit(self):
        async with self.sessions.begin() as db:
            original = await db.get(AgentGraphAdmission, "turn")
            db.add(Turn(id="resume", session_id="session", actor_id="actor", parent_turn="turn",
                        request_key="answer", request_fingerprint="e" * 64, prompt="sealed",
                        model="test", workflow_id="taskonaut-turn-resume"))
            db.add(AgentGraphAdmission(
                turn_id="resume", root_turn_id=original.root_turn_id, graph_id=original.graph_id,
                revision=original.revision, revision_digest=original.revision_digest, manifest=original.manifest,
                routes=original.routes, manifest_digest=original.manifest_digest, deadline=original.deadline,
            ))
        async with self.sessions() as db:
            receipt = await self.graphs.launch(db, "resume")
        self.assertEqual((receipt.entry_node_id, receipt.parent_turn), ("agent", "turn"))
        self.assertIn("inherited_root_receipt", receipt.gaps)
