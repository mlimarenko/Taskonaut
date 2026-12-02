"""Finite serial agent graphs. Definitions narrow existing execution authority."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal, Self

from app.automation_sources import CONTEXT_KEYS, EventTrigger
from app.context_contracts import ContextRequirements
from pydantic import MISSING, BaseModel, ConfigDict, Field, field_validator, model_validator

from .agent_graph_predicates import validate_json_value, validate_predicate
from .model_catalog import ModelSelection
from .runner_contracts import RunnerAdmission, RunnerIdentity

GraphId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
BuiltinToolName = Literal[
    "shell",
    "read_file",
    "write_file",
    "edit_file",
    "list_files",
    "grep",
    "ask_user_question",
    "search_tools",
    "read_plan",
    "write_plan",
    "add_task",
    "update_task_status",
    "update_task_statuses",
    "remove_task",
    "add_subtask",
    "set_dependency",
    "get_available_tasks",
    "read_memory",
    "search_memory",
    "search_conversation_history",
    "attachment_copy",
    "submit_acceptance_candidate",
    "get_goal",
    "update_goal",
    "save_artifact",
    "attach_link",
    "browser_open",
    "browser_read",
    "browser_action",
    "browser_assert",
    "desktop_read",
    "desktop_action",
]

# These names remain valid in immutable graph publications, but have no
# registered tool owner and are not offered for new graph definitions.
RETIRED_BUILTIN_TOOLS = frozenset({"read_memory", "search_memory"})


class GraphContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_serialization_defaults_required=True)


class AuthoredToolRef(GraphContract):
    """One allowed tool; required tools must be admissible before inference."""

    required: bool = False


class BuiltinToolRef(AuthoredToolRef):
    kind: Literal["builtin"] = "builtin"
    name: BuiltinToolName


class ConnectorToolRef(AuthoredToolRef):
    kind: Literal["connector"] = "connector"
    operation: str = Field(min_length=1, max_length=150, pattern=r"^[a-z][a-z0-9_]+$")
    grant_id: str | None = Field(default=None, min_length=1, max_length=200, strict=True, exclude_if=lambda value: value is None)


ToolRef = Annotated[BuiltinToolRef | ConnectorToolRef, Field(discriminator="kind")]

CapabilityReason = Literal[
    "missing_tool",
    "missing_grant",
    "wrong_scope",
    "runner_unavailable",
    "capacity_exhausted",
    "unsupported_mode",
    "credential_unavailable",
]


class GraphCapabilityState(GraphContract):
    """One authored capability and its mechanical admissibility at admission."""

    graph_id: GraphId
    revision: int | None = Field(default=None, ge=1)
    node_id: GraphId
    kind: Literal["builtin", "connector"]
    operation: str = Field(min_length=1, max_length=150)
    required: bool
    admissible: bool
    reason: CapabilityReason | None = None
    detail: str = Field(default="", max_length=1000)
    digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    grant_id: str | None = Field(default=None, max_length=512)
    grant_revision: int | None = Field(default=None, ge=0)


class GraphCapabilityRefusal(GraphContract):
    """The single reason required authority or resources are unavailable."""

    kind: Literal["capability_admission_refused"] = "capability_admission_refused"
    reason: CapabilityReason
    graph_id: GraphId
    revision: int | None = Field(default=None, ge=1)
    node_id: GraphId
    operation: str = Field(min_length=1, max_length=150)
    detail: str = Field(default="", max_length=1000)


class GraphCapabilityAdmission(GraphContract):
    """The retained admission plan for every authored tool and runner mode."""

    capabilities: tuple[GraphCapabilityState, ...] = Field(default=(), max_length=4096)
    runner: RunnerAdmission | None = None
    blocked_operations: tuple[str, ...] = Field(default=(), max_length=256)


class GraphLimits(GraphContract):
    visits: int = Field(default=32, strict=True, ge=1, le=256)
    transitions: int = Field(default=32, strict=True, ge=1, le=256)
    model_steps: int = Field(default=100, strict=True, ge=1, le=1024)
    inference_requests: int = Field(default=100, strict=True, ge=1, le=1024)
    tool_calls: int = Field(default=256, strict=True, ge=1, le=4096)
    deadline_seconds: int = Field(default=3600, strict=True, ge=1, le=604800)


class GraphCapabilityPin(GraphContract):
    operation: str = Field(min_length=1, max_length=150)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class GraphAuthorityPolicy(GraphContract):
    """Retained limits; names are intersected with the active node at dispatch."""

    models: tuple[str, ...] = Field(max_length=64)
    tools: tuple[str, ...] = Field(max_length=256)
    capability_pins: tuple[GraphCapabilityPin, ...] = Field(max_length=256)
    grants: tuple[str, ...] = Field(max_length=128)
    deadline: datetime
    visits: int = Field(strict=True, ge=1, le=256)
    transitions: int = Field(strict=True, ge=1, le=256)
    model_steps: int = Field(strict=True, ge=0, le=1024)
    inference_requests: int = Field(strict=True, ge=0, le=1024)
    tool_calls: int = Field(strict=True, ge=0, le=4096)
    output_bytes: int = Field(strict=True, ge=1, le=268435456)

    @model_validator(mode="after")
    def validate_authority(self) -> Self:
        if self.deadline.tzinfo is None or self.deadline.utcoffset() is None:
            raise ValueError("Authority deadline must include a timezone.")
        for values in (self.models, self.tools, self.grants):
            if any(not value or len(value) > 512 for value in values) or len(set(values)) != len(values):
                raise ValueError("Authority names must be nonempty, bounded and unique.")
        if (len({pin.operation for pin in self.capability_pins}) != len(self.capability_pins)
                or any(pin.operation not in self.tools for pin in self.capability_pins)):
            raise ValueError("Capability pins must uniquely bind permitted operations.")
        return self


class NodeLimits(GraphContract):
    visits: int = Field(default=16, strict=True, ge=1, le=256)
    inference_requests: int = Field(default=32, strict=True, ge=0, le=1024)
    deadline_seconds: int = Field(default=900, strict=True, ge=1, le=604800)


class LiteralBinding(GraphContract):
    kind: Literal["literal"] = "literal"
    value: Any

    @field_validator("value", mode="before")
    @classmethod
    def validate_value(cls, value: Any) -> Any:
        validate_json_value(value)
        return value


class ReferenceBinding(GraphContract):
    kind: Literal["reference"] = "reference"
    node_id: GraphId
    field: str = Field(min_length=1, max_length=100)


class InputBinding(GraphContract):
    kind: Literal["input"] = "input"
    key: str = Field(min_length=1, max_length=100)


DataBinding = Annotated[
    LiteralBinding | ReferenceBinding | InputBinding,
    Field(discriminator="kind"),
]


class ManifestRef(GraphContract):
    """One immutable retained manifest, referenced by its exact bytes."""

    artifact_id: str
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    bytes: int = Field(ge=0)


class ContextRevision(GraphContract):
    """The observed provider revisions of one context facet."""

    facet: str = Field(min_length=1, max_length=128)
    values: tuple[str, ...] = Field(default=(), max_length=1000)


class ContextReceipt(GraphContract):
    """The project context one graph visit admitted and what it re-evaluated."""

    input_id: str = Field(min_length=1, max_length=512)
    manifest: ManifestRef
    status: Literal["complete", "partial", "blocked"]
    used: tuple[ContextRevision, ...] = ()
    refreshed: tuple[ContextRevision, ...] = ()


class BaseNode(GraphContract):
    id: GraphId
    label: str = Field(min_length=1, max_length=200)
    outcomes: tuple[GraphId, ...] = Field(min_length=1, max_length=32)
    inputs: dict[str, DataBinding] = Field(default_factory=dict)
    outputs: tuple[str, ...] = Field(default=(), max_length=64)
    limits: NodeLimits = Field(default_factory=NodeLimits)

    def _check_unique(self) -> None:
        if len(set(self.outcomes)) != len(self.outcomes):
            raise ValueError("Node outcomes must be unique.")
        if len(set(self.outputs)) != len(self.outputs):
            raise ValueError("Node outputs must be unique.")

    @model_validator(mode="after")
    def validate_node(self) -> Self:
        self._check_unique()
        return self


class AgentNode(BaseNode):
    kind: Literal["agent"] = "agent"
    selection: ModelSelection
    instructions: str = Field(default="", max_length=32768)
    tools: tuple[ToolRef, ...] = Field(default=(), max_length=128)
    # True admits every catalog operation of the caller's selected grants at
    # admission; False keeps the explicit ``tools`` subset. The field is
    # additive: a historical serialized graph without it keeps the explicit
    # subset (fail closed), while newly authored default graphs set it.
    connector_tools_default: bool = False
    # True narrows the default-all catalog to operations whose canonical
    # descriptor effect is "read", both in the admitted plan and at durable
    # dispatch. Unknown descriptors are refused. Explicit subsets have their own
    # fence and may not combine with this flag.
    connector_reads_only: bool = False
    # Admitted project context this node must bind before inference and writes.
    context: ContextRequirements | None = None

    @model_validator(mode="after")
    def validate_agent_node(self) -> Self:
        self._check_unique()
        identities = {
            (item.kind, item.name, None) if isinstance(item, BuiltinToolRef)
            else (item.kind, item.operation, item.grant_id)
            for item in self.tools
        }
        if len(identities) != len(self.tools):
            raise ValueError("Node tools must be unique.")
        connector_refs = [item for item in self.tools if isinstance(item, ConnectorToolRef)]
        for item in connector_refs:
            if item.grant_id is None and sum(ref.operation == item.operation for ref in connector_refs) > 1:
                raise ValueError("An unpinned connector operation cannot be combined with another binding.")
        if self.connector_tools_default and any(
            isinstance(item, ConnectorToolRef) for item in self.tools
        ):
            raise ValueError("A default-all node must not also declare explicit connector tools.")
        if self.connector_reads_only and not self.connector_tools_default:
            raise ValueError("A read-only connector catalog requires the default-all catalog.")
        return self

    def required_tools(self) -> tuple[ToolRef, ...]:
        return tuple(item for item in self.tools if item.required)


class DeterministicNode(BaseNode):
    kind: Literal["deterministic"] = "deterministic"
    operation: str = Field(min_length=1, max_length=200)
    grant_id: str = Field(min_length=1, max_length=200, strict=True)
    success_outcome: GraphId = "success"
    error_outcome: GraphId | None = None

    @model_validator(mode="after")
    def validate_outcomes(self) -> Self:
        if self.error_outcome is not None and self.error_outcome == self.success_outcome:
            raise ValueError("Mapped outcomes must be distinct.")
        if self.success_outcome not in self.outcomes or (
            self.error_outcome is not None and self.error_outcome not in self.outcomes
        ):
            raise ValueError("Mapped outcomes must be declared.")
        return self


class WorkspaceCommandSpec(GraphContract):
    argv: tuple[Annotated[str, Field(strict=True, min_length=1, max_length=4096)], ...] = Field(min_length=1, max_length=128)
    cwd: str = Field(default=".", strict=True, min_length=1, max_length=1024)
    timeout_seconds: int = Field(strict=True, ge=1, le=900)
    max_output_bytes: int = Field(strict=True, ge=1, le=65536)

    @model_validator(mode="after")
    def validate_command(self) -> Self:
        if any("\x00" in value for value in self.argv) or sum(len(value.encode("utf-8")) for value in self.argv) > 32768:
            raise ValueError("Command arguments exceed their bound or contain NUL.")
        path = PurePosixPath(self.cwd)
        if "\x00" in self.cwd or "\\" in self.cwd or path.is_absolute() or ".." in path.parts or str(path) != self.cwd:
            raise ValueError("Command cwd must be a normalized relative path.")
        return self


class WorkspaceNode(BaseNode):
    kind: Literal["workspace"] = "workspace"
    operation: Literal["workspace_command"] = "workspace_command"
    remote_inference: Literal[False]
    workspace: RunnerIdentity
    command: WorkspaceCommandSpec
    success_outcome: GraphId = "success"
    failure_outcome: GraphId = "failure"
    timeout_outcome: GraphId = "timeout"
    output_limit_outcome: GraphId = "output_limit"

    @model_validator(mode="after")
    def validate_workspace_node(self) -> Self:
        mapped = {self.success_outcome, self.failure_outcome, self.timeout_outcome, self.output_limit_outcome}
        if len(mapped) != 4 or not mapped <= set(self.outcomes):
            raise ValueError("Workspace outcomes must be distinct and declared.")
        if set(self.inputs) - {"stdin"}:
            raise ValueError("Workspace commands accept only stdin input.")
        stdin = self.inputs.get("stdin")
        if isinstance(stdin, LiteralBinding) and (
            not isinstance(stdin.value, str) or "\x00" in stdin.value or len(stdin.value.encode("utf-8")) > 65536
        ):
            raise ValueError("Workspace stdin must be a string of at most 65536 bytes without NUL.")
        if self.command.timeout_seconds >= self.limits.deadline_seconds:
            raise ValueError("Command timeout must be shorter than the node deadline.")
        return self


class ConditionNode(BaseNode):
    kind: Literal["condition"] = "condition"
    predicate: str = Field(min_length=1, max_length=1000)
    true_outcome: GraphId = "true"
    false_outcome: GraphId = "false"
    missing_outcome: GraphId = "missing"
    error_outcome: GraphId = "error"

    @field_validator("predicate")
    @classmethod
    def validate_expression(cls, value: str) -> str:
        validate_predicate(value)
        return value

    @model_validator(mode="after")
    def validate_outcomes(self) -> Self:
        mapped = {self.true_outcome, self.false_outcome, self.missing_outcome, self.error_outcome}
        if len(mapped) != 4:
            raise ValueError("Mapped outcomes must be distinct.")
        if not mapped <= set(self.outcomes):
            raise ValueError("Mapped outcomes must be declared.")
        return self


class TimerWait(GraphContract):
    kind: Literal["timer"] = "timer"
    duration_seconds: int = Field(strict=True, ge=1, le=86400)


class PredicateWait(GraphContract):
    kind: Literal["read_predicate"] = "read_predicate"
    operation: str = Field(strict=True, min_length=1, max_length=200)
    grant_id: str = Field(strict=True, min_length=1, max_length=200)
    predicate: str = Field(strict=True, min_length=1, max_length=1000)
    interval_seconds: int = Field(strict=True, ge=1, le=3600)
    max_attempts: int = Field(strict=True, ge=1, le=256)

    @field_validator("predicate")
    @classmethod
    def validate_expression(cls, value: str) -> str:
        validate_predicate(value)
        return value


class QuestionWait(GraphContract):
    kind: Literal["question"] = "question"
    question: str = Field(strict=True, min_length=1, max_length=500)


class ApprovalWait(GraphContract):
    kind: Literal["approval"] = "approval"
    message: str = Field(strict=True, min_length=1, max_length=4000)


class ExternalWait(GraphContract):
    """One provider event that continues this pinned run instead of starting another."""

    kind: Literal["external_event"] = "external_event"
    trigger: EventTrigger
    # The exact provider item, for example "owner/repo:123" or a Slack message ts.
    resource: str = Field(strict=True, min_length=1, max_length=300)
    # Optional exact provider head, for example an MR head SHA.
    version: str = Field(default="", strict=True, max_length=100)
    include_body: bool = False
    max_cycles: int = Field(default=8, strict=True, ge=1, le=64)

    @model_validator(mode="after")
    def validate_external(self) -> Self:
        if self.trigger.provider == "session":
            raise ValueError("A session event cannot continue a graph run.")
        if not self.trigger.event or self.trigger.event == "*":
            raise ValueError("An external wait needs one concrete provider event.")
        if self.trigger.provider == "webhook":
            raise ValueError("A webhook without a provider vocabulary cannot be correlated.")
        if self.trigger.provider == "github" and self.trigger.repository_id is None:
            raise ValueError("A GitHub external wait needs its exact repository id.")
        if self.trigger.provider == "gitlab" and not self.trigger.repository:
            raise ValueError("A GitLab external wait needs its exact repository path.")
        return self


WaitSpec = Annotated[
    TimerWait | PredicateWait | QuestionWait | ApprovalWait | ExternalWait,
    Field(discriminator="kind"),
]


class WaitNode(BaseNode):
    kind: Literal["wait"] = "wait"
    wait: WaitSpec
    timeout_seconds: int = Field(strict=True, ge=1, le=604800)
    reason: str = Field(strict=True, min_length=1, max_length=500)
    satisfied_outcome: GraphId = "satisfied"
    timeout_outcome: GraphId = "timeout"
    unavailable_outcome: GraphId = "unavailable"

    @model_validator(mode="after")
    def validate_wait(self) -> Self:
        mapped = {self.satisfied_outcome, self.timeout_outcome, self.unavailable_outcome}
        if len(mapped) != 3 or not mapped <= set(self.outcomes):
            raise ValueError("Wait outcomes must be distinct and declared.")
        if self.timeout_seconds >= self.limits.deadline_seconds:
            raise ValueError("Wait timeout must be shorter than the node deadline.")
        if isinstance(self.wait, ExternalWait):
            unknown = set(self.outputs) - CONTEXT_KEYS
            if unknown:
                raise ValueError("External wait outputs must come from the normalized event context.")
            if "body" in self.outputs and not self.wait.include_body:
                raise ValueError("A declared event body needs include_body.")
        return self


SUBWORKFLOW_MAX_ITEMS = 256
SUBWORKFLOW_MAX_CONCURRENCY = 16
SUBWORKFLOW_MAX_DEPTH = 8
SUBWORKFLOW_MAX_DEPENDENCIES = 64
SUBWORKFLOW_MAX_CLOSURE_BYTES = 4_000_000


class SubworkflowFanOut(GraphContract):
    """One bounded expansion of the pinned child over an ordered item list."""

    items: DataBinding
    item_key: str = Field(min_length=1, max_length=100)
    index_key: str | None = Field(default=None, min_length=1, max_length=100)
    max_items: int = Field(default=64, strict=True, ge=1, le=SUBWORKFLOW_MAX_ITEMS)
    max_concurrency: int = Field(default=1, strict=True, ge=1, le=SUBWORKFLOW_MAX_CONCURRENCY)

    @model_validator(mode="after")
    def validate_keys(self) -> Self:
        if self.index_key is not None and self.index_key == self.item_key:
            raise ValueError("Fan-out item and index keys must be distinct.")
        return self


class SubworkflowTerminalMap(GraphContract):
    """One pinned child terminal edge, its parent class and selected outputs."""

    outcome: Literal["success", "failure"]
    outputs: tuple[str, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def validate_outputs(self) -> Self:
        if len(set(self.outputs)) != len(self.outputs):
            raise ValueError("Mapped child outputs must be unique.")
        return self


class SubworkflowItemResult(GraphContract):
    """One typed, ordered fan-out result retained on the parent visit."""

    ordinal: int = Field(strict=True, ge=0, le=SUBWORKFLOW_MAX_ITEMS - 1)
    state: Literal["succeeded", "failed", "cancelled"]
    mapped_data: dict[str, Any] = Field(default_factory=dict)
    error_code: str | None = Field(default=None, max_length=200)

    @field_validator("mapped_data", mode="before")
    @classmethod
    def validate_mapped_data(cls, value: Any) -> Any:
        validate_json_value(value)
        return value


class SubworkflowNode(BaseNode):
    kind: Literal["subworkflow"] = "subworkflow"
    graph_id: GraphId
    revision: int | None = Field(default=None, ge=1)
    fan_out: SubworkflowFanOut | None = None
    terminal_maps: dict[GraphId, SubworkflowTerminalMap] = Field(min_length=1, max_length=64)
    success_outcome: GraphId = "success"
    failure_outcome: GraphId = "failure"
    on_error: Literal["collect", "cancel_remaining"] = "collect"
    workspace: Literal["none", "shared_serial"] = "none"
    outputs: tuple[str, ...] = Field(default=("results",), max_length=64)

    @model_validator(mode="after")
    def validate_subworkflow(self) -> Self:
        if self.success_outcome == self.failure_outcome:
            raise ValueError("Subworkflow parent outcomes must be distinct.")
        if not {self.success_outcome, self.failure_outcome} <= set(self.outcomes):
            raise ValueError("Subworkflow parent outcomes must be declared.")
        if set(self.outputs) != {"results"}:
            raise ValueError("A subworkflow exposes exactly one ordered 'results' output.")
        if len({item.outcome for item in self.terminal_maps.values()}) > 2:
            raise ValueError("Child terminal mappings must classify every edge.")
        for binding in self.inputs.values():
            if binding.kind == "input":
                raise ValueError("A subworkflow cannot bind implicit root inputs.")
        if self.fan_out is not None:
            keys = {self.fan_out.item_key} | ({self.fan_out.index_key} if self.fan_out.index_key else set())
            if keys & set(self.inputs):
                raise ValueError("Fan-out keys cannot collide with fixed child inputs.")
        if self.workspace == "shared_serial" and self.fan_out is not None and self.fan_out.max_concurrency != 1:
            raise ValueError("Shared workspace subworkflows must run one child at a time.")
        return self


GraphNode = Annotated[
    AgentNode | DeterministicNode | WorkspaceNode | ConditionNode | WaitNode | SubworkflowNode,
    Field(discriminator="kind"),
]


class AgentEdge(GraphContract):
    id: GraphId
    source_node_id: GraphId
    on_outcome: GraphId
    # Null is an explicit terminal edge; omission is invalid.
    target_node_id: GraphId | None


ResultFieldType = Literal["string", "integer", "number", "boolean", "object", "array", "null"]
ResultFieldName = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class ResultInput(GraphContract):
    """One typed, admitted input available to the result predicate."""

    name: ResultFieldName
    type: ResultFieldType


class ResultOutput(GraphContract):
    """One typed field the accepted terminal result must carry."""

    name: ResultFieldName
    type: ResultFieldType


class ResultArtifactRequirement(GraphContract):
    """One authored artifact reference verified against retained session bytes."""

    name: str = Field(min_length=1, max_length=500, pattern=r"^\S(?:.*\S)?$")
    media_type: str | None = Field(default=None, min_length=1, max_length=150)
    min_bytes: int = Field(default=1, strict=True, ge=0, le=20 * 1024 * 1024)


ResultEvidenceKind = Literal["revision", "source", "target", "acceptance"]


class ResultEvidenceRequirement(GraphContract):
    """One host-retained receipt class the accepted result must bind."""

    kind: ResultEvidenceKind


class ResultContract(GraphContract):
    """Authored acceptance of one terminal result; model text never accepts itself."""

    version: Literal[1]
    terminal_edges: tuple[GraphId, ...] = Field(min_length=1, max_length=64)
    inputs: tuple[ResultInput, ...] = Field(default=(), max_length=32)
    outputs: tuple[ResultOutput, ...] = Field(default=(), max_length=32)
    predicate: str | None = Field(default=None, min_length=1, max_length=1000)
    required_artifacts: tuple[ResultArtifactRequirement, ...] = Field(default=(), max_length=16)
    evidence: tuple[ResultEvidenceRequirement, ...] = Field(default=(), max_length=4)

    @field_validator("version", mode="before")
    @classmethod
    def exact_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("Unsupported result contract version.")
        return value

    @field_validator("predicate")
    @classmethod
    def validate_expression(cls, value: str | None) -> str | None:
        if value is not None:
            validate_predicate(value)
        return value

    @model_validator(mode="after")
    def validate_requirements(self) -> Self:
        if len(set(self.terminal_edges)) != len(self.terminal_edges):
            raise ValueError("Result contract terminal edges must be unique.")
        if len({item.name for item in self.inputs}) != len(self.inputs):
            raise ValueError("Result contract inputs must be unique.")
        if len({item.name for item in self.outputs}) != len(self.outputs):
            raise ValueError("Result contract outputs must be unique.")
        if len({item.name for item in self.required_artifacts}) != len(self.required_artifacts):
            raise ValueError("Required artifact names must be unique.")
        if len({item.kind for item in self.evidence}) != len(self.evidence):
            raise ValueError("Result evidence kinds must be unique.")
        if not (self.inputs or self.outputs or self.predicate or self.required_artifacts or self.evidence):
            raise ValueError("A result contract needs at least one typed requirement.")
        return self


ResultState = Literal["satisfied", "unsatisfied", "failed"]
ResultRequirement = Literal["input", "output", "artifact", "evidence", "predicate"]


class ResultReason(GraphContract):
    """One explicit reason an authored result requirement passed, failed or is untrusted."""

    requirement: ResultRequirement
    code: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_.:-]*$")
    message: str = Field(min_length=1, max_length=1000)


class ResultEvidenceReference(GraphContract):
    """One receipt or retained artifact the pinned contract resolved."""

    kind: Literal["artifact", "revision", "source", "target", "acceptance"]
    reference: str = Field(min_length=1, max_length=500)
    digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    detail: dict[str, Any] = Field(default_factory=dict)

    @field_validator("detail", mode="before")
    @classmethod
    def validate_detail(cls, value: Any) -> Any:
        validate_json_value(value)
        return value


class GraphResultReceipt(GraphContract):
    """Immutable evaluation of the pinned result contract for one terminal visit."""

    run_id: str = Field(min_length=1, max_length=36)
    visit: int = Field(strict=True, ge=1)
    terminal_edge: GraphId
    state: ResultState
    contract_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy: dict[str, Any]
    policy_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    contract: ResultContract
    predicate_result: bool | None = None
    reasons: tuple[ResultReason, ...] = Field(default=(), max_length=256)
    evidence: tuple[ResultEvidenceReference, ...] = Field(default=(), max_length=256)
    evaluated_at: str = Field(min_length=1, max_length=40)

    @field_validator("policy", mode="before")
    @classmethod
    def validate_policy(cls, value: Any) -> Any:
        validate_json_value(value, max_items=100000, max_size=1_000_000)
        return value

    @model_validator(mode="after")
    def validate_state(self) -> Self:
        if self.state == "satisfied" and self.reasons:
            raise ValueError("A satisfied result contract cannot retain unmet reasons.")
        if self.state != "satisfied" and not self.reasons:
            raise ValueError("An unsatisfied or failed result contract needs explicit reasons.")
        return self


class AgentGraphDefinition(GraphContract):
    id: GraphId
    name: str = Field(min_length=1, max_length=200)
    entry_node_id: GraphId
    nodes: tuple[GraphNode, ...] = Field(min_length=1, max_length=64)
    edges: tuple[AgentEdge, ...] = Field(min_length=1, max_length=2048)
    limits: GraphLimits = Field(default_factory=GraphLimits)
    allow_entry_override: bool = False
    result_contract: ResultContract | None = None
    system_policy: Literal["native-v1"] = "native-v1"

    @model_validator(mode="before")
    @classmethod
    def default_node_kinds(cls, data: Any) -> Any:
        if isinstance(data, dict) and "nodes" in data and isinstance(data["nodes"], (list, tuple)):
            nodes = []
            for item in data["nodes"]:
                if isinstance(item, dict) and "kind" not in item:
                    item = {**item, "kind": "agent"}
                nodes.append(item)
            data = {**data, "nodes": nodes}
        return data

    @model_validator(mode="after")
    def topology(self) -> AgentGraphDefinition:
        nodes = {node.id: node for node in self.nodes}
        if len(nodes) != len(self.nodes) or self.entry_node_id not in nodes:
            raise ValueError("Node IDs must be unique and the entry node must exist.")
        if len({edge.id for edge in self.edges}) != len(self.edges):
            raise ValueError("Edge IDs must be unique.")
        expected = {(node.id, outcome) for node in self.nodes for outcome in node.outcomes}
        actual = set()
        for edge in self.edges:
            key = (edge.source_node_id, edge.on_outcome)
            if (
                key not in expected
                or key in actual
                or (edge.target_node_id is not None and edge.target_node_id not in nodes)
            ):
                raise ValueError("Every edge must bind one declared outcome to one existing node or end.")
            actual.add(key)
        if expected != actual:
            raise ValueError("Every declared outcome needs exactly one edge.")
        if self.result_contract is not None:
            edges_by_id = {edge.id: edge for edge in self.edges}
            for edge_id in self.result_contract.terminal_edges:
                edge = edges_by_id.get(edge_id)
                if edge is None or edge.target_node_id is not None:
                    raise ValueError("Result contract edges must be existing terminal edges.")
                source = nodes[edge.source_node_id]
                undeclared = [item.name for item in self.result_contract.outputs if item.name not in source.outputs]
                if undeclared:
                    raise ValueError(
                        "Result contract outputs must be declared by the terminal node: "
                        + ", ".join(undeclared)
                    )
        reachable = {self.entry_node_id}
        while True:
            expanded = reachable | {
                edge.target_node_id
                for edge in self.edges
                if edge.source_node_id in reachable and edge.target_node_id is not None
            }
            if expanded == reachable:
                break
            reachable = expanded
        if reachable != set(nodes):
            raise ValueError("Every node must be reachable from the entry node.")
        if not any(edge.target_node_id is None for edge in self.edges):
            raise ValueError("A graph needs an explicit terminal outcome.")
        for node in self.nodes:
            for binding in getattr(node, "inputs", {}).values():
                if binding.kind == "reference":
                    if binding.node_id not in nodes:
                        raise ValueError(f"Reference binding names unknown node '{binding.node_id}'.")
                    if binding.node_id == node.id:
                        raise ValueError("A node cannot reference its own output.")
                    target_node = nodes[binding.node_id]
                    if binding.field not in target_node.outputs:
                        raise ValueError(
                            f"Reference binding names undeclared output field '{binding.field}' on node '{binding.node_id}'."
                        )
            if (
                isinstance(node, AgentNode)
                and any(
                    ref.kind == "builtin" and ref.name == "submit_acceptance_candidate" for ref in node.tools
                )
                and any(
                    edge.source_node_id == node.id and edge.target_node_id is not None for edge in self.edges
                )
            ):
                raise ValueError("Only terminal task nodes may request host-owned candidate submission.")
            if (
                node.limits.visits > self.limits.visits
                or node.limits.inference_requests > self.limits.inference_requests
                or node.limits.deadline_seconds > self.limits.deadline_seconds
            ):
                raise ValueError("Node limits may only narrow graph limits.")
        return self

    def node(self, identity: str) -> GraphNode:
        return next(node for node in self.nodes if node.id == identity)

    def record_model(self, default_model: str) -> str:
        """Fill required record metadata; non-agent entries have no inference selection."""
        entry = self.node(self.entry_node_id)
        return entry.selection.model if isinstance(entry, AgentNode) else default_model


class GraphReference(GraphContract):
    id: GraphId
    revision: int = Field(strict=True, ge=1, le=2_147_483_647)


class PinnedGraphDependency(GraphContract):
    """One exact published revision retained inside an admitted closure."""

    graph: GraphReference
    revision_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    definition_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    depth: int = Field(strict=True, ge=1, le=SUBWORKFLOW_MAX_DEPTH)
    definition: dict[str, Any]
    routes: dict[str, Any]

    @model_validator(mode="after")
    def validate_pinned(self) -> Self:
        if persisted_content_digest(json.dumps(self.definition, sort_keys=True, separators=(",", ":"))) != self.definition_digest:
            raise ValueError("The pinned dependency content does not match its digest.")
        AgentGraphDefinition.model_validate(self.definition)
        return self


class PinnedGraphClosure(GraphContract):
    """The complete, immutable transitive subgraph closure of one root admission."""

    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    dependencies: tuple[PinnedGraphDependency, ...] = Field(default=(), max_length=SUBWORKFLOW_MAX_DEPENDENCIES)

    @property
    def total_content(self) -> int:
        return sum(len(json.dumps(item.definition, sort_keys=True, separators=(",", ":"))) for item in self.dependencies)

    def dependency(self, reference: GraphReference) -> PinnedGraphDependency:
        for item in self.dependencies:
            if item.graph == reference:
                return item
        raise ValueError("The pinned subgraph closure has no such dependency.")


class SubworkflowInvocationPlan(GraphContract):
    """One frozen child invocation identity and its immutable resolved inputs."""

    invocation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    ordinal: int = Field(strict=True, ge=0, le=SUBWORKFLOW_MAX_ITEMS - 1)
    inputs: dict[str, Any]
    input_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    authority_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    visit: int = Field(strict=True, ge=1)
    deadline: datetime

    @field_validator("inputs", mode="before")
    @classmethod
    def validate_inputs(cls, value: Any) -> Any:
        validate_json_value(value)
        return value


class SubworkflowPlan(GraphContract):
    """The sealed plan of one caller visit; duplicate planning must match it."""

    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    node_id: GraphId
    visit: int = Field(strict=True, ge=1)
    graph: GraphReference
    dependency_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    item_key: str | None = None
    index_key: str | None = None
    max_concurrency: int = Field(strict=True, ge=1, le=SUBWORKFLOW_MAX_CONCURRENCY)
    on_error: Literal["collect", "cancel_remaining"]
    workspace: Literal["none", "shared_serial"]
    deadline: datetime
    items: tuple[SubworkflowInvocationPlan, ...] = Field(default=(), max_length=SUBWORKFLOW_MAX_ITEMS)


class SubworkflowJoin(GraphContract):
    """Join state of one caller visit; incomplete joins name durable references."""

    complete: bool
    result: NodeResult | None = None
    pending: tuple[str, ...] = ()
    cancel_requested: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_join(self) -> Self:
        if self.complete != (self.result is not None):
            raise ValueError("A complete join must carry exactly its retained result.")
        return self


class NodeResult(GraphContract):
    outcome: GraphId
    summary: str = Field(min_length=1, max_length=32768)
    # Artifact IDs are references, never permissions to read their contents.
    artifacts: tuple[Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-fA-F0-9-]+$")], ...] = (
        Field(default=(), max_length=64)
    )
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None

    @field_validator("data", mode="before")
    @classmethod
    def validate_data(cls, value: Any) -> Any:
        validate_json_value(value)
        return value


class GraphBinding(GraphContract):
    run_id: str = Field(min_length=1, max_length=36)
    graph: GraphReference
    revision_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    node_id: GraphId
    selection: ModelSelection | None = None
    visit: int = Field(strict=True, ge=1, le=256)
    policy_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Set only for a durable child invocation; the manifest digest stays the
    # original root admission that owns authority.
    invocation_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def canonical_content(value: BaseModel) -> dict[str, Any]:
    """Return the complete current model representation used for new identities."""
    return value.model_dump(mode="json")


def parse_persisted_content(serialized: str | bytes) -> dict[str, Any]:
    """Parse one persisted JSON object without ambiguous or non-finite values."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON object key.")
            result[key] = value
        return result

    def finite(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite JSON number.")
        return number

    def invalid_constant(value: str) -> Any:
        raise ValueError("Non-finite JSON number.")

    if type(serialized) not in (str, bytes):
        raise ValueError("Persisted content must be JSON text or bytes.")
    try:
        parsed = json.loads(
            serialized, object_pairs_hook=unique, parse_float=finite, parse_constant=invalid_constant
        )
    except (UnicodeDecodeError, RecursionError) as exc:
        raise ValueError("Invalid persisted JSON.") from exc
    if type(parsed) is not dict:
        raise ValueError("Persisted content must be a JSON object.")
    return parsed


def persisted_content_digest(serialized: str | bytes) -> str:
    """Hash the exact persisted object shape, never reconstructed defaults."""
    return hashlib.sha256(
        json.dumps(parse_persisted_content(serialized), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def content_digest(value: BaseModel) -> str:
    return hashlib.sha256(
        json.dumps(canonical_content(value), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class GraphSave(GraphContract):
    expected_version: int = Field(strict=True, ge=0, le=2_147_483_646)
    definition: AgentGraphDefinition


class GraphPortable(GraphContract):
    definition: dict[str, Any]
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_authored_object(self) -> Self:
        validate_json_value(self.definition, max_items=100000, max_size=4_000_000)
        AgentGraphDefinition.model_validate(self.definition)
        serialized = json.dumps(self.definition, sort_keys=True, separators=(",", ":"))
        if persisted_content_digest(serialized) != self.digest:
            raise ValueError("The authored graph digest does not match its definition.")
        return self


class GraphImport(GraphContract):
    expected_version: int = Field(strict=True, ge=0, le=2_147_483_646)
    document: GraphPortable


class GraphConfiguration(GraphContract):
    graph: GraphReference
    selection: ModelSelection | None = None


class GraphPublish(GraphContract):
    expected_version: int = Field(strict=True, ge=1, le=2_147_483_646)


class GraphValidation(GraphContract):
    valid: Literal[True] = True
    installation_model_steps: int


class GraphDraft(GraphContract):
    definition: AgentGraphDefinition
    version: int
    published_revision: int | None


class GraphPublication(GraphContract):
    graph: GraphReference
    digest: str
    definition: AgentGraphDefinition
    author_id: str
    created_at: str


class GraphDefault(GraphContract):
    graph: GraphReference | None
    # The durable entry model/effort chosen for this session. The workspace
    # default never carries one, so an unselected session keeps the graph's own
    # entry selection.
    selection: ModelSelection | None = None


class GraphSelectionRequest(GraphContract):
    """A session graph selection: an explicit graph plus an optional entry choice."""

    graph: GraphReference
    selection: ModelSelection | None = None


GraphRunState = Literal["active", "completed", "stopped", "exhausted", "blocked"]


class GraphRunLimit(GraphContract):
    """One admitted allowance and the durable consumption against it."""

    name: Literal["visits", "transitions", "model_steps", "tool_calls", "deadline"]
    unit: Literal["count", "seconds"]
    limit: int | None
    used: int | None
    remaining: int | None
    state: Literal["available", "exhausted", "unavailable"]


class GraphRunStatus(GraphContract):
    turn_id: str
    run_id: str
    graph: GraphReference
    manifest_digest: str
    node_id: str
    selection: ModelSelection | None = None
    tools: tuple[ToolRef, ...] = ()
    visit: int
    transitions: int
    model_steps: int
    tool_calls: int
    inference_requests: int
    state: GraphRunState
    deadline: str
    limits: tuple[GraphRunLimit, ...] = ()
    # The allowance already consumed when this run can no longer dispatch;
    # null while the run may still proceed.
    exhaustion_reason: Literal["visits", "transitions", "model_steps", "tool_calls", "deadline"] | None = None
    capabilities: tuple[GraphCapabilityState, ...] = ()
    runner: RunnerAdmission | None = None
    result: GraphResultReceipt | None = None


class GraphWaitEvent(GraphContract):
    """One inbound provider delivery considered for a durable external wait."""

    identity: str
    provider: str
    event: str
    action: str = ""
    item: str = ""
    version: str = ""
    status: Literal["accepted", "rejected"]
    reason: str
    received_at: str


class GraphWaitProgress(GraphContract):
    wait_id: str
    mode: Literal["timer", "read_predicate", "question", "approval", "external_event"]
    node_id: str
    visit: int
    started_at: str
    deadline: str
    ready_at: str | None = None
    next_check_at: str | None = None
    attempts: int = 0
    max_attempts: int | None = None
    state: Literal["waiting", "deferred", "satisfied", "timeout", "unavailable"]
    reason: str
    correlation: str | None = None
    provider: str | None = None
    event: str | None = None
    action: str | None = None
    resource: str | None = None
    version: str | None = None
    cycles: int = 0
    max_cycles: int | None = None
    events: tuple[GraphWaitEvent, ...] = Field(default=(), max_length=32)


class WaitDecision(GraphContract):
    kind: Literal["sleep", "defer", "complete"]
    wait_id: str
    wake_at: str | None = None
    result: NodeResult | None = None
    progress: GraphWaitProgress


GraphNodeKind = Literal["agent", "deterministic", "condition", "workspace", "wait", "subworkflow"]


class GraphStepPlan(GraphContract):
    """The recorded application plan of one visit; never a model's private reasoning.

    Only the routing facts a subworkflow visit needs are projected. Retained
    invocation inputs stay sealed because they may carry user data.
    """

    kind: Literal["subworkflow"]
    # Integrity fingerprint of the retained plan record, so a plan is a receipt.
    receipt: str
    graph: GraphReference
    dependency_digest: str
    items: int
    item_key: str | None = None
    index_key: str | None = None
    max_concurrency: int
    on_error: Literal["collect", "cancel_remaining"]
    workspace: Literal["none", "shared_serial"]
    deadline: str


class GraphStepAttempt(GraphContract):
    """One physical provider request already recorded for this visit.

    The projection selects allowlisted ledger columns; it holds no prompt,
    credential or reasoning text and never estimates a missing amount.
    """

    id: str
    phase: Literal["inference", "context_preparation", "unrecorded"]
    status: Literal["pending", "completed", "failed", "interrupted", "not_dispatched", "unknown"]
    model: str
    response_model: str | None = None
    effort: str | None = None
    started_at: str
    finished_at: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: str | None = None
    cost_status: Literal["actual", "missing", "pending"] = "missing"
    cost_source: str | None = None
    # Worst-case USD reserved before dispatch, when the product ledger owns it.
    reserved_usd: str | None = None
    coverage_error: str | None = None


class GraphStepCost(GraphContract):
    """A known subtotal and its coverage; an unknown amount is never zero."""

    state: Literal["complete", "partial", "unknown"]
    known_usd: str | None
    priced_attempts: int = 0
    unpriced_attempts: int = 0
    pending_attempts: int = 0
    not_dispatched_attempts: int = 0
    reservation_usd: str | None = None


class GraphUnavailableCharge(GraphContract):
    """A counted operation that has no recorded price owner."""

    kind: Literal["tool", "computer"]
    count: int | None = None
    reason: Literal["units_only", "not_recorded"]


class GraphUsageAttribution(GraphContract):
    """Run-level totals over the same ledger rows, each counted once."""

    attempts: int = 0
    inference_attempts: int = 0
    context_preparation_attempts: int = 0
    unrecorded_attempts: int = 0
    retried_attempts: int = 0
    repeated_visits: int = 0
    delegated_visits: int = 0
    priced_attempts: int = 0
    unpriced_attempts: int = 0
    pending_attempts: int = 0
    not_dispatched_attempts: int = 0
    known_usd: str | None = None
    reservation_usd: str | None = None
    cost_state: Literal["complete", "partial", "unknown"] = "unknown"
    unavailable_charges: tuple[GraphUnavailableCharge, ...] = ()
    updated_at: str | None = None


class GraphStep(GraphContract):
    """One durable agent visit with the counts and usage already recorded for it."""

    ordinal: int = Field(ge=1)
    node_id: str
    node_kind: GraphNodeKind
    # Authored operation of a non-model node: the algorithm next to its result.
    operation: str | None = None
    # The admitted selection for an agent node, separate from what a provider ran.
    selection: ModelSelection | None = None
    recorded_models: tuple[str, ...] = ()
    response_models: tuple[str, ...] = ()
    reasoning_tokens: int | None = None
    plan: GraphStepPlan | None = None
    started_at: str
    output_digest: str | None
    conversation_ref: str | None
    next_visit: int | None
    model_reservations: int
    tool_reservations: int
    inference_requests: int
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: str | None
    # Physical attempts in ledger order, each an opaque reference to its row.
    attempts: tuple[GraphStepAttempt, ...] = ()
    attempts_limited: bool = False
    cost: GraphStepCost = GraphStepCost(state="unknown", known_usd=None)
    retried_attempts: int = 0
    delegated: bool = False
    updated_at: str | None = None
    outcome: str | None = None
    summary: str | None = None
    output_data: dict[str, Any] | None = None
    effect_id: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | MISSING = Field(
        default=MISSING, exclude_if=lambda value: value is MISSING,
        description="The requester's confirmed launch receipt, even if the visit output was not saved.",
    )
    # Artifact IDs are references; reading their contents still needs the
    # session-scoped file endpoint.
    artifacts: tuple[str, ...] = ()
    error: str | None = None
    wait: GraphWaitProgress | None = None
    # The project context this visit admitted, never its untrusted contents.
    context: ContextReceipt | None = None
    # Fields this visit does not carry by design or because no row was written.
    missing: tuple[str, ...]


class GraphSteps(GraphContract):
    turn_id: str
    run_id: str
    steps: tuple[GraphStep, ...]
    next_after: int | None
    usage: GraphUsageAttribution = GraphUsageAttribution()
    coverage: tuple[str, ...]
    gaps: tuple[str, ...]


class LaunchReceipt(GraphContract):
    """The immutable admission facts a chat, automation or API launch resolves."""

    turn_id: str
    session_id: str
    actor_id: str
    request_key: str
    request_fingerprint: str
    mode: str
    model: str
    created_at: str
    parent_turn: str | None
    connections: tuple[str, ...]
    graph: GraphReference
    revision_digest: str
    manifest_digest: str
    policy_digest: str
    deadline: str
    entry_node_id: str
    entry_selection: ModelSelection | None = None
    trigger: Literal["chat", "automation"]
    automation_id: str | None
    occurrence: str | None
    trigger_id: str | None
    gaps: tuple[str, ...]
