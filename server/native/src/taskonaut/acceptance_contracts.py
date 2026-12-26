"""Owner policy and candidate identities for goal acceptance."""

from typing import Annotated, Literal, Self

from pydantic import MISSING, BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from .browser_policy import BrowserAssertion, focus_target, keyboard_sequence, origin_key

Identifier = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^\S(?:.*\S)?$")]
CommitSHA = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
COMMIT_SHA = TypeAdapter(CommitSHA)
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
RecoveryOutcome = Literal["rollback_ready", "restore_verified"]


class AcceptanceValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)


DeliverableKind = Literal["report", "source_commit", "runnable", "artifact", "target_observation", "merge_request"]


class RequiredDeliverable(AcceptanceValue):
    """One owner-named result the accepted settlement must establish.

    ``code`` is the owner-facing identity and defaults to the kind, so the
    canonical default set needs no invented labels.
    """

    kind: DeliverableKind
    code: Identifier = ""

    @model_validator(mode="before")
    @classmethod
    def code_follows_kind(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(value.get("kind"), str) and not str(value.get("code") or "").strip():
            return {**value, "code": value["kind"]}
        return value


class GitAcceptancePolicy(AcceptanceValue):
    kind: Literal["git"] = "git"
    grant_id: Identifier
    project_id: Identifier
    ref: Identifier
    pipeline_source: Identifier
    extra_required_checks: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def unique_checks(self):
        if len(set(self.extra_required_checks)) != len(self.extra_required_checks):
            raise ValueError("Required check names must be unique.")
        return self


class DeliveryStandRequirement(AcceptanceValue):
    """Run the read-only scenario on the selected API grant's exact path."""

    grant_id: Identifier
    result_sha256: Digest


class ExternalApprover(AcceptanceValue):
    """One human the owner authorizes to decide this merge request in GitLab.

    ``user_id`` is the provider's permanent numeric identity. It is matched
    against the provider read, never against a comment author name or text.
    """

    user_id: int = Field(gt=0, strict=True)
    username: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class ExternalDecisionPolicy(AcceptanceValue):
    """Accept the reviewed head by an authorized human GitLab review decision.

    The decision is one exact merge request note body: ``<marker> accepted
    <sha>``, ``<marker> changes-requested <sha>`` or ``<marker> withdrawn
    <sha>``. The host reads the note from the provider at the exact pinned head
    and never merges. A policy with no approvers cannot accept anything.
    """

    kind: Literal["gitlab_review"] = "gitlab_review"
    marker: str = Field(default="taskonaut-decision", min_length=3, max_length=64,
                        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    approvers: tuple[ExternalApprover, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def unique_approvers(self):
        if len({approver.user_id for approver in self.approvers}) != len(self.approvers):
            raise ValueError("External approver identities must be unique.")
        return self


class DeliveryCandidatePin(AcceptanceValue):
    """The owner-selected head and CI of an existing merge request."""

    iid: int = Field(gt=0, strict=True)
    mr_id: int = Field(gt=0, strict=True)
    sha: CommitSHA
    pipeline_id: int | None = Field(gt=0, strict=True)


ReviewJudgmentArea = Literal["technical", "product"]
ReviewVerdict = Literal["accepted", "changes_requested"]
REVIEW_JUDGMENT_AREAS: tuple[ReviewJudgmentArea, ...] = ("technical", "product")


class ReviewJudgment(AcceptanceValue):
    """One required part of a structured independent review.

    The verdict is the reviewer's own judgement of that area, and the rationale
    must say what the reviewer observed. The two areas are fixed by the owner
    policy; an opinion that names only one cannot establish readiness.
    """

    area: ReviewJudgmentArea
    verdict: ReviewVerdict
    rationale: str = Field(min_length=1, max_length=4000)

    @field_validator("rationale")
    @classmethod
    def rationale_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A review judgment needs a nonblank rationale.")
        return value


def review_outcome(judgments: tuple[ReviewJudgment, ...]) -> ReviewVerdict | None:
    """Derive the single overall outcome from the two required judgments."""
    if not judgments:
        return None
    areas = tuple(sorted(item.area for item in judgments))
    if areas != tuple(sorted(REVIEW_JUDGMENT_AREAS)):
        raise ValueError("A structured review requires exactly one technical and one product judgment.")
    return "accepted" if all(item.verdict == "accepted" for item in judgments) else "changes_requested"


class StructuredReviewPolicy(AcceptanceValue):
    """Owner opt-in for two structured assigned-review judgments.

    The assigned independent review records both parts; the owner's external
    GitLab decision and required provider checks remain separate gates.
    """

    kind: Literal["technical_product"] = "technical_product"


class AdvisoryCIPolicy(AcceptanceValue):
    """Owner opt-in to accept an exact merge request whose checks are all advisory.

    The pipeline must be a terminal successful ``merge_request_event`` with at
    least one observed job or bridge. The pipeline state itself remains a
    required observed check; real advisory statuses stay advisory and retained.
    """

    kind: Literal["all_advisory"] = "all_advisory"


class DefaultBranchPushPolicy(AcceptanceValue):
    """Opt-in delivery acceptance where CI runs only on protected default-branch pushes.

    The owner seals the protected default target branch, base SHA and CI config
    digest before review. The source SHA comes from the submitted candidate.
    Acceptance requires the post-merge push pipeline and its complete jobs and
    bridges inventory. The optional disjoint exact job-name sets are sealed
    before review and every selected name must appear as a job. Only a selected
    allow-failure diagnostic's failed result is advisory. Only a selected
    allow-failure publication in manual state with both timestamps present and
    null can be deferred at source. The optional manual check set contains one
    to eight exact nonblank names and requires the explicit deploy effect on the
    goal terms. Successful jobs remain required and green; all other states,
    started publications, and bridges remain strict. Actual advisory results
    are retained. Omitted sets preserve existing identities.
    """

    kind: Literal["default_branch_push"] = "default_branch_push"
    target_branch: Identifier
    ci_config_path: Identifier
    base_sha: CommitSHA
    ci_config_digest: Digest
    diagnostic_jobs: tuple[Identifier, ...] | MISSING = Field(
        default=MISSING, exclude_if=lambda value: value is MISSING,
    )
    deferred_publication_jobs: tuple[Identifier, ...] | MISSING = Field(
        default=MISSING, exclude_if=lambda value: value is MISSING,
    )
    manual_check_jobs: tuple[Identifier, ...] | MISSING = Field(
        default=MISSING, exclude_if=lambda value: value is MISSING,
        min_length=1, max_length=8,
    )

    @model_validator(mode="after")
    def unique_job_names(self):
        diagnostics = () if self.diagnostic_jobs is MISSING else self.diagnostic_jobs
        publications = () if self.deferred_publication_jobs is MISSING else self.deferred_publication_jobs
        manual = () if self.manual_check_jobs is MISSING else self.manual_check_jobs
        if (len(set(diagnostics)) != len(diagnostics)
                or len(set(publications)) != len(publications)
                or len(set(manual)) != len(manual)):
            raise ValueError("Selected job names must be unique.")
        if set(diagnostics) & set(publications):
            raise ValueError("Diagnostic and deferred publication job names must be disjoint.")
        if set(manual) & (set(diagnostics) | set(publications)):
            raise ValueError(
                "Manual check job names must be disjoint from diagnostic and deferred publication job names."
            )
        return self


class DeliveryAcceptancePolicy(AcceptanceValue):
    """Owner terms for one reviewed merge request delivery.

    A new source branch is observed at submission. For an existing merge
    request, the owner can bind the candidate before submission. The optional
    tracker Review stage leaves live target verification outstanding after
    independent source acceptance and a confirmed host merge.
    """

    kind: Literal["delivery"] = "delivery"
    grant_id: Identifier
    project_id: Identifier
    target_branch: Identifier
    # Optional SonarQube project whose branch findings the host records for the
    # review. It is read with the parent goal's connected SonarQube grant.
    sonar_project: Identifier | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    pipeline_source: Identifier = "merge_request_event"
    expected_target_protected: bool = True
    extra_required_checks: tuple[Identifier, ...] = ()
    pinned_candidate: DeliveryCandidatePin | MISSING = Field(
        default=MISSING, exclude_if=lambda value: value is MISSING,
    )
    stand: DeliveryStandRequirement | None = None
    # Absent keeps the host merge contract. An external decision replaces the
    # merge requirement; it never weakens the host-merge policy of other orders.
    external_decision: ExternalDecisionPolicy | None = None
    # Explicit owner opt-in. Absence is omitted at the field boundary so stored
    # dicts written before this field existed keep their exact bytes.
    structured_review: StructuredReviewPolicy | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    # Explicit owner opt-in for an all-advisory merge request pipeline. The
    # same omission keeps older stored policy bytes unchanged.
    advisory_ci: AdvisoryCIPolicy | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    # Explicit owner-authored sealed policy for repositories where CI runs only
    # on protected default-branch pushes. Mutually exclusive with the external
    # decision path and with all-advisory CI acceptance. The owner seals the
    # protected target branch, base SHA and CI config digest before review.
    default_branch_push: DefaultBranchPushPolicy | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    tracker_completion_stage: Literal["review"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    review_return: Literal["once", "repeated"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def unique_checks(self):
        if len(set(self.extra_required_checks)) != len(self.extra_required_checks):
            raise ValueError("Required check names must be unique.")
        if self.tracker_completion_stage is not None and (
            self.external_decision is not None or self.pipeline_source != "merge_request_event"
            or self.stand is not None
        ):
            raise ValueError("Tracker Review requires direct source host merge without a post-merge stand.")
        if self.external_decision is not None and self.stand is not None:
            raise ValueError("An external decision cannot require a post-merge stand.")
        if self.structured_review is not None and self.external_decision is None:
            raise ValueError("Structured review judgments require the external decision path.")
        if self.advisory_ci is not None and self.external_decision is not None:
            raise ValueError("All-advisory CI acceptance is only for host merge delivery.")
        if self.advisory_ci is not None and self.pipeline_source != "merge_request_event":
            raise ValueError("All-advisory CI acceptance requires merge_request_event pipelines.")
        if self.default_branch_push is not None and self.external_decision is not None:
            raise ValueError("Default-branch push delivery is mutually exclusive with the external decision path.")
        if self.default_branch_push is not None and self.advisory_ci is not None:
            raise ValueError("Default-branch push delivery is mutually exclusive with all-advisory CI acceptance.")
        if self.default_branch_push is not None and (
            self.default_branch_push.target_branch != self.target_branch
            or not self.expected_target_protected or self.pipeline_source != "merge_request_event"
        ):
            raise ValueError("Default-branch push delivery requires the protected target and merge request source.")
        if self.default_branch_push is not None and self.extra_required_checks:
            raise ValueError("Default-branch push delivery cannot move owner-required checks across the merge.")
        if isinstance(self.pinned_candidate, DeliveryCandidatePin) and (
            (self.pinned_candidate.pipeline_id is None) != (self.default_branch_push is not None)
        ):
            raise ValueError("A missing pinned pipeline requires default-branch push delivery.")
        if self.review_return is not None and (
            self.tracker_completion_stage != "review" or not self.expected_target_protected
            or self.pinned_candidate is not MISSING or self.structured_review is not None
        ):
            raise ValueError("Review return requires an unpinned direct source delivery to a protected branch in Review.")
        return self


class ResearchAcceptancePolicy(AcceptanceValue):
    kind: Literal["research"] = "research"
    coverage: tuple[Identifier, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_coverage(self):
        if len(set(self.coverage)) != len(self.coverage):
            raise ValueError("Research coverage items must be unique.")
        return self


class BrowserViewport(AcceptanceValue):
    """Owner-pinned viewport for one browser verification run."""

    width: int = Field(ge=320, le=3840, strict=True)
    height: int = Field(ge=320, le=2160, strict=True)

    def matches(self, observed: object) -> bool:
        return (isinstance(observed, dict) and all(type(value) is int for value in observed.values())
                and observed == self.model_dump())

    def key(self) -> str:
        return f"{self.width}x{self.height}"


class BrowserTargetBinding(AcceptanceValue):
    """Owner-pinned target build identity for one browser verification run."""

    source_sha: CommitSHA
    deployment_target: Identifier
    deployment_generation: int | None = Field(
        default=None, ge=1, strict=True, exclude_if=lambda value: value is None,
    )


# Deterministic extension map for browser artifacts; see BrowserArtifact.
ARTIFACT_MEDIA_TYPES = {
    "gif": "image/gif",
    "html": "text/html",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "json": "application/json",
    "md": "text/markdown",
    "pdf": "application/pdf",
    "png": "image/png",
    "svg": "image/svg+xml",
    "txt": "text/plain",
    "webp": "image/webp",
}


class BrowserArtifact(AcceptanceValue):
    """One retained artifact the accepted browser result must carry.

    The name is the exact workspace label the run must save the artifact under
    (``save_artifact(path, name=...)``); its extension decides the media type.
    The mapping is local and deterministic because this model is decoded inside
    the Temporal workflow sandbox, where ``mimetypes`` reaches a restricted
    ``os`` call.
    """

    name: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    media_type: str = Field(min_length=1, max_length=150)
    min_bytes: int = Field(default=1, ge=1, le=20 * 1024 * 1024, strict=True)

    @model_validator(mode="after")
    def media_type_follows_name(self) -> Self:
        _, _, extension = self.name.rpartition(".")
        expected = ARTIFACT_MEDIA_TYPES.get(extension.lower(), "application/octet-stream")
        if self.media_type != expected:
            raise ValueError("The browser artifact media type must match its file extension.")
        return self


class BrowserAcceptancePolicy(AcceptanceValue):
    """Owner terms for one browser e2e verification.

    The target, origins, assertions, viewport and artifact policy are
    server-authored and sealed with the goal contract. The broker derives the
    browser origin and mutation limits from here; the model cannot widen them
    through chat links or prompt text.
    """

    kind: Literal["browser"] = "browser"
    target_url: str = Field(min_length=1, max_length=2048)
    allowed_origins: tuple[str, ...] = Field(default=(), max_length=16)
    scenario: str = Field(min_length=1, max_length=4000)
    assertions: tuple[BrowserAssertion, ...] = Field(min_length=1, max_length=32)
    actor_ref: Identifier | None = None
    viewport: BrowserViewport = BrowserViewport(width=1280, height=720)
    viewports: tuple[BrowserViewport, ...] | None = Field(
        default=None, min_length=1, max_length=8, exclude_if=lambda value: value is None,
    )
    target_binding: BrowserTargetBinding | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    allow_mutations: bool = False
    allow_local_preview: bool = Field(default=False, exclude_if=lambda value: not value)
    deadline_seconds: int = Field(default=300, ge=60, le=7200)
    artifacts: tuple[BrowserArtifact, ...] = (
        BrowserArtifact(name="screenshot.png", media_type="image/png"),
    )

    @staticmethod
    def _is_relative_path(value: str) -> bool:
        return (
            value.startswith("/")
            and not value.startswith("//")
            and "\\" not in value
            and not any(ord(character) < 33 or ord(character) == 127 for character in value)
        )

    @field_validator("target_url")
    @classmethod
    def http_target(cls, value: str) -> str:
        if origin_key(value) is None and not cls._is_relative_path(value):
            raise ValueError("The browser target must be an absolute HTTP(S) URL without credentials.")
        return value

    @field_validator("allowed_origins")
    @classmethod
    def http_origins(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(origin_key(origin) is None for origin in value):
            raise ValueError("Every browser origin must be an absolute HTTP(S) URL without credentials.")
        return value

    @model_validator(mode="after")
    def target_is_allowed(self) -> Self:
        allowed = {origin_key(origin) for origin in self.allowed_origins}
        target_origin = origin_key(self.target_url)
        if not self.allow_local_preview:
            if not self.allowed_origins:
                raise ValueError("At least one allowed browser origin is required.")
            if target_origin is None:
                raise ValueError("The browser target must be an absolute HTTP(S) URL without credentials.")
            if target_origin not in allowed:
                raise ValueError("The browser target must belong to the declared origins.")
        elif target_origin is not None and target_origin not in allowed:
            raise ValueError("The browser target must belong to the declared origins.")
        foreign = [
            item.expected for item in self.assertions
            if item.kind == "url"
            and not (self.allow_local_preview and self._is_relative_path(item.expected))
            and origin_key(item.expected) not in allowed
        ]
        if foreign:
            raise ValueError("A URL assertion must stay inside the declared origins.")
        focus_target(self.assertions)
        keyboard_sequence(self.assertions)
        if self.viewports is not None and len(set(self.viewports)) != len(self.viewports):
            raise ValueError("Browser acceptance viewports must be distinct.")
        if len({artifact.name for artifact in self.artifacts}) != len(self.artifacts):
            raise ValueError("Browser artifact names must be unique.")
        return self

    def required_viewports(self) -> tuple[BrowserViewport, ...]:
        return self.viewports if self.viewports is not None else (self.viewport,)

    def matches_page(self, url: object) -> bool:
        """Only an owner-authored final URL can replace the original target."""
        destinations = [item.expected for item in self.assertions if item.kind == "url"]
        return all(url == expected for expected in destinations) if destinations else url == self.target_url


OwnerAcceptancePolicy = Annotated[
    GitAcceptancePolicy | DeliveryAcceptancePolicy | ResearchAcceptancePolicy | BrowserAcceptancePolicy,
    Field(discriminator="kind"),
]


class RuntimeRequirement(AcceptanceValue):
    target: Identifier
    artifact_id: Identifier
    source_sha: CommitSHA


class ReviewCompletion(AcceptanceValue):
    """The accepted source submission and live checks required to complete its tracker review."""

    submission_id: Digest
    checks: tuple[Identifier, ...] = Field(min_length=1, max_length=32)

    @field_validator("checks")
    @classmethod
    def unique_checks(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("Review completion checks must be unique.")
        return value


class DeploymentAcceptancePolicy(AcceptanceValue):
    """Owner-pinned identity of one deployable result on a configured target.

    The producer manifest binds source to artifact, the artifact digest names
    the immutable bytes the operator must materialize, and ``minimum_generation``
    is the oldest target generation that still represents this deployment.
    Data preservation and a recovery outcome are required for every deployment.
    """

    kind: Literal["deployment"] = "deployment"
    target: Identifier
    source_sha: CommitSHA
    manifest_digest: Digest
    artifact_digest: Digest
    minimum_generation: int = Field(ge=0, strict=True)
    data_preservation: Literal[True] = True
    recovery_outcome: RecoveryOutcome
    review_completion: ReviewCompletion | MISSING = Field(
        default=MISSING, exclude_if=lambda value: value is MISSING,
    )


class OperationAcceptancePolicy(AcceptanceValue):
    """Owner terms for a non-Git operational target.

    Unrelated to a Git project: the admitted intent digest and expected observed
    state must be matched on the authenticated resource identity itself.
    """

    kind: Literal["operation"] = "operation"
    resource: Identifier
    intent_digest: Digest
    observed_state_digest: Digest


class GitSubject(AcceptanceValue):
    kind: Literal["git"] = "git"
    origin: Identifier
    project_id: Identifier
    sha: CommitSHA


class DeploymentSubject(AcceptanceValue):
    """The claimed deployment identity; an operator observation authenticates it."""

    kind: Literal["deployment"] = "deployment"
    target: Identifier
    source_sha: CommitSHA
    manifest_digest: Digest
    artifact_digest: Digest


class OperationSubject(AcceptanceValue):
    """The claimed operation on a resource that has no Git identity."""

    kind: Literal["operation"] = "operation"
    resource: Identifier
    intent_digest: Digest
    observed_state_digest: Digest


class DeliverySubject(AcceptanceValue):
    """Provider-confirmed merge request identity for one reviewed delivery.

    Every field is read from GitLab at submission: the selected account grant,
    instance origin, project, merge request IID and permanent ID, source and
    target branch, exact head SHA, head pipeline and the observed target
    protection. A caller cannot supply or edit these claims.
    """

    kind: Literal["delivery"] = "delivery"
    grant_id: Identifier
    origin: Identifier
    project_id: Identifier
    iid: int = Field(gt=0, strict=True)
    mr_id: int = Field(gt=0, strict=True)
    source_branch: Identifier
    target_branch: Identifier
    sha: CommitSHA
    pipeline_id: int | None = Field(gt=0, strict=True)
    pipeline_source: Identifier
    target_protected: bool
    base_sha: CommitSHA | None = Field(default=None, exclude_if=lambda value: value is None)
    web_url: str | None = Field(
        default=None, min_length=1, max_length=2048, exclude_if=lambda value: value is None,
    )

    @field_validator("web_url")
    @classmethod
    def provider_web_url(cls, value: str | None) -> str | None:
        if value is not None and origin_key(value) is None:
            raise ValueError("The provider merge request URL must be an absolute HTTP(S) URL.")
        return value

    @model_validator(mode="after")
    def web_url_matches_origin(self) -> Self:
        if self.web_url is not None and origin_key(self.web_url) != origin_key(self.origin):
            raise ValueError("The provider merge request URL must belong to the admitted GitLab origin.")
        if self.base_sha is not None and self.base_sha == self.sha:
            raise ValueError("An isolated delivery base must precede the merge request head.")
        return self


class ResearchSubject(AcceptanceValue):
    kind: Literal["research"] = "research"
    report_object: Identifier
    evidence_objects: tuple[Identifier, ...] = Field(min_length=1, max_length=100)


ResearchText = Annotated[str, Field(min_length=1, max_length=20000, pattern=r"\S")]


class ResearchSource(AcceptanceValue):
    id: Identifier
    claimed_locator: ResearchText
    claimed_provenance: ResearchText
    evidence_index: Annotated[int, Field(strict=True, ge=0, lt=100)] | None = None
    unavailable_reason: ResearchText | None = None
    evidence_object: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None

    @model_validator(mode="after")
    def availability(self) -> Self:
        if (self.evidence_index is None) == (self.unavailable_reason is None):
            raise ValueError("A source needs retained evidence or an unavailable reason, exclusively.")
        if self.evidence_index is None and self.evidence_object is not None:
            raise ValueError("Unavailable sources cannot claim retained content.")
        return self


class ResearchFact(AcceptanceValue):
    statement: ResearchText
    source_ids: tuple[Identifier, ...] = Field(min_length=1, max_length=100)
    coverage_items: tuple[Identifier, ...] = Field(max_length=100)


class ResearchHypothesis(AcceptanceValue):
    statement: ResearchText
    uncertainty: ResearchText


class ResearchGap(AcceptanceValue):
    reason: ResearchText
    coverage_items: tuple[Identifier, ...] = Field(max_length=100)


class ResearchReport(AcceptanceValue):
    summary: ResearchText
    sources: tuple[ResearchSource, ...] = Field(min_length=1, max_length=100)
    facts: tuple[ResearchFact, ...] = Field(max_length=100)
    hypotheses: tuple[ResearchHypothesis, ...] = Field(max_length=100)
    gaps: tuple[ResearchGap, ...] = Field(max_length=100)
    limits: ResearchText

    @model_validator(mode="after")
    def supported_facts(self) -> Self:
        sources = {source.id: source for source in self.sources}
        if len(sources) != len(self.sources):
            raise ValueError("Research source IDs must be unique.")
        for fact in self.facts:
            if any(source not in sources or sources[source].evidence_index is None for source in fact.source_ids):
                raise ValueError("Facts require explicitly available supporting source IDs.")
        return self

    def required_materials(self, coverage: tuple[str, ...], evidence: tuple[str, ...]) -> set[str]:
        owner = set(coverage)
        claimed = {*fact.coverage_items for fact in self.facts}
        gaps = {*gap.coverage_items for gap in self.gaps}
        if (claimed | gaps) - owner:
            raise ValueError("Report coverage must name only owner policy items.")
        if owner - claimed or owner & gaps:
            raise ValueError("Required research coverage is omitted or has unresolved gaps.")
        for source in self.sources:
            if source.evidence_index is not None and source.evidence_index >= len(evidence):
                raise ValueError("Research source names missing retained evidence.")
            if source.evidence_index is not None and source.evidence_object != evidence[source.evidence_index]:
                raise ValueError("Research source does not pin its retained evidence object.")
        required = {*fact.source_ids for fact in self.facts}
        return {evidence[source.evidence_index] for source in self.sources
                if source.id in required and source.evidence_index is not None}

    def pin_materials(self, evidence: tuple[str, ...]) -> Self:
        sources = []
        for source in self.sources:
            if source.evidence_index is None:
                sources.append(source)
                continue
            if source.evidence_index >= len(evidence):
                raise ValueError("Research source names missing retained evidence.")
            reference = evidence[source.evidence_index]
            if source.evidence_object is not None and source.evidence_object != reference:
                raise ValueError("Research source object does not match actual retained bytes.")
            sources.append(source.model_copy(update={"evidence_object": reference}))
        return self.model_copy(update={"sources": tuple(sources)})


AcceptanceSubject = Annotated[
    GitSubject | DeliverySubject | DeploymentSubject | OperationSubject | ResearchSubject,
    Field(discriminator="kind"),
]
