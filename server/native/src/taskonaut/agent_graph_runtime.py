"""Native capability policy and durable visit boundaries; no model dispatch engine."""

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, cast

from app.mcp_tools import MCP_NAMES
from openai.types.shared import ReasoningEffort as SDKReasoningEffort
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import RunContext
from pydantic_ai.capabilities import (
    AbstractCapability,
    CapabilityOrdering,
    CompactionThreshold,
    SetToolMetadata,
    ToolSearch,
    durable_operation,
)
from pydantic_ai.exceptions import AgentRunError, ModelRetry, ToolFailed, UserError
from pydantic_ai.messages import InstructionPart, ModelMessage, ModelRequest, SystemPromptPart, ToolCallPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.decision import (
    ChoiceAnswer,
    ChoiceQuestion,
    DecisionModelSettings,
    DecisionRequest,
    DecisionResponse,
)
from pydantic_ai.models.openai import OpenAIResponsesModelSettings
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai_harness import SummarizingCompaction
from pydantic_ai_harness.compaction import DEFAULT_CONTEXT_WINDOW, resolve_context_window
from pydantic_ai_harness.compaction._summary import WrittenSummary
from temporalio import activity, workflow

from .acceptance_review import selected_review
from .acceptance_tools import candidate_for_model
from .agent_graph_contracts import (
    AgentNode,
    ConnectorRetry,
    DecisionNode,
    GraphAuthorityPolicy,
    GraphNode,
    HandoffCorrection,
    InvalidHandoff,
    NodeResult,
    WaitDecision,
)
from .agent_graph_evidence import EVIDENCE_TOOL
from .connections import (
    PINNED_CONNECTOR_OPERATIONS,
    admitted_catalog_operation,
    canonical_connection_operation,
    resolve_scoped_name,
)
from .contracts import PREPARED_TURN, PreparedTurn, RunScope
from .database import Database
from .goal_contracts import connector_goal_effect
from .graph_frontier import GraphFrontier, GraphTerminalReceipt
from .inference_routes import DecisionBound
from .inference_usage import INFERENCE_ACTIVITY
from .structured_logging import log_event
from .telemetry import scope_attributes


def connector_ref_grants(node: AgentNode, scope: RunScope, operation: str) -> set[str]:
    """Resolve explicit refs without choosing between eligible sibling grants."""
    refs = [item for item in node.tools if item.kind == "connector" and item.operation == operation]
    if not refs:
        return set()
    if operation in PINNED_CONNECTOR_OPERATIONS and any(ref.grant_id is None for ref in refs):
        return set()
    from .connection_policy import ConnectionPolicy
    from .connections import SelectedConnection

    matches = set()
    for grant in scope.grants:
        if not any(ref.grant_id is None or grant.id == ref.grant_id for ref in refs):
            continue
        try:
            connection = SelectedConnection(grant, ConnectionPolicy.model_validate(grant.policy))
            descriptor = admitted_catalog_operation(connection, operation)
        except ValueError:
            continue
        if descriptor is not None and (grant.policy.get("product") or grant.credential):
            matches.add(grant.id)
    if refs[0].grant_id is None and len(matches) != 1:
        return set()
    return matches


def permits(node: GraphNode, scope: RunScope, definition: ToolDefinition) -> bool:
    if not isinstance(node, AgentNode):
        return False
    if definition.name == EVIDENCE_TOOL:
        # Host-owned evidence decision names no gate or version from the model;
        # the tool resolves the declared decider and the retained version itself.
        return True
    try:
        operation = canonical_connection_operation(scope, definition.name, definition)
    except ToolFailed:
        return False
    if operation is not None:
        if node.connector_tools_default:
            if operation[0] in MCP_NAMES:
                return False
            resolved = resolve_scoped_name(scope, definition.name)
            if resolved is None:
                return False
            connection, name = resolved
            descriptor = admitted_catalog_operation(connection, name, reads_only=node.connector_reads_only)
            return (
                name == operation[0] and connection.grant.id == operation[1]
                and descriptor is not None and not descriptor.remote_inference
                and bool(connection.grant.policy.get("product") or connection.grant.credential)
            )
        return operation[1] in connector_ref_grants(node, scope, operation[0])
    return any(ref.kind == "builtin" and ref.name == definition.name for ref in node.tools)


def permits_wire_tool(
    node: GraphNode, scope: RunScope, policy: GraphAuthorityPolicy | None, name: object, *, evidence_decider: bool = False,
) -> bool:
    """Check the tools on the model request, including the SDK output tool."""
    if not isinstance(node, AgentNode) or not isinstance(name, str):
        return False
    if name == "final_result":
        return True
    if name == EVIDENCE_TOOL:
        return evidence_decider and policy is not None and EVIDENCE_TOOL in policy.tools
    if any(ref.kind == "builtin" and ref.name == name for ref in node.tools):
        return policy is None or name in policy.tools
    return permits_scoped_connector(node, scope, policy, name)


