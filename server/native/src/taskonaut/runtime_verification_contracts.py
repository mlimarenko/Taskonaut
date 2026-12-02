"""Finite operator-owned policy and content-free target evidence."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .acceptance import Candidate, ReviewerIdentity
from .acceptance_contracts import CommitSHA, Digest, Identifier, RecoveryOutcome

ImageDigest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
NativeRole = Literal["api", "coordinator", "broker", "worker"]
Scenario = Literal["artifact_materialization_sha256_v1"]


class RuntimeValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)


class SelfRuntimeBinding(RuntimeValue):
    """Installation configuration, never a model tool argument or inferred pin."""

    target: Literal["taskonaut:self"]
    scenario: Scenario
    installation_id: Identifier
    cluster: Identifier
    namespace: Identifier
    origin: Identifier
    project_id: Annotated[str, Field(pattern=r"^[1-9][0-9]*$")]
    source_sha: CommitSHA
    artifact_id: ImageDigest
    operator_principal_id: Identifier
    probe_owner_id: Identifier
    probe_artifact_id: Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]
    expected_bytes: int = Field(ge=0, le=20 * 1024 * 1024, strict=True)
    expected_sha256: Digest


class NativeRoleOwner(RuntimeValue):
    role: NativeRole
    pid: int = Field(gt=0, strict=True)
    backend_start: Identifier
    source_policy: Digest
    role_policy: Digest


class InstallationObservation(RuntimeValue):
    installation_id: Identifier
    revision: CommitSHA
    generation: int = Field(ge=0, strict=True)
    source_policy: Digest
    roles: tuple[NativeRoleOwner, ...] = Field(min_length=4, max_length=4)

    @model_validator(mode="after")
    def unique_roles(self):
        if {role.role for role in self.roles} != {"api", "coordinator", "broker", "worker"}:
            raise ValueError("Exactly one current owner of each native role is required.")
        if len({(role.pid, role.backend_start) for role in self.roles}) != 4:
            raise ValueError("Native roles must have separate live process owners.")
        return self


class KubernetesRoleObservation(RuntimeValue):
    """Operator-observed control-plane identity, not a workload health claim."""

    native_owner: NativeRoleOwner
    pod_uid: Identifier
    controller_uid: Identifier
    container_id: Identifier
    image_id: Identifier
    ready: Literal[True]
    terminating: Literal[False]


class TargetBehaviorObservation(RuntimeValue):
    """One named behavior the operator asserted about the target, and whether it held."""

    check: Identifier
    satisfied: bool


class OperatorObservation(RuntimeValue):
    """Server-derived assignment authority shared by every operator observation."""

    observation_id: Identifier
    submission_id: Identifier
    candidate: Candidate
    input_id: Identifier
    reviewer: ReviewerIdentity
    reviewer_turn_id: Identifier
    owner_id: Identifier
    owner_auth_version: int = Field(ge=0, strict=True)
    observer: ReviewerIdentity
    collected_at: AwareDatetime

    def fresh(self, at: datetime) -> bool:
        return 0 <= (at - self.collected_at).total_seconds() <= 60


class OperatorRuntimeObservation(OperatorObservation):
    """Self-installation control-plane evidence; the historical operator path."""

    kind: Literal["self"] = "self"
    target: Literal["taskonaut:self"]
    scenario: Scenario
    cluster: Identifier
    namespace: Identifier
    release_source_sha: CommitSHA
    release_artifact_id: ImageDigest
    installation: InstallationObservation
    roles: tuple[KubernetesRoleObservation, ...] = Field(min_length=4, max_length=4)


class DeploymentObservation(OperatorObservation):
    """Operator-attested deployment on a configured target, not a source claim."""

    kind: Literal["deployment"] = "deployment"
    target: Identifier
    source_sha: CommitSHA
    manifest_digest: Digest
    artifact_digest: Digest
    generation: int = Field(ge=0, strict=True)
    data_preserved: Literal[True]
    recovery: RecoveryOutcome
    behavior: tuple[TargetBehaviorObservation, ...] = Field(min_length=1, max_length=32)
    entrypoints: tuple[Identifier, ...] = Field(default=(), max_length=32)

    @model_validator(mode="after")
    def unique_observations(self):
        if len({item.check for item in self.behavior}) != len(self.behavior):
            raise ValueError("Target behavior checks must be unique.")
        if len(set(self.entrypoints)) != len(self.entrypoints):
            raise ValueError("Observed entrypoints must be unique.")
        return self


class OperationObservation(OperatorObservation):
    """Operator-attested state of a resource that has no Git identity."""

    kind: Literal["operation"] = "operation"
    resource: Identifier
    intent_digest: Digest
    observed_state_digest: Digest
    behavior: tuple[TargetBehaviorObservation, ...] = Field(min_length=1, max_length=32)
    entrypoints: tuple[Identifier, ...] = Field(default=(), max_length=32)

    @model_validator(mode="after")
    def unique_observations(self):
        if len({item.check for item in self.behavior}) != len(self.behavior):
            raise ValueError("Target behavior checks must be unique.")
        if len(set(self.entrypoints)) != len(self.entrypoints):
            raise ValueError("Observed entrypoints must be unique.")
        return self


OperatorEvidence = Annotated[
    OperatorRuntimeObservation | DeploymentObservation | OperationObservation,
    Field(discriminator="kind"),
]
