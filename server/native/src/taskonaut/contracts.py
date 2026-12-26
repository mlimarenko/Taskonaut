"""Serializable, server-authored inputs to native agent execution."""

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter, model_validator
from pydantic.json_schema import SkipJsonSchema
from pydantic_ai import DeferredToolResults
from pydantic_ai.workspaces import WorkspaceRef

from .acceptance_contracts import DeliveryAcceptancePolicy
from .acceptance_review import AcceptanceReviewSelection
from .agent_graph_contracts import (
    ContextReceipt,
    GraphBinding,
    GraphNode,
    GraphReference,
    LaunchParameters,
    ReviewedTarget,
    YouTrackIssueScope,
)
from .goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from .inbound_events import InboundEvent
from .model_catalog import ModelSelection
from .product_identity import ProductGrant

if TYPE_CHECKING:
    from app.automation_definitions import Timing
    from app.automation_sources import EventTrigger

# The largest output a native tool invocation can reserve; a workspace result
# without an invocation receipt is held to the same absolute bound.
MAX_OUTPUT_HOLD = 1048576
WORKSPACE_REF = TypeAdapter(WorkspaceRef)
DEFERRED_RESULTS = TypeAdapter(DeferredToolResults)
TOOL_PAYLOAD = TypeAdapter(Any)


def native_receipt_payload(metadata: Any, call_id: str | None) -> dict[str, Any] | None:
    """Read the receipt of this exact call from the call-keyed run metadata."""
    if not isinstance(metadata, dict):
        return None
    receipts = metadata.get("taskonaut_tool_invocations")
    if isinstance(receipts, dict) and isinstance(call_id, str):
        raw = receipts.get(call_id)
        if isinstance(raw, dict):
            return raw
    raw = metadata.get("taskonaut_tool_invocation")
    return raw if isinstance(raw, dict) and raw.get("call_id") == call_id else None


class GuidanceChanged(PermissionError):
    """A newer authenticated input fenced an action before it executed."""


class NativeToolInvocation(BaseModel):
    """Per-call accounting receipt transported with the native run context."""

    model_config = {"extra": "forbid", "frozen": True, "hide_input_in_errors": True}

    root_id: str = Field(min_length=1, max_length=36)
    authority_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    visit: int = Field(strict=True, ge=1, le=256)
    run_id: str = Field(min_length=1, max_length=512)
    call_id: str = Field(min_length=1, max_length=512)
    operation: str = Field(min_length=1, max_length=200)
    grant_id: str | None = Field(default=None, max_length=512)
    input_id: str = Field(min_length=1, max_length=512)
    definition_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    arguments_json: str = Field(strict=True, min_length=2, max_length=1048576)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    output_hold: int = Field(strict=True, ge=1, le=MAX_OUTPUT_HOLD)

    @property
    def reservation_identity(self) -> str:
        value = [self.root_id, self.visit, self.run_id, self.call_id]
        return "sdk-tool:" + hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def canonical_arguments(arguments: dict[str, Any]) -> str:
        if not isinstance(arguments, dict):
            raise TypeError("A native tool invocation requires object arguments.")
        try:
            encoded = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                 allow_nan=False)
            if len(encoded.encode("utf-8")) > 1048576:
                raise ValueError("The native tool arguments exceed their size bound.")
            return encoded
        except (TypeError, ValueError, RecursionError) as error:
            raise ValueError("The native tool arguments are not bounded stable JSON.") from error

    @model_validator(mode="after")
    def validate_retained_arguments(self) -> NativeToolInvocation:
        try:
            arguments = json.loads(self.arguments_json)
            if self.canonical_arguments(arguments) != self.arguments_json:
                raise ValueError("The native tool arguments are not canonical JSON.")
            if self.request_fingerprint(operation=self.operation, grant_id=self.grant_id,
                definition_digest=self.definition_digest, arguments=arguments, input_id=self.input_id) != self.fingerprint:
                raise ValueError("The native tool arguments do not match the invocation fingerprint.")
        except (TypeError, ValueError, RecursionError) as error:
            raise ValueError("The native tool invocation arguments are invalid.") from error
        return self

    @staticmethod
    def request_fingerprint(*, operation: str, grant_id: str | None, definition_digest: str,
                            arguments: dict[str, Any], input_id: str) -> str:
        if not isinstance(arguments, dict):
            raise TypeError("A native tool invocation requires object arguments.")
        try:
            encoded = json.dumps([operation, grant_id, definition_digest, arguments, input_id],
                                 sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                 allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError) as error:
            raise ValueError("The native tool arguments are not stable JSON.") from error
        return hashlib.sha256(encoded).hexdigest()


