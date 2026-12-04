"""Evidence gates count distinct required deciders over one exact version.

A gate approves on its authored number of independent acceptances; a missing
decider beyond that number is not a rejection, while one explicit rejection
still blocks. Only one gate may own a reviewed artifact, and a decider stays
read-only and binds the criteria the gate reviews.
"""

import unittest

from taskonaut.agent_graph_contracts import AgentGraphDefinition, EvidenceGateNode
from taskonaut.agent_graph_evidence import DecisionRecord, SubjectVersion, gate_result

VERSION = "a" * 64


def decision(decider, outcome="accepted"):
    return DecisionRecord.model_validate({
        "gate_id": "gate",
        "version_digest": VERSION,
        "decider": decider,
        "visit": 1,
        "model": "model",
        "session_id": "session",
        "turn_id": "run",
        "actor_id": "admin",
        "outcome": outcome,
        "reason": "Reviewed the exact version.",
        "submitted_at": "2026-01-01T00:00:00+00:00",
    })


def gate_node(*, required, deciders=("review_a", "review_b"), subject=("plan",), inputs=None):
    return EvidenceGateNode.model_validate({
        "kind": "evidence_gate",
        "id": "gate",
        "label": "Gate",
        "outcomes": ["approved", "blocked"],
        "subject": list(subject),
        "deciders": list(deciders),
        "required_decisions": required,
        "inputs": inputs or {},
        "outputs": ["decisions", "version", "approved", "reasons"],
    })


def subject_version():
    return SubjectVersion(
        digest=VERSION, artifact_digests={"plan": "d"}, producers={"plan": "author"},
        values={"plan": "Plan v1"}, criteria={},
    )


def agent(node_id, outcomes=("done",), *, outputs=(), inputs=None, tools=()):
    return {
        "kind": "agent",
        "id": node_id,
        "label": node_id.title(),
        "outcomes": list(outcomes),
        "outputs": list(outputs),
        "inputs": inputs or {},
        "tools": list(tools),
        "selection": {"model": "model", "effort": None},
        "instructions": f"Run the {node_id} visit.",
    }


def gate_definition(node_id, subject, deciders):
    return {
        "kind": "evidence_gate",
        "id": node_id,
        "label": node_id.title(),
        "outcomes": ["approved", "blocked"],
        "subject": list(subject),
        "deciders": list(deciders),
        "required_decisions": 1,
        "outputs": ["decisions", "version", "approved", "reasons"],
    }


def evidence_graph(*, extra_gate=False, second_subject="spec"):
    nodes = [
        agent("author", ("ready",), outputs=("plan", "spec")),
        agent("review_a"),
        agent("review_b"),
        gate_definition("gate", ("plan",), ("review_a", "review_b")),
        agent("apply"),
    ]
    edges = [
        {"id": "author-a", "source_node_id": "author", "on_outcome": "ready", "target_node_id": "review_a"},
        {"id": "author-b", "source_node_id": "author", "on_outcome": "ready", "target_node_id": "review_b"},
        {"id": "a-gate", "source_node_id": "review_a", "on_outcome": "done", "target_node_id": "gate"},
        {"id": "b-gate", "source_node_id": "review_b", "on_outcome": "done", "target_node_id": "gate"},
        {"id": "gate-apply", "source_node_id": "gate", "on_outcome": "approved", "target_node_id": "apply"},
        {"id": "gate-end", "source_node_id": "gate", "on_outcome": "blocked", "target_node_id": None},
        {"id": "apply-end", "source_node_id": "apply", "on_outcome": "done", "target_node_id": None},
    ]
    needs = [
        {"node_id": "review_a", "source_node_id": "author", "artifact_ids": ["plan"]},
        {"node_id": "review_b", "source_node_id": "author", "artifact_ids": ["plan"]},
        {"node_id": "gate", "source_node_id": "review_a", "artifact_ids": []},
        {"node_id": "gate", "source_node_id": "review_b", "artifact_ids": []},
        {"node_id": "apply", "source_node_id": "gate", "artifact_ids": []},
        {"node_id": "apply", "source_node_id": "author", "artifact_ids": ["plan"]},
    ]
    if extra_gate:
        nodes.append(agent("review_c"))
        nodes.append(gate_definition("second", (second_subject,), ("review_c",)))
        edges.extend([
            {"id": "author-c", "source_node_id": "author", "on_outcome": "ready", "target_node_id": "review_c"},
            {"id": "c-gate", "source_node_id": "review_c", "on_outcome": "done", "target_node_id": "second"},
            {"id": "second-apply", "source_node_id": "second", "on_outcome": "approved", "target_node_id": "apply"},
            {"id": "second-end", "source_node_id": "second", "on_outcome": "blocked", "target_node_id": None},
        ])
        needs.extend([
            {"node_id": "review_c", "source_node_id": "author", "artifact_ids": ["plan", "spec"]},
            {"node_id": "second", "source_node_id": "review_c", "artifact_ids": []},
            {"node_id": "apply", "source_node_id": "second", "artifact_ids": []},
        ])
    return {
        "id": "evidence-graph",
        "name": "Evidence graph",
        "entry_node_id": "author",
        "nodes": nodes,
        "edges": edges,
        "artifact_outputs": [
            {"id": "plan", "node_id": "author", "name": "plan.txt", "type": "text"},
            {"id": "spec", "node_id": "author", "name": "spec.txt", "type": "text"},
        ],
        "needs": needs,
    }


