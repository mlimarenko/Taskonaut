"""Deterministic model escalation policy and failure counting for agent graph nodes."""

from collections.abc import Iterable
from typing import Any, Self

from pydantic import Field, model_validator

from .agent_graph_contracts import GraphContract
from .inference_routes import ReasoningEffort
from .model_catalog import ModelAlias, ModelSelection

MAX_ESCALATE_AFTER_FAILURES = 8


class ModelEscalationPolicy(GraphContract):
    """Escalation target applied after a deterministic failure threshold.

    ``escalation_model`` and ``escalate_after_failures`` must either both be
    unset or both be set. ``escalation_effort`` is optional and requires
    ``escalation_model``.
    """

    escalation_model: ModelAlias | None = None
    escalation_effort: ReasoningEffort | None = None
    escalate_after_failures: int | None = Field(
        default=None, strict=True, ge=1, le=MAX_ESCALATE_AFTER_FAILURES,
    )

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        if self.escalation_model is None:
            if self.escalation_effort is not None:
                raise ValueError("An escalation effort requires an escalation model.")
            if self.escalate_after_failures is not None:
                raise ValueError("An escalation failure threshold requires an escalation model.")
        elif self.escalate_after_failures is None:
            raise ValueError("An escalation model requires escalate_after_failures.")
        return self

    def validate_against(self, primary_selection: ModelSelection) -> None:
        if self.escalation_model is not None and self.escalation_model == primary_selection.model:
            raise ValueError("The escalation model must differ from the primary model.")


def validate_escalation_fields(
    primary_selection: ModelSelection,
    escalation_model: str | None,
    escalation_effort: str | None,
    escalate_after_failures: int | None,
) -> None:
    """Validate flat escalation fields against a node's primary selection."""
    policy = ModelEscalationPolicy(
        escalation_model=escalation_model,
        escalation_effort=ReasoningEffort(escalation_effort) if isinstance(escalation_effort, str) else escalation_effort,
        escalate_after_failures=escalate_after_failures,
    )
    policy.validate_against(primary_selection)


def _node_policy(node: Any) -> ModelEscalationPolicy | None:
    embedded = getattr(node, "escalation", None)
    if isinstance(embedded, ModelEscalationPolicy):
        return embedded
    escalation_model = getattr(node, "escalation_model", None)
    escalation_effort = getattr(node, "escalation_effort", None)
    escalate_after_failures = getattr(node, "escalate_after_failures", None)
    if escalation_model is None and escalation_effort is None and escalate_after_failures is None:
        return None
    return ModelEscalationPolicy(
        escalation_model=escalation_model,
        escalation_effort=ReasoningEffort(escalation_effort) if isinstance(escalation_effort, str) else escalation_effort,
        escalate_after_failures=escalate_after_failures,
    )


def count_prior_node_failures(
    visits: Iterable[Any],
    node_id: str,
    *,
    rework_attempts: int = 0,
    subworkflow_attempt: int = 1,
) -> int:
    """Count prior failed/superseded attempts for ``node_id`` deterministically.

    Each settled visit of ``node_id`` (identified uniquely by ``turn_id``,
    ``invocation_id`` and ``ordinal`` when present) represents one prior
    execution. ``rework_attempts`` is folded with ``max`` rather than summed so
    a single rework cycle does not double-count alongside its settled visit.
    ``subworkflow_attempt`` is 1-based and contributes ``subworkflow_attempt - 1``
    prior failed child invocations.
    """
    if type(rework_attempts) is not int or rework_attempts < 0:
        raise ValueError("rework_attempts must be a non-negative integer.")
    if type(subworkflow_attempt) is not int or subworkflow_attempt < 1:
        raise ValueError("subworkflow_attempt must be an integer >= 1.")
    seen: set[tuple[Any, Any, Any]] = set()
    prior_settled = 0
    for index, visit in enumerate(visits):
        if getattr(visit, "node_id", None) != node_id:
            continue
        if not getattr(visit, "output_digest", None):
            continue
        ordinal = getattr(visit, "ordinal", None)
        if ordinal is not None:
            key = (getattr(visit, "turn_id", None), getattr(visit, "invocation_id", None), ordinal)
        else:
            key = (getattr(visit, "turn_id", None), getattr(visit, "invocation_id", None), index)
        if key in seen:
            continue
        seen.add(key)
        prior_settled += 1
    return max(prior_settled, rework_attempts) + (subworkflow_attempt - 1)


def effective_selection(node: Any, failure_count: int) -> ModelSelection:
    """Return the active ``ModelSelection`` for ``node`` after ``failure_count`` failures."""
    if type(failure_count) is not int or failure_count < 0:
        raise ValueError("failure_count must be a non-negative integer.")
    primary: ModelSelection = node.selection
    policy = _node_policy(node)
    if policy is None or policy.escalation_model is None or policy.escalate_after_failures is None:
        return primary
    policy.validate_against(primary)
    if failure_count >= policy.escalate_after_failures:
        return ModelSelection(model=policy.escalation_model, effort=policy.escalation_effort)
    return primary


def all_model_selections(node: Any) -> tuple[ModelSelection, ...]:
    """Return all declared selections for ``node``, including any escalation target."""
    base = node.model_selections() if hasattr(node, "model_selections") else (node.selection,)
    policy = _node_policy(node)
    if policy is None or policy.escalation_model is None:
        return tuple(base)
    policy.validate_against(node.selection)
    escalation = ModelSelection(model=policy.escalation_model, effort=policy.escalation_effort)
    if escalation in base:
        return tuple(base)
    return (*base, escalation)


def distinct_model_compatible(producer: Any, decider: Any) -> bool:
    """Check whether producer and decider model sets are disjoint (including escalation)."""
    producer_models = {item.model for item in all_model_selections(producer)}
    decider_models = {item.model for item in all_model_selections(decider)}
    return not (producer_models & decider_models)