@dataclass
class Grant:
    id: str
    kind: str
    revision: int
    credential: str  # Encrypted; opened only on the trusted worker.
    read_only: bool = True
    policy: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionContext:
    """Policy context, independent of the conversation's display/ACL context."""

    visibility: str = "private"
    surface: str = "web"


@dataclass
class RunScope:
    session_id: str
    turn_id: str
    actor_id: str
    model: str
    grants: list[Grant] = field(default_factory=list)
    visibility: str = "private"
    surface: str = "web"
    product_grant: ProductGrant | None = None
    swarm_id: str | None = None
    swarm_name: str | None = None
    delegation_depth: int = 0
    delegation_generated: bool = False
    # Chosen by the workflow and carried into tool activities. Old payloads
    # must retain SDK delegation and its shared parent computer.
    interactive_delegation: bool = False
    # Workflow-owned state, carried through replay and history checkpoints.
    # Older activity payloads retain synchronous delegation.
    background_delegation: bool = False
    background_agents: list[str] = field(default_factory=list)
    agent_messages: bool = False
    message_watches: list[str] = field(default_factory=list)
    execution_context: ExecutionContext | None = None
    history_segment: int = 0
    # Recorded by the workflow, so old activity inputs keep the original stream.
    workflow_public_events: bool = False
    goal_generation: int | None = None
    goal_contract: GoalContractSnapshot | None = None
    acceptance_review_id: str | None = None
    graph: GraphBinding | None = None
    # Independent of the local graph cursor. Dispatch wiring must authorize it.
    authority_id: str | None = None
    # Set only by the server-side reviewed-delivery merge continuation. It is the
    # saved AcceptanceSubmission id, never a model-supplied identity.
    acceptance_continuation_id: str | None = None
    # The project context this visit admitted; it never enters the scope identity.
    context: ContextReceipt | None = None
    # Exact Temporal parent resolved during preparation; older payloads keep None.
    caller_workflow_id: str | None = None
    # Exact installation selection pinned for an independent acceptance review.
    acceptance_review: AcceptanceReviewSelection | None = None

    @property
    def root_run_id(self) -> str:
        """One logical turn can contain several SDK runs across Temporal histories."""
        root = f"{self.turn_id}:visit:{self.graph.visit}" if self.graph else self.turn_id
        return root if not self.history_segment else f"{root}:segment:{self.history_segment}"

    @property
    def authority(self) -> ExecutionContext:
        return self.execution_context or ExecutionContext(self.visibility, self.surface)

    @property
    def grants_key(self) -> str:
        return hashlib.sha256(json.dumps(
            sorted((grant.id, grant.revision) for grant in self.grants)
        ).encode()).hexdigest()

    @property
    def conversation_id(self) -> str:
        # Native history search must have the same privacy boundary as native
        # history reuse. A shared product session is not a shared working context.
        return hashlib.sha256(json.dumps([
            self.session_id, self.actor_id, self.model, self.grants_key,
            *([self.graph.run_id, self.graph.node_id, self.graph.manifest_digest] if self.graph else []),
            # Child conversations never share an identity with a same-named root node.
            *([self.graph.invocation_id] if self.graph and self.graph.invocation_id else []),
        ]).encode()).hexdigest()

    @property
    def workspace_key(self) -> str:
        return hashlib.sha256(json.dumps([
            self.visibility, self.actor_id if self.visibility == "private" else "shared",
            self.grants_key,
        ]).encode()).hexdigest()


@dataclass
class InputImage:
    digest: str
    media_type: str
    name: str
    data: str = ""  # Hydrated by the activity; encrypted/offloaded in Temporal.
    # Keep the serialized type/field names compatible with recorded workflows.
    # Non-image uploads carry a reference for the shared attachment_copy tool.
    upload_id: str = ""
    size: int = 0


