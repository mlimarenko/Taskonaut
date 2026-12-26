"""Response models for the routes defined in api.py.

These are the source of the generated frontend types (native/web/generated/api).
"""

from typing import Annotated, Any, Literal

from pydantic import MISSING, BaseModel, ConfigDict, Field, JsonValue, RootModel, computed_field
from pydantic_ai.messages import ToolCallPart
from pydantic_ai_harness.ask_user import AskUserRequest

from .acceptance_service import AcceptanceSummary
from .agent_graph_delivery_result import TerminalDeliveryResult
from .connection_policy import ConnectionPolicy
from .general_preferences import GeneralPreferences
from .goal_contracts import GoalContractSnapshot
from .product_history import absent


class MeUser(BaseModel):
    id: str
    name: str
    role: str
    individual: bool


class Me(BaseModel):
    user: MeUser
    csrf: str
    preferences: GeneralPreferences
    product_mode: Literal["existing", "standalone"]


class ApiView(BaseModel):
    """Response payload: fields with defaults are still always present in output."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class HealthStatus(ApiView):
    status: Literal["ok"]
    engine: str
    durability: str


class ReleaseUpdate(ApiView):
    status: Literal["up_to_date", "update_available", "unknown"]
    current_version: str
    latest_version: str | None
    release_url: str | None


class WorkspaceBrandingValues(ApiView):
    name: str
    monogram: str
    accent: str
    logo_data_url: str | None = None
    favicon_data_url: str | None = None


class WorkspaceBrandingView(WorkspaceBrandingValues):
    customized: bool
    defaults: WorkspaceBrandingValues


class AuthConfig(ApiView):
    mode: Literal["existing", "standalone"]
    policy_source: Literal["product_store", "fixed"]
    login_policy: Literal["local", "sso", "both"]
    revision: int | None
    password_enabled: bool
    oidc_enabled: bool
    oidc_configured: bool
    oidc_display_name: str
    access_enabled: bool
    telemetry_enabled: bool


class LoginResult(ApiView):
    csrf: str
    # Product (organization) password sign-in only.
    authenticated: bool | None = None
    role: Literal["admin", "member"] | None = None


class LogoutResult(ApiView):
    signed_out: bool
    logout_url: str | None = None


class InvocableSkill(ApiView):
    id: str
    name: str
    description: str
    scope: str
    reference: str
    icon: str
    # Canonical (product) skill catalog only.
    revision: int | None = None
    archived: bool | None = None
    created_at: str | None = None
    updated_at: str | None = None
    can_manage: bool | None = None
    source: str | None = None


class InvocableSkillPage(ApiView):
    skills: list[InvocableSkill]
    has_more: bool
    next_offset: int | None
    # Canonical (product) skill catalog only.
    can_publish: bool | None = None
    capabilities: dict[str, bool] | None = None
    source: str | None = None
    note: str | None = None


class SessionSummary(ApiView):
    id: str
    title: str
    owner_id: str
    visibility: str
    surface: str
    model: str
    status: str
    active_turn: str | None
    archived: bool
    deleted: bool
    # A pydantic-ai WorkspaceRef; opaque to the web app beyond presence.
    workspace: dict[str, JsonValue] | None
    save_warning: str | None
    updated_at: str
    folder: str


class SessionListItem(SessionSummary):
    can_manage: bool
    pinned: bool
    participated: bool
    unread: bool


class SessionSearchItem(ApiView):
    id: str
    title: str
    visibility: str


class SessionSearchPage(ApiView):
    sessions: list[SessionSearchItem]
    next_cursor: str | None = None


class SessionDetailSession(SessionSummary):
    can_change_visibility: bool
    pending_visibility: Literal["private", "shared"] | None
    can_manage: bool
    pinned: bool
    unread: bool
    swarm_id: str | None = None
    parent_session_id: str | None = None
    parent_turn_id: str | None = None
    parent_step_ordinal: int | None = None
    parent_node_id: str | None = None
    parent_node_name: str | None = None


class TurnEvidence(ApiView):
    id: str
    model: str
    status: str
    usage: dict[str, JsonValue]


class TurnView(TurnEvidence):
    session_id: str
    actor_id: str
    mode: str
    parent_turn: str | None
    enqueue_id: str | None
    connections: list[str]
    accepted_at: str | None
    error: str | None
    created_at: str
    finished_at: str | None
    elapsed_seconds: float | None = None


class GoalView(ApiView):
    acceptance: AcceptanceSummary | MISSING = absent()
    contract: GoalContractSnapshot | MISSING = absent()
    elapsed_seconds: float
    objective: str
    status: Literal["active", "paused", "complete", "blocked", "budget_limited"]
    owner_id: str
    generation: int
    tokens_used: int
    token_budget: int | None
    turns: int
    blocked_count: int
    reason: str
    created_at: str


class GoalCommandResult(ApiView):
    goal: GoalView | None
    help: str | None = None


class GoalStartedResult(TurnView):
    goal: GoalView


class SessionTurn(TurnView):
    guidance_at: str | None
    is_self: bool


class MessageAttachment(ApiView):
    id: str
    name: str
    media_type: str
    size: int


class MessageAttachmentStatus(ApiView):
    file_id: str | None = None
    upload_id: str | None = None
    name: str | None = None
    bytes: int | None = None
    media_type: str | None = None
    error: Literal["unavailable"] | None = None
    preview_error: Literal["preview_unavailable"] | None = None


class SessionMessage(ApiView):
    sent_as_goal: bool = False
    id: int
    turn_id: str
    role: str
    author_id: str | None
    author_name: str | None
    is_self: bool
    content: str
    slack_mentions: dict[str, str] = Field(default_factory=dict)
    created_at: str
    attachments: list[MessageAttachment]
    source: Literal["slack", "delegation"] | None = None
    # Slack provenance (message_sources.source_view) only.
    source_url: str | None = None
    source_timestamp: str | None = None
    attachment_status: list[MessageAttachmentStatus] | None = None
    context_status: str | None = None
    edited: bool | None = None
    edited_in: Literal["web", "slack"] | None = None
    deleted: bool | None = None
    edited_after_start: bool | None = None
    attachments_changed: bool | None = None
    legacy_review_required: bool | None = None


class SlackDeliveryStatus(ApiView):
    pending: int
    sending: int
    rejected: int
    rejected_files: int = 0
    file_error_codes: list[str] = Field(default_factory=list)


class SlackDeliveryRetry(ApiView):
    retried: int


class SessionEffect(ApiView):
    id: str
    turn_id: str
    tool_name: str
    arguments: JsonValue


class PendingEffect(SessionEffect):
    created_at: str


class PendingToolCall(ApiView):
    """A pydantic-ai ToolCallPart awaiting an answer or approval."""

    tool_name: str
    args: str | dict[str, JsonValue] | None
    tool_call_id: str
    tool_kind: str | None = None
    id: str | None = None
    provider_name: str | None = None
    provider_details: dict[str, JsonValue] | None = None
    part_kind: str


class PendingRequests(ApiView):
    calls: list[PendingToolCall]
    approvals: list[PendingToolCall]
    # Per tool_call_id metadata; its shape depends on the tool (e.g. browser sign-in).
    metadata: dict[str, dict[str, JsonValue]]

    @computed_field
    @property
    def questions(self) -> list[AskUserRequest]:
        """Use the same validated questions for presentation and answer checking."""
        return [
            AskUserRequest.from_tool_call(ToolCallPart(
                call.tool_name, call.args, tool_call_id=call.tool_call_id,
            ))
            for call in self.calls if call.tool_name == "ask_user_question"
        ]


class CredentialRequestRef(ApiView):
    request_id: str


class SessionReference(ApiView):
    """The product read adapter's view of a native session (resolve=true)."""

    id: str
    title: str
    owner_id: str
    visibility: str
    surface: str
    model: str
    status: str
    active_turn: str | None
    archived: bool
    deleted: bool
    created_at: str
    updated_at: str
    pinned: bool
    folder: str
    created_by_me: bool
    participated: bool
    parent_session_id: str | None
    # Present when product continuations are configured.
    source_session_id: str | None = None
    source_format: str
    execution_engine: str
    read_only: bool
    unread: bool
    workspace: None
    save_warning: None
    capabilities: dict[str, bool]
    can_manage: bool
    source: Literal["native", "legacy"]
    key: str
    url: str


