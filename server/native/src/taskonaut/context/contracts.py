"""Native requirements for preparing retained source evidence."""

from typing import Literal

from app.context_contracts import ContextRequirements, ContextUsage, FacetReceipt
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..agent_graph_contracts import ManifestRef


class CaptureRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    turn_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    call_id: str = Field(min_length=1, max_length=128)
    capture_id: str = Field(min_length=1, max_length=128)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ContextGap(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    facet: str
    required: bool
    reason: Literal["missing", "retention", "coverage", "freshness", "boundary", "limits", "mismatch"]
    capture: CaptureRef | None = None
    observation: FacetReceipt | None = None


class ContextEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    capture: CaptureRef
    bytes: int = Field(ge=0)
    observation: FacetReceipt
    authority: dict
    retention: Literal["complete"] = "complete"
    current_state: Literal["unknown"] = "unknown"

    @property
    def facet(self) -> str:
        return self.observation.facet

    @property
    def started_at(self) -> str:
        return self.observation.started_at.isoformat()


class ContextManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    format: Literal["taskonaut-context-manifest-v1"] = "taskonaut-context-manifest-v1"
    turn_id: str
    session_id: str
    actor_id: str
    actor_auth_version: int = Field(ge=0)
    scope_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    input_id: str
    boundary: Literal["input", "resume", "package"]
    requirements: ContextRequirements
    evidence: tuple[ContextEvidence, ...]
    gaps: tuple[ContextGap, ...]
    usage: ContextUsage
    status: Literal["complete", "partial", "blocked"]

    @model_validator(mode="after")
    def consistent_facets(self) -> "ContextManifest":
        requirements = {facet.name: facet for facet in self.requirements.facets}
        names = [item.facet for item in self.evidence] + [gap.facet for gap in self.gaps]
        if len(names) != len(set(names)) or set(names) != set(requirements):
            raise ValueError("Every requested facet must have exactly one outcome.")
        if any(gap.required != requirements[gap.facet].required for gap in self.gaps):
            raise ValueError("A gap must retain the facet's required status.")
        if any((gap.reason == "missing") != (gap.capture is None) for gap in self.gaps):
            raise ValueError("A missing facet has no capture; other gaps retain their exact capture.")
        status = "blocked" if any(gap.required for gap in self.gaps) else "partial" if self.gaps else "complete"
        if self.status != status:
            raise ValueError("Manifest status does not match its gaps.")
        return self


class ContextPackage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    manifest: ManifestRef
    content: str
    bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ContextReuseDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    status: Literal["reusable", "refresh_required", "replan_required", "unsupported_boundary"]
    manifest: ManifestRef | None = None
    evidence: tuple[ContextEvidence, ...] = ()
    gaps: tuple[ContextGap, ...] = ()
    reasons: tuple[str, ...] = ()
