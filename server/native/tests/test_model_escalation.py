"""Tests for deterministic model escalation policy and failure counting."""

import unittest
from types import SimpleNamespace

from pydantic import ValidationError

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    EvidenceGateNode,
    GraphArtifactOutput,
    GraphNeed,
    ModelSelection,
)
from taskonaut.agent_graph_escalation import (
    ModelEscalationPolicy,
    all_model_selections,
    count_prior_node_failures,
    distinct_model_compatible,
    effective_selection,
    validate_escalation_fields,
)
from taskonaut.inference_routes import ReasoningEffort


def _visit(
    node_id: str,
    ordinal: int,
    *,
    output_digest: str | None = "a" * 64,
    turn_id: str = "run-1",
    invocation_id: str | None = None,
):
    return SimpleNamespace(
        turn_id=turn_id,
        invocation_id=invocation_id,
        ordinal=ordinal,
        node_id=node_id,
        output_digest=output_digest,
    )


class ModelEscalationPolicyTests(unittest.TestCase):
    def test_empty_policy_is_valid(self) -> None:
        policy = ModelEscalationPolicy()
        self.assertIsNone(policy.escalation_model)
        self.assertIsNone(policy.escalation_effort)
        self.assertIsNone(policy.escalate_after_failures)

    def test_valid_policy_with_and_without_effort(self) -> None:
        p1 = ModelEscalationPolicy(escalation_model="strong", escalate_after_failures=2)
        self.assertEqual(p1.escalation_model, "strong")
        self.assertIsNone(p1.escalation_effort)
        self.assertEqual(p1.escalate_after_failures, 2)

        p2 = ModelEscalationPolicy(
            escalation_model="strong",
            escalation_effort=ReasoningEffort.HIGH,
            escalate_after_failures=1,
        )
        self.assertEqual(p2.escalation_effort, ReasoningEffort.HIGH)
        p2.validate_against(ModelSelection(model="fast"))

        p3 = ModelEscalationPolicy(escalation_model="strong", escalate_after_failures=8)
        self.assertEqual(p3.escalate_after_failures, 8)

    def test_iff_and_bounds_validation(self) -> None:
        with self.assertRaises(ValidationError):
            ModelEscalationPolicy(escalation_model="strong")
        with self.assertRaises(ValidationError):
            ModelEscalationPolicy(escalate_after_failures=2)
        with self.assertRaises(ValidationError):
            ModelEscalationPolicy(escalation_effort=ReasoningEffort.HIGH)
        with self.assertRaises(ValidationError):
            ModelEscalationPolicy(escalation_model="strong", escalate_after_failures=0)
        with self.assertRaises(ValidationError):
            ModelEscalationPolicy(escalation_model="strong", escalate_after_failures=9)
        with self.assertRaises(ValidationError):
            ModelEscalationPolicy(escalation_model="strong", escalate_after_failures=True)  # type: ignore[arg-type]

    def test_validate_escalation_fields_rejects_same_model(self) -> None:
        primary = ModelSelection(model="fast", effort=ReasoningEffort.LOW)
        with self.assertRaises(ValueError):
            validate_escalation_fields(primary, "fast", "high", 2)
        validate_escalation_fields(primary, "strong", "high", 2)
        validate_escalation_fields(primary, None, None, None)
        with self.assertRaises(ValueError):
            validate_escalation_fields(primary, "strong", "invalid-effort", 2)


class FailureCountingTests(unittest.TestCase):
    def test_counts_settled_visits_deduplicated_and_node_scoped(self) -> None:
        visits = [
            _visit("other", 1),
            _visit("worker", 2),
            _visit("worker", 2),  # duplicate record for same visit
            _visit("worker", 3),
            _visit("worker", 4, output_digest=None),  # current open visit
        ]
        self.assertEqual(count_prior_node_failures(visits, "worker"), 2)
        self.assertEqual(count_prior_node_failures(visits, "other"), 1)
        self.assertEqual(count_prior_node_failures(visits, "missing"), 0)

    def test_rework_and_subworkflow_attempts(self) -> None:
        visits = [_visit("worker", 1)]
        # Rework folds via max so 1 settled visit + 1 rework event == 1 failure, not 2
        self.assertEqual(count_prior_node_failures(visits, "worker", rework_attempts=1), 1)
        self.assertEqual(count_prior_node_failures(visits, "worker", rework_attempts=3), 3)
        # Subworkflow attempt is 1-based
        self.assertEqual(count_prior_node_failures([], "worker", subworkflow_attempt=1), 0)
        self.assertEqual(count_prior_node_failures([], "worker", subworkflow_attempt=2), 1)
        self.assertEqual(count_prior_node_failures(visits, "worker", rework_attempts=1, subworkflow_attempt=2), 2)

    def test_invalid_arguments_raise(self) -> None:
        with self.assertRaises(ValueError):
            count_prior_node_failures([], "worker", rework_attempts=-1)
        with self.assertRaises(ValueError):
            count_prior_node_failures([], "worker", subworkflow_attempt=0)
        with self.assertRaises(ValueError):
            count_prior_node_failures([], "worker", rework_attempts=True)  # type: ignore[arg-type]


