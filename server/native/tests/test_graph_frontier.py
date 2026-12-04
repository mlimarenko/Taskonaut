"""Root frontier receipts survive replay and joins wait for declared needs."""

import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_graph_branch_plan import branching_graph, graph, node

from taskonaut.agent_graph_artifacts import record_artifact_creation
from taskonaut.agent_graph_contracts import AgentGraphDefinition, GraphAuthorityPolicy, NodeResult
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_runtime import graph_frontier
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import RunScope
from taskonaut.models import Artifact, Base, Event, Session, Turn, User
from taskonaut.product_automation_models import ProductAutomationOccurrence


class FrontierTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert ProductAutomationOccurrence.__table__ is not None
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.definition = AgentGraphDefinition.model_validate(branching_graph())
        manifest = self.definition.model_dump_json()
        self.admission = AgentGraphAdmission(
            turn_id="root", root_turn_id="root", graph_id=self.definition.id, revision=1,
            revision_digest="a" * 64, manifest=manifest, routes="{}",
            manifest_digest=AgentGraphs.manifest_digest(self.definition, "{}", serialized=manifest),
            deadline="2099-01-01T00:00:00+00:00",
        )
        security = SimpleNamespace(
            seal=lambda value: json.dumps(value) if isinstance(value, dict) else value,
            unseal=lambda value: value.encode(),
        )
        self.database = SimpleNamespace(sessions=self.sessions, security=security, authorize_scope=AsyncMock())
        self.graphs = AgentGraphs(self.database)
        self.objects = SimpleNamespace(put=AsyncMock(return_value="conversation"), get=AsyncMock())
        self.graphs.definition_for = AsyncMock(return_value=(self.admission, self.definition, {}))
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            db.add(Session(id="session", owner_id="actor", model="test", status="running"))
            db.add(Turn(id="root", session_id="session", actor_id="actor", model="test", status="running",
                        request_key="root", request_fingerprint="root", prompt="prompt", workflow_id="root"))
            db.add(self.admission)
            db.add(AgentGraphRun(turn_id="root", node_id="start", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="root", ordinal=1, node_id="start"))
            policy = GraphAuthorityPolicy(
                models=("test",), tools=(), grants=(), capability_pins=(),
                deadline=datetime.now(UTC) + timedelta(hours=1), visits=32, transitions=32,
                model_steps=100, inference_requests=100, tool_calls=256, output_bytes=262144,
            )
            db.add(AgentGraphAuthority(
                id=hashlib.sha256(b"graph-authority/root/root").hexdigest(),
                root_turn_id="root", parent_id=None, child_key="root", scope_digest="a" * 64,
                manifest_digest=self.admission.manifest_digest, policy=policy.model_dump_json(),
            ))
        self.conversation = ConversationTypeAdapter.dump_json(Conversation()).decode()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def settle(self, ordinal, node_id, outcome="done", data=None):
        node = self.definition.node(node_id)
        scope = RunScope("session", "root", "actor", "test",
                         graph=self.graphs.pin(self.admission, node, ordinal))
        self.graphs.authorize = AsyncMock(return_value=node)
        result = NodeResult(outcome=outcome, summary="done", data=data or {})
        return await self.graphs.complete(scope, result, self.conversation, self.objects)

    async def test_fork_join_and_duplicate_settlement(self):
        self.assertEqual((await self.graphs.frontier("root", self.objects)).ready_visits, (1,))
        self.assertFalse(await self.settle(1, "start", "go"))
        self.assertFalse(await self.settle(1, "start", "go"))
        first = await self.graphs.frontier("root", self.objects)
        self.assertEqual(first.ready_visits, (2, 3))
        self.assertEqual(await self.graphs.frontier("root", self.objects), first)
        await self.settle(2, "left", data={"scope": {"ok": True}})
        self.assertEqual((await self.graphs.frontier("root", self.objects)).ready_visits, (3,))
        await self.settle(3, "right")
        self.assertEqual((await self.graphs.frontier("root", self.objects)).ready_visits, (4,))
        await self.settle(4, "join")
        self.assertEqual((await self.graphs.frontier("root", self.objects)).status, "completed")
        async with self.sessions() as db:
            rows = list((await db.scalars(select(AgentGraphVisit).order_by(AgentGraphVisit.ordinal))).all())
            self.assertEqual([row.node_id for row in rows], ["start", "left", "right", "join"])
            self.assertEqual((await db.get(AgentGraphRun, "root")).transitions, 4)

    async def test_unactivated_producers_block_join(self):
        await self.settle(1, "start", "stop")
        result = await self.graphs.frontier("root", self.objects)
        self.assertEqual(result.status, "blocked")
        self.assertIn("left", result.reason)
        self.assertIn("right", result.reason)
        self.assertEqual(await self.graphs.frontier("root", self.objects), result)

    async def test_terminal_receipt_reads_canonical_settled_visit(self):
        self.objects.get.return_value = self.conversation.encode()
        await self.settle(1, "start", "go")
        await self.graphs.frontier("root", self.objects)
        await self.settle(2, "left", data={"scope": {"ok": True}})
        await self.settle(3, "right")
        await self.graphs.frontier("root", self.objects)
        await self.settle(4, "join")
        self.assertEqual((await self.graphs.frontier("root", self.objects)).status, "completed")
        receipts = await self.graphs.terminal_receipts("root", self.objects)
        self.assertEqual([receipt.ordinal for receipt in receipts], [4])
        self.assertEqual(receipts[0].binding.visit, 4)
        self.assertEqual(receipts[0].binding.node_id, "join")
        self.assertEqual(receipts[0].label, "Join")
        self.assertEqual(receipts[0].output.outcome, "done")
        ConversationTypeAdapter.validate_json(receipts[0].conversation)
        with self.assertRaises(PermissionError):
            await self.graphs.terminal_receipts("missing-root", self.objects)

    async def test_activity_returns_durable_frontier(self):
        runtime = SimpleNamespace(database=SimpleNamespace(graphs=self.graphs), objects=self.objects)
        with patch("taskonaut.runtime.current", return_value=runtime):
            first = await graph_frontier("root")
            second = await graph_frontier("root")
        self.assertEqual(first.ready_visits, (1,))
        self.assertEqual(first, second)

    async def test_strict_serial_admission_returns_typed_serial(self):
        data = graph(
            [node("only", ["done"])],
            [{"id": "end", "source_node_id": "only", "on_outcome": "done", "target_node_id": None}],
            entry="only",
        )
        data.update(id="linear", name="Linear")
        definition = AgentGraphDefinition.model_validate(data)
        manifest = definition.model_dump_json()
        admission = AgentGraphAdmission(
            turn_id="serial-root", root_turn_id="serial-root", graph_id=definition.id, revision=1,
            revision_digest="b" * 64, manifest=manifest, routes="{}",
            manifest_digest=AgentGraphs.manifest_digest(definition, "{}", serialized=manifest),
            deadline="2099-01-01T00:00:00+00:00",
        )
        async with self.sessions.begin() as db:
            db.add(Turn(
                id="serial-root", session_id="session", actor_id="actor", model="test", status="running",
                request_key="serial-root", request_fingerprint="serial-root", prompt="prompt",
                workflow_id="serial-workflow",
            ))
            db.add(admission)
            db.add(AgentGraphRun(turn_id="serial-root", node_id="only", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="serial-root", ordinal=1, node_id="only"))

        result = await self.graphs.frontier("serial-root", self.objects)
        self.assertEqual(result.status, "serial")
        self.assertEqual(result.ready_visits, ())
        # A missing admission or authority is a real error, never serial.
        with self.assertRaises(PermissionError):
            await self.graphs.frontier("missing-root", self.objects)
        async with self.sessions.begin() as db:
            run = await db.get(AgentGraphRun, "serial-root")
            run.state = "completed"
        with self.assertRaises(PermissionError):
            await self.graphs.frontier("serial-root", self.objects)

    async def test_file_requires_producer_receipt_and_root_ownership(self):
        data = branching_graph()
        data["artifact_outputs"] = [{"id": "scope", "node_id": "left", "name": "scope", "type": "file"}]
        definition = AgentGraphDefinition.model_validate(data)
        artifact_id = "12345678-1234-1234-1234-123456789abc"
        content = b"file"
        self.objects.get.return_value = content
        async with self.sessions.begin() as db:
            artifact = Artifact(id=artifact_id, session_id="session", turn_id="root", name="scope",
                                media_type="text/plain", digest="a" * 64,
                                content_hash=hashlib.sha256(content).hexdigest(), size=len(content))
            db.add(artifact)
            producer_scope = SimpleNamespace(
                graph=SimpleNamespace(run_id="root", visit=2, node_id="left", invocation_id=None),
                session_id="session", turn_id="root",
            )
            record_artifact_creation(db, self.database, producer_scope, artifact)
        async with self.sessions() as db:
            turn = await db.get(Turn, "root")
            visit = AgentGraphVisit(turn_id="root", ordinal=2, node_id="left")
            valid = NodeResult(outcome="done", summary="done", data={"scope": artifact_id}, artifacts=(artifact_id,))
            await self.graphs.validate_dag_artifacts(db, definition, visit, valid, self.objects)
            missing = NodeResult(outcome="done", summary="done", data={"scope": artifact_id})
            with self.assertRaises(PermissionError):
                await self.graphs.validate_dag_artifacts(db, definition, visit, missing, self.objects)
            turn.session_id = "foreign"
            with self.assertRaises(PermissionError):
                await self.graphs.validate_dag_artifacts(db, definition, visit, valid, self.objects)
        async with self.sessions.begin() as db:
            receipt = await db.scalar(select(Event).where(Event.kind == "graph_artifact_creation"))
            await db.delete(receipt)
        async with self.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.validate_dag_artifacts(db, definition, visit, valid, self.objects)
