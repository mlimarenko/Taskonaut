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


def agent(node_id, outcomes=("done",), *, outputs=(), inputs=None, tools=(), model="model"):
    return {
        "kind": "agent",
        "id": node_id,
        "label": node_id.title(),
        "outcomes": list(outcomes),
        "outputs": list(outputs),
        "inputs": inputs or {},
        "tools": list(tools),
        "selection": {"model": model, "effort": None},
        "instructions": f"Run the {node_id} visit.",
    }


def typed_definition(*, subject_type="text", verdicts=None, rework=True):
    values = verdicts if verdicts is not None else [
        {
            "decider": "typed", "choice": "accepted", "outcome": "accepted",
            "explanation": "The plan satisfies the authored criteria.",
        },
        {
            "decider": "typed", "choice": "changes_requested", "outcome": "changes_requested",
            "explanation": "The plan misses an authored check.", "step": "author",
        },
    ]
    gate = {
        **gate_definition("gate", ("plan",), ("typed",)),
        "distinct_model": True,
        "verdicts": values,
    }
    if rework:
        gate["rework"] = {"from_nodes": ["author"], "max_attempts": 2}
    return {
        "id": "typed-evidence",
        "name": "Typed evidence",
        "entry_node_id": "author",
        "nodes": [
            agent("author", ("ready",), outputs=("plan",), model="other"),
            {
                "kind": "decision", "id": "typed", "label": "Typed",
                "selection": {"model": "model", "effort": None},
                "instructions": "Judge the exact plan against the criteria.",
                "choices": {
                    "accepted": "Accept the plan.",
                    "changes_requested": "Return the plan for changes.",
                },
                "outcomes": ["accepted", "changes_requested"],
            },
            gate,
        ],
        "edges": [
            {"id": "author-typed", "source_node_id": "author", "on_outcome": "ready",
             "target_node_id": "typed"},
            {"id": "typed-accepted", "source_node_id": "typed", "on_outcome": "accepted",
             "target_node_id": "gate"},
            {"id": "typed-changes", "source_node_id": "typed", "on_outcome": "changes_requested",
             "target_node_id": "gate"},
            {"id": "gate-approved", "source_node_id": "gate", "on_outcome": "approved",
             "target_node_id": None},
            {"id": "gate-blocked", "source_node_id": "gate", "on_outcome": "blocked",
             "target_node_id": None},
        ],
        "artifact_outputs": [{"id": "plan", "node_id": "author", "name": "plan.txt", "type": subject_type}],
        "needs": [
            {"node_id": "typed", "source_node_id": "author", "artifact_ids": ["plan"]},
            {"node_id": "gate", "source_node_id": "typed", "artifact_ids": []},
        ],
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


class TypedDecisionsEvidenceContractTests(unittest.TestCase):
    """A typed Decisions decider selects only authored, version-bound verdicts."""

    def test_typed_decider_accepts_one_verdict_for_every_choice(self):
        graph = AgentGraphDefinition.model_validate(typed_definition())
        gate = next(node for node in graph.nodes if isinstance(node, EvidenceGateNode))
        self.assertEqual(
            set(gate.verdicts_for("typed")),
            {"accepted", "changes_requested"},
        )
        self.assertEqual(gate.verdicts_for("typed")["changes_requested"].step, "author")

    def test_typed_decider_requires_a_verdict_for_every_choice(self):
        values = [
            {"decider": "typed", "choice": "accepted", "outcome": "accepted",
             "explanation": "The plan satisfies the authored criteria."},
        ]
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(typed_definition(verdicts=values))
        self.assertIn("verdict for every choice", str(raised.exception))

    def test_agent_decider_cannot_declare_typed_verdicts(self):
        graph = evidence_graph()
        gate = graph["nodes"][3]
        gate["verdicts"] = [
            {"decider": "review_a", "choice": "done", "outcome": "accepted",
             "explanation": "Not a typed decider."},
        ]
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(graph)
        self.assertIn("only a decisions decider", str(raised.exception))

    def test_typed_decider_cannot_inspect_a_file_subject(self):
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(typed_definition(subject_type="file"))
        self.assertIn("cannot inspect a file subject", str(raised.exception))

    def test_typed_verdict_repair_step_must_be_an_authored_rework_step(self):
        values = typed_definition()["nodes"][2]["verdicts"]
        values[1]["step"] = "typed"
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(typed_definition(verdicts=values))
        self.assertIn("authored rejection step", str(raised.exception))
        values[1]["step"] = "author"
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(typed_definition(verdicts=values, rework=False))
        self.assertIn("authored rejection step", str(raised.exception))

    def test_typed_verdicts_must_retain_distinguishable_decisions(self):
        values = typed_definition()["nodes"][2]["verdicts"]
        values[1].update(outcome="accepted", explanation=values[0]["explanation"])
        values[1].pop("step")
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(typed_definition(verdicts=values))
        self.assertIn("distinguishable decisions", str(raised.exception))

    def test_every_typed_verdict_edge_must_lead_only_to_the_gate(self):
        graph = typed_definition()
        next(edge for edge in graph["edges"] if edge["id"] == "typed-changes")["target_node_id"] = None
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(graph)
        self.assertIn("lead only to gate", str(raised.exception))

    def test_typed_decider_must_receive_the_exact_reviewed_version(self):
        graph = typed_definition()
        next(need for need in graph["needs"] if need["node_id"] == "typed")["artifact_ids"] = []
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(graph)
        self.assertIn("exact reviewed version", str(raised.exception))

    def test_typed_decider_still_requires_a_distinct_model(self):
        graph = typed_definition()
        graph["nodes"][1]["selection"]["model"] = "other"
        with self.assertRaises(ValueError) as raised:
            AgentGraphDefinition.model_validate(graph)
        self.assertIn("model distinct", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
