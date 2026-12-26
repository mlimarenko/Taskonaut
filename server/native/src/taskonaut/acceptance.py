"""Evaluate acceptance evidence without executing or scheduling work.

The receipt registry is a trusted dependency, populated by authenticated adapters
or a durable receipt store, never from agent tool arguments. Callers may accept
receipt IDs from an agent, but must resolve their contents through that registry.
Pydantic validation establishes shape, not authenticity. This module neither
authenticates providers nor persists receipts or applies completion decisions.
"""

from collections.abc import Mapping, Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .acceptance_contracts import (
    AcceptanceSubject,
    CommitSHA,
    DeliveryAcceptancePolicy,
    DeliverySubject,
    DeploymentAcceptancePolicy,
    DeploymentSubject,
    Digest,
    ExternalDecisionPolicy,
    GitSubject,
    Identifier,
    OperationAcceptancePolicy,
    OperationSubject,
    RecoveryOutcome,
    RequiredDeliverable,
    ResearchSubject,
    ReviewJudgment,
    RuntimeRequirement,
    review_outcome,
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


class RequiredCheckResult(AcceptanceValue):
    """One owner-required provider check and its current observed state."""

    name: Identifier
    state: CheckState | Literal["missing"]
    baseline_pipeline_id: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)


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
            "source": (GitSubject, DeliverySubject),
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
    delivery: DeliveryAcceptancePolicy | None = None
    external_decision: ExternalDecisionPolicy | None = None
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
        if self.candidate.phase in {"source", "runtime", "runnable"} and not self.required_checks and (
            self.external_decision is None
        ):
            raise ValueError("Source and target acceptance require explicit required checks.")
        if self.candidate.phase not in {"runtime", "runnable"} and (
            self.runtime_requirement is not None or self.deployment is not None
        ):
            raise ValueError("Only target acceptance requires a runtime or deployment identity.")
        if self.delivery is not None and (
            self.candidate.phase != "source"
            or not isinstance(self.candidate.subject, DeliverySubject)
            or self.runtime_requirement is not None or self.deployment is not None
            or (self.delivery.project_id, self.delivery.target_branch) != (
                self.candidate.subject.project_id, self.candidate.subject.target_branch,
            )
            or self.delivery.grant_id != self.candidate.subject.grant_id
        ):
            raise ValueError("Delivery terms and the candidate subject must name one exact merge request.")
        if self.candidate.phase == "source" and isinstance(self.candidate.subject, DeliverySubject) and self.delivery is None:
            raise ValueError("A delivery candidate requires owner delivery terms.")
        if self.external_decision is not None and (
            self.delivery is None or self.delivery.external_decision != self.external_decision
        ):
            raise ValueError("An external decision requires its matching delivery terms.")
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
    judgments: tuple[ReviewJudgment, ...] = Field(default=(), exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def outcome_follows_judgments(self):
        if self.judgments and review_outcome(self.judgments) != self.outcome:
            raise ValueError("The review outcome must follow its technical and product judgments.")
        return self


class CheckReceipt(Receipt):
    kind: Literal["check"] = "check"
    check: Identifier
    state: CheckState
    baseline_pipeline_id: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)

    def meets_requirement(self, subject: AcceptanceSubject) -> bool:
        return self.state == "success" or (
            self.state == "failed" and self.baseline_pipeline_id is not None
            and isinstance(subject, DeliverySubject) and subject.base_sha is not None
            and self.issuer == "taskonaut:gitlab-observer"
        )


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


class MergeReceipt(Receipt):
    """Proof that one reviewed merge request was merged by the host.

    The receipt carries the provider-confirmed merge request identity, so a
    later head, branch or project cannot claim an earlier merge.
    """

    kind: Literal["merge"] = "merge"
    grant_id: Identifier
    project_id: Identifier
    iid: int = Field(gt=0, strict=True)
    mr_id: int = Field(gt=0, strict=True)
    source_branch: Identifier
    target_branch: Identifier
    source_sha: CommitSHA
    merge_commit_sha: CommitSHA | None = None
    outcome: Literal["merged", "failed", "foreign", "unknown"]

    @model_validator(mode="after")
    def merged_commit(self):
        if (self.outcome == "merged") != (self.merge_commit_sha is not None):
            raise ValueError("A merged receipt requires exactly one merge commit SHA.")
        return self

    def matches(self, subject: DeliverySubject) -> bool:
        return (self.grant_id, self.project_id, self.iid, self.mr_id, self.source_branch,
                self.target_branch, self.source_sha) == (
            subject.grant_id, subject.project_id, subject.iid, subject.mr_id,
            subject.source_branch, subject.target_branch, subject.sha,
        )


