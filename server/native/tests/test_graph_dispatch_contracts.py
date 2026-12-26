"""Product graph dispatch contracts and historical integrity."""

import hashlib
import json
import unittest

from pydantic import ValidationError

from taskonaut.agent_graph_contracts import (
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    DeterministicNode,
    LiteralBinding,
    NodeResult,
    canonical_content,
    content_digest,
    persisted_content_digest,
)
from taskonaut.agent_graph_predicates import (
    PredicateError,
    PredicateMissing,
    evaluate_predicate,
    validate_json_value,
    validate_predicate,
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class DispatchContracts(unittest.TestCase):
    def test_outcome_mapping_is_explicit_and_declared(self):
        node = DeterministicNode(
            id="fetch",
            label="Fetch",
            operation="gitlab_projects",
            grant_id="g",
            outcomes=("ok", "failure"),
            success_outcome="ok",
            error_outcome="failure",
        )
        self.assertEqual((node.grant_id, node.success_outcome, node.error_outcome), ("g", "ok", "failure"))
        with self.assertRaises(ValidationError):
            DeterministicNode(id="fetch", label="Fetch", operation="op", outcomes=("success",))
        with self.assertRaises(ValidationError):
            ConditionNode(id="check", label="Check", predicate="True", outcomes=("true", "false"))
        condition = ConditionNode(
            id="check",
            label="Check",
            predicate="True",
            outcomes=("yes", "no", "absent", "invalid"),
            true_outcome="yes",
            false_outcome="no",
            missing_outcome="absent",
            error_outcome="invalid",
        )
        self.assertEqual(condition.missing_outcome, "absent")
        with self.assertRaises(ValidationError):
            ConditionNode(
                id="check",
                label="Check",
                predicate="True",
                outcomes=("true", "false", "error"),
                missing_outcome="error",
            )
        with self.assertRaises(ValidationError):
            DeterministicNode(
                id="fetch",
                label="Fetch",
                operation="op",
                grant_id="g",
                outcomes=("success",),
                error_outcome="success",
            )
        with self.assertRaises(ValidationError):
            ConditionNode(
                id="check",
                label="Check",
                predicate="False and dangerous()",
                outcomes=("true", "false", "missing", "error"),
            )

    def test_historical_integrity(self):
        # Serialized by the graph contracts before typed nodes were introduced.
        old_node = {
            "id": "worker",
            "label": "Worker",
            "selection": {"model": "test", "effort": None},
            "instructions": "",
            "tools": [],
            "outcomes": ["done"],
            "limits": {"visits": 16, "inference_requests": 32, "deadline_seconds": 900},
        }
        old_graph = {
            "id": "example",
            "name": "Example",
            "entry_node_id": "worker",
            "nodes": [old_node],
            "edges": [
                {"id": "end", "source_node_id": "worker", "on_outcome": "done", "target_node_id": None}
            ],
            "limits": {
                "visits": 32,
                "transitions": 32,
                "model_steps": 100,
                "inference_requests": 100,
                "tool_calls": 256,
                "deadline_seconds": 3600,
            },
            "allow_entry_override": False,
            "system_policy": "native-v1",
        }
        old_result = {"outcome": "done", "summary": "Finished", "artifacts": []}
        routes = '{"worker":"route"}'
        graph = AgentGraphDefinition.model_validate(old_graph)
        self.assertEqual(persisted_content_digest(json.dumps(old_graph)), digest(old_graph))
        self.assertEqual(persisted_content_digest(json.dumps(old_node).encode()), digest(old_node))
        self.assertEqual(persisted_content_digest(json.dumps(old_result)), digest(old_result))
        self.assertEqual(canonical_content(graph), graph.model_dump(mode="json"))
        self.assertEqual(content_digest(graph), digest(graph.model_dump(mode="json")))
        self.assertEqual(
            content_digest(graph.node("worker")), digest(graph.node("worker").model_dump(mode="json"))
        )
        self.assertEqual(
            content_digest(NodeResult.model_validate(old_result)),
            digest(NodeResult.model_validate(old_result).model_dump(mode="json")),
        )
        self.assertNotEqual(
            digest([canonical_content(graph), json.loads(routes)]), digest([old_graph, json.loads(routes)])
        )
        self.assertEqual(graph.model_dump(mode="json")["nodes"][0]["kind"], "agent")
        self.assertEqual(NodeResult.model_validate(old_result).model_dump(mode="json")["data"], {})
        enriched = AgentNode.model_validate(
            {**old_node, "inputs": {"x": {"kind": "literal", "value": 1}}, "outputs": ["result"]}
        )
        self.assertNotEqual(content_digest(enriched), digest(old_node))
        self.assertNotEqual(
            content_digest(NodeResult.model_validate({**old_result, "data": {"x": 1}})), digest(old_result)
        )
        conditional = {
            "kind": "condition",
            "id": "check",
            "label": "Check",
            "predicate": "x == 1",
            "inputs": {"x": {"kind": "reference", "node_id": "worker", "field": "result"}},
            "outcomes": ["true", "false", "missing", "error"],
        }
        linked = {
            **old_graph,
            "nodes": [old_node, conditional],
            "edges": [
                {"id": "next", "source_node_id": "worker", "on_outcome": "done", "target_node_id": "check"},
                *[
                    {"id": outcome, "source_node_id": "check", "on_outcome": outcome, "target_node_id": None}
                    for outcome in conditional["outcomes"]
                ],
            ],
        }
        with self.assertRaises(ValidationError):
            AgentGraphDefinition.model_validate(linked)
        linked["nodes"][0] = {**old_node, "outputs": ["result"]}
        AgentGraphDefinition.model_validate(linked)

    def test_persisted_json_rejects_ambiguous_input(self):
        for raw in (
            '{"a":1,"a":2}',
            '{"a":{"b":1,"b":2}}',
            '{"a":NaN}',
            '{"a":1e999}',
            "[]",
            "null",
            b"\xff",
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                persisted_content_digest(raw)

    def test_predicate_outcomes_and_safety(self):
        self.assertTrue(
            evaluate_predicate("len(items) > 0 and record['ok']", {"items": [1], "record": {"ok": True}})
        )
        self.assertFalse(evaluate_predicate("len(items) > 0", {"items": []}))
        for expression, context in [("missing", {}), ("x['absent']", {"x": {}}), ("x[3]", {"x": []})]:
            with self.assertRaises(PredicateMissing):
                evaluate_predicate(expression, context)
        for expression in ("1", "bool(1)", "True and 1", "x.__class__", "len(x, x)", "x < 1", "1 is 1"):
            with self.assertRaises(PredicateError):
                evaluate_predicate(expression, {"x": {}})

        class Hostile:
            def __bool__(self):
                raise AssertionError("must not execute")

        with self.assertRaises(PredicateError):
            evaluate_predicate("x", {"x": Hostile()})
        with self.assertRaises(PredicateError):
            validate_json_value({"x": float("nan")})
        with self.assertRaises(PredicateError):
            validate_json_value([[[0]]] * 10001)
        with self.assertRaises(PredicateError):
            validate_json_value(["x" * 65536] * 17)
        with self.assertRaises(PredicateError):
            validate_json_value({"diff": "x" * (1024 * 1024 + 1)})
        result = NodeResult(outcome="done", summary="Done", data={"diff": "x" * 70000})
        self.assertEqual(len(result.data["diff"]), 70000)
        with self.assertRaises(PredicateError):
            validate_predicate("False and dangerous()")
        with self.assertRaises(ValidationError):
            LiteralBinding(value=Hostile())
        with self.assertRaises(ValidationError):
            NodeResult(outcome="done", summary="Done", data={"bad": Hostile()})


if __name__ == "__main__":
    unittest.main()
