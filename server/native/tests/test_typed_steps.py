"""Typed graph steps, bindings, and output validation."""

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    DeterministicNode,
    NodeResult,
    SubworkflowNode,
    WaitNode,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Turn, User


class TypedStepContractTests(unittest.TestCase):
    def test_legacy_untyped_nodes_parse_as_agent_nodes(self):
        legacy = {
            "id": "legacy-graph",
            "name": "Legacy",
            "entry_node_id": "step1",
            "nodes": [
                {
                    "id": "step1",
                    "label": "Step 1",
                    "selection": {"model": "test", "effort": None},
                    "outcomes": ["done"],
                }
            ],
            "edges": [
                {"id": "e1", "source_node_id": "step1", "on_outcome": "done", "target_node_id": None}
            ],
        }
        graph = AgentGraphDefinition.model_validate(legacy)
        self.assertEqual(len(graph.nodes), 1)
        node = graph.node("step1")
        self.assertIsInstance(node, AgentNode)
        self.assertEqual(node.kind, "agent")

    def test_discriminated_node_variants(self):
        graph_def = {
            "id": "hybrid-graph",
            "name": "Hybrid",
            "entry_node_id": "fetch",
            "nodes": [
                {
                    "kind": "deterministic",
                    "id": "fetch",
                    "label": "Fetch Data",
                    "operation": "gitlab_projects",
                    "grant_id": "gitlab-grant",
                    "success_outcome": "fetched",
                    "error_outcome": "failed",
                    "inputs": {"query": {"kind": "literal", "value": "harness"}},
                    "outputs": ["projects"],
                    "outcomes": ["fetched", "failed"],
                },
                {
                    "kind": "condition",
                    "id": "check",
                    "label": "Check Data",
                    "predicate": "len(projects) > 0",
                    "inputs": {"projects": {"kind": "reference", "node_id": "fetch", "field": "projects"}},
                    "outcomes": ["valid", "empty", "missing", "error"],
                    "true_outcome": "valid",
                    "false_outcome": "empty",
                },
                {
                    "kind": "wait",
                    "id": "pause",
                    "label": "Wait Approval",
                    "wait": {"kind": "approval", "message": "Acknowledge the retained analysis."},
                    "timeout_seconds": 300,
                    "reason": "Await the owner's acknowledgement, without granting effect authority.",
                    "satisfied_outcome": "approved",
                    "outcomes": ["approved", "timeout", "unavailable"],
                },
                {
                    "kind": "agent",
                    "id": "analyze",
                    "label": "Analyze",
                    "selection": {"model": "test", "effort": None},
                    "inputs": {"context": {"kind": "input", "key": "instruction"}},
                    "outputs": ["report"],
                    "outcomes": ["done"],
                },
                {
                    "kind": "subworkflow",
                    "id": "sub",
                    "label": "Subworkflow",
                    "graph_id": "legacy-graph",
                    "revision": 1,
                    "outputs": ["results"],
                    "outcomes": ["done", "failed"],
                    "success_outcome": "done",
                    "failure_outcome": "failed",
                    "terminal_maps": {"finish": {"outcome": "success", "outputs": ["report"]}},
                },
            ],
            "edges": [
                {"id": "e1", "source_node_id": "fetch", "on_outcome": "fetched", "target_node_id": "check"},
                {"id": "e2", "source_node_id": "fetch", "on_outcome": "failed", "target_node_id": None},
                {"id": "e3", "source_node_id": "check", "on_outcome": "valid", "target_node_id": "analyze"},
                {"id": "e4", "source_node_id": "check", "on_outcome": "empty", "target_node_id": "pause"},
                {"id": "missing", "source_node_id": "check", "on_outcome": "missing", "target_node_id": None},
                {"id": "error", "source_node_id": "check", "on_outcome": "error", "target_node_id": None},
                {"id": "e5", "source_node_id": "pause", "on_outcome": "approved", "target_node_id": "sub"},
                {"id": "e6", "source_node_id": "pause", "on_outcome": "timeout", "target_node_id": None},
                {"id": "wait-unavailable", "source_node_id": "pause", "on_outcome": "unavailable", "target_node_id": None},
                {"id": "e7", "source_node_id": "analyze", "on_outcome": "done", "target_node_id": None},
                {"id": "e8", "source_node_id": "sub", "on_outcome": "done", "target_node_id": None},
                {"id": "e9", "source_node_id": "sub", "on_outcome": "failed", "target_node_id": None},
            ],
        }
        graph = AgentGraphDefinition.model_validate(graph_def)
        self.assertIsInstance(graph.node("fetch"), DeterministicNode)
        self.assertIsInstance(graph.node("check"), ConditionNode)
        self.assertIsInstance(graph.node("pause"), WaitNode)
        self.assertIsInstance(graph.node("analyze"), AgentNode)
        self.assertIsInstance(graph.node("sub"), SubworkflowNode)

    def test_reference_to_unknown_node_fails_validation(self):
        graph_def = {
            "id": "bad-ref",
            "name": "Bad Ref",
            "entry_node_id": "n1",
            "nodes": [
                {
                    "kind": "condition",
                    "id": "n1",
                    "label": "N1",
                    "predicate": "True",
                    "inputs": {"data": {"kind": "reference", "node_id": "unknown", "field": "x"}},
                    "outcomes": ["true", "false", "missing", "error"],
                }
            ],
            "edges": [
                {"id": outcome, "source_node_id": "n1", "on_outcome": outcome, "target_node_id": None}
                for outcome in ("true", "false", "missing", "error")
            ],
        }
        with self.assertRaisesRegex(ValueError, "unknown node 'unknown'"):
            AgentGraphDefinition.model_validate(graph_def)

    def test_self_reference_fails_validation(self):
        graph_def = {
            "id": "self-ref",
            "name": "Self Ref",
            "entry_node_id": "n1",
            "nodes": [
                {
                    "kind": "condition",
                    "id": "n1",
                    "label": "N1",
                    "predicate": "True",
                    "inputs": {"data": {"kind": "reference", "node_id": "n1", "field": "x"}},
                    "outcomes": ["true", "false", "missing", "error"],
                }
            ],
            "edges": [
                {"id": outcome, "source_node_id": "n1", "on_outcome": outcome, "target_node_id": None}
                for outcome in ("true", "false", "missing", "error")
            ],
        }
        with self.assertRaisesRegex(ValueError, "cannot reference its own output"):
            AgentGraphDefinition.model_validate(graph_def)

    def test_reference_to_undeclared_output_fails_validation(self):
        graph_def = {
            "id": "undeclared-output",
            "name": "Undeclared",
            "entry_node_id": "n1",
            "nodes": [
                {
                    "kind": "deterministic",
                    "id": "n1",
                    "label": "N1",
                    "operation": "gitlab_projects",
                    "grant_id": "gitlab-grant",
                    "success_outcome": "done",
                    "outputs": ["projects"],
                    "outcomes": ["done"],
                },
                {
                    "kind": "condition",
                    "id": "n2",
                    "label": "N2",
                    "predicate": "True",
                    "inputs": {"data": {"kind": "reference", "node_id": "n1", "field": "undeclared"}},
                    "outcomes": ["true", "false", "missing", "error"],
                },
            ],
            "edges": [
                {"id": "e1", "source_node_id": "n1", "on_outcome": "done", "target_node_id": "n2"},
                *[
                    {"id": outcome, "source_node_id": "n2", "on_outcome": outcome, "target_node_id": None}
                    for outcome in ("true", "false", "missing", "error")
                ],
            ],
        }
        with self.assertRaisesRegex(ValueError, "undeclared output field 'undeclared'"):
            AgentGraphDefinition.model_validate(graph_def)


class TypedExecutionHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from taskonaut.inference_usage import InferenceUsage

        assert InferenceUsage.__table__ is not None
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.route = SimpleNamespace(
            authority_identity=("test", "test", "litellm", None, ("admin", "member")),
            authorize=lambda _role: None,
        )
        self.security = SimpleNamespace(
            seal=lambda s: b"sealed:" + s.encode(),
            unseal=lambda b: b.removeprefix(b"sealed:"),
        )
        self.objects = SimpleNamespace(put=AsyncMock(return_value="ref123"))
        self.database = SimpleNamespace(
            sessions=self.sessions,
            security=self.security,
            settings=SimpleNamespace(route_for=lambda _alias: self.route),
            authorize_scope=AsyncMock(),
        )
        self.graphs = AgentGraphs(self.database)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_complete_validates_required_outputs(self):
        manifest = AgentGraphDefinition(
            id="req-out",
            name="Req Out",
            entry_node_id="step",
            nodes=(AgentNode(
                id="step",
                label="Step",
                selection=ModelSelection(model="test", effort=None),
                outputs=("report", "metrics"),
                outcomes=("done",),
            ),),
            edges=(AgentEdge(id="e1", source_node_id="step", on_outcome="done", target_node_id=None),),
        )
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p", role="admin", enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt="fixture", model="test", status="running",
                        workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id="req-out", revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="step", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="step", started_at=datetime.now(UTC).isoformat()))

        binding, _node = await self.graphs.binding(self.sessions(), "turn")
        scope = SimpleNamespace(turn_id="turn", graph=binding, model="test", acceptance_review_id=None,
                                actor_id="actor", authority_id=None)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()

        # Missing required outputs raises PermissionError
        with self.assertRaisesRegex(PermissionError, "missing required outputs: report, metrics"):
            await self.graphs.complete(scope, NodeResult(outcome="done", summary="Missing data"), conversation, self.objects)

        # Providing partial required outputs raises PermissionError
        with self.assertRaisesRegex(PermissionError, "missing required outputs: metrics"):
            await self.graphs.complete(scope, NodeResult(
                outcome="done", summary="Partial data", data={"report": "Full Report"}
            ), conversation, self.objects)

        # Providing all required outputs succeeds
        terminal = await self.graphs.complete(scope, NodeResult(
            outcome="done", summary="Complete data", data={"report": "Full Report", "metrics": {"acc": 0.99}}
        ), conversation, self.objects)
        self.assertTrue(terminal)

        # Check steps projection reflects the saved data
        async with self.sessions() as db:
            steps_page = await self.graphs.steps(db, "turn")
        self.assertEqual(len(steps_page.steps), 1)
        step = steps_page.steps[0]
        self.assertEqual(step.output_data, {"report": "Full Report", "metrics": {"acc": 0.99}})
        self.assertIsNone(step.error)
