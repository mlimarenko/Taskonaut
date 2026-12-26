"""A pinned read-only connector runs as a root DAG node and hands declared JSON outputs over needs."""

import hashlib
import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    ConditionNode,
    DeterministicNode,
    GraphArtifactOutput,
    GraphNeed,
    GraphParameter,
    InputBinding,
    LiteralBinding,
    NodeResult,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import Grant, RunScope
from taskonaut.models import Base, Event, Turn, User

SHA = "a" * 40
OPERATION = "sonarqube_project_findings"
GRANT = "read-grant"
FINDINGS = [{"key": "AZ1", "rule": "python:S1", "component": "src/main.py", "line": 7}]
COVERAGE = {"complete": True, "has_more": False, "clean": False}


class TrackerOutcomeSummaryTests(unittest.TestCase):
    def test_tracker_outcomes_and_untrusted_fields(self):
        cases = (
            ("youtrack_issue_settle", "Review", "YouTrack issue TSK-9: Review. Target behavior still requires verification."),
            ("youtrack_issue_settle", "Done", "YouTrack issue TSK-9: Done."),
            ("youtrack_issue_settle", "Open", "YouTrack issue TSK-9: Open. The result was not accepted; the issue is open for further work."),
            ("youtrack_issue_stop", "Open", "YouTrack issue TSK-9: Open. The result was not accepted; the issue is open for further work."),
        )
        for operation, state, expected in cases:
            with self.subTest(operation=operation, state=state):
                node = DeterministicNode(id="outcome", label="Outcome", operation=operation,
                                         grant_id=GRANT, outputs=("state",), outcomes=("success",))
                data = {"id_readable": "TSK-9", "state": state, "session_id": "secret",
                        "remaining_verification": "Live target behavior still requires verification; Review is not Done."}
                result = AgentGraphs.deterministic_result(node, data)
                self.assertEqual(result.summary, expected)
                self.assertEqual(result.data, data)

    def test_missing_or_untrusted_outcome_does_not_leak(self):
        node = DeterministicNode(id="outcome", label="Outcome", operation="youtrack_issue_stop",
                                 grant_id=GRANT, outputs=(), outcomes=("success",))
        for data in ({"state": "Open"}, {"id_readable": "TSK-9\nsecret", "state": "Open"},
                     {"id_readable": "TSK-9", "state": "Done"},
                     {"id_readable": "TSK-9", "state": []}):
            with self.subTest(data=data):
                self.assertEqual(AgentGraphs.deterministic_result(node, data).summary,
                                 "The returned YouTrack data did not confirm the issue and state.")


def dag_definition() -> AgentGraphDefinition:
    """Entry fans out to an unrelated sibling and the deterministic reader."""
    return AgentGraphDefinition(
        id="dag-read",
        name="DAG read",
        entry_node_id="start",
        parameters=(
            GraphParameter(key="sonar_base", label="Base SHA", type="string", default=""),
        ),
        nodes=(
            ConditionNode(
                id="start", label="Start",
                inputs={"mode": LiteralBinding(value="go")},
                predicate="mode == 'go'",
                outcomes=("go", "stop", "missing", "error"),
                true_outcome="go", false_outcome="stop",
                missing_outcome="missing", error_outcome="error",
            ),
            ConditionNode(
                id="sibling", label="Sibling",
                predicate="1 == 1",
                outcomes=("done", "skip", "missing", "error"),
                true_outcome="done", false_outcome="skip",
                missing_outcome="missing", error_outcome="error",
            ),
            DeterministicNode(
                id="read", label="Read Sonar findings",
                operation=OPERATION, grant_id=GRANT,
                inputs={
                    "project_key": LiteralBinding(value="example:example-app"),
                    "branch": LiteralBinding(value="main"),
                    "revision": InputBinding(key="sonar_base"),
                    "page": LiteralBinding(value=1),
                    "page_size": LiteralBinding(value=100),
                },
                outputs=("findings", "coverage"),
                outcomes=("success", "blocked"),
                success_outcome="success", error_outcome="blocked",
            ),
            ConditionNode(
                id="consumer", label="Consumer",
                predicate="len(graph_outputs) == 2",
                outcomes=("done", "skip", "missing", "error"),
                true_outcome="done", false_outcome="skip",
                missing_outcome="missing", error_outcome="error",
            ),
        ),
        edges=(
            AgentEdge(id="go-read", source_node_id="start", on_outcome="go", target_node_id="read"),
            AgentEdge(id="go-sibling", source_node_id="start", on_outcome="go", target_node_id="sibling"),
            AgentEdge(id="stop", source_node_id="start", on_outcome="stop", target_node_id=None),
            AgentEdge(id="start-missing", source_node_id="start", on_outcome="missing", target_node_id=None),
            AgentEdge(id="start-error", source_node_id="start", on_outcome="error", target_node_id=None),
            AgentEdge(id="sibling-done", source_node_id="sibling", on_outcome="done", target_node_id=None),
            AgentEdge(id="sibling-skip", source_node_id="sibling", on_outcome="skip", target_node_id=None),
            AgentEdge(id="sibling-missing", source_node_id="sibling", on_outcome="missing", target_node_id=None),
            AgentEdge(id="sibling-error", source_node_id="sibling", on_outcome="error", target_node_id=None),
            AgentEdge(id="read-consumer", source_node_id="read", on_outcome="success", target_node_id="consumer"),
            AgentEdge(id="read-blocked", source_node_id="read", on_outcome="blocked", target_node_id=None),
            AgentEdge(id="consumer-done", source_node_id="consumer", on_outcome="done", target_node_id=None),
            AgentEdge(id="consumer-skip", source_node_id="consumer", on_outcome="skip", target_node_id=None),
            AgentEdge(id="consumer-missing", source_node_id="consumer", on_outcome="missing", target_node_id=None),
            AgentEdge(id="consumer-error", source_node_id="consumer", on_outcome="error", target_node_id=None),
        ),
        artifact_outputs=(
            GraphArtifactOutput(id="findings", node_id="read", name="findings.json", type="json"),
            GraphArtifactOutput(id="coverage", node_id="read", name="coverage.json", type="json"),
        ),
        needs=(
            GraphNeed(node_id="consumer", source_node_id="read", artifact_ids=("findings", "coverage")),
        ),
    )