class ExternalIdentity(AcceptanceValue):
    """One provider-confirmed human identity that made the external decision."""

    provider: Literal["gitlab"] = "gitlab"
    user_id: int = Field(gt=0, strict=True)
    username: Identifier


class ExternalDecisionReceipt(Receipt):
    """An authorized human decision note for one exact merge request head.

    It proves the provider-confirmed human decision, not a merge or a generic
    comment. The head, pipeline, note identity and author are read from GitLab,
    so a later head, another note or a foreign author cannot reuse this receipt.
    """

    kind: Literal["external_decision"] = "external_decision"
    provider: Literal["gitlab"] = "gitlab"
    grant_id: Identifier
    project_id: Identifier
    iid: int = Field(gt=0, strict=True)
    mr_id: int = Field(gt=0, strict=True)
    source_branch: Identifier
    target_branch: Identifier
    source_sha: CommitSHA
    pipeline_id: int = Field(gt=0, strict=True)
    decision: Literal["accepted", "changes_requested"]
    note_id: int = Field(gt=0, strict=True)
    note_url: str = Field(min_length=1, max_length=2048)
    approvers: tuple[ExternalIdentity, ...] = ()
    reviewers: tuple[ExternalIdentity, ...] = ()

    @model_validator(mode="after")
    def decision_has_human(self):
        if self.decision == "accepted" and not self.approvers:
            raise ValueError("An accepted external decision requires its approved human identity.")
        if self.decision == "changes_requested" and not self.reviewers:
            raise ValueError("A changes-requested external decision requires its reviewer identity.")
        return self

    def matches(self, subject: DeliverySubject) -> bool:
        return (self.grant_id, self.project_id, self.iid, self.mr_id, self.source_branch,
                self.target_branch, self.source_sha, self.pipeline_id) == (
            subject.grant_id, subject.project_id, subject.iid, subject.mr_id,
            subject.source_branch, subject.target_branch, subject.sha, subject.pipeline_id,
        )


class DeliveryStandReceipt(Receipt):
    kind: Literal["delivery_stand"] = "delivery_stand"
    grant_id: Identifier
    target_sha256: Digest
    merge_commit_sha: CommitSHA
    source_sha: CommitSHA | None
    result_sha256: Digest | None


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
    | ExecutionReceipt | ResearchReceipt | MergeReceipt | DeliveryStandReceipt
    | ExternalDecisionReceipt
)


class AcceptanceDecision(AcceptanceValue):
    """The structured settlement of one candidate; its outcome follows its gaps."""

    outcome: AcceptanceOutcome
    gaps: tuple[AcceptanceGap, ...]
    advisories: tuple[str, ...]
    receipt_ids: tuple[str, ...]
    required_checks: tuple[RequiredCheckResult, ...] = ()
    delivery_ci_ready: bool = Field(default=False, exclude=True)

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"

    def with_gap(self, code: str) -> AcceptanceDecision:
        """Return the settlement with one further gap; used where policy still holds."""
        gaps = ordered_gaps((*self.gaps, acceptance_gap(code)))
        return self.model_copy(update={"gaps": gaps, "outcome": settlement_outcome(gaps)})


def ordered_gaps(gaps: Sequence[AcceptanceGap]) -> tuple[AcceptanceGap, ...]:
    """Report a rejection before checks that cannot run until approval."""
    unique: dict[str, AcceptanceGap] = {}
    for gap in gaps:
        unique.setdefault(gap.code, gap)
    priority = {"review_changes_requested": 0, "external_decision_changes_requested": 1}
    return tuple(unique[code] for code in sorted(unique, key=lambda code: (priority.get(code, 2), code)))


