"""Typed graph steps, bindings, and output validation."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import ValidationError
from pydantic_ai import Conversation, ConversationTypeAdapter, DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    DeterministicNode,
    MissingNodeOutputs,
    NodeResult,
    ReferenceBinding,
    SubworkflowNode,
    WaitNode,
    graph_result_instruction,
    graph_result_output,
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

    def test_node_result_rejects_unknown_top_level_fields(self):
        with self.assertRaises(ValidationError):
            NodeResult.model_validate({
                "outcome": "done", "summary": "Complete", "data": {"report": "R"}, "unknown": "extra",
            })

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


class GraphResultWireTests(unittest.IsolatedAsyncioTestCase):
    def test_final_result_offers_only_the_current_steps_outcomes(self):
        from jsonschema import Draft202012Validator
        from pydantic_ai._output import OutputSchema

        node = AgentNode(id="route", label="Route", selection=ModelSelection(model="test"),
                         outcomes=("small", "blocked"))
        for outputs, contracts in [((), None), (("report",), None), (("report",), ("blocked",)),
                                   (("report",), node.outcomes), (("report",), ())]:
            with self.subTest(outputs=outputs, contracts=contracts):
                step = node.model_copy(update={"outputs": outputs})
                built = OutputSchema.build([graph_result_output(step, contracts), DeferredToolRequests])
                tool, = built.toolset._tool_defs
                self.assertEqual(tool.name, "final_result")
                schema = Draft202012Validator(tool.parameters_json_schema)
                result = {"summary": "Ready.", "data": {"report": "ok"}}
                self.assertFalse(schema.is_valid({**result, "outcome": "small_change"}))
                for outcome in node.outcomes:
                    self.assertTrue(schema.is_valid({**result, "outcome": outcome}))
                if contracts is None:
                    self.assertTrue(schema.is_valid({"summary": "Ready.", "outcome": "small"}))

    def test_final_result_tool_description_reflects_required_outputs(self):
        from jsonschema import Draft202012Validator
        from pydantic_ai._output import OutputSchema

        node = AgentNode(
            id="step",
            label="Step",
            selection=ModelSelection(model="test", effort=None),
            outputs=("report", "details"),
            outcomes=("confirmed", "blocked"),
        )
        required = OutputSchema.build([graph_result_output(node, ()), DeferredToolRequests])
        tool, = required.toolset._tool_defs
        self.assertEqual(tool.name, "final_result")
        self.assertEqual(tool.description, "Required NodeResult.data fields: report, details.")
        schema = tool.parameters_json_schema
        self.assertEqual(schema["properties"]["data"]["required"], ["report", "details"])
        self.assertNotIn("description", schema["properties"]["data"])
        wire = Draft202012Validator(schema)
        self.assertFalse(wire.is_valid({
            "outcome": "confirmed", "summary": "Ready.", "data": {"report": "R"},
        }))
        self.assertTrue(wire.is_valid({
            "outcome": "confirmed", "summary": "Ready.", "data": {"report": "R", "details": "D"},
        }))

        conditional = OutputSchema.build([
            graph_result_output(node, ("blocked",)), DeferredToolRequests,
        ])
        tool, = conditional.toolset._tool_defs
        self.assertEqual(tool.description, "Required NodeResult.data fields for confirmed: report, details.")
        conditional_wire = Draft202012Validator(tool.parameters_json_schema)
        self.assertFalse(conditional_wire.is_valid({"outcome": "confirmed", "summary": "Ready."}))
        self.assertTrue(conditional_wire.is_valid({"outcome": "blocked", "summary": "Blocked."}))

        base_data = NodeResult.model_json_schema()["properties"]["data"]
        for contracts in (None, node.outcomes):
            with self.subTest(contracts=contracts):
                exempt = OutputSchema.build([
                    graph_result_output(node, contracts), DeferredToolRequests,
                ])
                tool, = exempt.toolset._tool_defs
                self.assertEqual(tool.parameters_json_schema["properties"]["data"], base_data)
                self.assertNotIn("data", tool.parameters_json_schema["required"])
                self.assertTrue(Draft202012Validator(tool.parameters_json_schema).is_valid({
                    "outcome": "blocked", "summary": "Blocked.",
                }))

    def test_public_failure_preserves_graph_keys_and_escapes_control_characters(self):
        from temporalio.exceptions import ApplicationError

        from taskonaut.failure_diagnostics import output_failure_notice

        error = MissingNodeOutputs("step", ("итог", 'name\n"\u202e', "report\u034f", "\U000E0100", "x" * 100))
        transported = ApplicationError("Untrusted wire text", *error.details, type=error.type)
        message = output_failure_notice(transported)
        self.assertIsNotNone(message)
        assert message is not None
        self.assertIn("итог", message)
        self.assertIn(r'name\n\"\u202e', message)
        self.assertIn(r'"report\u034f"', message)
        self.assertIn(json.dumps("\U000E0100", ensure_ascii=True), message)
        self.assertIn("x" * 64 + "…", message)
        self.assertNotIn("x" * 65, message)
        self.assertNotIn("Untrusted wire text", message)
        self.assertTrue(message.isprintable())

    def test_declared_outputs_are_required_in_the_final_result_wire(self):
        from pydantic_ai._output import OutputSchema

        node = AgentNode(
            id="step",
            label="Step",
            selection=ModelSelection(model="test", effort=None),
            outputs=("request",),
            outcomes=("question",),
        )
        # The SDK's own output-schema builder is what Agent.iter(output_type=...)
        # installs as the `final_result` tool; no model request is needed.
        built = OutputSchema.build([graph_result_output(node, ()), DeferredToolRequests])
        toolset = built.toolset
        assert toolset is not None
        definitions = {definition.name: definition for definition in toolset._tool_defs}
        self.assertIn("final_result", definitions)
        definition = definitions["final_result"]
        self.assertIn("data", definition.parameters_json_schema["required"])
        data_schema = definition.parameters_json_schema["properties"]["data"]
        self.assertEqual(data_schema["required"], ["request"])
        self.assertEqual(set(data_schema["properties"]), {"request"})
        self.assertIn("Required NodeResult.data fields: request", graph_result_instruction(node, ()))

        validator = toolset.processors["final_result"].validator
        with self.assertRaises(ValidationError) as caught:
            validator.validate_python({
                "outcome": "question", "summary": "Need a decision.", "error": "No request.",
            })
        self.assertIn("missing declared outputs: request", str(caught.exception))

        value = validator.validate_python({
            "outcome": "question", "summary": "Need a decision.",
            "data": {"request": {"question": "Which branch?"}},
        })
        self.assertIsInstance(value, NodeResult)
        self.assertEqual(value.data, {"request": {"question": "Which branch?"}})

        # A text artifact is a string; the model retries a structured value
        # before the visit settles. A json artifact keeps its structure.
        typed = OutputSchema.build([graph_result_output(node, (), {"request": "text"}), DeferredToolRequests])
        typed_validator = typed.toolset.processors["final_result"].validator
        typed_value = typed_validator.validate_python({
            "outcome": "question", "summary": "Need a decision.",
            "data": {"request": "Which branch?"},
        })
        self.assertEqual(typed_value.data, {"request": "Which branch?"})
        with self.assertRaises(ValidationError):
            typed_validator.validate_python({
                "outcome": "question", "summary": "Need a decision.",
                "data": {"request": {"question": "Which branch?"}},
            })
        structured = OutputSchema.build([graph_result_output(node, (), {"request": "json"}), DeferredToolRequests])
        structured_validator = structured.toolset.processors["final_result"].validator
        structured_value = structured_validator.validate_python({
            "outcome": "question", "summary": "Need a decision.",
            "data": {"request": {"question": "Which branch?"}},
        })
        self.assertEqual(structured_value.data, {"request": {"question": "Which branch?"}})

    async def test_malformed_final_result_is_retried(self):
        from pydantic_ai import Agent
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        node = AgentNode(
            id="step",
            label="Step",
            selection=ModelSelection(model="test", effort=None),
            outputs=("request",),
            outcomes=("question",),
        )
        valid = {
            "outcome": "question", "summary": "Need a decision.",
            "data": {"request": "Which branch?"},
        }
        malformed = '{"outcome": "question", "summary": "Need a decision.",\n}'
        calls = []

        def model(_messages, _info):
            calls.append(len(calls) + 1)
            wire = malformed if len(calls) == 1 else valid
            return ModelResponse(parts=[ToolCallPart("final_result", wire)])

        agent = Agent(FunctionModel(model), retries=2)
        async with agent.iter("Run the step", output_type=[
            graph_result_output(node, ()), DeferredToolRequests,
        ]) as run:
            async for _ in run:
                pass
        self.assertEqual(len(calls), 2)
        self.assertIsInstance(run.result.output, NodeResult)
        self.assertEqual(run.result.output.data, valid["data"])

    async def test_sdk_corrects_missing_outputs_without_repeating_action(self):
        from jsonschema import Draft202012Validator
        from pydantic_ai import Agent
        from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
        from pydantic_ai.models.function import FunctionModel

        node = AgentNode(id="step", label="Step", selection=ModelSelection(model="test"),
                         outputs=("report", "merge_request", "flag", "count"), outcomes=("next", "done"))
        async def scenario(outcome, has_contract=True):
            requests, actions = [], []
            contract_outcomes = ("done",) if has_contract else ()
            exempt = outcome in contract_outcomes
            wire = {"outcome": outcome, "summary": "Ready.", "data": {
                "report": None, "flag": False, "count": 0,
            }}

            def observed_action() -> str:
                actions.append("called")
                return "recorded"

            def model(messages, info):
                requests.append(outcome)
                self.assertLessEqual(len(requests), 3)
                schema = Draft202012Validator(info.output_tools[0].parameters_json_schema)
                self.assertFalse(schema.is_valid({"outcome": "next", "summary": "Missing data"}))
                self.assertEqual(schema.is_valid(wire), exempt)
                if len(requests) == 1:
                    call = ToolCallPart("observed_action", {})
                elif len(requests) == 2:
                    call = ToolCallPart("final_result", wire)
                else:
                    retry = [part for message in messages for part in message.parts
                             if isinstance(part, ToolReturnPart) and part.outcome == "retried"]
                    self.assertIn("merge_request", str(retry[-1].content))
                    self.assertIn("without repeating completed actions", str(retry[-1].content))
                    call = ToolCallPart("final_result", {**wire, "data": {**wire["data"], "merge_request": "url"}})
                return ModelResponse(parts=[call])

            agent = Agent(FunctionModel(model), tools=[observed_action], retries=2)

            async def visit():
                async with agent.iter("Run the step", output_type=[
                    graph_result_output(node, contract_outcomes), DeferredToolRequests,
                ]) as run:
                    async for _ in run:
                        pass
                assert run.result is not None
                return run.result.output

            with self.subTest(outcome=outcome, has_contract=has_contract):
                result = await visit()
                self.assertEqual(result.data, {
                    **wire["data"], **({} if exempt else {"merge_request": "url"}),
                })
                self.assertEqual(actions, ["called"])
                self.assertEqual(len(requests), 2 if exempt else 3)

        await scenario("next")
        await scenario("done")
        await scenario("done", has_contract=False)
        self.assertIs(graph_result_output(None, None), NodeResult)

    async def test_missing_outputs_exhausts_sdk_retries_without_replaying_action(self):
        from pydantic_ai import Agent
        from pydantic_ai.exceptions import UnexpectedModelBehavior
        from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
        from pydantic_ai.models.function import FunctionModel

        from taskonaut.failure_diagnostics import exhausted_output_error, output_failure_notice

        node = AgentNode(id="step", label="Step", selection=ModelSelection(model="test"),
                         outputs=("request",), outcomes=("next",))
        requests, actions = [], []

        def action() -> str:
            actions.append("called")
            return "recorded"

        def model(messages, _info):
            requests.append(1)
            if len(requests) == 1:
                return ModelResponse(parts=[ToolCallPart("action", {})])
            if len(requests) > 2:
                retries = [part for message in messages for part in message.parts
                             if isinstance(part, ToolReturnPart) and part.outcome == "retried"]
                self.assertIn("missing declared outputs: request", str(retries[-1].content))
            return ModelResponse(parts=[ToolCallPart("final_result", {
                "outcome": "next", "summary": "Ready.", "data": {},
            })])

        agent = Agent(FunctionModel(model), tools=[action], retries=2)
        with self.assertRaises(UnexpectedModelBehavior) as failure:
            await agent.run("Run the step", output_type=[graph_result_output(node, ()), DeferredToolRequests])
        diagnostic = exhausted_output_error(failure.exception)
        self.assertIsInstance(diagnostic, MissingNodeOutputs)
        self.assertEqual(output_failure_notice(diagnostic), "Node 'step' result is missing declared outputs: request.")
        self.assertEqual(len(requests), 4)
        self.assertEqual(actions, ["called"])

        from unittest.mock import patch

        from taskonaut.workflow import TurnWorkflow

        with (
            patch("taskonaut.workflow.AgentEventStream"),
            patch("taskonaut.workflow.workflow.in_workflow", return_value=False),
        ):
            visit = TurnWorkflow("turn", root_visit=1)
            with self.assertRaises(MissingNodeOutputs) as transported:
                async with visit.agent_visit_lifetime():
                    raise failure.exception
        self.assertEqual(output_failure_notice(transported.exception), output_failure_notice(diagnostic))
        self.assertTrue(transported.exception.__suppress_context__)

    async def test_other_exhausted_validation_is_not_missing_outputs(self):
        from pydantic_ai import Agent
        from pydantic_ai.exceptions import UnexpectedModelBehavior
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        from taskonaut.failure_diagnostics import exhausted_output_error

        node = AgentNode(id="step", label="Step", selection=ModelSelection(model="test"),
                         outputs=("request",), outcomes=("next",))

        def model(_messages, _info):
            return ModelResponse(parts=[ToolCallPart("final_result", {
                "outcome": "next", "summary": "Ready.", "data": {"request": 42},
            })])

        agent = Agent(FunctionModel(model), retries=2)
        with self.assertRaises(UnexpectedModelBehavior) as failure:
            await agent.run("Run the step", output_type=[
                graph_result_output(node, (), {"request": "text"}), DeferredToolRequests,
            ])
        self.assertIsNone(exhausted_output_error(failure.exception))
        self.assertIsNone(exhausted_output_error(UnexpectedModelBehavior("unrelated")))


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
            protocol="responses", decision_bound=None,
            authorize=lambda _role: None,
        )
        self.security = SimpleNamespace(
            seal=lambda s: b"sealed:" + (s if isinstance(s, str) else json.dumps(s)).encode(),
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
        self.database.graphs = self.graphs

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def _seed(self, manifest: AgentGraphDefinition, *, node_id: str = "step") -> None:
        routes = self.graphs.route_pins(manifest)
        async with self.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="p", role="admin", enabled=True, auth_version="v1"))
            db.add(Turn(id="turn", session_id="session", actor_id="actor", request_key="turn",
                        request_fingerprint="f", prompt="fixture", model="test", status="running",
                        workflow_id="taskonaut-turn-turn"))
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=manifest.id, revision=1, revision_digest="a" * 64,
                manifest=manifest.model_dump_json(), routes=routes,
                manifest_digest=self.graphs.manifest_digest(manifest, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id=node_id, visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id=node_id, started_at=datetime.now(UTC).isoformat()))

    async def test_complete_validates_required_outputs(self):
        manifest = AgentGraphDefinition(
            id="req-out",
            name="Req Out",
            entry_node_id="step",
            nodes=(
                AgentNode(
                    id="step",
                    label="Step",
                    selection=ModelSelection(model="test", effort=None),
                    outputs=("report", "metrics"),
                    outcomes=("done",),
                ),
                AgentNode(
                    id="consumer",
                    label="Consumer",
                    selection=ModelSelection(model="test", effort=None),
                    outputs=("rendered",),
                    outcomes=("done",),
                    inputs={"report": ReferenceBinding(node_id="step", field="report")},
                ),
            ),
            edges=(
                AgentEdge(id="e1", source_node_id="step", on_outcome="done", target_node_id="consumer"),
                AgentEdge(id="e2", source_node_id="consumer", on_outcome="done", target_node_id=None),
            ),
        )
        await self._seed(manifest)

        async with self.sessions() as db:
            binding, _node = await self.graphs.binding(db, "turn")
        scope = SimpleNamespace(turn_id="turn", session_id="session", graph=binding, model="test",
                                acceptance_review_id=None, actor_id="actor", authority_id=None)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()

        # Missing required outputs raises PermissionError naming the node and fields.
        with self.assertRaisesRegex(
            PermissionError, "Node 'step' result is missing declared outputs: report, metrics",
        ):
            await self.graphs.complete(scope, NodeResult(outcome="done", summary="Missing data"), conversation, self.objects)

        # Providing partial required outputs names only the absent field.
        with self.assertRaisesRegex(
            PermissionError, "Node 'step' result is missing declared outputs: metrics",
        ):
            await self.graphs.complete(scope, NodeResult(
                outcome="done", summary="Partial data", data={"report": "Full Report"}
            ), conversation, self.objects)

        # An extra data key is preserved but never substitutes for a declared output.
        exact = {"report": "Full Report", "metrics": {"acc": 0.99}, "note": "extra"}
        terminal = await self.graphs.complete(scope, NodeResult(
            outcome="done", summary="Complete data", data=exact,
        ), conversation, self.objects)
        self.assertFalse(terminal)

        # The consumer receives the exact persisted value of every declared field.
        async with self.sessions() as db:
            next_binding, next_node = await self.graphs.binding(db, "turn")
            handoff = await self.graphs.previous_outputs(db, next_binding, manifest)
        self.assertEqual(next_binding.visit, 2)
        self.assertEqual(next_node.id, "consumer")
        self.assertEqual(handoff, {"step": exact})

        # The model contract names every declared field before inference.
        self.assertIn("Required NodeResult.data fields: report, metrics", graph_result_instruction(manifest.node("step"), ()))

        # Check steps projection reflects the saved data
        async with self.sessions() as db:
            steps_page = await self.graphs.steps(db, "turn")
        step = next(item for item in steps_page.steps if item.node_id == "step")
        self.assertEqual(step.output_data, exact)
        self.assertIsNone(step.error)
