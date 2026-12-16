"""Serial exclusive references validate one completed branch and fail closed at runtime."""

import copy
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    DeterministicNode,
    ExclusiveReferenceBinding,
    GraphBinding,
    GraphEntry,
    GraphLimits,
    InputBinding,
    ModelSelection,
    NodeLimits,
    NodeResult,
    ReferenceBinding,
    SubworkflowNode,
    SubworkflowTerminalMap,
    content_digest,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.agent_graph_predicates import PredicateMissing
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import RunScope
from taskonaut.models import Base, Turn, User
from taskonaut.security import Security

MODEL = "exclusive-model"
LIMITS = GraphLimits(
    visits=8, transitions=8, model_steps=8, inference_requests=8,
    tool_calls=8, deadline_seconds=600,
)
NODE_LIMITS = NodeLimits(visits=4, inference_requests=4, deadline_seconds=120)


def agent(node_id, *, inputs=(), outputs=(), outcomes=("done",)):
    return AgentNode(
        id=node_id,
        label=node_id.title(),
        selection=ModelSelection(model=MODEL, effort=None),
        instructions=f"Run {node_id}.",
        inputs=dict(inputs),
        outputs=outputs,
        outcomes=outcomes,
        limits=NODE_LIMITS,
    )


def reader(node_id):
    return DeterministicNode(
        id=node_id,
        label=node_id.title(),
        operation="record",
        grant_id="grant",
        outputs=("value",),
        outcomes=("success", "error"),
        success_outcome="success",
        error_outcome="error",
        limits=NODE_LIMITS,
    )


def exclusive(sources=("left", "right"), field="value"):
    return ExclusiveReferenceBinding(
        kind="exclusive_reference",
        sources=tuple(ReferenceBinding(node_id=node_id, field=field) for node_id in sources),
    )


def edge(node_id, source, outcome, target):
    return AgentEdge(id=node_id, source_node_id=source, on_outcome=outcome, target_node_id=target)


def branch_document():
    return {
        "id": "exclusive-graph",
        "name": "Exclusive graph",
        "entry_node_id": "start",
        "entries": [],
        "nodes": [
            agent("start", outcomes=("left", "right")).model_dump(mode="json"),
            agent("left", outputs=("value",)).model_dump(mode="json"),
            agent("right", outputs=("value",)).model_dump(mode="json"),
            agent(
                "consumer",
                inputs={"value": exclusive()},
                outputs=("rendered",),
            ).model_dump(mode="json"),
        ],
        "edges": [
            edge("start-left", "start", "left", "left").model_dump(mode="json"),
            edge("start-right", "start", "right", "right").model_dump(mode="json"),
            edge("left-consumer", "left", "done", "consumer").model_dump(mode="json"),
            edge("right-consumer", "right", "done", "consumer").model_dump(mode="json"),
            edge("consumer-end", "consumer", "done", None).model_dump(mode="json"),
        ],
        "limits": LIMITS.model_dump(mode="json"),
    }


def node(document, node_id):
    return next(item for item in document["nodes"] if item["id"] == node_id)


def remove_edge(document, node_id):
    document["edges"] = [item for item in document["edges"] if item["id"] != node_id]


def add_edge(document, node_id, source, outcome, target):
    document["edges"].append(edge(node_id, source, outcome, target).model_dump(mode="json"))


def entry_sources(document):
    document["entry_node_id"] = "left"
    document["entries"] = [GraphEntry(id="external", kind="api", target_node_id="right").model_dump(mode="json")]
    document["nodes"] = [item for item in document["nodes"] if item["id"] != "start"]
    remove_edge(document, "start-left")
    remove_edge(document, "start-right")


def disabled_empty_entry(document):
    document["nodes"].append(agent("other").model_dump(mode="json"))
    add_edge(document, "other-empty", "other", "done", "consumer")
    document["entries"] = [
        GraphEntry(id="disabled", kind="api", target_node_id="other", enabled=False).model_dump(mode="json"),
    ]


def ambiguous_path(document):
    node(document, "start")["outcomes"] = ["left"]
    remove_edge(document, "start-right")
    remove_edge(document, "right-consumer")
    next(item for item in document["edges"] if item["id"] == "left-consumer")["target_node_id"] = "right"
    add_edge(document, "right-consumer", "right", "done", "consumer")