# One table owns the category and the owner next action of every gap code.
GAP_RULES: dict[str, tuple[GapCategory, str]] = {
    "delivery_push_observation_unavailable": (
        "evidence_missing",
        "The post-merge push pipeline or complete check inventory was unavailable within the observation window.",
    ),
    "delivery_push_checks_unfinished": (
        "evidence_missing",
        "The post-merge push checks were not verified within the observation window.",
    ),
    "delivery_push_manual_check": (
        "evidence_missing",
        "The post-merge push contains a manual check that was not verified.",
    ),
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
    "delivery_merge_missing": (
        "evidence_missing",
        "Wait for the host to merge the accepted merge request head, then read the settlement.",
    ),
    "delivery_merge_failed": (
        "evidence_failed",
        "Repair the failed reviewed merge and submit a fresh candidate.",
    ),
    "delivery_identity_mismatch": (
        "identity_mismatch",
        "Discard the foreign merge receipt and verify the admitted merge request identity.",
    ),
    "delivery_merge_foreign": (
        "identity_mismatch",
        "The merge request was already merged without this delivery attempt; start a fresh review target.",
    ),
    "delivery_merge_unknown": (
        "evidence_pending",
        "The merge outcome is not proven by this attempt's saved result; owner reconciliation is required.",
    ),
    "external_decision_pending": (
        "evidence_pending",
        "Wait for an authorized GitLab reviewer to decide the exact current head, then read the settlement.",
    ),
    "external_decision_changes_requested": (
        "evidence_failed",
        "Address the authorized reviewer's changes and submit a fresh candidate for the same merge request.",
    ),
    "external_decision_expired": (
        "evidence_missing",
        "The owner review deadline expired before an authorized decision; the owner must reauthorize the review.",
    ),
    "external_decision_unverifiable": (
        "evidence_missing",
        "GitLab cannot prove the approval is bound to the current head; owner reconciliation is required.",
    ),
    "external_decision_machine_authority": (
        "identity_mismatch",
        "A writable GitLab grant uses an authorized approver account; remove that write authority before review.",
    ),
    "external_decision_pipeline_mismatch": (
        "identity_mismatch",
        "The newest pipeline is not the pinned reviewed pipeline; submit the decision for the exact pinned head pipeline.",
    ),
    "external_decision_identity_mismatch": (
        "identity_mismatch",
        "Discard the foreign external decision and verify the admitted merge request identity.",
    ),
    "delivery_stand_pending": (
        "evidence_pending",
        "Wait for the selected stand to serve the accepted merge commit.",
    ),
    "delivery_stand_unconfirmed": (
        "evidence_missing",
        "The selected stand did not serve the accepted merge commit within the observation window.",
    ),
    "delivery_stand_behavior_failed": (
        "evidence_failed",
        "Compare the selected API scenario's result with its sealed expected digest.",
    ),
    "delivery_stand_identity_mismatch": (
        "identity_mismatch",
        "The stand receipt does not identify this delivery's selected grant and accepted merge.",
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
    "review_judgment_missing": (
        "evidence_missing",
        "Wait for the assigned reviewer to record both the technical and product judgments for this exact candidate.",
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
    delivery = policy.delivery
    target_receipts = [
        receipt for receipt in selected
        if isinstance(receipt, RuntimeReceipt | DeploymentReceipt | OperationReceipt)
    ]
    subject = policy.candidate.subject
    merged = [
        receipt for receipt in selected
        if isinstance(receipt, MergeReceipt) and receipt.outcome == "merged"
        and isinstance(subject, DeliverySubject) and receipt.matches(subject)
    ]
    external_accepted = [
        receipt for receipt in selected
        if isinstance(receipt, ExternalDecisionReceipt) and receipt.decision == "accepted"
        and isinstance(subject, DeliverySubject) and receipt.matches(subject)
    ]
    evidence = {
        "source_commit": isinstance(subject, GitSubject | DeliverySubject | DeploymentSubject),
        "merge_request": delivery is not None and (bool(merged) or bool(external_accepted)),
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
    changes_requested = any(review.outcome == "changes_requested" for review in independent_reviews)
    if changes_requested:
        gaps.append("review_changes_requested")
    elif not independent_reviews and (
        policy.candidate.phase in {"runtime", "runnable", "operation"} or policy.delivery is not None
    ):
        gaps.append("independent_review_missing")
    if policy.delivery is not None and policy.delivery.structured_review is not None:
        accepted = [review for review in independent_reviews if review.outcome == "accepted"]
        if accepted and not any(
            review_outcome(review.judgments) == "accepted" for review in accepted
        ):
            gaps.append("review_judgment_missing")

    required_results: list[RequiredCheckResult] = []
    for required, names in ((True, policy.required_checks), (False, policy.advisory_checks)):
        destination = gaps if required else advisories
        for name in sorted(names):
            checks = [receipt for receipt in selected if isinstance(receipt, CheckReceipt) and receipt.check == name]
            state: CheckState | Literal["missing"]
            baseline_pipeline_id = None
            if not checks:
                # A rejected MR skips CI discovery. Post-merge requirements still stand.
                if (
                    changes_requested and policy.delivery is not None
                    and policy.delivery.default_branch_push is None and policy.external_decision is None
                    and not any(isinstance(item, CheckReceipt) for item in selected)
                ):
                    continue
                destination.append(f"check_missing:{name}")
                state = "missing"
            else:
                states = sorted({check.state for check in checks
                                 if not check.meets_requirement(policy.candidate.subject)})
                if not states:
                    previous = {check.baseline_pipeline_id for check in checks if check.state == "failed"}
                    if previous:
                        baseline_pipeline_id = min(item for item in previous if item is not None)
                        advisories.append(f"check_not_successful:{name}:failed")
                        state = "failed"
                    else:
                        state = "success"
                elif required and set(states) <= {"pending", "running"}:
                    destination.append(f"check_pending:{name}")
                    state = "pending" if "pending" in states else "running"
                else:
                    destination.append(f"check_not_successful:{name}:{','.join(states)}")
                    state = states[0] if len(states) == 1 else "failed"
            if required:
                required_results.append(RequiredCheckResult(
                    name=name, state=state, baseline_pipeline_id=baseline_pipeline_id,
                ))

    if policy.delivery is not None:
        expected = policy.candidate.subject
        assert isinstance(expected, DeliverySubject)
        if policy.external_decision is not None:
            decisions = [receipt for receipt in selected if isinstance(receipt, ExternalDecisionReceipt)]
            matching = [receipt for receipt in decisions if receipt.matches(expected)]
            accepted = any(receipt.decision == "accepted" for receipt in matching)
            if not accepted and any(receipt.decision == "changes_requested" for receipt in matching):
                gaps.append("external_decision_changes_requested")
            for receipt in decisions:
                if receipt not in matching:
                    gaps.append(f"external_decision_identity_mismatch:{receipt.receipt_id}")
        else:
            merges = [receipt for receipt in selected if isinstance(receipt, MergeReceipt)]
            matching = [receipt for receipt in merges if receipt.matches(expected)]
            outcomes = {receipt.outcome for receipt in matching}
            if "merged" not in outcomes:
                if "foreign" in outcomes:
                    gaps.append("delivery_merge_foreign")
                elif "unknown" in outcomes:
                    gaps.append("delivery_merge_unknown")
                elif not changes_requested:
                    gaps.append("delivery_merge_missing")
            if "failed" in outcomes:
                gaps.append("delivery_merge_failed")
            for receipt in merges:
                if receipt not in matching:
                    gaps.append(f"delivery_identity_mismatch:{receipt.receipt_id}")
            stand = policy.delivery.stand
            if stand is not None and "merged" in outcomes:
                merge_shas = {receipt.merge_commit_sha for receipt in matching if receipt.outcome == "merged"}
                observations = [receipt for receipt in selected if isinstance(receipt, DeliveryStandReceipt)]
                if not observations:
                    gaps.append("delivery_stand_pending")
                for receipt in observations:
                    if receipt.grant_id != stand.grant_id or merge_shas != {receipt.merge_commit_sha}:
                        gaps.append(f"delivery_stand_identity_mismatch:{receipt.receipt_id}")
                    elif receipt.source_sha != receipt.merge_commit_sha:
                        gaps.append("delivery_stand_unconfirmed")
                    elif receipt.result_sha256 != stand.result_sha256:
                        gaps.append("delivery_stand_behavior_failed")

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
        required_checks=tuple(required_results),
    )