class ToolCallActivity(ApiView):
    type: Literal["tool_call"]
    id: str
    name: str
    arguments: str | dict[str, JsonValue] | None


class ToolResultActivity(ApiView):
    type: Literal["tool_result"]
    id: str
    name: str
    content: str | None
    failed: bool


SavedActivity = Annotated[ToolCallActivity | ToolResultActivity, Field(discriminator="type")]


class SessionActivity(ApiView):
    session_id: str
    turn: TurnEvidence | None
    events: list[SavedActivity]


class ResponseStartEvent(ApiView):
    type: Literal["response_start"]
    run_id: str
    step: int


class TextEvent(ApiView):
    type: Literal["text_start", "text_delta", "text_end"]
    index: int
    text: str
    phase: Literal["commentary", "final_answer"] | None


class AgentFinishedEvent(ApiView):
    type: Literal["agent_finished"]
    run_id: str


class CapabilityUpdateEvent(ApiView):
    type: Literal["capability"]
    name: str
    # asdict() of a public pydantic-ai capability update; shapes vary by capability.
    data: dict[str, Any]


class LiveEvent(RootModel[Annotated[
    ResponseStartEvent | TextEvent | ToolCallActivity | ToolResultActivity | AgentFinishedEvent | CapabilityUpdateEvent,
    Field(discriminator="type"),
]]):
    """One `data:` frame of GET /api/sessions/{id}/events (see presentation.public_event)."""