def infeasible_alternative(document):
    next(item for item in document["edges"] if item["id"] == "right-consumer")["target_node_id"] = None


def source_cycle(document):
    node(document, "left")["outcomes"].append("again")
    add_edge(document, "left-again", "left", "again", "left")


def consumer_cycle(document):
    node(document, "consumer")["outcomes"].append("again")
    add_edge(document, "consumer-again", "consumer", "again", "consumer")


def unrelated_cycle(document):
    document["nodes"].append(agent("middle", outcomes=("done", "again")).model_dump(mode="json"))
    next(item for item in document["edges"] if item["id"] == "left-consumer")["target_node_id"] = "middle"
    add_edge(document, "middle-consumer", "middle", "done", "consumer")
    add_edge(document, "middle-again", "middle", "again", "middle")


def exclusive_definition(mutator=None):
    document = copy.deepcopy(branch_document())
    if mutator is not None:
        mutator(document)
    return AgentGraphDefinition.model_validate(document)


class ExclusiveReferenceValidationTests(unittest.TestCase):
    def test_serial_exclusive_topologies(self):
        cases = (
            ("valid branch", None, None),
            ("declared enabled entries", entry_sources, None),
            ("disabled entry ignored", disabled_empty_entry, None),
            ("unrelated cycle", unrelated_cycle, None),
            ("empty path", lambda d: (
                node(d, "start")["outcomes"].append("direct"),
                add_edge(d, "start-direct", "start", "direct", "consumer"),
            ), "empty path"),
            ("ambiguous path", ambiguous_path, "ambiguous path"),
            ("infeasible alternative", infeasible_alternative, "at least one entry"),
            ("source cycle", source_cycle, "revisited"),
            ("consumer cycle", consumer_cycle, "revisited"),
        )
        for name, mutator, failure in cases:
            with self.subTest(name):
                definition = exclusive_definition(mutator)
                if failure is None:
                    AgentGraphs._validate_references(definition)
                else:
                    with self.assertRaises(HTTPException) as error:
                        AgentGraphs._validate_references(definition)
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn(failure, error.exception.detail)


class ExclusiveReferenceRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.security = Security(Fernet.generate_key())
        self.database = SimpleNamespace(
            product_mode="standalone",
            sessions=self.sessions,
            security=self.security,
            authorize_scope=AsyncMock(),
        )
        self.graphs = AgentGraphs(self.database)
        self.definition = self.runtime_definition()
        await self.store()

    async def asyncTearDown(self):
        await self.engine.dispose()

    def runtime_definition(self):
        return AgentGraphDefinition(
            id="exclusive-runtime",
            name="Exclusive runtime",
            entry_node_id="start",
            nodes=(
                ConditionNode(
                    id="start",
                    label="Start",
                    predicate="True",
                    outcomes=("true", "false", "missing", "error"),
                    limits=NODE_LIMITS,
                ),
                reader("left"),
                reader("right"),
                ConditionNode(
                    id="check",
                    label="Check",
                    predicate="value == 'ok'",
                    inputs={"value": exclusive()},
                    outcomes=("true", "false", "missing", "error"),
                    limits=NODE_LIMITS,
                ),
            ),
            edges=(
                edge("start-left", "start", "true", "left"),
                edge("start-right", "start", "false", "right"),
                edge("start-missing", "start", "missing", None),
                edge("start-error", "start", "error", None),
                edge("left-check", "left", "success", "check"),
                edge("left-error", "left", "error", None),
                edge("right-check", "right", "success", "check"),
                edge("right-error", "right", "error", None),
                edge("check-true", "check", "true", None),
                edge("check-false", "check", "false", None),
                edge("check-missing", "check", "missing", None),
                edge("check-error", "check", "error", None),
            ),
            limits=LIMITS,
        )

    def visit(self, ordinal, node_id, *, data=None, outcome="success", invocation_id=None):
        row = AgentGraphVisit(
            turn_id="turn",
            ordinal=ordinal,
            node_id=node_id,
            started_at=datetime.now(UTC).isoformat(),
            invocation_id=invocation_id,
        )
        if data is not None:
            result = NodeResult(outcome=outcome, summary="settled", data=data)
            row.output = self.security.seal(result.model_dump_json())
            row.output_digest = content_digest(result)
        return row

    async def store(self):
        routes = self.graphs.route_pins(self.definition)
        now = datetime.now(UTC)
        async with self.sessions.begin() as db:
            db.add(User(
                id="actor", username="actor", display_name="Actor", password="unused",
                role="admin", enabled=True, auth_version=1,
            ))
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="fingerprint", prompt=self.security.seal("Check the branch."),
                model=MODEL, status="running", workflow_id="taskonaut-turn-turn", connections="[]",
            ))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=self.definition.id, revision=1,
                revision_digest="b" * 64, manifest=self.definition.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(self.definition, routes),
                deadline=(now + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="check", visit=3, transitions=1, state="active"))
            db.add(self.visit(3, "check"))

    async def binding(self):
        async with self.sessions() as db:
            admission = await db.get(AgentGraphAdmission, "turn")
            return self.graphs.pin(admission, self.definition.node("check"), 3)

    async def scope(self):
        return RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model=MODEL,
            graph=await self.binding(),
        )

    async def clear_visits(self):
        async with self.sessions.begin() as db:
            for ordinal in (1, 2):
                row = await db.get(AgentGraphVisit, ("turn", ordinal))
                if row is not None:
                    await db.delete(row)

    async def seed(self, *visits):
        await self.clear_visits()
        async with self.sessions.begin() as db:
            db.add_all(visits)

    async def test_settled_selection_and_missing_output(self):
        await self.seed(self.visit(1, "right", data={"value": "ok"}))
        result = await self.graphs.execute_condition(await self.scope(), "turn")
        self.assertEqual((result.outcome, result.data), ("true", {"result": True}))

        await self.seed(self.visit(1, "left", data={}, outcome="error"))
        result = await self.graphs.execute_condition(await self.scope(), "turn")
        self.assertEqual(result.outcome, "missing")

    async def test_unsettled_integrity_and_invalid_sources_fail_closed(self):
        cases = (
            ("unsettled", (self.visit(1, "left"),), PermissionError, "unsettled"),
            ("absent", (), ValueError, "no settled source"),
            ("multiple", (
                self.visit(1, "left", data={"value": "ok"}),
                self.visit(2, "right", data={"value": "ok"}),
            ), ValueError, "multiple settled sources"),
            ("repeated", (
                self.visit(1, "left", data={"value": "ok"}),
                self.visit(2, "left", data={"value": "ok"}),
            ), ValueError, "visited once"),
        )
        for name, visits, error_type, message in cases:
            with self.subTest(name):
                await self.seed(*visits)
                with self.assertRaisesRegex(error_type, message):
                    await self.graphs.execute_condition(await self.scope(), "turn")

        await self.seed(self.visit(1, "left", data={"value": "ok"}))
        async with self.sessions.begin() as db:
            row = await db.get(AgentGraphVisit, ("turn", 1))
            row.output_digest = "0" * 64
        with self.assertRaisesRegex(PermissionError, "integrity"):
            await self.graphs.execute_condition(await self.scope(), "turn")

    async def test_previous_outputs_is_scoped_to_turn_and_invocation(self):
        await self.seed(self.visit(1, "left", data={"value": "root"}))
        binding = await self.binding()
        child = GraphBinding.model_validate({**binding.model_dump(), "invocation_id": "a" * 64})
        other_turn = GraphBinding.model_validate({**binding.model_dump(), "run_id": "other-turn"})
        async with self.sessions() as db:
            self.assertEqual(await self.graphs.previous_outputs(db, binding, self.definition),
                             {"left": {"value": "root"}})
            self.assertEqual(await self.graphs.previous_outputs(db, child, self.definition), {})
            self.assertEqual(await self.graphs.previous_outputs(db, other_turn, self.definition), {})
        async with self.sessions.begin() as db:
            db.add(self.visit(2, "left", data={"value": "child"}, invocation_id="a" * 64))
        async with self.sessions() as db:
            root_outputs = await self.graphs.previous_outputs(db, binding, self.definition)
            child_outputs = await self.graphs.previous_outputs(db, child, self.definition)
        self.assertEqual(root_outputs, {"left": {"value": "root"}})
        self.assertEqual(child_outputs, {"left": {"value": "child"}})
        check = self.definition.node("check")
        self.assertEqual(
            AgentGraphs.resolve_inputs(check, child_outputs, "", self.definition),
            {"value": "child"},
        )

    def test_resolution_does_not_select_by_field_or_order(self):
        check = self.definition.node("check")
        cases = (
            ("multiple despite missing field", {"right": {"value": "ok"}, "left": {}}, ValueError,
             "multiple settled sources", None),
            ("absent", {}, ValueError, "no settled source", None),
            ("missing field", {"left": {}}, PredicateMissing, "declared graph output is missing", None),
            ("single out of order", {"right": {"value": "ok"}}, None, None, {"value": "ok"}),
        )
        for name, data, error_type, message, expected in cases:
            with self.subTest(name):
                if error_type is not None:
                    with self.assertRaisesRegex(error_type, message):
                        AgentGraphs.resolve_inputs(check, data, "", self.definition)
                else:
                    self.assertEqual(
                        AgentGraphs.resolve_inputs(check, data, "", self.definition),
                        expected,
                    )

    def subworkflow_node(self, inputs):
        return SubworkflowNode(
            id="fan",
            label="Fan",
            graph_id="child",
            revision=1,
            inputs=inputs,
            terminal_maps={"finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",))},
            outcomes=("done", "failed"),
            success_outcome="done",
            failure_outcome="failed",
            limits=NODE_LIMITS,
        )

    def subworkflow_parent(self, subworkflow):
        return AgentGraphDefinition(
            id="parent",
            name="Parent",
            entry_node_id="start",
            nodes=(
                agent("start", outcomes=("left", "right")),
                agent("left", outputs=("value",)),
                agent("right", outputs=("value",)),
                subworkflow,
            ),
            edges=(
                edge("start-left", "start", "left", "left"),
                edge("start-right", "start", "right", "right"),
                edge("left-fan", "left", "done", "fan"),
                edge("right-fan", "right", "done", "fan"),
                edge("fan-done", "fan", "done", None),
                edge("fan-failed", "fan", "failed", None),
            ),
            limits=LIMITS,
        )

    async def test_subworkflow_inputs_resolve_exclusive_sources_and_refuse_invalid_ones(self):
        subworkflow = self.subworkflow_node({"draft": exclusive()})
        definition = self.subworkflow_parent(subworkflow)
        AgentGraphs._validate_references(definition)
        cases = (
            ("left", {"left": {"value": "L"}}, None, [{"draft": "L"}]),
            ("right", {"right": {"value": "R"}}, None, [{"draft": "R"}]),
            ("multiple", {"left": {"value": "L"}, "right": {"value": "R"}}, ValueError,
             "multiple settled sources"),
            ("absent", {}, ValueError, "no settled source"),
            ("missing", {"left": {}}, PredicateMissing, "declared graph output is missing"),
        )
        for name, context, error_type, expected in cases:
            with self.subTest(name):
                if error_type is not None:
                    with self.assertRaisesRegex(error_type, expected):
                        self.graphs._subworkflow_items(subworkflow, context, definition)
                else:
                    self.assertEqual(
                        self.graphs._subworkflow_items(subworkflow, context, definition),
                        expected,
                    )
        await self.seed(
            self.visit(1, "left", data={"value": "L"}),
            self.visit(2, "left", data={"value": "L"}),
        )
        binding = await self.binding()
        with self.assertRaisesRegex(ValueError, "visited once"):
            async with self.sessions() as db:
                previous = await self.graphs.previous_outputs(db, binding, self.definition)
            self.graphs._subworkflow_items(subworkflow, previous, definition)

    def test_subworkflow_input_coverage_accepts_exclusive_binding_key_and_refuses_gaps(self):
        worker = DeterministicNode(
            id="worker",
            label="Worker",
            operation="record",
            grant_id="grant",
            inputs={"draft": InputBinding(key="draft")},
            outputs=("draft",),
            outcomes=("success",),
            success_outcome="success",
            limits=NODE_LIMITS,
        )
        child = AgentGraphDefinition(
            id="child",
            name="Child",
            entry_node_id="worker",
            nodes=(worker,),
            edges=(edge("finish", "worker", "success", None),),
            limits=LIMITS,
        )
        self.graphs._validate_subworkflow_node(self.subworkflow_node({"draft": exclusive()}), child)
        with self.assertRaises(HTTPException) as error:
            self.graphs._validate_subworkflow_node(self.subworkflow_node({}), child)
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("must bind every required child input", error.exception.detail)