_DECISION_SDK_ERRORS = frozenset({
    "UnexpectedModelBehavior", "OutputTokenLimitExceeded", "ModelHTTPError", "UsageLimitExceeded",
    "ModelRetry", "AgentRunError", "UserError",
})


class _DecisionAnswerError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__("The Decisions response does not satisfy its admitted node and bound.")
        self.reason = reason


def _block_decision(
    reason: str, *, node_id: str | None = None, turn_id: str | None = None,
    denial_code: str | None = None, error_type: str | None = None, http_status: int | None = None,
):
    from .product_continuation_errors import decision_blocked

    fields: dict[str, str | int | None] = {"reason": reason, "node_id": node_id, "turn_id": turn_id}
    if denial_code is not None:
        fields["denial_reason"] = denial_code
    if error_type is not None:
        fields["error_type"] = error_type
    if http_status is not None:
        fields["http_status"] = http_status
    log_event(
        "decision.blocked", "Decision step did not produce an accepted answer",
        level="warning", deduplicate=False, **fields,
    )
    return decision_blocked()


def require_decision_answer(response: DecisionResponse, node: DecisionNode, bound: DecisionBound) -> ChoiceAnswer:
    """Validate the choice, model identity and usage before settling the visit."""
    answer = response.answers.get("route") if set(response.answers) == {"route"} else None
    usage = response.usage
    if response.model_name != bound.response_identity:
        raise _DecisionAnswerError("model_name_mismatch")
    if not isinstance(answer, ChoiceAnswer):
        raise _DecisionAnswerError("invalid_answer_shape")
    if answer.choice not in node.choices:
        raise _DecisionAnswerError("invalid_choice")
    if not bound.permits_usage(usage.input_tokens, usage.output_tokens):
        raise _DecisionAnswerError("usage_exceeded")
    return answer


def permits_scoped_connector(
    node: AgentNode, scope: RunScope, policy: GraphAuthorityPolicy | None, name: str,
) -> bool:
    """Share the connector check between discovery and wire admission."""
    resolved = resolve_scoped_name(scope, name)
    if resolved is None:
        return False
    connection, operation = resolved
    if policy is not None and (operation not in policy.tools or connection.grant.id not in policy.grants):
        return False
    if not connection.grant.policy.get("product") and not connection.grant.credential:
        return False
    descriptor = admitted_catalog_operation(connection, operation, reads_only=node.connector_reads_only)
    if descriptor is None:
        return False
    if node.connector_tools_default:
        # A default-all node has no explicit ref; without retained authority the
        # admitted operation set is unknown, so the wire cannot advertise it.
        if policy is None or descriptor.remote_inference or operation in MCP_NAMES:
            return False
    elif connection.grant.id not in connector_ref_grants(node, scope, operation):
        return False
    if policy is None:
        return True
    pinned = next((pin.digest for pin in policy.capability_pins if pin.operation == operation), None)
    return pinned is not None and pinned == descriptor.authority_digest()