class SessionDetail(ApiView):
    goal: GoalView | None = None
    session: SessionDetailSession
    turns: list[SessionTurn]
    terminal_deliveries: list[TerminalDeliveryResult] = Field(default_factory=list)
    has_unsettled_effects: bool
    effects: list[SessionEffect]
    transcript_version: str | None = None
    slack_delivery: SlackDeliveryStatus | None = None
    reference: SessionReference | None = None
    activity: SessionActivity | None = None
    can_answer: bool | None = None
    pending: PendingRequests | None = None
    can_reply_with_text: bool | None = None
    question_deadline: str | None = None
    credential_requests: list[CredentialRequestRef] | None = None
    messages: list[SessionMessage] | None = None


class WorkCommentary(ApiView):
    id: str
    text: str
    phase: Literal["commentary"]
    created_at: str


class WorkProgressMessage(ApiView):
    id: str
    text: str
    phase: Literal["commentary", "final_answer"]
    created_at: str


class WorkToolProgress(ApiView):
    id: str
    name: str
    status: Literal["running", "completed", "failed", "interrupted"]
    created_at: str
    finished_at: str | None
    source_turn_id: str | None
    source_step_ordinal: int | None


class WorkAgentProgress(ApiView):
    id: str
    session_id: str | None
    parent_id: str | None
    parent_name: str | None
    source_turn_id: str | None = None
    source_step_ordinal: int | None = None
    source_node_id: str | None = None
    source_node_name: str | None = None
    name: str
    avatar: int
    depth: int
    status: str
    created_at: str
    updated_at: str
    messages: list[WorkProgressMessage]
    tools: list[WorkToolProgress]
    messages_limited: bool
    tools_limited: bool


class TurnWorkProgress(ApiView):
    messages: list[WorkCommentary]
    # Present only with include_activity=true.
    tools: list[WorkToolProgress] | None = None
    subagents: list[WorkAgentProgress] | None = None
    tools_limited: bool | None = None
    subagents_limited: bool | None = None


class WorkActionWindow(ApiView):
    """A character window of redacted retained payload, not original resource bytes."""

    state: Literal["complete", "partial", "unavailable", "restricted"]
    offset: int
    total_chars: int | None
    next_offset: int | None


class WorkSourceCoordinates(ApiView):
    unit: Literal["bytes", "chars", "unknown"] = "unknown"
    start: int | None = None
    end: int | None = None
    total: int | None = None
    has_more: bool | None = None


class WorkSourceCaptureVersion(ApiView):
    id: str
    created_at: str
    bytes: int


class WorkSourceCapture(ApiView):
    id: str
    versions: list[WorkSourceCaptureVersion]
    kind: Literal["read", "search"]
    operation: str
    retention: Literal["complete", "budget_exhausted"]
    read_window: Literal["complete", "search_result", "unavailable"]
    readability: Literal["readable", "unknown", "processing", "failed", "unavailable"]
    source_revision: str | None
    selected_scope: str
    observed_scope: str
    original_coordinates: WorkSourceCoordinates
    observations: int
    staleness: Literal["unknown", "observed_revision_changed"]
    later_source_revision: str | None
    retained_output_chars: int
    observed_output_chars: int


