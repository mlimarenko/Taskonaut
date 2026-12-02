"""Owner policy and candidate identities for goal acceptance."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .browser_policy import BrowserAssertion, origin_key

Identifier = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^\S(?:.*\S)?$")]
CommitSHA = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
RecoveryOutcome = Literal["rollback_ready", "restore_verified"]


class AcceptanceValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)


DeliverableKind = Literal["report", "source_commit", "runnable", "artifact", "target_observation"]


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
    allowed_origins: tuple[str, ...] = Field(min_length=1, max_length=16)
    scenario: str = Field(min_length=1, max_length=4000)
    assertions: tuple[BrowserAssertion, ...] = Field(min_length=1, max_length=32)
    actor_ref: Identifier | None = None
    viewport: BrowserViewport = BrowserViewport(width=1280, height=720)
    allow_mutations: bool = False
    deadline_seconds: int = Field(default=300, ge=60, le=7200)
    artifacts: tuple[BrowserArtifact, ...] = (
        BrowserArtifact(name="screenshot.png", media_type="image/png"),
    )

    @field_validator("target_url")
    @classmethod
    def http_target(cls, value: str) -> str:
        if origin_key(value) is None:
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
        if origin_key(self.target_url) not in {origin_key(origin) for origin in self.allowed_origins}:
            raise ValueError("The browser target must belong to the declared origins.")
        foreign = [
            item.expected for item in self.assertions
            if item.kind == "url" and origin_key(item.expected) not in {
                origin_key(origin) for origin in self.allowed_origins
            }
        ]
        if foreign:
            raise ValueError("A URL assertion must stay inside the declared origins.")
        if len({artifact.name for artifact in self.artifacts}) != len(self.artifacts):
            raise ValueError("Browser artifact names must be unique.")
        return self


OwnerAcceptancePolicy = Annotated[
    GitAcceptancePolicy | ResearchAcceptancePolicy | BrowserAcceptancePolicy,
    Field(discriminator="kind"),
]


class RuntimeRequirement(AcceptanceValue):
    target: Identifier
    artifact_id: Identifier
    source_sha: CommitSHA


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
        claimed = {item for fact in self.facts for item in fact.coverage_items}
        gaps = {item for gap in self.gaps for item in gap.coverage_items}
        if (claimed | gaps) - owner:
            raise ValueError("Report coverage must name only owner policy items.")
        if owner - claimed or owner & gaps:
            raise ValueError("Required research coverage is omitted or has unresolved gaps.")
        for source in self.sources:
            if source.evidence_index is not None and source.evidence_index >= len(evidence):
                raise ValueError("Research source names missing retained evidence.")
            if source.evidence_index is not None and source.evidence_object != evidence[source.evidence_index]:
                raise ValueError("Research source does not pin its retained evidence object.")
        required = {source_id for fact in self.facts for source_id in fact.source_ids}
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
    GitSubject | DeploymentSubject | OperationSubject | ResearchSubject, Field(discriminator="kind"),
]