class NodeRequestAllowance(BaseModel):
    """The active node and its authoritative dispatched-request count."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    node: GraphNode
    used: int = Field(strict=True, ge=0)
    limit: int = Field(strict=True, ge=0)
    included_only: bool = False

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)


class NodePolicy(AbstractCapability[RunScope]):
    id = "taskonaut_node_policy"

    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def enforce_request_tools(ctx: RunContext[RunScope]) -> None:
        if ctx.deps.graph is not None and ctx.metadata is not None and ctx.metadata.get("taskonaut_output_only_request"):
            raise PermissionError("The final graph request permits only its output tool.")

    @durable_operation("binding")
    async def binding(
        self, scope: RunScope, *, with_allowance: bool = False, proposed: NodeResult | None = None,
    ) -> GraphNode | NodeRequestAllowance | InvalidHandoff:
        async with self.database.sessions() as db:
            _, node, _ = await self.database._authorize_scope(scope, db=db)
            if node is None:
                node = await self.database.graphs.authorize(db, scope)
            if (proposed is not None and isinstance(node, AgentNode) and node.outputs
                    and proposed.outcome in node.outcomes
                    and (problem := await self.database.graphs.check_handoff(db, scope, node, proposed))):
                return problem
            if not with_allowance or scope.graph is None or not isinstance(node, AgentNode):
                return node
            product = getattr(self.database, "product_mode", "standalone") == "existing"
            _total, node_count = await self.database.graphs.inference_request_counts(
                db, scope, node, product=product,
            )
            return NodeRequestAllowance(
                node=node, used=node_count, limit=node.limits.inference_requests,
                included_only=any(route.alias == scope.model for route in self.database.settings.included_routes),
            )

    @durable_operation("permitted_tool")
    async def permitted_tool(self, scope: RunScope, definition: ToolDefinition) -> bool:
        return (await self._filter_catalog(scope, [definition]))[0]

    @durable_operation("permitted_tools")
    async def permitted_tools(self, scope: RunScope, definitions: list[ToolDefinition]) -> list[bool]:
        return await self._filter_catalog(scope, definitions)

    async def _filter_catalog(self, scope: RunScope, definitions: list[ToolDefinition]) -> list[bool]:
        async with self.database.sessions() as db:
            _, node, policy = await self.database._authorize_scope(scope, db=db)
            if node is None:
                node = await self.database.graphs.authorize(db, scope)
            # Discovery shares one snapshot. Dispatch still rechecks live authority.
            return [await self._permits_definition(db, node, scope, policy, definition) for definition in definitions]

    async def _permits_definition(
        self, db: Any, node: GraphNode, scope: RunScope, policy: GraphAuthorityPolicy | None, definition: ToolDefinition,
    ) -> bool:
        if not permits(node, scope, definition):
            return False
        binding = canonical_connection_operation(scope, definition.name, definition)
        if policy is None:
            if definition.name == EVIDENCE_TOOL:
                return False
            # Default-all connector operations require retained authority.
            return not (
                isinstance(node, AgentNode)
                and node.connector_tools_default
                and binding is not None
            )
        try:
            operation, grant_id = binding if binding is not None else (definition.name, None)
            await self.database.graphs.check_operation(db, scope, node, policy, operation, grant_id, definition)
        except (PermissionError, ToolFailed):
            return False
        return True

    @durable_operation("context_effect")
    async def context_effect(self, scope: RunScope) -> None:
        """Refuse an external connector write without a still-reusable admitted context."""
        if scope.graph is None:
            return  # Host-owned reviewer and maintenance paths have no task node.
        async with self.database.sessions() as db:
            await self.database.authorize_scope(scope, db=db)
            node = await self.database.graphs.authorize(db, scope)
        if not isinstance(node, AgentNode) or node.context is None:
            return
        captures = getattr(self.database.product_connections, "source_captures", None)
        if captures is None:
            raise PermissionError("Project context is required for this write but is not configured.")
        from .context.wiring import ContextWiring

        await ContextWiring(captures).before_effect(scope, node)

    def get_ordering(self) -> CapabilityOrdering:
        # Discovery must index only authorized definitions. Their pins include the final activity metadata.
        return CapabilityOrdering(wrapped_by=[ToolSearch], wraps=[SetToolMetadata])

    def get_wrapper_toolset(self, toolset: AbstractToolset[RunScope]) -> AbstractToolset[RunScope]:
        return toolset.prepared(self.filter_definitions)

    async def _filter_permitted(self, scope: RunScope, definitions: list[ToolDefinition]) -> list[ToolDefinition]:
        # Histories recorded before batching scheduled one activity per definition.
        if workflow.in_workflow() and not workflow.patched("node-policy-batch-v1"):
            return [definition for definition in definitions if await self.permitted_tool(scope, definition)]
        admitted = await self.permitted_tools(scope, definitions)
        return [definition for definition, allowed in zip(definitions, admitted, strict=True) if allowed]

    async def filter_definitions(
        self, ctx: RunContext[RunScope], tool_defs: list[ToolDefinition]
    ) -> list[ToolDefinition]:
        if ctx.deps.graph is None:
            return tool_defs
        return await self._filter_permitted(ctx.deps, tool_defs)

    @staticmethod
    def _last_request_guidance(node: AgentNode) -> str:
        text = (
            "This is this node's last authorized model request. "
            "Return a declared result now with final_result; do not call other tools."
        )
        if "blocked" in node.outcomes:
            text += ' If the work is not finished, return the declared "blocked" outcome.'
        return text

    async def before_model_request(
        self, ctx: RunContext[RunScope], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        if ctx.deps.graph is None:
            return request_context  # Host-owned reviewer/maintenance is not a task node.
        allowance: NodeRequestAllowance | None = None
        if workflow.in_workflow() and not workflow.patched("node-policy-request-allowance-v1"):
            bound = await self.binding(ctx.deps)
        else:
            bound = await self.binding(ctx.deps, with_allowance=True)
            if isinstance(bound, NodeRequestAllowance):
                allowance = bound
        node = bound.node if allowance is not None else bound
        if not isinstance(node, AgentNode):
            raise PermissionError("Non-agent graph nodes cannot dispatch model inference.")
        parameters = request_context.model_request_parameters
        definitions = parameters.function_tools
        admitted = await self._filter_permitted(ctx.deps, definitions)
        settings = dict(request_context.model_settings or {})
        # Omission remains provider default; it is not explicit reasoning "none".
        settings.pop("openai_reasoning_effort", None)
        active_selection = getattr(ctx.deps.graph, "selection", None)
        if active_selection is None or active_selection not in node.model_selections():
            active_selection = node.selection
        if active_selection.effort is not None:
            settings["openai_reasoning_effort"] = active_selection.effort.value
        correcting = bool(ctx.metadata and ctx.metadata.get("taskonaut_correct_handoff"))
        output_only = correcting or (
            allowance is not None
            and allowance.remaining == 1
            and bool(parameters.output_tools)
            and not any(tool.name == EVIDENCE_TOOL for tool in admitted)
            and not node.required_tools()
            and settings.get("tool_choice") in (None, "auto")
        )
        # The SDK retains its prepared execution table even when a request hook
        # removes definitions from the wire. Fence that table for this request.
        enforce_output_only = not workflow.in_workflow() or workflow.patched("node-policy-output-only-execution-v1")
        if enforce_output_only:
            metadata = getattr(ctx, "metadata", None)
            if output_only and metadata is None:
                raise PermissionError("The final graph request requires request-scoped tool authorization.")
            if metadata is not None:
                metadata["taskonaut_output_only_request"] = output_only
        guidance: list[str] = []
        tail_reminder = allowance is not None and allowance.included_only
        started = (getattr(ctx, "metadata", None) or {}).get("taskonaut_chat_started_at")
        if started:
            instant = workflow.now() if workflow.in_workflow() else datetime.now(UTC)
            seconds = int((instant - datetime.fromisoformat(started)).total_seconds())
            if seconds >= 0:
                minutes, seconds = divmod(seconds, 60)
                guidance.append(f"Elapsed before this reply (minutes:seconds): {minutes}:{seconds:02d}.")
        if allowance is not None:
            guidance.append(
                f"This node has {allowance.remaining} of {allowance.limit} inference requests "
                "remaining including the current request."
            )
        if correcting:
            guidance.append("Correct only the rejected final_result. Do not repeat tools or completed work.")
        elif output_only:
            guidance.append(self._last_request_guidance(node))
        messages = request_context.messages
        if tail_reminder:
            # A new list keeps the changing reminder out of both the prefix and persisted history.
            timestamp = workflow.now() if workflow.in_workflow() else datetime.now(UTC)
            reminder = ModelRequest(parts=[SystemPromptPart(content="\n".join(guidance), timestamp=timestamp)])
            messages = [*messages, reminder]
        elif guidance:
            if parameters.instruction_parts is None:
                previous = next(
                    (message.instructions for message in reversed(request_context.messages)
                     if getattr(message, "instructions", None)),
                    None,
                )
                parts = [InstructionPart(content=previous)] if previous else []
            else:
                parts = list(parameters.instruction_parts)
            parts.append(InstructionPart(content="\n".join(guidance), dynamic=True))
            parameters = replace(parameters, instruction_parts=parts)
        parameters = replace(
            parameters,
            native_tools=[],
            function_tools=[] if output_only else [candidate_for_model(ctx.deps, tool) for tool in admitted],
        )
        return replace(request_context, messages=messages, model_request_parameters=parameters, model_settings=settings)

    async def before_tool_execute(
        self,
        ctx: RunContext[RunScope],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        if ctx.deps.graph is not None:
            if not await self.permitted_tool(ctx.deps, tool_def):
                raise ToolFailed("The active graph node does not permit this tool or connector operation.")
            binding = canonical_connection_operation(ctx.deps, tool_def.name, tool_def)
            if binding is not None:
                from app.capabilities import descriptor_for

                descriptor = descriptor_for(binding[0])
                if descriptor is not None and connector_goal_effect(binding[0], args, descriptor.effect) != "read":
                    await self.context_effect(ctx.deps)
        return args

    async def after_output_validate(self, ctx: RunContext[RunScope], *, output_context, output: Any) -> Any:
        if ctx.deps.graph is not None and isinstance(output, NodeResult):
            if workflow.in_workflow() and not workflow.patched("node-policy-handoff-check-v1"):
                node = await self.binding(ctx.deps)
            else:
                node = await self.binding(ctx.deps, proposed=output)
            if isinstance(node, InvalidHandoff):
                if ctx.metadata is None:
                    raise PermissionError("Output correction requires request-scoped tool authorization.")
                ctx.metadata["taskonaut_correct_handoff"] = True
                raise HandoffCorrection(node)
            if not isinstance(node, AgentNode):
                raise PermissionError("Only an agent node can propose a graph result.")
            if output.outcome not in node.outcomes:
                raise ModelRetry("Choose one of this node's declared outcomes: " + ", ".join(node.outcomes))
        return output


@dataclass(kw_only=True)
class GraphCompaction(SummarizingCompaction[RunScope]):
    """Keep native summarization on the originating node's admitted selection."""

    request_settings: Callable[[RunContext[RunScope]], OpenAIResponsesModelSettings] = field(repr=False)
    window_for_alias: Callable[[str], int | None] | None = field(default=None, repr=False)

    async def prepare_model_request(
        self,
        ctx: RunContext[RunScope],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        """Resolve the selected route before applying a graph's narrower window."""
        declared = ctx.deps.graph.context_tokens if ctx.deps.graph is not None else None
        window = self.window_for_alias(ctx.deps.model) if self.window_for_alias is not None else None
        if window is None:
            window = resolve_context_window(request_context.model)
        window = window or DEFAULT_CONTEXT_WINDOW
        threshold = CompactionThreshold(
            fraction=0.75, context_window=min(declared, window) if declared is not None else window,
        )
        return await threshold.prepare_model_request(ctx, request_context)

    @durable_operation("summarize")
    async def _summarize(
        self,
        messages: list[ModelMessage],
        ctx: RunContext[RunScope],
        *,
        previous_summary: str | None = None,
        inherited_settings: dict[str, object] | None = None,
        focus: str | None = None,
    ) -> WrittenSummary | str:
        # The SDK creates a separate agent for the summary, without the parent
        # agent's attribution, output bound or single-dispatch settings.
        settings = dict(inherited_settings or {})
        settings.update(self.model_settings or {})
        settings.update(self.request_settings(ctx))
        selection = None
        if ctx.deps.graph is not None:
            if ctx.deps.graph.selection is None:
                raise PermissionError("Non-agent graph nodes cannot dispatch model compaction.")
            selection = ctx.deps.graph.selection
        elif (review := selected_review(ctx.deps)) is not None:
            selection = review.primary
        if selection is not None:
            # Admission intersects the configured model capability and pinned
            # SDK enum before this derived native activity runs.
            settings.pop("openai_reasoning_effort", None)
            if selection.effort is not None:
                settings["openai_reasoning_effort"] = cast(SDKReasoningEffort, selection.effort.value)
        configured = replace(self, model_settings=settings)
        # Preserve the SDK's prompt rendering, summary validation, usage and
        # incremental compaction. Only the portable selection binding changes.
        return await super(GraphCompaction, configured)._summarize(
            messages,
            ctx,
            previous_summary=previous_summary,
            focus=focus,
        )


@activity.defn(name="taskonaut_startup_graph_binding_v1")
async def startup_graph_binding(scope: RunScope) -> GraphNode:
    """Resolve fresh graph authority before the SDK installs run operations."""
    from .runtime import current

    return await NodePolicy(current().database).binding(scope)


@activity.defn(name="taskonaut_begin_graph_visit_v1")
async def begin_graph_visit(prepared: PreparedTurn) -> PreparedTurn:
    from .runtime import current

    runtime = current()
    attributes = scope_attributes(prepared.scope)
    if prepared.scope.graph is not None:
        attributes.update({
            "taskonaut.graph.node": prepared.scope.graph.node_id,
            "taskonaut.graph.visit": prepared.scope.graph.visit,
        })
    with runtime.database.tracer.start_as_current_span("taskonaut.graph.visit", attributes=attributes):
        return await _begin_graph_visit(runtime, prepared)


async def _begin_graph_visit(runtime: Any, prepared: PreparedTurn) -> PreparedTurn:
    prepared = await runtime.database.graphs.begin(prepared, runtime.objects)
    captures = getattr(getattr(runtime, "product_connections", None), "source_captures", None)
    if isinstance(prepared.graph_node, AgentNode) and prepared.graph_node.context is not None:
        if captures is None:
            raise PermissionError("This graph node requires project context that is not configured.")
        from .context.wiring import ContextWiring

        prepared = await ContextWiring(captures).bind(prepared, "input")
    if prepared.scope.graph is not None and prepared.scope.graph.invocation_id is not None:
        # Child preparation is invocation-owned: no root images, attachments or
        # shared turn checkpoint may enter or be overwritten by a sibling.
        return prepared
    if prepared.scope.graph is not None and prepared.scope.graph.run_id != prepared.scope.turn_id:
        async with runtime.database.sessions() as db:
            _, definition, _ = await runtime.database.graphs.definition_for(db, prepared.scope.turn_id)
        if definition.uses_dag:
            return prepared
    async with runtime.database.sessions() as db:
        _admission, definition, _routes = await runtime.database.graphs.definition_for(
            db, prepared.scope.turn_id,
        )
        parallel_root = definition.uses_dag
    if prepared.scope.graph is not None and isinstance(prepared.graph_node, AgentNode) and not prepared.deferred_results:
        from .images import hydrate

        prepared.images = await runtime.database.input_images(
            prepared.scope.graph.run_id,
            session_id=prepared.scope.session_id,
        )
        await hydrate(runtime, prepared)
    if not parallel_root:
        async with runtime.database.sessions.begin() as db:
            from .models import Turn

            turn = await db.get(Turn, prepared.scope.turn_id)
            assert turn is not None
            turn.preparation = runtime.security.seal(PREPARED_TURN.dump_json(prepared))
    return prepared


@activity.defn(name="taskonaut_resume_graph_context_v1")
async def resume_graph_context(prepared: PreparedTurn) -> PreparedTurn:
    """Rebind a resumed visit to the retained captures before it dispatches again."""
    from .runtime import current

    runtime = current()
    captures = getattr(getattr(runtime, "product_connections", None), "source_captures", None)
    if isinstance(prepared.graph_node, AgentNode) and prepared.graph_node.context is not None:
        if prepared.context is None or captures is None:
            raise PermissionError("The resumed visit has no admitted project context; refresh before inference.")
        from .context.wiring import ContextWiring

        prepared = await ContextWiring(captures).bind(prepared, "resume")
    return prepared


@activity.defn(name="taskonaut_complete_graph_visit_v1")
async def complete_graph_visit(scope: RunScope, output: NodeResult, conversation: str) -> bool:
    from .runtime import current

    runtime = current()
    return await runtime.database.graphs.complete(scope, output, conversation, runtime.objects)


@activity.defn(name="taskonaut_graph_frontier_v1")
async def graph_frontier(turn_id: str) -> GraphFrontier:
    from .runtime import current

    runtime = current()
    return await runtime.database.graphs.frontier(turn_id, runtime.objects)


@activity.defn(name="taskonaut_graph_terminal_v1")
async def graph_terminal_receipts(turn_id: str) -> tuple[GraphTerminalReceipt, ...]:
    """Read the canonical settled terminal visits; never advance the graph."""
    from .runtime import current

    runtime = current()
    return await runtime.database.graphs.terminal_receipts(turn_id, runtime.objects)


@activity.defn(name="taskonaut_graph_usage_v1")
async def graph_usage(scope: RunScope, conversation: str) -> dict:
    from .runtime import current

    runtime = current()
    return await runtime.database.graphs.usage(scope, conversation, runtime.objects)


@activity.defn(name="taskonaut_terminal_delivery_v1")
async def terminal_delivery(turn_id: str) -> str | None:
    """Allocate only after the root answer was accepted; retries reuse its receipt."""
    from .agent_graph_contracts import AgentGraphDefinition, EvidenceGateNode
    from .agent_graph_models import AgentGraphAdmission
    from .runtime import current

    database = current().database
    async with database.sessions() as db:
        admission = await db.get(AgentGraphAdmission, turn_id)
        if admission is None or admission.root_turn_id != turn_id:
            raise PermissionError("The root graph admission is unavailable.")
        definition = AgentGraphDefinition.model_validate_json(admission.manifest)
        if not any(isinstance(node, EvidenceGateNode) and node.delivery is not None for node in definition.nodes):
            return None
    return await database.graphs.allocate_terminal_delivery(turn_id)


@activity.defn(name="taskonaut_execute_deterministic_node_v1")
async def execute_deterministic_node(scope: RunScope, input_id: str | None = None) -> NodeResult | ConnectorRetry:
    return await _execute_attempt(scope, input_id, 1)


@activity.defn(name="taskonaut_retry_connector_v1")
async def retry_connector(scope: RunScope, input_id: str, attempt: int) -> NodeResult | ConnectorRetry:
    if type(attempt) is not int or attempt < 2:
        raise PermissionError("A retry requires a prior connector attempt.")
    return await _execute_attempt(scope, input_id, attempt)


async def _execute_attempt(scope: RunScope, input_id: str | None, attempt: int) -> NodeResult | ConnectorRetry:
    from .runtime import current

    runtime = current()
    output = await runtime.database.graphs.execute_deterministic(scope, input_id, attempt=attempt)
    if isinstance(output, ConnectorRetry):
        return output
    captures = getattr(getattr(runtime, "product_connections", None), "source_captures", None)
    if input_id is not None and output.error is None and captures is not None:
        from .context.wiring import ContextWiring

        # A collection visit retains its capture; every other node is a no-op here.
        await ContextWiring(captures).refresh_input(scope, input_id)
    return output


@activity.defn(name="taskonaut_execute_condition_node_v1")
async def execute_condition_node(scope: RunScope, input_id: str | None = None) -> NodeResult:
    from .runtime import current

    runtime = current()
    return await runtime.database.graphs.execute_condition(scope, input_id)


@activity.defn(name="taskonaut_execute_decision_node_v1")
async def execute_decision_node(scope: RunScope, input_id: str, prompt: str) -> NodeResult:
    """One typed Decisions call for the pinned node; no branch is chosen on refusal."""
    from .agent import decision_model
    from .product_inference import InferenceAdmissionError, denial_reason
    from .runtime import current

    node_id = scope.graph.node_id if scope.graph is not None else None
    turn_id = scope.turn_id
    if not isinstance(input_id, str) or not input_id or not isinstance(prompt, str) or not prompt.strip():
        raise _block_decision("empty_input", node_id=node_id, turn_id=turn_id)
    runtime = current()
    service = runtime.database.product_inference
    usage = INFERENCE_ACTIVITY.get()
    if service is None or usage is None or usage.database is not runtime.database or usage.scope != scope or usage.requests:
        raise _block_decision("invalid_scope", node_id=node_id, turn_id=turn_id)
    typed_gate = None
    typed_version = None
    state = prompt
    async with runtime.database.sessions() as db:
        await runtime.database.authorize_scope(scope, input_id=input_id, db=db)
        node = await runtime.database.graphs.authorize(db, scope)
        if not isinstance(node, DecisionNode) or scope.graph is None:
            raise _block_decision("not_decision_node", node_id=node_id, turn_id=turn_id)
        node_id = node.id
        _admission, definition, _routes = await runtime.database.graphs.definition_for(
            db, scope.turn_id, invocation_id=scope.graph.invocation_id,
        )
        from .agent_graph_evidence import (
            decider_gate,
            decision_state,
            is_evidence_decider,
            subject_version,
        )

        if is_evidence_decider(definition, node.id):
            try:
                typed_gate = decider_gate(definition, node.id)
                if set(typed_gate.verdicts_for(node.id)) != set(node.choices):
                    raise PermissionError("The gate does not declare a verdict for every choice.")
                typed_version = await subject_version(
                    db, runtime.database, scope, definition, typed_gate,
                )
                state = decision_state(typed_version)
            except (PermissionError, ValueError):
                raise _block_decision("gate_config_invalid", node_id=node_id, turn_id=turn_id) from None
            # A stale preparation never reaches the provider or records a verdict.
            if state != prompt:
                raise _block_decision("stale_state", node_id=node_id, turn_id=turn_id)
    active_selection = scope.graph.selection if scope.graph.selection in (node.selection,) else node.selection
    if scope.graph.selection is not None and scope.graph.selection.model == scope.model:
        active_selection = scope.graph.selection
    if active_selection.model != scope.model:
        raise _block_decision("model_mismatch", node_id=node_id, turn_id=turn_id)
    try:
        route = runtime.database.settings.route_for(active_selection.model)
        if route.alias != scope.model:
            raise ValueError("The decision route does not match the admitted node.")
        # Budget, tariff, gateway scope and the paid ceiling are rechecked
        # against the live service before the SDK can build a request.
        bound = service.decision_bound(route)
    except InferenceAdmissionError as error:
        raise _block_decision(
            "bound_denied", node_id=node_id, turn_id=turn_id, denial_code=denial_reason(error),
        ) from None
    except (PermissionError, ValueError):
        raise _block_decision("route_error", node_id=node_id, turn_id=turn_id) from None
    request = DecisionRequest(
        state=state,
        questions={
            "route": ChoiceQuestion(
                instructions=node.instructions,
                criteria=dict(sorted(node.choices.items())),
            ),
        },
    )
    decision_settings = DecisionModelSettings(
        extra_body={"num_retries": 0, "disable_fallbacks": True},
    )
    model = decision_model(runtime.database.settings, route)
    try:
        response = await model.decide(request, decision_settings)
    except (AgentRunError, UserError) as error:
        name = type(error).__name__
        raw_status = getattr(error, "status_code", None)
        status = raw_status if type(raw_status) is int else None
        raise _block_decision(
            "sdk_error", node_id=node_id, turn_id=turn_id,
            error_type=name if name in _DECISION_SDK_ERRORS else "other",
            http_status=status,
        ) from None
    finally:
        with suppress(Exception):
            await model.client.close()
    try:
        answer = require_decision_answer(response, node, bound)
    except ValueError as error:
        reason = error.reason if isinstance(error, _DecisionAnswerError) else "invalid_answer"
        raise _block_decision(reason, node_id=node_id, turn_id=turn_id) from None
    if typed_gate is not None and typed_version is not None:
        from .agent_graph_evidence import decider_gate, record_verdict, subject_version

        try:
            async with runtime.database.sessions.begin() as db:
                await runtime.database.authorize_scope(scope, input_id=input_id, db=db)
                _admission, current_definition, _routes = await runtime.database.graphs.definition_for(
                    db, scope.turn_id, invocation_id=scope.graph.invocation_id,
                )
                current_gate = decider_gate(current_definition, node.id)
                current_version = await subject_version(
                    db, runtime.database, scope, current_definition, current_gate,
                )
                if current_version.digest != typed_version.digest:
                    raise PermissionError("The reviewed evidence version changed before recording.")
                await record_verdict(
                    db, runtime.database, scope, current_definition, current_gate,
                    current_version, answer.choice,
                )
        except (PermissionError, ValueError):
            raise _block_decision("verdict_record_failed", node_id=node_id, turn_id=turn_id) from None
        return NodeResult(
            outcome=answer.choice,
            summary=f"Recorded evidence verdict {answer.choice} for gate '{typed_gate.id}'.",
        )
    return node.route_result(answer.choice)


@activity.defn(name="taskonaut_execute_evidence_gate_v1")
async def execute_evidence_gate(scope: RunScope, input_id: str | None = None) -> NodeResult:
    from .runtime import current

    runtime = current()
    return await runtime.database.graphs.execute_evidence_gate(scope, input_id)


@activity.defn(name="taskonaut_plan_subworkflow_v1")
async def plan_subworkflow(scope: RunScope):
    """Freeze or restore one caller visit's bounded child identities."""
    from .runtime import current

    return await current().database.graphs.plan_subworkflow(scope)


@activity.defn(name="taskonaut_join_subworkflow_v1")
async def join_subworkflow(scope: RunScope):
    """Read the ordered, all-settled join of the caller's durable children."""
    from .runtime import current

    return await current().database.graphs.join_subworkflow(scope)


@activity.defn(name="taskonaut_cancel_undispatched_subworkflow_v1")
async def cancel_undispatched_subworkflow(scope: RunScope) -> int:
    from .runtime import current

    return await current().database.graphs.cancel_undispatched(scope)


@activity.defn(name="taskonaut_fail_graph_invocation_v1")
async def fail_graph_invocation(root_turn_id: str, invocation_id: str, error_code: str) -> None:
    from .runtime import current

    await current().database.graphs.settle_invocation_state(
        root_turn_id, invocation_id, "failed", error_code,
    )


@activity.defn(name="taskonaut_cancel_graph_invocation_v1")
async def cancel_graph_invocation(root_turn_id: str, invocation_id: str, error_code: str) -> None:
    from .runtime import current

    await current().database.graphs.settle_invocation_state(
        root_turn_id, invocation_id, "cancelled", error_code,
    )


@activity.defn(name="taskonaut_recover_deterministic_node_v1")
async def recover_deterministic_node(scope: RunScope, input_id: str | None = None) -> NodeResult:
    """Recover an original confirmed receipt without invoking a provider."""
    from .runtime import current

    return await current().database.graphs.recover_deterministic(scope, input_id)


@activity.defn(name="taskonaut_advance_graph_wait_v1")
async def advance_graph_wait(scope: RunScope, input_id: str) -> WaitDecision:
    from .agent_graph_wait import GraphWaits
    from .runtime import current

    return await GraphWaits(current().database).advance(scope, input_id)


@activity.defn(name="taskonaut_advance_graph_wait_deadline_v1")
async def advance_graph_wait_deadline(
    scope: RunScope, input_id: str, deadline: str,
) -> WaitDecision:
    from .agent_graph_wait import GraphWaits
    from .runtime import current

    return await GraphWaits(current().database).advance(scope, input_id, deadline=deadline)


@activity.defn(name="taskonaut_prepare_graph_wait_deferred_v1")
async def prepare_graph_wait_deferred(prepared: PreparedTurn, decision: WaitDecision) -> str:
    from .graph_wait_deferred import GraphWaitDeferred
    from .runtime import current

    return await GraphWaitDeferred(current().database).prepare(prepared, decision)


@activity.defn(name="taskonaut_recover_graph_wait_v1")
async def recover_graph_wait(scope: RunScope, input_id: str) -> WaitDecision:
    """Observe retained wait state; recovery cannot issue another provider check."""
    from .agent_graph_wait import GraphWaits
    from .runtime import current

    return await GraphWaits(current().database).advance(scope, input_id, recover=True)


@activity.defn(name="taskonaut_recover_graph_wait_deadline_v1")
async def recover_graph_wait_deadline(
    scope: RunScope, input_id: str, deadline: str,
) -> WaitDecision:
    """Observe retained wait state against the pinned deadline without provider I/O."""
    from .agent_graph_wait import GraphWaits
    from .runtime import current

    return await GraphWaits(current().database).advance(
        scope, input_id, recover=True, deadline=deadline,
    )


@activity.defn(name="taskonaut_consume_graph_wait_deferred_v1")
async def consume_graph_wait_deferred(prepared: PreparedTurn) -> str:
    from .graph_wait_deferred import GraphWaitDeferred
    from .runtime import current

    return await GraphWaitDeferred(current().database).conversation(prepared)


GRAPH_ACTIVITIES = [
    startup_graph_binding,
    begin_graph_visit,
    resume_graph_context,
    complete_graph_visit,
    graph_frontier,
    graph_terminal_receipts,
    graph_usage,
    terminal_delivery,
    execute_deterministic_node,
    retry_connector,
    execute_condition_node,
    execute_decision_node,
    execute_evidence_gate,
    plan_subworkflow,
    join_subworkflow,
    cancel_undispatched_subworkflow,
    fail_graph_invocation,
    cancel_graph_invocation,
    recover_deterministic_node,
    advance_graph_wait,
    advance_graph_wait_deadline,
    prepare_graph_wait_deferred,
    consume_graph_wait_deferred,
    recover_graph_wait,
    recover_graph_wait_deadline,
]