@dataclass
class PreparedTurn:
    scope: RunScope
    prompt: str
    conversation: str | None = None
    workspace: dict[str, Any] | None = None
    deferred_results: dict[str, Any] | None = None
    images: list[InputImage] = field(default_factory=list)
    # Result settlement intent, retained if a checkpoint activity is interrupted.
    checkpoint_workspace: bool = False
    checkpoint_waiting: bool = False
    graph_node: GraphNode | None = None
    # None denotes a historical preparation without a projected edge contract.
    contract_outcomes: tuple[str, ...] | None = None
    chat_final_outcomes: tuple[str, ...] = ()
    chat_started_at: str | None = None
    # Declared artifact id -> artifact type for this node. Text and file
    # artifacts are strings; json artifacts stay structured.
    artifact_outputs: dict[str, str] = field(default_factory=dict)
    guidance_input_id: str | None = None
    # Admitted context receipt, retained across checkpoints and resume.
    context: ContextReceipt | None = None


RUN_SCOPE = TypeAdapter(RunScope)
PREPARED_TURN = TypeAdapter(PreparedTurn)


@dataclass
class SteeringInput:
    turn_id: str
    prompt: str
    mode: Literal["asap", "when_idle"] = "asap"
    images: list[InputImage] = field(default_factory=list)


@dataclass
class CompletedTurn:
    scope: RunScope
    conversation: str
    output: str
    workspace: dict[str, Any] | None
    usage: dict[str, Any]
    deferred: bool = False
    checkpoint_workspace: bool = False


class NewSession(BaseModel):
    title: str = Field(default="New conversation", max_length=300)
    visibility: Literal["private", "shared"] = "shared"
    model: str | None = None
    folder_id: str | None = Field(default=None, min_length=1, max_length=36)

    @model_validator(mode="after")
    def explicit_folder_visibility(self) -> NewSession:
        if self.folder_id is not None and "visibility" not in self.model_fields_set:
            raise ValueError("Choose the chat visibility when creating a session in a folder.")
        return self