class EffectiveSelectionTests(unittest.TestCase):
    def test_switches_at_threshold_with_flat_and_embedded_fields(self) -> None:
        primary = ModelSelection(model="fast", effort=ReasoningEffort.LOW)
        flat_node = SimpleNamespace(
            selection=primary,
            escalation_model="strong",
            escalation_effort="high",
            escalate_after_failures=2,
        )
        self.assertEqual(effective_selection(flat_node, 0), primary)
        self.assertEqual(effective_selection(flat_node, 1), primary)
        self.assertEqual(
            effective_selection(flat_node, 2),
            ModelSelection(model="strong", effort=ReasoningEffort.HIGH),
        )
        self.assertEqual(
            effective_selection(flat_node, 5),
            ModelSelection(model="strong", effort=ReasoningEffort.HIGH),
        )

        embedded_node = SimpleNamespace(
            selection=primary,
            escalation=ModelEscalationPolicy(
                escalation_model="strong",
                escalation_effort=ReasoningEffort.MEDIUM,
                escalate_after_failures=1,
            ),
        )
        self.assertEqual(effective_selection(embedded_node, 0), primary)
        self.assertEqual(
            effective_selection(embedded_node, 1),
            ModelSelection(model="strong", effort=ReasoningEffort.MEDIUM),
        )

    def test_plain_agent_node_without_escalation(self) -> None:
        node = AgentNode(
            id="worker",
            label="Worker",
            outcomes=("done",),
            selection=ModelSelection(model="fast"),
        )
        self.assertEqual(effective_selection(node, 0), node.selection)
        self.assertEqual(effective_selection(node, 10), node.selection)

    def test_negative_or_bool_failure_count_rejected(self) -> None:
        node = SimpleNamespace(selection=ModelSelection(model="fast"))
        with self.assertRaises(ValueError):
            effective_selection(node, -1)
        with self.assertRaises(ValueError):
            effective_selection(node, True)  # type: ignore[arg-type]


class DistinctModelCompatibilityTests(unittest.TestCase):
    def test_escalation_model_participates_in_distinct_model_check(self) -> None:
        producer = SimpleNamespace(
            selection=ModelSelection(model="fast"),
            escalation_model="strong",
            escalation_effort="high",
            escalate_after_failures=2,
            model_selections=lambda: (ModelSelection(model="fast"),),
        )
        colliding_decider = AgentNode(
            id="reviewer",
            label="Reviewer",
            outcomes=("approved", "changes_requested"),
            selection=ModelSelection(model="strong"),
        )
        disjoint_decider = AgentNode(
            id="reviewer2",
            label="Reviewer 2",
            outcomes=("approved", "changes_requested"),
            selection=ModelSelection(model="auditor"),
        )
        self.assertEqual(
            {s.model for s in all_model_selections(producer)},
            {"fast", "strong"},
        )
        self.assertFalse(distinct_model_compatible(producer, colliding_decider))
        self.assertTrue(distinct_model_compatible(producer, disjoint_decider))

    def test_existing_evidence_gate_distinct_model_definition(self) -> None:
        definition = AgentGraphDefinition(
            id="gate-test",
            name="Gate Test",
            entry_node_id="producer",
            artifact_outputs=(
                GraphArtifactOutput(id="doc", name="Doc", type="text", node_id="producer"),
            ),
            nodes=(
                AgentNode(
                    id="producer",
                    label="Producer",
                    outcomes=("done",),
                    outputs=("doc",),
                    selection=ModelSelection(model="fast"),
                ),
                AgentNode(
                    id="reviewer",
                    label="Reviewer",
                    outcomes=("done",),
                    selection=ModelSelection(model="auditor"),
                ),
                EvidenceGateNode(
                    id="gate",
                    label="Gate",
                    subject=("doc",),
                    deciders=("reviewer",),
                    distinct_model=True,
                    outcomes=("approved", "blocked"),
                ),
            ),
            edges=(
                AgentEdge(id="e1", source_node_id="producer", on_outcome="done", target_node_id="reviewer"),
                AgentEdge(id="e2", source_node_id="reviewer", on_outcome="done", target_node_id="gate"),
                AgentEdge(id="e3", source_node_id="gate", on_outcome="approved", target_node_id=None),
                AgentEdge(id="e4", source_node_id="gate", on_outcome="blocked", target_node_id=None),
            ),
            needs=(
                GraphNeed(node_id="reviewer", source_node_id="producer", artifact_ids=("doc",)),
                GraphNeed(node_id="gate", source_node_id="reviewer"),
            ),
        )
        self.assertTrue(
            distinct_model_compatible(definition.node("producer"), definition.node("reviewer"))
        )