class WorkActionDetail(WorkToolProgress):
    input: str | None
    output: str | None
    restricted: bool
    input_truncated: bool
    output_truncated: bool
    revision: str
    content_scope: Literal["retained_tool_payload", "original_source_capture"]
    source_completeness: Literal["unknown", "complete", "partial"]
    source_capture: WorkSourceCapture | None = None
    input_window: WorkActionWindow
    output_window: WorkActionWindow


class FailureCauseView(ApiView):
    type: str
    application_type: str | MISSING = absent()
    activity_type: str | MISSING = absent()
    activity_id: str | MISSING = absent()


class FailureRuntimeView(ApiView):
    exception_chain: list[FailureCauseView]


class FailureActionView(ApiView):
    id: str
    tool: str
    timestamp: str | None
    status: Literal["completed", "failed", "interrupted"]


class FailureToolErrorView(FailureActionView):
    error: str | None
    restricted: bool
    truncated: bool


class FailureUsageView(ApiView):
    requests: int | float | MISSING = absent()
    partial_tokens: bool | MISSING = absent()
    input_tokens: int | float | MISSING = absent()
    output_tokens: int | float | MISSING = absent()


class TurnFailureDetails(ApiView):
    session_id: str
    turn_id: str
    workflow_id: str
    # Uses the same runtime state vocabulary as TurnView.
    status: str
    models: list[str]
    confirmed_actions: int
    unverified_actions: int
    completed_steps: int
    completed_tool_calls: int
    last_completed_step: str | None
    reasoning_only: bool
    summary: str
    created_at: str
    finished_at: str | None
    runtime: FailureRuntimeView | None
    notes: list[str]
    last_action: FailureActionView | None
    recent_failures: list[FailureToolErrorView]
    failures_limited: bool
    usage: FailureUsageView


class SessionUpdateResult(ApiView):
    updated: bool


class SessionDeleteResult(ApiView):
    deleted: bool


class SessionRestoreResult(ApiView):
    restored: bool


class QueuedTurnUpdateResult(ApiView):
    updated: bool


class QueuedTurnCancelResult(ApiView):
    cancelled: bool


class SessionStopResult(ApiView):
    status: Literal["stopping"]


class EffectResolveResult(ApiView):
    recorded: bool


class ConnectionPolicyView(ConnectionPolicy):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class ConnectionView(ApiView):
    id: str
    instance_id: str
    name: str
    kind: str
    owner_id: str
    shared: bool
    read_only: bool
    enabled: bool
    revision: int
    policy: ConnectionPolicyView
    source: Literal["product"] | None = None

    @computed_field
    @property
    def supports_youtrack_issue_scope(self) -> bool:
        from .integrations.youtrack_issue_scope import supports_youtrack_issue_scope

        return (self.enabled and self.source == "product"
                and supports_youtrack_issue_scope(self.kind, self.read_only, self.policy))

    @computed_field
    @property
    def available_operations(self) -> list[str]:
        """Account choices for graph authoring; dispatch checks the current grant again."""
        from app.connectors import TOOLS

        if not self.enabled:
            return []
        return [name for name, descriptor in TOOLS.items()
                if self.policy.permits_connector(descriptor, kind=self.kind, read_only=self.read_only)]

    @computed_field
    @property
    def agent_operations(self) -> list[str]:
        from .connections import agent_connector_operation

        if self.policy.browser_only:
            return []
        return [name for name in self.available_operations if agent_connector_operation(name) is not None]

    @computed_field
    @property
    def mcp_operation(self) -> str | None:
        from app.mcp_tools import mcp_operation

        operation = mcp_operation(self.kind, read_only=self.read_only)
        return operation if operation and operation in self.agent_operations else None


class SessionFile(ApiView):
    id: str
    name: str
    media_type: str
    size: int
    created_at: str


class PlanStep(ApiView):
    id: str
    content: str
    status: Literal["pending", "in_progress", "completed", "cancelled", "blocked"]
    active_form: str
    parent_id: str | None
    depends_on: list[str]
