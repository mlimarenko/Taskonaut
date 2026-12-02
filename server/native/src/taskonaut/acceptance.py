"""Evaluate acceptance evidence without executing or scheduling work.

The receipt registry is a trusted dependency, populated by authenticated adapters
or a durable receipt store, never from agent tool arguments. Callers may accept
receipt IDs from an agent, but must resolve their contents through that registry.
Pydantic validation establishes shape, not authenticity. This module neither
authenticates providers nor persists receipts or applies completion decisions.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .acceptance_contracts import (
    AcceptanceSubject,
    CommitSHA,
    DeploymentAcceptancePolicy,
    DeploymentSubject,
    Digest,
    GitSubject,
    Identifier,
    OperationAcceptancePolicy,
    OperationSubject,
    RecoveryOutcome,
    RequiredDeliverable,
    ResearchSubject,
    RuntimeRequirement,
)
from .goal_contracts import AcceptancePhase

CheckState = Literal["pending", "running", "success", "failed", "cancelled", "skipped"]
GapCategory = Literal[
    "deliverable_missing", "evidence_missing", "evidence_failed",
    "evidence_pending", "identity_mismatch", "superseded", "infrastructure",
]
AcceptanceOutcome = Literal["accepted", "blocked", "failed", "cancelled"]


class AcceptanceValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class AcceptanceGap(AcceptanceValue):
    """One reason the settlement did not accept, with its owner next action."""

    code: Identifier
    category: GapCategory
    next_action: str = Field(min_length=1, max_length=1000)


class Candidate(AcceptanceValue):
    """One goal generation and phase, with a discriminated immutable subject."""

    session_id: Identifier
    subject: AcceptanceSubject
    generation: int = Field(gt=0)
    phase: AcceptancePhase

    @model_validator(mode="after")
    def subject_matches_phase(self):
        expected = {
            "research": ResearchSubject,
            "operation": OperationSubject,
            "source": GitSubject,
        }.get(self.phase)
        if expected is not None and not isinstance(self.subject, expected):
            raise ValueError("This acceptance phase requires its own subject identity.")
        if self.phase in {"runtime", "runnable"} and not isinstance(self.subject, GitSubject | DeploymentSubject):
            raise ValueError("A target phase requires a Git or deployment subject.")
        return self


class ReviewerIdentity(AcceptanceValue):
    """Server-derived actor identity and execution session, not display names.

    Agent principal IDs identify the agent actor, not its shared requesting human.
    Human reviewers use their authenticated human principal and review session.
    """

    principal_id: Identifier
    session_id: Identifier


class AcceptancePolicy(AcceptanceValue):
    candidate: Candidate
    implementers: tuple[ReviewerIdentity, ...] = Field(min_length=1)
    required_checks: tuple[Identifier, ...] = ()
    advisory_checks: tuple[Identifier, ...] = ()
    runtime_requirement: RuntimeRequirement | None = None
    deployment: DeploymentAcceptancePolicy | None = None
    operation: OperationAcceptancePolicy | None = None
    research_coverage: tuple[Identifier, ...] = ()
    required_deliverables: tuple[RequiredDeliverable, ...] = ()

    @model_validator(mode="after")
    def coherent_requirements(self) -> AcceptancePolicy:
        for names in (self.required_checks, self.advisory_checks, self.research_coverage):
            if len(set(names)) != len(names):
                raise ValueError("Acceptance requirement identities must be unique.")
        if len({deliverable.code for deliverable in self.required_deliverables}) != len(
            self.required_deliverables
        ):
            raise ValueError("Required deliverable codes must be unique.")
        if set(self.required_checks) & set(self.advisory_checks):
            raise ValueError("A check cannot be both required and advisory.")
        if self.candidate.phase in {"source", "runtime", "runnable"} and not self.required_checks:
            raise ValueError("Source and target acceptance require explicit required checks.")
        if self.candidate.phase not in {"runtime", "runnable"} and (
            self.runtime_requirement is not None or self.deployment is not None
        ):
            raise ValueError("Only target acceptance requires a runtime or deployment identity.")
        if (self.candidate.phase == "operation") != (self.operation is not None):
            raise ValueError("Exactly the operation phase requires authenticated resource terms.")
        if self.candidate.phase in {"runtime", "runnable"} and (
            (self.runtime_requirement is None) == (self.deployment is None)
        ):
            raise ValueError("A target candidate requires exactly one runtime or deployment requirement.")
        if self.runtime_requirement is not None and isinstance(self.candidate.subject, GitSubject) and (
            self.runtime_requirement.source_sha != self.candidate.subject.sha
        ):
            raise ValueError("The expected runtime artifact must come from the candidate source SHA.")
        if self.deployment is not None and (
            not isinstance(self.candidate.subject, DeploymentSubject)
            or (self.deployment.target, self.deployment.source_sha, self.deployment.manifest_digest,
                self.deployment.artifact_digest) != (
                self.candidate.subject.target, self.candidate.subject.source_sha,
                self.candidate.subject.manifest_digest, self.candidate.subject.artifact_digest,
            )
        ):
            raise ValueError("The deployment terms and the candidate subject must name one exact deployment.")
        if self.operation is not None and (
            not isinstance(self.candidate.subject, OperationSubject)
            or (self.operation.resource, self.operation.intent_digest, self.operation.observed_state_digest) != (
                self.candidate.subject.resource, self.candidate.subject.intent_digest,
                self.candidate.subject.observed_state_digest,
            )
        ):
            raise ValueError("The operation terms and the candidate subject must name one exact operation.")
        if (self.candidate.phase == "research") != bool(self.research_coverage):
            raise ValueError("Only research acceptance requires explicit coverage items.")
        return self


class Receipt(AcceptanceValue):
    receipt_id: Identifier
    candidate: Candidate
    issuer: Identifier
    evidence_reference: Identifier


class ReviewReceipt(Receipt):
    kind: Literal["review"] = "review"
    reviewer: ReviewerIdentity
    outcome: Literal["accepted", "changes_requested"]


class CheckReceipt(Receipt):
    kind: Literal["check"] = "check"
    check: Identifier
    state: CheckState


class RuntimeReceipt(Receipt):
    kind: Literal["runtime"] = "runtime"
    target: Identifier
    artifact_id: Identifier
    artifact_source_sha: CommitSHA
    outcome: Literal["passed", "failed"]


class DeploymentReceipt(Receipt):
    kind: Literal["deployment"] = "deployment"
    target: Identifier
    source_sha: CommitSHA
    manifest_digest: Digest
    artifact_digest: Digest
    generation: int = Field(ge=0)
    data_preserved: Literal[True]
    recovery: RecoveryOutcome
    outcome: Literal["passed", "failed"]


class OperationReceipt(Receipt):
    kind: Literal["operation"] = "operation"
    resource: Identifier
    intent_digest: Digest
    observed_state_digest: Digest
    outcome: Literal["passed", "failed"]


class ExecutionReceipt(Receipt):
    """Proof that the accepted target actually ran, not only that it was installed."""

    kind: Literal["execution"] = "execution"
    target: Identifier
    entrypoints: tuple[Identifier, ...] = Field(min_length=1, max_length=32)
    outcome: Literal["passed", "failed"]


class ResearchReceipt(Receipt):
    kind: Literal["research"] = "research"
    covered_items: tuple[Identifier, ...] = Field(min_length=1)
    outcome: Literal["passed", "failed"]


AcceptanceReceipt = (
    ReviewReceipt | CheckReceipt | RuntimeReceipt | DeploymentReceipt | OperationReceipt
    | ExecutionReceipt | ResearchReceipt
)


class AcceptanceDecision(AcceptanceValue):
    """The structured settlement of one candidate; its outcome follows its gaps."""

    outcome: AcceptanceOutcome
    gaps: tuple[AcceptanceGap, ...]
    advisories: tuple[str, ...]
    receipt_ids: tuple[str, ...]

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"

    def with_gap(self, code: str) -> AcceptanceDecision:
        """Return the settlement with one further gap; used where policy still holds."""
        gaps = ordered_gaps((*self.gaps, acceptance_gap(code)))
        return self.model_copy(update={"gaps": gaps, "outcome": settlement_outcome(gaps)})


def ordered_gaps(gaps: Sequence[AcceptanceGap]) -> tuple[AcceptanceGap, ...]:
    """One gap per exact code, in the stable order the settlement reports."""
    unique: dict[str, AcceptanceGap] = {}
    for gap in gaps:
        unique.setdefault(gap.code, gap)
    return tuple(unique[code] for code in sorted(unique))


# One table owns the category and the owner next action of every gap code.
GAP_RULES: dict[str, tuple[GapCategory, str]] = {
    "acceptance_pending": (
        "evidence_pending",
        "Wait for the host-assigned independent review and its trusted receipts, then read the settlement.",
    ),
    "candidate_mismatch": (
        "identity_mismatch",
        "Submit a fresh candidate for the current goal generation and input frontier.",
    ),
    "check_missing": (
        "evidence_missing",
        "Wait for the required pipeline check to report, or select a pipeline that ran it.",
    ),
    "check_not_successful": (
        "evidence_failed",
        "Repair the failing required pipeline check and submit a fresh candidate commit.",
    ),
    "check_pending": (
        "evidence_pending",
        "Wait for the running required pipeline check, then read the settlement again.",
    ),
    "deliverable_missing": (
        "deliverable_missing",
        "Retain the required deliverable under the admitted contract, then submit a fresh candidate.",
    ),
    "deployment_artifact_missing": (
        "evidence_missing",
        "Retain the exact immutable artifact bytes the operator must materialize, then observe the deployment again.",
    ),
    "deployment_behavior_unmet": (
        "evidence_failed",
        "Restore the named target behavior and observe the configured deployment again.",
    ),
    "deployment_evidence_missing": (
        "evidence_missing",
        "Complete the operator deployment observation for the pinned artifact, target and generation.",
    ),
    "deployment_generation_stale": (
        "identity_mismatch",
        "Deploy the admitted artifact at or above the owner minimum generation and observe it again.",
    ),
    "deployment_identity_mismatch": (
        "identity_mismatch",
        "Discard the foreign deployment observation and verify the admitted target, artifact and manifest.",
    ),
    "deployment_verification_failed": (
        "evidence_failed",
        "Repair the failed target deployment or its recovery outcome and submit a fresh candidate.",
    ),
    "execution_evidence_missing": (
        "evidence_missing",
        "Observe a live entrypoint of the admitted artifact on the configured target.",
    ),
    "operation_evidence_missing": (
        "evidence_missing",
        "Complete the operator observation of the admitted resource, intent and state.",
    ),
    "operation_identity_mismatch": (
        "identity_mismatch",
        "Discard the foreign resource observation and verify the admitted resource identity and intent.",
    ),
    "operation_verification_failed": (
        "evidence_failed",
        "Repair the failed resource operation or its observed state and submit a fresh candidate.",
    ),
    "goal_budget": (
        "evidence_missing",
        "Raise the goal token budget or narrow the objective, then submit a fresh candidate.",
    ),
    "independent_review_missing": (
        "evidence_missing",
        "Wait for an independent reviewer's accepted opinion on this exact candidate.",
    ),
    "input_superseded": (
        "superseded",
        "Submit a fresh candidate for the current input frontier.",
    ),
    "receipt_unavailable": (
        "identity_mismatch",
        "Submit a fresh candidate so every referenced receipt is retained by the host.",
    ),
    "research_coverage_missing": (
        "evidence_missing",
        "Retain and review the missing research coverage item, then submit a fresh candidate.",
    ),
    "research_verification_failed": (
        "evidence_failed",
        "Repair the failed research review findings and submit a fresh report.",
    ),
    "review_changes_requested": (
        "evidence_failed",
        "Address the requested changes and submit a fresh candidate.",
    ),
    "reviewer_not_independent": (
        "evidence_missing",
        "Wait for a reviewer that is independent of every implementer.",
    ),
    "runtime_evidence_missing": (
        "evidence_missing",
        "Complete the operator-verified runtime observation for the pinned artifact and target.",
    ),
    "runtime_identity_mismatch": (
        "identity_mismatch",
        "Discard the foreign runtime observation and verify the admitted artifact and target.",
    ),
    "runtime_operator_verification_pending": (
        "evidence_pending",
        "Wait for the privileged installer operator observation, then read the settlement again.",
    ),
    "runtime_verification_failed": (
        "evidence_failed",
        "Repair the failed target verification for the pinned artifact and submit a fresh candidate.",
    ),
    "acceptance_infrastructure_failed": (
        "infrastructure",
        "Restore acceptance infrastructure and evidence storage, then resume the goal.",
    ),
}


def acceptance_gap(code: str) -> AcceptanceGap:
    """Classify one exact gap code through the single closed table."""
    category, next_action = GAP_RULES[code.split(":", 1)[0]]
    return AcceptanceGap(code=code, category=category, next_action=next_action)


def settlement_outcome(gaps: Sequence[AcceptanceGap]) -> AcceptanceOutcome:
    """Derive the outcome from gap categories; no free-text input decides it."""
    categories = {gap.category for gap in gaps}
    if "superseded" in categories:
        return "cancelled"
    if categories & {"evidence_failed", "infrastructure"}:
        return "failed"
    if categories:
        return "blocked"
    return "accepted"


def satisfied_deliverables(policy: AcceptancePolicy, selected: Sequence[AcceptanceReceipt]) -> set[str]:
    """Decide each deliverable from the candidate subject and trusted receipts only."""
    requirement = policy.runtime_requirement
    deployment = policy.deployment
    target_receipts = [
        receipt for receipt in selected
        if isinstance(receipt, RuntimeReceipt | DeploymentReceipt | OperationReceipt)
    ]
    evidence = {
        "source_commit": isinstance(policy.candidate.subject, GitSubject | DeploymentSubject),
        "report": any(
            isinstance(receipt, ResearchReceipt) and receipt.outcome == "passed"
            and set(policy.research_coverage) <= set(receipt.covered_items)
            for receipt in selected
        ),
        "artifact": (
            requirement is not None and any(
                isinstance(receipt, RuntimeReceipt) and receipt.outcome == "passed"
                and receipt.artifact_id == requirement.artifact_id
                for receipt in target_receipts
            )
        ) or (
            deployment is not None and any(
                isinstance(receipt, DeploymentReceipt) and receipt.outcome == "passed"
                and receipt.artifact_digest == deployment.artifact_digest
                for receipt in target_receipts
            )
        ),
        "target_observation": any(receipt.outcome == "passed" for receipt in target_receipts),
        "runnable": any(
            isinstance(receipt, ExecutionReceipt) and receipt.outcome == "passed" for receipt in selected
        ),
    }
    return {deliverable.code for deliverable in policy.required_deliverables if evidence[deliverable.kind]}


def evaluate_acceptance(
    policy: AcceptancePolicy,
    receipt_ids: Sequence[str],
    *,
    trusted_receipts: Mapping[str, AcceptanceReceipt],
) -> AcceptanceDecision:
    """Resolve references against trusted records and judge one exact candidate.

    Registry entries must be authoritative, current observations. Adapters select
    the applicable CI attempt before insertion; contradictory current receipts
    fail closed. Every current record for this candidate is considered, so an
    agent cannot hide a failed check or review by omitting its ID. Explicitly
    referenced old candidate receipts fail closed rather than counting as proof.
    A decision does not replace settlement or authorization checks.
    """
    gaps: list[str] = []
    advisories: list[str] = []
    selected: list[AcceptanceReceipt] = []
    identities = tuple(sorted(set(receipt_ids) | {
        identity for identity, receipt in trusted_receipts.items() if receipt.candidate == policy.candidate
    }))
    for identity in identities:
        receipt = trusted_receipts.get(identity)
        if receipt is None or receipt.receipt_id != identity:
            gaps.append(f"receipt_unavailable:{identity}")
        elif receipt.candidate != policy.candidate:
            gaps.append(f"candidate_mismatch:{identity}")
        else:
            selected.append(receipt)

    reviews = [receipt for receipt in selected if isinstance(receipt, ReviewReceipt)]
    independent_reviews = []
    for review in reviews:
        if any(
            review.reviewer.principal_id == implementer.principal_id
            or review.reviewer.session_id == implementer.session_id
            for implementer in policy.implementers
        ):
            gaps.append(f"reviewer_not_independent:{review.receipt_id}")
        else:
            independent_reviews.append(review)
    if policy.candidate.phase in {"runtime", "runnable", "operation"} and not any(
        review.outcome == "accepted" for review in independent_reviews
    ):
        gaps.append("independent_review_missing")
    if any(review.outcome == "changes_requested" for review in independent_reviews):
        gaps.append("review_changes_requested")

    for required, names in ((True, policy.required_checks), (False, policy.advisory_checks)):
        destination = gaps if required else advisories
        for name in sorted(names):
            checks = [receipt for receipt in selected if isinstance(receipt, CheckReceipt) and receipt.check == name]
            if not checks:
                destination.append(f"check_missing:{name}")
            elif any(check.state != "success" for check in checks):
                states = sorted({check.state for check in checks if check.state != "success"})
                if required and set(states) <= {"pending", "running"}:
                    destination.append(f"check_pending:{name}")
                else:
                    destination.append(f"check_not_successful:{name}:{','.join(states)}")

    if policy.candidate.phase in {"runtime", "runnable"}:
        if policy.deployment is not None:
            expected = policy.deployment
            observations = [receipt for receipt in selected if isinstance(receipt, DeploymentReceipt)]
            matching = [
                receipt for receipt in observations
                if (receipt.target, receipt.source_sha, receipt.manifest_digest, receipt.artifact_digest) == (
                    expected.target, expected.source_sha, expected.manifest_digest, expected.artifact_digest,
                ) and receipt.generation >= expected.minimum_generation
                and receipt.data_preserved and receipt.recovery == expected.recovery_outcome
            ]
            if not any(receipt.outcome == "passed" for receipt in matching):
                gaps.append("deployment_evidence_missing")
            if any(receipt.outcome == "failed" for receipt in matching):
                gaps.append("deployment_verification_failed")
            for receipt in observations:
                if receipt not in matching:
                    gaps.append(f"deployment_identity_mismatch:{receipt.receipt_id}")
            target = expected.target
        else:
            expected = policy.runtime_requirement
            observations = [receipt for receipt in selected if isinstance(receipt, RuntimeReceipt)]
            matching = [receipt for receipt in observations if expected is not None
                        and receipt.target == expected.target and receipt.artifact_id == expected.artifact_id
                        and receipt.artifact_source_sha == expected.source_sha]
            if not any(receipt.outcome == "passed" for receipt in matching):
                gaps.append("runtime_evidence_missing")
            if any(receipt.outcome == "failed" for receipt in matching):
                gaps.append("runtime_verification_failed")
            for receipt in observations:
                if receipt not in matching:
                    gaps.append(f"runtime_identity_mismatch:{receipt.receipt_id}")
            target = expected.target if expected is not None else ""
        for receipt in selected:
            if isinstance(receipt, RuntimeReceipt | DeploymentReceipt | OperationReceipt) and receipt not in matching:
                gap = "deployment_identity_mismatch" if policy.deployment is not None else "runtime_identity_mismatch"
                gaps.append(f"{gap}:{receipt.receipt_id}")
        if policy.candidate.phase == "runnable":
            executions = [
                receipt for receipt in selected
                if isinstance(receipt, ExecutionReceipt) and receipt.target == target
            ]
            if not any(receipt.outcome == "passed" for receipt in executions):
                gaps.append("execution_evidence_missing")
            if any(receipt.outcome == "failed" for receipt in executions):
                gaps.append("deployment_verification_failed")

    if policy.candidate.phase == "operation":
        expected = policy.operation
        observations = [receipt for receipt in selected if isinstance(receipt, OperationReceipt)]
        matching = [
            receipt for receipt in observations
            if expected is not None
            and (receipt.resource, receipt.intent_digest, receipt.observed_state_digest) == (
                expected.resource, expected.intent_digest, expected.observed_state_digest,
            )
        ]
        if not any(receipt.outcome == "passed" for receipt in matching):
            gaps.append("operation_evidence_missing")
        if any(receipt.outcome == "failed" for receipt in matching):
            gaps.append("operation_verification_failed")
        for receipt in observations:
            if receipt not in matching:
                gaps.append(f"operation_identity_mismatch:{receipt.receipt_id}")
        for receipt in selected:
            if isinstance(receipt, RuntimeReceipt | DeploymentReceipt):
                gaps.append(f"operation_identity_mismatch:{receipt.receipt_id}")

    if policy.candidate.phase == "research":
        covered: set[str] = set()
        for receipt in selected:
            if isinstance(receipt, ResearchReceipt):
                if receipt.outcome == "failed":
                    gaps.append(f"research_verification_failed:{receipt.receipt_id}")
                else:
                    covered.update(receipt.covered_items)
        gaps.extend(f"research_coverage_missing:{item}" for item in sorted(set(policy.research_coverage) - covered))

    satisfied = satisfied_deliverables(policy, selected)
    gaps.extend(
        f"deliverable_missing:{deliverable.code}" for deliverable in policy.required_deliverables
        if deliverable.code not in satisfied
    )

    settlement = ordered_gaps(tuple(acceptance_gap(code) for code in gaps))
    return AcceptanceDecision(
        outcome=settlement_outcome(settlement),
        gaps=settlement,
        advisories=tuple(sorted(set(advisories))),
        receipt_ids=identities,
    )