class NewMessage(BaseModel):
    expected_visibility: Literal["private", "shared"] | None = None
    delivery_intent: ReviewedTarget | None = Field(default=None, exclude_if=lambda value: value is None)
    # Transport provenance is assigned only by verified server ingress. It is
    # deliberately not a request field, even when a client submits these names.
    _event: InboundEvent | None = PrivateAttr(default=None)

    # A graph entry is a server-owned admission fact; an unknown field such as a
    # client-chosen `entry_node_id` is refused rather than ignored.
    model_config = ConfigDict(extra="forbid")

    @property
    def authored_text(self) -> str:
        return self.prompt if self._event is None else self._event.text

    @property
    def source(self) -> dict[str, Any]:
        return {"kind": "web"} if self._event is None else self._event.source_data()

    @classmethod
    def from_event(
        cls, event: InboundEvent, *, connections: list[str] | None = None,
        graph: GraphReference | None = None, selection: ModelSelection | None = None,
        mode: Literal["asap", "when_idle"] = "asap",
        reply_to: str | None = None,
    ) -> NewMessage:
        body = cls(prompt=event.prompt, request_key=event.request_key, attachments=list(event.attachments),
                   connections=connections or [], graph=graph, selection=selection, mode=mode, reply_to=reply_to)
        body._event = event.model_copy(deep=True)
        return body

    def validate_event(self, actor_id: str) -> None:
        event = self._event
        if event is not None and (
            event.sender_id != actor_id or event.request_key != self.request_key
            or event.prompt != self.prompt or event.attachments != tuple(self.attachments)
        ):
            raise ValueError("Inbound event does not match the admitted sender or message.")

    def with_model_input(self, prompt: str, *, context_status: str | None = None) -> NewMessage:
        body = self.model_copy(update={"prompt": prompt})
        if self._event is not None:
            body._event = self._event.with_model_input(prompt, context_status=context_status)
        return body

    prompt: str = Field(default="", max_length=500_000)
    request_key: str = Field(min_length=1, max_length=200)
    model: None = Field(default=None, description="Task model-only selection is forbidden. Null preserves stored request identity; use graph and selection.")
    mode: Literal["asap", "when_idle"] = "when_idle"
    graph: GraphReference | None = None
    selection: ModelSelection | None = None
    parameters: LaunchParameters | None = None
    youtrack_issue: YouTrackIssueScope | None = None
    connections: list[str] = Field(default_factory=list, max_length=30)
    attachments: list[str] = Field(default_factory=list, max_length=8)
    reply_to: str | None = Field(default=None, min_length=1, max_length=36)
    engineering_contract: EngineeringGoalTerms | None = None
    goal_generation: int | None = Field(default=None, strict=True, ge=1)
    goal_status: Literal["active", "paused", "complete", "blocked", "budget_limited"] | None = None

    def request_fingerprint(
        self, *, goal: bool = False, entry_source: str = "chat", entry_connections: tuple[str, ...] = (),
        entry_schedule: Timing | None = None, entry_event: EventTrigger | None = None,
    ) -> str:
        omitted: dict[str, Any] = {
            name: True for name in ("engineering_contract", "goal_generation", "goal_status", "graph", "selection", "parameters", "youtrack_issue")
            if getattr(self, name) is None
        }
        if self.expected_visibility is None:
            omitted["expected_visibility"] = True
        if not goal and self.reply_to is None:
            omitted["reply_to"] = True
        policy = self.engineering_contract.acceptance_policy if self.engineering_contract else None
        if isinstance(policy, DeliveryAcceptancePolicy):
            # Absence never changes the identity of an older goal command. The
            # external decision field was added after saved receipts existed, so
            # each absent optional policy field keeps its historical omission.
            absent = {name for name in ("stand", "external_decision") if getattr(policy, name) is None}
            if absent:
                omitted["engineering_contract"] = {"acceptance_policy": absent}
        payload = self.model_dump_json(exclude=omitted)
        if not goal:
            # A caller's key cannot attest which ingress admitted a previous turn.
            payload = json.dumps([
                entry_source, sorted(entry_connections),
                entry_schedule.model_dump(mode="json") if entry_schedule else None,
                entry_event.model_dump(mode="json") if entry_event else None,
                payload,
            ], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    @model_validator(mode="after")
    def nonblank_prompt(self) -> NewMessage:
        if not self.prompt.strip() and not self.attachments:
            raise ValueError("Enter a message or attach a file.")
        if len(set(self.attachments)) != len(self.attachments):
            raise ValueError("A file can only be attached once per message.")
        return self


class MessageWithoutIssueScope(NewMessage):
    """Swarm and history requests cannot select a YouTrack issue for a new chat."""

    youtrack_issue: SkipJsonSchema[YouTrackIssueScope | None] = Field(default=None, exclude=True)
    delivery_intent: SkipJsonSchema[ReviewedTarget | None] = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def reject_issue_scope(self) -> MessageWithoutIssueScope:
        if self.delivery_intent is not None:
            raise ValueError("Reviewed delivery requires a new private chat.")
        if self.youtrack_issue is not None:
            raise ValueError("This request does not carry one chat turn's issue scope.")
        return self


class SessionVisibilityChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visibility: Literal["private", "shared"]
    expected_visibility: Literal["private", "shared"]
    expected_pending_visibility: Literal["private", "shared"] | None


class SessionEdit(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    archived: bool | None = None
    pinned: bool | None = None
    folder: str | None = Field(default=None, max_length=200)
    unread: bool | None = None

    @model_validator(mode="after")
    def trim_title(self) -> SessionEdit:
        if self.title is not None:
            self.title = self.title.strip()
            if not self.title:
                raise ValueError("Enter a session name.")
        return self


class ApprovalReply(BaseModel):
    turn_id: str
    request_key: str = Field(min_length=1, max_length=200)
    approvals: dict[str, bool] = Field(default_factory=dict)
    answers: dict[str, Any] = Field(default_factory=dict)
    browser_logins: dict[str, Literal["signed_in", "cancelled"]] = Field(default_factory=dict)


class QueuedEdit(BaseModel):
    prompt: str = Field(min_length=1, max_length=500_000)
    # Stored skill references may be longer than the original input.
    expected_prompt: str


class EffectResolution(BaseModel):
    outcome: Literal["completed", "not_executed"]
    evidence: str = Field(min_length=10, max_length=20_000)