class GateResultTests(unittest.TestCase):
    def test_required_subset_of_declared_deciders_approves(self):
        gate = gate_node(required=1, deciders=("review_a", "review_b", "review_c"))
        result = gate_result(gate, subject_version(), (decision("review_b"),))

        self.assertEqual(result.outcome, "approved")
        self.assertEqual(result.data["reasons"], [])
        self.assertEqual(result.data["approved"], {"plan": "Plan v1"})
        self.assertEqual([item["decider"] for item in result.data["decisions"]], ["review_b"])

    def test_two_required_decisions_need_two_distinct_acceptances(self):
        gate = gate_node(required=2, deciders=("review_a", "review_b", "review_c"))
        approved = gate_result(gate, subject_version(), (decision("review_a"), decision("review_c")))
        self.assertEqual(approved.outcome, "approved")
        self.assertEqual(approved.data["reasons"], [])

        blocked = gate_result(gate, subject_version(), (decision("review_a"),))
        self.assertEqual(blocked.outcome, "blocked")
        self.assertEqual(blocked.data["approved"], {})
        missing = [item["decider"] for item in blocked.data["reasons"] if item["code"] == "decision_missing"]
        self.assertEqual(missing, ["review_b", "review_c"])
        self.assertIn("decisions_insufficient", [item["code"] for item in blocked.data["reasons"]])

    def test_one_rejection_blocks_an_otherwise_sufficient_gate(self):
        gate = gate_node(required=1, deciders=("review_a", "review_b"))
        result = gate_result(
            gate, subject_version(),
            (decision("review_a"), decision("review_b", "changes_requested")),
        )
        self.assertEqual(result.outcome, "blocked")
        self.assertEqual(result.data["reasons"][0]["code"], "changes_requested")


class EvidenceContractTests(unittest.TestCase):
    def test_two_gates_cannot_own_one_artifact(self):
        AgentGraphDefinition.model_validate(evidence_graph(extra_gate=True))
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(evidence_graph(extra_gate=True, second_subject="plan"))
        self.assertIn("claimed by evidence gates", str(raised.exception))

    def test_decider_cannot_hold_the_graph_write_tool(self):
        graph = evidence_graph()
        graph["nodes"][1]["tools"] = [{"kind": "builtin", "name": "graph_write_file"}]
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(graph)
        self.assertIn("must not hold a write tool", str(raised.exception))

    def test_decider_cannot_declare_a_gate_decision_outcome(self):
        graph = evidence_graph()
        graph["nodes"][1]["outcomes"] = ["approved"]
        next(edge for edge in graph["edges"] if edge["id"] == "a-gate")["on_outcome"] = "approved"
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(graph)
        self.assertIn("gate decision outcome", str(raised.exception))

    def test_decider_must_bind_the_reviewed_criteria(self):
        graph = evidence_graph()
        graph["nodes"][3]["inputs"] = {"criteria": {"kind": "input", "key": "prompt"}}
        graph["nodes"][1]["inputs"] = {"criteria": {"kind": "literal", "value": "other criteria"}}
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(graph)
        self.assertIn("binds criterion 'criteria'", str(raised.exception))

    def test_gate_criteria_use_the_prompt_binding_only(self):
        with self.assertRaises(ValueError):
            gate_node(required=1, inputs={"criteria": {"kind": "reference", "node_id": "author", "field": "plan"}})
        with self.assertRaises(ValueError):
            gate_node(required=1, inputs={"criteria": {"kind": "input", "key": "goal"}})


if __name__ == "__main__":
    unittest.main()