class MemoryObjects:
    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}

    async def put(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        self.items[digest] = data
        return digest


class DagDeterministicExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.security = SimpleNamespace(
            seal=lambda value: "sealed:" + (value if isinstance(value, str) else value.decode()),
            unseal=lambda value: (value if isinstance(value, str) else value.decode())
            .removeprefix("sealed:").encode(),
        )
        self.database = SimpleNamespace(
            product_mode="standalone",
            sessions=self.sessions,
            security=self.security,
            authorize_scope=AsyncMock(),
            _authorize_scope=AsyncMock(return_value=([], None, None)),
        )
        self.graphs = AgentGraphs(self.database)
        self.objects = MemoryObjects()
        self.definition = dag_definition()
        await self.store()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def store(self) -> None:
        definition = self.definition
        routes = self.graphs.route_pins(definition)
        now = datetime.now(UTC)
        async with self.sessions.begin() as db:
            db.add(User(
                id="actor", username="actor", display_name="Actor", password="unused",
                role="admin", enabled=True, auth_version=1,
            ))
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="fingerprint", prompt=self.security.seal("Read the findings."),
                model="model", status="running", workflow_id="workflow", connections="[]",
            ))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="b" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(definition, routes),
                deadline=(now + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="read", visit=2, transitions=1, state="active"))
            # Visit 1 is an unrelated sibling that is still pending.
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=1, node_id="sibling", started_at=now.isoformat(),
            ))
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=2, node_id="read", started_at=now.isoformat(),
            ))
            # The typed launch snapshot supplies the admitted commit SHA.
            db.add(Event(
                session_id="session", turn_id="turn", kind="process_launch",
                identity="process-inputs:turn",
                content=self.security.seal(json.dumps({"parameters": {"sonar_base": SHA}})),
            ))

    async def binding(self, node_id: str, visit: int):
        async with self.sessions() as db:
            admission = await db.get(AgentGraphAdmission, "turn")
            return self.graphs.pin(admission, self.definition.node(node_id), visit)

    async def test_read_only_dag_node_ignores_pending_sibling_and_hands_outputs_through_needs(self):
        AgentGraphs.validate_execution_support(self.definition)
        async with self.sessions() as db:
            self.assertEqual((await self.graphs.status(db, "turn")).active_visits, (1, 2))

        binding = await self.binding("read", 2)
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="model",
            grants=[Grant(id=GRANT, kind="sonarqube", revision=1, credential="unused", read_only=True)],
            graph=binding,
        )
        tool = AsyncMock(return_value={"findings": FINDINGS, "coverage": COVERAGE})
        runtime = SimpleNamespace(
            product_connections=SimpleNamespace(
                execution=SimpleNamespace(tool=tool, recover_host_result=AsyncMock()),
            ),
        )
        with patch("taskonaut.runtime.current", return_value=runtime):
            output = await self.graphs.execute_deterministic(scope, "turn")

        # The connector received only authored and admitted inputs, never a sibling scan.
        self.assertEqual(tool.await_args.args[3], {
            "project_key": "example:example-app",
            "branch": "main",
            "revision": SHA,
            "page": 1,
            "page_size": 100,
        })
        self.assertEqual(output, NodeResult(
            outcome="success", summary=f"Executed {OPERATION}",
            data={"findings": FINDINGS, "coverage": COVERAGE},
        ))

        # The serial output scan would have refused the pending sibling; the DAG path did not use it.
        async with self.sessions() as db:
            with self.assertRaisesRegex(PermissionError, "unsettled"):
                await self.graphs.previous_outputs(db, binding, self.definition)

        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=scope.conversation_id),
        ).decode()
        self.assertFalse(await self.graphs.complete(scope, output, conversation, self.objects))
        async with self.sessions() as db:
            status = await self.graphs.status(db, "turn")
            self.assertEqual((status.active_visits, status.visit, status.node_id), ((1,), 1, "sibling"))
            self.assertEqual(next(row.used for row in status.limits if row.name == "visits"), 2)

        consumer = self.definition.node("consumer")
        consumer_scope = replace(scope, graph=await self.binding("consumer", 3))
        async with self.sessions.begin() as db:
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=3, node_id="consumer", started_at=datetime.now(UTC).isoformat(),
            ))
        checked = await self.graphs.execute_condition(consumer_scope, "turn")
        self.assertEqual((checked.outcome, checked.data), ("done", {"result": True}))
        async with self.sessions() as db:
            resolved = await self.graphs.resolve_node_inputs(
                db, consumer_scope, consumer, {}, self.definition,
            )
        self.assertEqual(resolved, {"graph_outputs": {"findings": FINDINGS, "coverage": COVERAGE}})
        async with self.sessions() as db:
            page = await self.graphs.steps(db, "turn", after=2)
            self.assertEqual(page.steps[0].handoffs, {"findings": 2, "coverage": 2})
            previous = await self.graphs.steps(db, "turn", limit=2)
            self.assertEqual(previous.steps[0].handoffs, {})
            self.assertEqual(previous.steps[1].output_data, resolved["graph_outputs"])
            producer = await db.get(AgentGraphVisit, ("turn", 2))
            producer.output_digest = "0" * 64
            await db.flush()
            invalid = await self.graphs.steps(db, "turn", after=2)
            self.assertEqual(invalid.steps[0].handoffs, {"findings": None, "coverage": None})

        # A node without an explicit need never sees the settled handoff.
        sibling = self.definition.node("sibling")
        sibling_scope = replace(scope, graph=await self.binding("sibling", 1))
        async with self.sessions() as db:
            sibling_inputs = await self.graphs.resolve_node_inputs(
                db, sibling_scope, sibling, {}, self.definition,
            )
        self.assertEqual(sibling_inputs, {})

    async def test_dag_condition_completion_records_bound_finish_without_payload(self):
        async with self.sessions.begin() as db:
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=4, node_id="sibling", started_at=datetime.now(UTC).isoformat(),
            ))
        binding = await self.binding("sibling", 4)
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="model", graph=binding,
        )
        output = await self.graphs.execute_condition(scope, "turn")
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id=scope.conversation_id),
        ).decode()

        self.assertFalse(await self.graphs.complete(scope, output, conversation, self.objects))

        async with self.sessions() as db:
            row = await db.scalar(select(Event).where(
                Event.identity == "graph_visit_finished:turn:4",
            ))
            self.assertIsNotNone(row)
            binding_content = json.loads(self.security.unseal(row.content))
            self.assertEqual((binding_content["run_id"], binding_content["ordinal"]), ("turn", 4))
            self.assertEqual(binding_content["finished_at"], row.created_at)
            self.assertEqual(set(binding_content), {"run_id", "ordinal", "finished_at"})
            self.assertNotIn(output.summary, json.dumps(binding_content))

    async def test_dag_rejects_writes_inference_context_collection_and_artifact_arguments(self):
        reader = self.definition.node("read")
        for operation, reason in (
            ("sonarqube_quality_gate_select", "read-only"),
            ("github_issues", "remote inference"),
            ("gitlab_context_read", "context collection"),
        ):
            alternate = reader.model_copy(update={"operation": operation})
            candidate = self.definition.model_copy(update={
                "nodes": tuple(alternate if node.id == "read" else node for node in self.definition.nodes),
            })
            with self.subTest(operation=operation):
                with self.assertRaises(HTTPException) as error:
                    AgentGraphs.validate_execution_support(candidate)
                self.assertEqual(error.exception.status_code, 422)
                self.assertIn(reason, error.exception.detail)

        sibling = self.definition.node("sibling").model_copy(update={"outputs": ("sibling_value",)})
        artifact = GraphArtifactOutput(
            id="sibling_value", node_id="sibling", name="sibling.json", type="json",
        )
        consumed = self.definition.model_copy(update={
            "nodes": tuple(sibling if node.id == "sibling" else node for node in self.definition.nodes),
            "artifact_outputs": (*self.definition.artifact_outputs, artifact),
            "needs": (
                *self.definition.needs,
                GraphNeed(node_id="read", source_node_id="sibling", artifact_ids=("sibling_value",)),
            ),
        })
        with self.assertRaises(HTTPException) as error:
            AgentGraphs.validate_execution_support(consumed)
        self.assertIn("artifact inputs", error.exception.detail)

        # An empty dependency only waits; it passes no artifact into provider arguments.
        waited = self.definition.model_copy(update={
            "needs": (
                *self.definition.needs,
                GraphNeed(node_id="read", source_node_id="sibling", artifact_ids=()),
            ),
        })
        AgentGraphs.validate_execution_support(waited)


if __name__ == "__main__":
    unittest.main()
