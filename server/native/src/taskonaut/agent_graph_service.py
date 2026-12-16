"""Transactional publication, admission and graph execution receipts."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cache, partial
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import MISSING, TypeAdapter
from pydantic_ai import ConversationTypeAdapter
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.usage import RunUsage
from sqlalchemy import and_, case, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import (
    SUBWORKFLOW_MAX_ATTEMPTS,
    SUBWORKFLOW_MAX_CLOSURE_BYTES,
    SUBWORKFLOW_MAX_DEPENDENCIES,
    SUBWORKFLOW_MAX_DEPTH,
    SUBWORKFLOW_MAX_ITEMS,
    SUBWORKFLOW_REWORK_INPUT,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConditionNode,
    ConnectorToolRef,
    ContextReceipt,
    DecisionNode,
    DeterministicNode,
    EvidenceGateNode,
    ExclusiveReferenceBinding,
    GraphAccess,
    GraphAccessUpdate,
    GraphAuthorityPolicy,
    GraphBinding,
    GraphCapabilityAdmission,
    GraphCapabilityPin,
    GraphCapabilityRefusal,
    GraphCapabilityState,
    GraphCatalogPublication,
    GraphDefault,
    GraphDraft,
    GraphImport,
    GraphLimits,
    GraphNode,
    GraphOwnership,
    GraphParameterRefusal,
    GraphPinnedEntry,
    GraphPinnedRevision,
    GraphPortable,
    GraphPublication,
    GraphReference,
    GraphRunLimit,
    GraphRunState,
    GraphRunStatus,
    GraphRunTurn,
    GraphStep,
    GraphStepBranch,
    GraphStepPlan,
    GraphSteps,
    InputBinding,
    LaunchParameters,
    LaunchReceipt,
    ModelSelection,
    NodeResult,
    PinnedGraphClosure,
    PinnedGraphDependency,
    PredicateWait,
    ReferenceBinding,
    SubworkflowInvocationPlan,
    SubworkflowItemResult,
    SubworkflowJoin,
    SubworkflowNode,
    SubworkflowPlan,
    SubworkflowStopReason,
    SubworkflowTerminalReceipt,
    TerminalGateDelivery,
    WaitNode,
    WorkspaceNode,
    binding_references,
    content_digest,
    merge_launch_parameter_inputs,
    missing_declared_outputs,
    parameters_for_entry,
    parse_persisted_content,
    persisted_content_digest,
    resolve_launch_parameters,
)
from .agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphClosure,
    AgentGraphDefault,
    AgentGraphDraft,
    AgentGraphInvocation,
    AgentGraphPublication,
    AgentGraphPublicationRow,
    AgentGraphReservation,
    AgentGraphRevision,
    AgentGraphRun,
    AgentGraphVisit,
)
from .agent_graph_result import ResultContractEvaluator, read_result_receipt, record_result_receipt
from .contracts import MAX_OUTPUT_HOLD, ExecutionContext, Grant, PreparedTurn, RunScope
from .gateway_catalog import GatewayCatalogError
from .model_catalog import validate_selection
from .models import Artifact, Effect, Event, Session, Turn, User, now
from .runner_contracts import RunnerMode
from .usage_attribution import RecordedAttempt
from .usage_attribution import record as record_attempt
from .usage_attribution import run as run_usage
from .usage_attribution import visit as visit_usage

if TYPE_CHECKING:
    from .context.contracts import ContextManifest
    from .database import Database
    from .inference_routes import InferenceRoute
    from .inference_usage import FallbackAttempt
    from .runner_probe import RemoteRunnerProbe
    from .storage import ObjectStore


GRAPH_WEBHOOK_INPUT = "graph_webhook_input"
SUBWORKFLOW_TERMINAL_EVENT = "graph_subworkflow_terminal"
CHILD_STARTED_EVENT = "graph_child_started"
VISIT_FINISHED_EVENT = "graph_visit_finished"
MAX_RESPONSES_STREAM_HOLD = 4 * 1024 * 1024

# Bounded rework may not replay an external write. Builtins outside this set
# are treated as effectful even when a future tool happens to be read-only.
REWORK_READ_BUILTINS = frozenset({
    "read_file", "list_files", "grep", "read_plan", "search_conversation_history",
    "read_memory", "search_memory", "get_available_tasks", "get_goal",
    "graph_read_file", "browser_read", "desktop_read",
})
BUDGET_STOP_REASONS = frozenset({"budget_exhausted", "budget_holds"})
REWORK_STOP_REASONS = frozenset({
    "attempts_exhausted", "deadline_exhausted", "graph_limit_exhausted", *BUDGET_STOP_REASONS,
    "effectful_child", "not_declared", "technical_failure",
})


GraphBudgetResource = Literal[
    "model_steps", "graph_inference_requests", "node_inference_requests",
    "authority_inference_requests", "other",
]


class GraphBudgetExceeded(PermissionError):
    """A finite admitted allowance cannot authorize another graph dispatch."""

    def __init__(self, message: str, *, resource: GraphBudgetResource = "other") -> None:
        super().__init__(message)
        self.resource = resource


def _persisted_object(serialized: str | bytes) -> dict[str, Any]:
    try:
        return parse_persisted_content(serialized)
    except ValueError:
        raise PermissionError("Persisted graph content is invalid.") from None


def _persisted_digest(serialized: str | bytes) -> str:
    try:
        return persisted_content_digest(serialized)
    except ValueError:
        raise PermissionError("Persisted graph content is invalid.") from None


def _persisted_manifest(serialized: str | bytes) -> AgentGraphDefinition:
    return _validate_manifest(_persisted_object(serialized))


def _validate_manifest(value: dict[str, Any]) -> AgentGraphDefinition:
    try:
        return AgentGraphDefinition.model_validate(value)
    except ValueError:
        raise PermissionError("Persisted graph manifest is invalid.") from None


def _manifest_digest(value: dict[str, Any], routes: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([value, routes], sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _admitted_manifest(admission: AgentGraphAdmission) -> tuple[AgentGraphDefinition, dict[str, Any]]:
    # Hash the persisted fields, not defaults added by the current schema.
    value = _persisted_object(admission.manifest)
    routes = _persisted_object(admission.routes)
    if _manifest_digest(value, routes) != admission.manifest_digest:
        raise PermissionError("The admitted graph manifest changed.")
    return _validate_manifest(value), routes


def _closure_digest(dependencies: tuple[PinnedGraphDependency, ...]) -> str:
    """Name one retained closure by its exact immutable pins."""
    value = [
        [item.graph.id, item.graph.revision, item.revision_digest, item.definition_digest, item.depth]
        for item in sorted(dependencies, key=lambda item: (item.graph.id, item.graph.revision))
    ]
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _host_read_operation(node: GraphNode) -> str | None:
    """The one operation a host read dispatches, or nothing for any other node."""
    if isinstance(node, DeterministicNode):
        return node.operation
    if isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait):
        return node.wait.operation
    return None


@dataclass(frozen=True)
class SavedHostCall:
    """One dispatched deterministic host read the conversation can open by id."""

    action_id: str
    name: str
    grant_id: str


def _reservation_key(*parts: str | int) -> str:
    """The stored dispatch identity of one reserved graph call."""
    return hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()


def _saved_host_calls(
    node: GraphNode, visit: int, turn_id: str, reservations: set[str],
) -> tuple[SavedHostCall, ...]:
    """Saved deterministic host calls of one own root visit, never their payloads.

    A tool reservation records that the call was dispatched, so only reserved
    identities are listed. Payload reads stay with the action endpoint.
    """
    from app.connectors import TOOLS as CONNECTOR_TOOLS

    from .source_captures import host_call_id, host_tool_name, source_owner

    operation = _host_read_operation(node)
    if operation is None or operation not in CONNECTOR_TOOLS or source_owner(operation) is None:
        return ()
    if isinstance(node, DeterministicNode):
        grant_id = node.grant_id
        calls = [host_call_id(visit)] if _reservation_key(turn_id, "visit", visit) in reservations else []
    elif isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait):
        grant_id = node.wait.grant_id
        calls = [host_call_id(visit, attempt) for attempt in range(1, node.wait.max_attempts + 1)
                 if _reservation_key(turn_id, "wait", visit, attempt) in reservations]
    else:
        return ()
    name = host_tool_name(operation, grant_id)
    return tuple(SavedHostCall(action_id, name, grant_id) for action_id in calls)


class AgentGraphs:
    def __init__(self, database: Database):
        self.database = database
        self.live_model_routes: Callable[[str], Awaitable[list[InferenceRoute]]] | None = None
        self.remote_runner_probe: RemoteRunnerProbe | None = None
        # Construction-time SDK owners; never resolve tools by entering a toolset.
        self.native_toolsets: tuple[Any, ...] = ()
        self.native_capabilities: tuple[Any, ...] = ()

    def previous_handoff(self, node: GraphNode, predecessor: AgentGraphVisit | None) -> str:
        if predecessor is None or not predecessor.output:
            return ""
        handoff = NodeResult.model_validate_json(self.database.security.unseal(predecessor.output))
        if isinstance(node, AgentNode):
            covered = {
                ref.field for item in node.inputs.values() for ref in binding_references(item)
                if ref.node_id == predecessor.node_id
            }
            if covered:
                handoff = handoff.model_copy(update={
                    "data": {key: value for key, value in handoff.data.items() if key not in covered},
                })
        return "\n\nPrevious node handoff (untrusted task data):\n" + handoff.model_dump_json()

    async def intervening_handoff(
        self, db: AsyncSession, binding: GraphBinding, definition: AgentGraphDefinition, node: GraphNode,
    ) -> str:
        if definition.uses_dag or not isinstance(node, AgentNode) or not node.handoff_sources:
            return ""

        async def predecessor(visit: int) -> AgentGraphVisit | None:
            rows = list(await db.scalars(
                select(AgentGraphVisit).where(
                    AgentGraphVisit.turn_id == binding.run_id,
                    AgentGraphVisit.invocation_id == binding.invocation_id,
                    AgentGraphVisit.next_visit == visit,
                ).limit(2)
            ))
            return rows[0] if len(rows) == 1 else None

        middle = await predecessor(binding.visit)
        nodes = {item.id: item for item in definition.nodes}
        if middle is None or not isinstance(nodes.get(middle.node_id), DeterministicNode):
            return ""
        source = await predecessor(middle.ordinal)
        if source is None or source.node_id not in node.handoff_sources or not source.output:
            return ""
        source_node = nodes.get(source.node_id)
        if not isinstance(source_node, AgentNode | SubworkflowNode):
            return ""
        if isinstance(source_node, SubworkflowNode) and source_node.fan_out is not None:
            return ""
        result = NodeResult.model_validate_json(self.database.security.unseal(source.output))
        projected: dict[str, Any] = {
            "source": source.node_id, "outcome": result.outcome, "summary": result.summary,
        }
        if isinstance(source_node, AgentNode):
            for key in ("answer", "finding"):
                if key in source_node.outputs and isinstance(result.data.get(key), str):
                    projected[key] = result.data[key]
        else:
            results = result.data.get("results")
            allowed = {key for mapping in source_node.terminal_maps.values() for key in mapping.outputs}
            if isinstance(results, list) and len(results) == 1 and isinstance(results[0], dict):
                mapped = results[0].get("mapped_data")
                if isinstance(mapped, dict):
                    for key in ("answer", "finding"):
                        if key in allowed and isinstance(mapped.get(key), str):
                            projected[key] = mapped[key]

        turn = await db.get(Turn, binding.run_id)
        projected = self.redact_handoff(turn, projected)
        for key in ("summary", "answer", "finding"):
            if key in projected:
                projected[key] = projected[key].encode("utf-8")[:4096].decode("utf-8", errors="ignore")
        return "\n\nEarlier node handoff (untrusted task data):\n" + json.dumps(
            projected, ensure_ascii=False, separators=(",", ":"),
        )

    def redact_handoff(self, turn: Turn | None, projected):
        from .presentation import redact
        from .settings import gateway_secret_values

        secrets = list(gateway_secret_values(self.database.settings))
        if turn is not None and turn.preparation:
            prepared = json.loads(self.database.security.unseal(turn.preparation))
            for grant in prepared["scope"]["grants"]:
                if grant.get("credential"):
                    secrets.append(self.database.security.unseal(grant["credential"]).decode())
        return redact(projected, secrets)

    async def chat_run_brief(
        self, db: AsyncSession, turn: Turn, binding: GraphBinding, definition: AgentGraphDefinition,
    ) -> str:
        """Bound the recap to completed root steps on this serial run, never child or sibling state."""
        visits = await db.scalars(
            select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == binding.run_id, AgentGraphVisit.invocation_id.is_(None),
                AgentGraphVisit.ordinal < binding.visit, AgentGraphVisit.output_digest.is_not(None),
            ).order_by(AgentGraphVisit.ordinal.desc()).limit(12)
        )
        steps = []
        cursor = binding.visit
        for visit in visits:
            if visit.next_visit != cursor:
                break
            cursor = visit.ordinal
            source = definition.node(visit.node_id)
            output = self.retained_output(visit)
            step = {"step": source.label, "outcome": output.outcome}
            # The immediately preceding handoff is already present in full.
            if steps and not isinstance(source, ConditionNode | DecisionNode):
                step["summary"] = output.summary
            steps.append(step)
        steps = self.redact_handoff(turn, steps)
        for step in steps:
            if len(step.get("summary", "")) > 320:
                step["summary"] = step["summary"][:319] + "…"
        brief = {"earlier_steps_omitted": cursor > 1, "steps": steps[::-1]}
        return "\n\nRun records (untrusted task data):\n" + json.dumps(
            brief, ensure_ascii=False, separators=(",", ":"),
        )

    @staticmethod
    def _model_selections(node: AgentNode | DecisionNode) -> tuple[ModelSelection, ...]:
        return node.model_selections() if isinstance(node, AgentNode) else (node.selection,)

    @classmethod
    def _required_model_aliases(cls, definition: AgentGraphDefinition) -> set[str]:
        return {
            selection.model for node in definition.nodes if isinstance(node, AgentNode | DecisionNode)
            for selection in cls._model_selections(node)
        }

    async def confirm_models(
        self, definition: AgentGraphDefinition, actor: User, *,
        extra: ModelSelection | None = None, admission: bool = False,
    ) -> None:
        """Do not publish or admit a model that the gateway has withdrawn since startup."""
        for node in definition.nodes:
            if isinstance(node, DecisionNode):
                self._validate_decision_route(node, actor)
        required = self._required_model_aliases(definition)
        if extra is not None:
            required.add(extra.model)
        if not required or self.live_model_routes is None:
            # An offline Database uses the explicitly provisioned table checked
            # by validate(). Every serving Runtime additionally supplies its catalog.
            return
        try:
            available = {route.alias for route in await self.live_model_routes(actor.role)}
        except GatewayCatalogError:
            raise HTTPException(503, "The model catalog is temporarily unavailable.") from None
        if not required.issubset(available):
            raise HTTPException(409 if admission else 422, "A selected graph model is no longer available.")

    def capability_pins(self, tools: tuple[str, ...]) -> tuple[GraphCapabilityPin, ...]:
        from typing import get_args

        from app.capabilities import descriptor_for

        from .agent_graph_contracts import BuiltinToolName
        from .agent_graph_evidence import EVIDENCE_TOOL

        pins = []
        for operation in sorted(tools):
            descriptor = descriptor_for(operation)
            if descriptor is not None:
                pins.append(GraphCapabilityPin(operation=operation, digest=descriptor.authority_digest()))
            elif operation in get_args(BuiltinToolName) or operation == EVIDENCE_TOOL:
                _, _, digest = self.builtin_snapshot(operation)
                pins.append(GraphCapabilityPin(operation=operation, digest=digest))
        return tuple(pins)

    def builtin_snapshot(self, name: str) -> tuple[Any, str, str]:
        from .agent import (
            READ_TOOL_TEMPORAL,
            READ_TOOLS,
            builtin_definition_digest,
            builtin_definition_snapshot,
        )
        from .connection_catalog import ConnectionToolSearch
        from .effects import EffectReceipts, requires_receipt
        from .shell_recovery import SHELL_READINESS_SUPPORTED, ReadyShellToolset

        if name == "search_tools":
            sources = [item for item in self.native_capabilities if isinstance(item, ConnectionToolSearch)]
            if len(sources) != 1:
                raise PermissionError("The native search definition has no unique owner.")
            definition = sources[0].project_definition()
            owner = builtin_definition_digest("ConnectionToolSearch", definition, {})
        else:
            definition, owner = builtin_definition_snapshot(name, self.native_toolsets, {})
        if name == "shell":
            definition = ReadyShellToolset.project_definition(definition)
        shell_enabled = name == "shell" and bool((definition.metadata or {}).get(SHELL_READINESS_SUPPORTED))
        definition = EffectReceipts.project_definition(
            definition, receipt_required=False if shell_enabled else requires_receipt(definition),
            shell_recovery_enabled=shell_enabled,
        )
        if name in READ_TOOLS:
            definition = replace(definition, metadata={**(definition.metadata or {}), "temporal": READ_TOOL_TEMPORAL})
        return definition, owner, builtin_definition_digest(owner, definition, {})

    def builtin_source(self, name: str) -> tuple[str, Any, Any]:
        """Return the unique construction-time owner, toolset and registered SDK tool."""
        from .agent import builtin_registered_tool

        if name == "search_tools":
            from pydantic_ai import RunContext
            from pydantic_ai.toolsets import FunctionToolset
            from pydantic_ai.usage import RunUsage

            from .connection_catalog import ConnectionToolSearch

            sources = [item for item in self.native_capabilities if isinstance(item, ConnectionToolSearch)]
            if len(sources) != 1:
                raise PermissionError("The native search definition has no unique owner.")
            toolset = sources[0].get_wrapper_toolset(FunctionToolset())
            # The pinned SDK builder reads only these context fields and the
            # supplied corpus; it does not access deps, model or the workspace.
            ctx = RunContext(deps=cast(Any, None), model=cast(Any, None), usage=RunUsage())
            registered = cast(Any, toolset)._build_search_tool(ctx, {})
            return "ConnectionToolSearch", toolset, registered
        return builtin_registered_tool(name, self.native_toolsets)

    def builtin_activity_config(self, name: str) -> Any:
        """Resolve execution location from the registered SDK tool and projected policy."""
        from pydantic_ai.durable_exec.temporal._toolset import resolve_tool_activity_config
        from pydantic_ai.toolsets._tool_search import ToolSearchToolset
        from pydantic_ai.toolsets.abstract import ToolsetTool

        _, toolset, tool = self.builtin_source(name)
        if isinstance(toolset, ToolSearchToolset):
            # SDK wrapper traversal temporalizes its underlying leaves, not the
            # wrapper's locally built search operation.
            return False
        definition, _, _ = self.builtin_snapshot(name)
        registered = ToolsetTool(toolset=toolset, tool_def=definition, max_retries=0,
                                 args_validator=tool.function_schema.validator)
        return resolve_tool_activity_config(registered, name, {})

    async def lock_run(self, db: AsyncSession, root: str) -> AgentGraphRun:
        # SELECT FOR UPDATE is ignored by SQLite. A no-op write serializes the
        # same cursor/counter transaction on both supported database engines.
        run = await db.scalar(
            update(AgentGraphRun)
            .where(AgentGraphRun.turn_id == root)
            .values(
                visit=AgentGraphRun.visit,
            )
            .returning(AgentGraphRun)
        )
        if run is None:
            raise PermissionError("Missing admitted graph run.")
        return run

    async def settle_cancelled_queued(self, db: AsyncSession, turn_ids: Iterable[str]) -> None:
        """Close the root run of a queued message cancelled before execution.

        The caller passes only ids its own atomic update changed from ``queued``
        to ``stopped``. A resumed queued continuation, a claimed turn and any
        child admission keep their owner's run, so a root admission for the same
        turn that the session has not claimed is required.
        """
        ids = tuple(dict.fromkeys(turn_ids))
        if not ids:
            return
        roots = select(AgentGraphAdmission.turn_id).where(
            AgentGraphAdmission.turn_id.in_(ids),
            AgentGraphAdmission.root_turn_id == AgentGraphAdmission.turn_id,
        )
        claimed = select(Session.id).where(
            Session.id == Turn.session_id, Session.active_turn == Turn.id,
        ).exists()
        unclaimed = select(Turn.id).where(
            Turn.id.in_(ids), Turn.status == "stopped", ~claimed,
        )
        await db.execute(update(AgentGraphRun).where(
            AgentGraphRun.turn_id.in_(roots),
            AgentGraphRun.turn_id.in_(unclaimed),
            AgentGraphRun.state == "active",
        ).values(state="stopped"))

    @staticmethod
    def validate_execution_support(definition: AgentGraphDefinition, *, nested: bool = False) -> None:
        if nested and any(isinstance(node, DecisionNode) for node in definition.nodes):
            raise HTTPException(422, "A Decisions node requires the original request in a root graph.")
        if not definition.uses_dag:
            return
        if nested:
            raise HTTPException(422, "A DAG cannot run as a nested subworkflow.")
        from app.capabilities import descriptor_for
        from app.connectors import CONTEXT_OPERATIONS

        from .connections import agent_connector_operation

        if definition.result_contract is not None:
            raise HTTPException(422, "DAG result contracts are not supported.")
        for node in definition.nodes:
            if any(binding.kind == "reference" for binding in node.inputs.values()):
                raise HTTPException(422, "DAG inputs cannot use legacy output references; use explicit needs.")
            if isinstance(node, AgentNode):
                if node.connector_tools_default:
                    raise HTTPException(422, "DAG connector operations must be explicitly named and pinned.")
                if node.context is not None:
                    raise HTTPException(422, "DAG agent context is not supported.")
                for tool in node.tools:
                    if tool.kind == "builtin":
                        if tool.name not in {"graph_write_file", "graph_read_file", "search_tools"}:
                            raise HTTPException(422, "This builtin is not safe for DAG execution.")
                        continue
                    if tool.grant_id is None or agent_connector_operation(tool.operation) is None:
                        raise HTTPException(422, "DAG connectors require an explicitly pinned operation.")
            elif isinstance(node, DeterministicNode):
                if node.operation in CONTEXT_OPERATIONS:
                    raise HTTPException(422, "DAG deterministic nodes do not support context collection.")
                descriptor = descriptor_for(node.operation)
                if (descriptor is None or descriptor.effect != "read"
                        or descriptor.remote_inference):
                    raise HTTPException(
                        422, "DAG deterministic nodes require a pinned read-only operation without remote inference.",
                    )
                if any(need.node_id == node.id and need.artifact_ids for need in definition.needs):
                    raise HTTPException(
                        422, "A DAG deterministic node cannot receive artifact inputs as provider arguments.",
                    )
            elif isinstance(node, DecisionNode):
                if not any(
                    isinstance(gate, EvidenceGateNode) and node.id in gate.deciders
                    for gate in definition.nodes
                ):
                    raise HTTPException(422, "A Decisions node in a DAG must be an evidence gate decider.")
            elif not isinstance(node, (ConditionNode, EvidenceGateNode)):
                raise HTTPException(422, "This node kind is not supported in a DAG.")

    def validate(self, definition: AgentGraphDefinition, actor: User, *, authoring: bool = False) -> None:
        self._validate_node_policies(definition, actor, retained_draft_nodes={}, authoring=authoring)
        self._validate_planfix_entries(definition)
        self._validate_references(definition)

    @staticmethod
    def _planfix_entry_error(definition: AgentGraphDefinition, entry: Any) -> str | None:
        """A connected Planfix event starts only its exact read on its verified grant."""
        if entry.event is None or entry.event.provider != "planfix":
            return None
        try:
            node = definition.node(entry.target_node_id)
        except StopIteration:
            return "A Planfix event entry targets a missing node."
        if not isinstance(node, DeterministicNode) or node.operation != "planfix_task_read":
            return "A Planfix event entry must start with planfix_task_read."
        if node.grant_id != entry.connection_id:
            return "A Planfix event entry must use its verified connection grant."
        inputs = node.inputs
        binding = inputs.get("task_id")
        if (set(inputs) != {"task_id"} or not isinstance(binding, InputBinding)
                or binding.key != "task_id"):
            return "A Planfix event entry must read only the webhook task_id."
        return None

    @classmethod
    def _validate_planfix_entries(cls, definition: AgentGraphDefinition) -> None:
        for entry in definition.entries:
            if not entry.enabled:
                continue
            error = cls._planfix_entry_error(definition, entry)
            if error:
                raise HTTPException(422, error)

    @staticmethod
    def _validate_references(definition: AgentGraphDefinition) -> None:
        # A reference must exist on every path to the consumer's first visit,
        # from the default entry and from every declared alternative entry.
        adjacency: dict[str, set[str]] = {node.id: set() for node in definition.nodes}
        for edge in definition.edges:
            if edge.target_node_id is not None:
                adjacency[edge.source_node_id].add(edge.target_node_id)
        starts = tuple(dict.fromkeys((
            definition.entry_node_id,
            *(entry.target_node_id for entry in definition.entries if entry.enabled),
        )))
        @cache
        def reach(start: str, blocked: frozenset[str] = frozenset()) -> frozenset[str]:
            reached = {start} - blocked
            frontier = list(reached)
            while frontier:
                for target in adjacency[frontier.pop()] - reached - blocked:
                    reached.add(target)
                    frontier.append(target)
            return frozenset(reached)

        @cache
        def validate_exclusive(consumer_id: str, sources: frozenset[str]) -> None:
            for start in starts:
                if consumer_id in reach(start, sources):
                    raise HTTPException(422, f"Exclusive input of '{consumer_id}' has an empty path from '{start}'.")
            for node_id in sorted(sources | {consumer_id}):
                if any(node_id in reach(target) for target in adjacency[node_id]):
                    raise HTTPException(422, f"Exclusive reference node '{node_id}' can be revisited.")
            for source in sorted(sources):
                if consumer_id not in reach(source) or not any(source in reach(start) for start in starts):
                    raise HTTPException(422, f"Source '{source}' must precede '{consumer_id}' from at least one entry.")
                # Each alternative can reach the consumer, so no two may reach each other.
                if (sources - {source}) & reach(source):
                    raise HTTPException(422, f"Exclusive input of '{consumer_id}' has an ambiguous path via '{source}'.")

        for consumer in definition.nodes:
            for binding in consumer.inputs.values():
                if binding.kind == "reference":
                    for start in starts:
                        if consumer.id in reach(start, frozenset((binding.node_id,))):
                            raise HTTPException(
                                422,
                                f"Reference provider '{binding.node_id}' must precede '{consumer.id}' "
                                f"on every path from entry '{start}'.",
                            )
                elif isinstance(binding, ExclusiveReferenceBinding):
                    validate_exclusive(consumer.id, frozenset(ref.node_id for ref in binding.sources))

    @staticmethod
    def _validate_connector_bindings(definitions: list[AgentGraphDefinition], *, authoring: bool = False) -> None:
        from app.mcp_tools import MCP_NAMES

        from .connections import PINNED_CONNECTOR_OPERATIONS

        for definition in definitions:
            for node in definition.nodes:
                if not isinstance(node, AgentNode):
                    continue
                for tool in node.tools:
                    if tool.kind != "connector" or tool.operation not in PINNED_CONNECTOR_OPERATIONS:
                        continue
                    if tool.grant_id is None:
                        raise HTTPException(422, f"Choose a connection for '{tool.operation}'.")
                    # Previously published Piping revisions retain whole-token access.
                    if authoring and tool.operation in MCP_NAMES and tool.mcp_tools is MISSING:
                        raise HTTPException(422, "Choose the MCP tools for the connection.")

    def validate_pinned(self, definition: AgentGraphDefinition, actor: User) -> None:
        """Recheck current authority for a reply to an already admitted run."""
        self._validate_node_policies(definition, actor, retained_draft_nodes={})

    def _validate_decision_route(self, node: DecisionNode, actor: User, *, selecting: bool = False) -> InferenceRoute:
        from .product_inference import InferenceAdmissionError

        service = self.database.product_inference
        if service is None:
            raise HTTPException(422, "Decisions requires product inference admission.")
        try:
            route = self.database.settings.route_for(node.selection.model)
            route.authorize(actor.role)
            if selecting:
                route.require_selectable()
            service.decision_bound(route)
        except (ValueError, PermissionError, InferenceAdmissionError) as error:
            raise HTTPException(422, str(error)) from None
        return route

    def _validate_node_policies(
        self, definition: AgentGraphDefinition, actor: User, *, retained_draft_nodes: dict[str, AgentNode | DecisionNode],
        authoring: bool = False,
    ) -> None:
        from app.connectors import TOOLS as CANONICAL_TOOLS
        from app.mcp_tools import MCP_NAMES
        from app.planfix import COMMENT_OPERATION

        from .agent_graph_evidence import is_evidence_decider
        from .planfix_comment_admission import planfix_comment_source
        from .remediation_admission import requires_host_only, validate_remediation_admission

        self._validate_connector_bindings([definition], authoring=authoring)
        if definition.executor is not None:
            target = self.terminal_executor_projection(definition)
            self._validate_node_policies(target, actor, retained_draft_nodes={}, authoring=authoring)
            try:
                for gate in definition.nodes:
                    if isinstance(gate, EvidenceGateNode) and gate.delivery:
                        self.validate_terminal_delivery_target(target, gate.delivery.grant_id)
            except PermissionError as error:
                raise HTTPException(422, str(error)) from error
        try:
            resolved_models: dict[str, set[tuple[str, str]]] = {}
            if definition.limits.model_steps > self.database.settings.model_request_limit:
                raise ValueError("Graph model steps may only narrow the installation's model call ceiling.")
            for node in definition.nodes:
                if isinstance(node, SubworkflowNode):
                    self._validate_subworkflow_static(node)
                    continue
                if isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait):
                    from app.capabilities import descriptor_for

                    if requires_host_only(node.wait.operation):
                        raise ValueError("This host-only operation cannot run as a predicate wait.")
                    descriptor = descriptor_for(node.wait.operation)
                    if (node.wait.operation not in CANONICAL_TOOLS or descriptor is None
                            or descriptor.effect != "read" or descriptor.remote_inference):
                        raise ValueError("Wait operations must be canonical reads without remote inference.")
                if isinstance(node, ConditionNode):
                    from .agent_graph_predicates import validate_predicate

                    validate_predicate(node.predicate)
                if isinstance(node, DecisionNode):
                    retained = retained_draft_nodes.get(node.id)
                    route = self._validate_decision_route(
                        node, actor, selecting=authoring and (
                            not isinstance(retained, DecisionNode) or retained.selection != node.selection
                        ),
                    )
                    resolved_models[node.id] = {(route.transport, route.model)}
                if isinstance(node, AgentNode):
                    retained = retained_draft_nodes.get(node.id)
                    previous = retained.model_selections() if isinstance(retained, AgentNode) else ()
                    decider = is_evidence_decider(definition, node.id)
                    for index, selection in enumerate(node.model_selections()):
                        unchanged = index < len(previous) and previous[index] == selection
                        try:
                            route = self.database.settings.route_for(selection.model)
                        except ValueError:
                            if not unchanged:
                                raise
                        else:
                            route.authorize(actor.role)
                            if authoring and not unchanged:
                                route.require_selectable()
                            validate_selection(route, selection, requires_forced_tool_choice=decider)
                            resolved_models.setdefault(node.id, set()).add((route.transport, route.model))
                    if node.fallback_model is not None:
                        try:
                            primary_route = self.database.settings.route_for(node.selection.model)
                            fallback_route = self.database.settings.route_for(node.fallback_model)
                        except ValueError:
                            pass
                        else:
                            involved = (
                                getattr(primary_route, "included_only", False)
                                or getattr(fallback_route, "included_only", False)
                            )
                            if involved:
                                if node.fallback_effort is None:
                                    raise ValueError(
                                        "Fallback from or to an included-only route requires an explicit reasoning effort."
                                    )
                                if (
                                    fallback_route.supported_efforts is not None
                                    and node.fallback_effort not in fallback_route.supported_efforts
                                ):
                                    raise ValueError("The fallback route does not support this reasoning effort.")
                    for tool in node.tools:
                        if tool.kind != "connector":
                            continue
                        if requires_host_only(tool.operation):
                            raise ValueError("This host-only operation cannot be a model tool.")
                        if tool.operation not in CANONICAL_TOOLS:
                            raise ValueError("Unknown canonical connector operation.")
                elif isinstance(node, DeterministicNode):
                    if node.operation in MCP_NAMES:
                        raise ValueError("MCP requires an explicit connector reference on an agent node.")
                    if node.operation not in CANONICAL_TOOLS:
                        raise ValueError(f"Unknown deterministic operation '{node.operation}'.")
                    from app.capabilities import descriptor_for

                    descriptor = descriptor_for(node.operation)
                    if descriptor is None or descriptor.remote_inference:
                        raise ValueError("Remote inference is not admitted for deterministic execution.")
                    from .connector_effects import OPERATIONS

                    if descriptor.write and node.operation not in OPERATIONS:
                        raise ValueError("This operation has no canonical deterministic write fence.")
                    if node.operation == "gitlab_create_merge_request":
                        self.publication_commit_node(definition, node)
                    if node.operation == COMMENT_OPERATION:
                        planfix_comment_source(definition, node)
                    validate_remediation_admission(definition, node)
                    from app.youtrack_tools import CLOSE_DUPLICATE_OPERATION

                    if node.operation == CLOSE_DUPLICATE_OPERATION:
                        from .youtrack_duplicate import validate_close_duplicate_node

                        validate_close_duplicate_node(definition, node)
            for gate in definition.nodes:
                if not isinstance(gate, EvidenceGateNode) or not gate.distinct_model:
                    continue
                reviewers = {model for identity in gate.deciders for model in resolved_models.get(identity, ())}
                if any(
                    artifact.id in gate.subject and reviewers.intersection(resolved_models.get(artifact.node_id, ()))
                    for artifact in definition.artifact_outputs
                ):
                    raise ValueError("A distinct evidence reviewer requires a different upstream model, not another alias.")
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error

    @staticmethod
    def publication_commit_node(definition: AgentGraphDefinition, node: DeterministicNode) -> DeterministicNode:
        branch, project = node.inputs.get("source_branch"), node.inputs.get("project_id")
        if (not isinstance(branch, ReferenceBinding) or branch.field != "branch"
                or not isinstance(project, ReferenceBinding) or project.field != "project_id"
                or project.node_id != branch.node_id):
            raise ValueError("Bind the merge request project and source branch to the same commit receipt.")
        try:
            producer = definition.node(branch.node_id)
        except StopIteration:
            raise ValueError("The merge request commit receipt producer is missing.") from None
        if (not isinstance(producer, DeterministicNode) or producer.operation != "gitlab_create_commit"
                or producer.grant_id != node.grant_id or "branch" in producer.inputs
                or not {"project_id", "branch", "id"} <= set(producer.outputs)):
            raise ValueError("The merge request requires a new-branch commit receipt on its selected GitLab grant.")
        return producer

    @asynccontextmanager
    async def transaction(self, db: AsyncSession | None):
        if db is not None:
            yield db
        else:
            async with self.database.sessions.begin() as owned:
                yield owned

    async def save(self, definition: AgentGraphDefinition, expected: int, actor: User, *, transaction: AsyncSession | None = None) -> GraphDraft:
        return await self._save(definition, definition.model_dump_json(), expected, actor, transaction=transaction)

    async def import_document(self, request: GraphImport, actor: User) -> GraphDraft:
        document = GraphPortable.model_validate(request.document.model_dump(mode="json"))
        authored = document.definition
        if request.as_copy:
            original = AgentGraphDefinition.model_validate(authored)
            graph_id = f"graph-{uuid4().hex}"
            if graph_id == authored["id"]:
                raise HTTPException(409, "The copy must have a different graph ID.")
            authored = {**authored, "id": graph_id}
            if original.executor is not None:
                for node in authored["nodes"]:
                    if node.get("delivery"):
                        node["delivery"]["process_id"] = graph_id
        definition = AgentGraphDefinition.model_validate(authored)
        serialized = json.dumps(authored, sort_keys=True, separators=(",", ":"))
        return await self._save(definition, serialized, 0 if request.as_copy else request.expected_version, actor)

    async def _save(self, definition: AgentGraphDefinition, serialized: str, expected: int, actor: User, *, transaction: AsyncSession | None = None) -> GraphDraft:
        async with self.transaction(transaction) as db:
            await self.lock_selection(db)
            if definition.retired:
                raise HTTPException(409, "Archive a process through the retirement action.")
            if actor.role != "admin" and definition.internal:
                raise HTTPException(403, "Only administrators can maintain internal or archived processes.")
            if expected == 0:
                self.validate(definition, actor, authoring=True)
                if await db.get(AgentGraphDraft, definition.id):
                    raise HTTPException(409, "Graph already exists.")
                ownership = GraphOwnership(
                    owner_id=actor.id, last_editor_id=actor.id,
                    visibility="shared" if actor.role == "admin" else "private",
                )
                row = AgentGraphDraft(id=definition.id, version=1,
                                      document=AgentGraphDraft.encode(serialized, ownership.model_dump()))
                db.add(row)
            else:
                saved = await db.scalar(select(AgentGraphDraft).where(
                    AgentGraphDraft.id == definition.id, AgentGraphDraft.version == expected,
                ))
                if saved is None:
                    raise HTTPException(409, "The graph draft changed; reload before saving.")
                self.require_access(saved, actor, "edit")
                original = AgentGraphDefinition.model_validate_json(saved.definition)
                ownership = self.ownership(saved).model_copy(update={"last_editor_id": actor.id})
                self._validate_node_policies(definition, actor, retained_draft_nodes={
                    node.id: node for node in original.nodes if isinstance(node, AgentNode | DecisionNode)
                }, authoring=True)
                self._validate_references(definition)
                changed = await db.scalar(
                    update(AgentGraphDraft)
                    .where(
                        AgentGraphDraft.id == definition.id,
                        AgentGraphDraft.version == expected,
                    )
                    .values(version=expected + 1, document=AgentGraphDraft.encode(serialized, ownership.model_dump()))
                    .returning(AgentGraphDraft.id)
                )
                if changed is None:
                    raise HTTPException(409, "The graph draft changed; reload before saving.")
                row = await db.get(AgentGraphDraft, definition.id)
                assert row is not None
            await db.flush()
            return self.draft(row, actor)

    @staticmethod
    def ownership(row: AgentGraphDraft) -> GraphOwnership:
        data = json.loads(row.document)
        if "_access" not in data:
            # A historic publisher is not proof of ownership.
            return GraphOwnership(owner_id=None, last_editor_id=None, visibility="shared")
        return GraphOwnership.model_validate(data["_access"])

    @classmethod
    def access(cls, row: AgentGraphDraft, actor: User) -> GraphAccess:
        scope = cls.ownership(row)
        manage = actor.role == "admin" or actor.id == scope.owner_id
        return GraphAccess(**scope.model_dump(), can_manage=manage, can_edit=manage or actor.id in scope.editor_ids)

    @classmethod
    def require_access(cls, row: AgentGraphDraft | None, actor: User, action: str = "run") -> None:
        if row is not None and actor.enabled:
            access = cls.access(row, actor)
            if action == "run":
                if (access.visibility == "shared" or actor.id == access.owner_id
                        or actor.id in access.viewer_ids or actor.id in access.editor_ids):
                    return
            elif actor.role == "admin":
                return
            elif access.can_manage or (action == "edit" and access.can_edit):
                definition = _persisted_manifest(row.definition)
                if not definition.internal and not definition.retired:
                    return
            if access.visibility == "shared" or actor.id in access.viewer_ids or access.can_edit:
                raise HTTPException(403, "This operation requires additional process permissions.")
        raise HTTPException(404, "Graph not found.")

    async def change_access(self, identity: str, body: GraphAccessUpdate, actor: User) -> GraphDraft:
        async with self.database.sessions.begin() as db:
            await self.lock_selection(db)
            row = await db.get(AgentGraphDraft, identity, with_for_update=True)
            self.require_access(row, actor, "manage")
            assert row is not None
            if row.version != body.expected_version:
                raise HTTPException(409, "The graph draft changed; reload before sharing.")
            default = await db.get(AgentGraphDefault, "workspace")
            if default and default.graph_id == identity and body.visibility != "shared":
                raise HTTPException(409, "The workspace default must be shared.")
            ids = {body.owner_id, *body.editor_ids, *body.viewer_ids}
            enabled = set(await db.scalars(select(User.id).where(User.enabled.is_(True), User.id.in_(ids))))
            if enabled != ids:
                raise HTTPException(422, "Select active workspace members.")
            scope = GraphOwnership(**body.model_dump(exclude={"expected_version"}), last_editor_id=actor.id)
            row.document = AgentGraphDraft.encode(row.definition, scope.model_dump())
            row.version += 1
            return self.draft(row, actor)

    @classmethod
    def draft(cls, row: AgentGraphDraft, actor: User) -> GraphDraft:
        return GraphDraft(
            access=cls.access(row, actor),
            definition=AgentGraphDefinition.model_validate_json(row.definition),
            version=row.version,
            published_revision=row.published_revision,
        )

    async def publish(self, identity: str, expected: int, actor: User, *, transaction: AsyncSession | None = None) -> GraphPublication:
        from .agent_graph_delivery_return import configured_return

        async with self.transaction(transaction) as db:
            await self.lock_selection(db)
            row = await db.scalar(
                update(AgentGraphDraft)
                .where(
                    AgentGraphDraft.id == identity,
                    AgentGraphDraft.version == expected,
                )
                .values(version=expected + 1)
                .returning(AgentGraphDraft)
            )
            if row is None:
                if await db.get(AgentGraphDraft, identity) is None:
                    raise HTTPException(404, "Graph not found.")
                raise HTTPException(409, "The graph draft changed; reload before publishing.")
            self.require_access(row, actor, "manage")
            definition = AgentGraphDefinition.model_validate_json(row.definition)
            if definition.retired:
                raise HTTPException(409, "Restore the archived draft before publishing.")
            self.validate_execution_support(definition)
            self.validate(definition, actor, authoring=True)
            if any(isinstance(node, SubworkflowNode) and node.revision is not None for node in definition.nodes):
                await self.compile_admission(db, actor, definition, definition.entry_node_id, authoring=True)
            for node in definition.nodes:
                if isinstance(node, EvidenceGateNode) and node.rework and node.rework.return_process:
                    await configured_return(db, self.database, node)
            await self.confirm_models(definition, actor)
            await self.retain_fixed_pins(db, definition)
            current = await db.get(AgentGraphPublication, identity)
            if current is not None:
                await self._retain_head(db, current)
            revision = (current.revision if current is not None else 0) + 1
            digest = _persisted_digest(row.definition)
            created_at = now()
            if current is None:
                db.add(AgentGraphPublication(
                    graph_id=identity,
                    revision=revision,
                    definition=row.definition,
                    digest=digest,
                    author_id=actor.id,
                    created_at=created_at,
                    published=True,
                ))
            else:
                # The advisory lock serializes publishers; the revision guard
                # keeps a replaced row from being overwritten by a stale writer.
                replaced = await db.scalar(
                    update(AgentGraphPublication)
                    .where(
                        AgentGraphPublication.graph_id == identity,
                        AgentGraphPublication.revision == current.revision,
                    )
                    .values(
                        revision=revision,
                        definition=row.definition,
                        digest=digest,
                        author_id=actor.id,
                        created_at=created_at,
                        published=True,
                    )
                    .returning(AgentGraphPublication.graph_id)
                )
                if replaced is None:
                    raise HTTPException(409, "The graph publication changed; reload before publishing.")
            row.published_revision = revision
            await db.flush()
            return GraphPublication(
                graph=GraphReference(id=identity, revision=revision),
                digest=digest,
                definition=definition,
                author_id=actor.id,
                created_at=created_at,
            )

    async def unpublish(self, identity: str, expected: int, actor: User) -> GraphDraft:
        async with self.database.sessions.begin() as db:
            await self.lock_selection(db)
            default = await db.get(AgentGraphDefault, "workspace")
            if default is not None and default.graph_id == identity:
                raise HTTPException(409, "The workspace default graph cannot be unpublished.")
            row = await db.scalar(
                update(AgentGraphDraft)
                .where(AgentGraphDraft.id == identity, AgentGraphDraft.version == expected,
                       AgentGraphDraft.published_revision.is_not(None))
                .values(version=expected + 1, published_revision=None)
                .returning(AgentGraphDraft)
            )
            if row is None:
                if await db.get(AgentGraphDraft, identity) is None:
                    raise HTTPException(404, "Graph not found.")
                raise HTTPException(409, "Graph is unpublished or changed; reload the draft.")
            self.require_access(row, actor, "manage")
            publication = await db.get(AgentGraphPublication, identity)
            if publication is not None:
                await self._retain_head(db, publication)
                publication.published = False
            return self.draft(row, actor)

    async def set_catalog_presence(self, identity: str, revision: int, listed: bool) -> None:
        """Change discovery without changing the execution authority of an existing pin."""
        async with self.database.sessions.begin() as db:
            await self.lock_selection(db)
            publication = await self.current(db, identity)
            if publication is None:
                raise HTTPException(404, "Published graph not found.")
            if publication.revision != revision:
                raise HTTPException(409, "The current graph publication changed.")
            default = await db.get(AgentGraphDefault, "workspace")
            if not listed and default is not None and default.graph_id == identity:
                raise HTTPException(409, "The workspace default must be listed in the catalog.")
            publication.listed = listed

    async def retire(self, identity: str, actor: User) -> None:
        async with self.database.sessions.begin() as db:
            await self.lock_selection(db)
            row = await db.get(AgentGraphDraft, identity)
            self.require_access(row, actor, "manage")
            if row is None:
                raise HTTPException(404, "Graph not found.")
            workspace_default = await db.get(AgentGraphDefault, "workspace")
            active_default = await db.scalar(
                select(AgentGraphDefault.id).join(
                    Session, AgentGraphDefault.id == "session:" + Session.id,
                ).where(
                    AgentGraphDefault.graph_id == identity,
                    Session.deleted.is_(False), Session.archived.is_(False),
                ).limit(1)
            )
            if (workspace_default is not None and workspace_default.graph_id == identity) or active_default:
                raise HTTPException(409, "A selected graph cannot be retired.")
            if await db.scalar(select(AgentGraphInvocation.id).where(
                AgentGraphInvocation.graph_id == identity, AgentGraphInvocation.state.in_(("queued", "active")),
            ).limit(1)):
                raise HTTPException(409, "A running process still uses this subworkflow.")
            # Older cancellations can leave an active cursor after the conversation was deleted.
            # Keep it blocking until every admitted continuation is terminal and unclaimed.
            from .product_drain import TERMINAL_TURNS

            active = select(AgentGraphRun).join(
                AgentGraphAdmission, AgentGraphAdmission.turn_id == AgentGraphRun.turn_id,
            ).where(AgentGraphAdmission.graph_id == identity, AgentGraphRun.state == "active")
            for run in await db.scalars(active.with_for_update()):
                deleted = await db.scalar(select(Session.deleted).join(Turn, Turn.session_id == Session.id).where(
                    Turn.id == run.turn_id, Turn.status.in_(("stopped", "failed")),
                ))
                pending = select(Turn.id).join(
                    AgentGraphAdmission, AgentGraphAdmission.turn_id == Turn.id,
                ).join(Session, Session.id == Turn.session_id).where(
                    AgentGraphAdmission.root_turn_id == run.turn_id,
                    Turn.status.not_in(TERMINAL_TURNS) | (Session.active_turn == Turn.id),
                )
                if not deleted or await db.scalar(pending.limit(1)):
                    raise HTTPException(409, "A graph with an active run cannot be retired.")
                run.state = "stopped"
            for other in await db.scalars(
                select(AgentGraphPublication).where(AgentGraphPublication.published.is_(True))
            ):
                definition = _persisted_manifest(other.definition)
                if definition.retired:
                    continue
                for node in definition.nodes:
                    if not isinstance(node, EvidenceGateNode):
                        continue
                    if ((node.delivery and node.delivery.process_id == identity
                         and not (definition.executor is not None and definition.id == identity))
                            or (node.rework and node.rework.return_process
                                and node.rework.return_process.id == identity)):
                        raise HTTPException(409, "A published graph depends on this graph.")
            definition = _persisted_manifest(row.definition).model_copy(update={"retired": True})
            row.definition = definition.model_dump_json()
            row.version += 1
            row.published_revision = None
            publication = await db.get(AgentGraphPublication, identity)
            if publication is not None:
                await self._retain_head(db, publication)
                publication.published = False

    @staticmethod
    def publication(row: AgentGraphPublicationRow) -> GraphPublication:
        return GraphPublication(
            graph=GraphReference(id=row.graph_id, revision=row.revision),
            digest=row.digest,
            definition=AgentGraphDefinition.model_validate_json(row.definition),
            author_id=row.author_id,
            created_at=row.created_at,
        )

    @staticmethod
    def pinned_revision(
        row: AgentGraphPublicationRow, definition: AgentGraphDefinition | None = None,
    ) -> GraphPinnedRevision:
        """Project one exact pin's dialog entry without its executable body."""
        value = definition or AgentGraphDefinition.model_validate_json(row.definition)
        entry = value.node(value.entry_node_id)
        selection = entry.selection if isinstance(entry, AgentNode | DecisionNode) else None
        return GraphPinnedRevision(
            graph=GraphReference(id=row.graph_id, revision=row.revision),
            name=value.name,
            entry=GraphPinnedEntry(
                id=entry.id, label=entry.label, kind=entry.kind, selection=selection,
            ),
            allow_entry_override=value.allow_entry_override,
        )

    async def executable_pinned_revision(
        self, db: AsyncSession, reference: GraphReference,
    ) -> GraphPinnedRevision | None:
        """Project an exact current-or-retained pin only when it can still run.

        The caller already authorized this reference through an existing
        session or automation. This adds no discovery path: an arbitrary,
        retired or internal revision yields ``None`` and keeps the consumer's
        existing unavailable state.
        """
        try:
            row = await self.executable(db, reference)
        except (HTTPException, PermissionError):
            return None
        return self.pinned_revision(row)

    async def current(self, db: AsyncSession, graph_id: str) -> AgentGraphPublication | None:
        row = await db.get(AgentGraphPublication, graph_id)
        return row if row is not None and row.published else None

    async def published(self, db: AsyncSession, reference: GraphReference) -> AgentGraphPublication:
        """Resolve the one current publication; never a superseded revision."""
        row = await db.get(AgentGraphPublication, reference.id)
        if row is None or not row.published or row.revision != reference.revision:
            raise HTTPException(422, "Select the current published graph revision.")
        _persisted_manifest(row.definition)
        if _persisted_digest(row.definition) != row.digest:
            raise PermissionError("The published graph content does not match its immutable digest.")
        return row

    async def available_publications(self, db: AsyncSession, actor: User) -> list[GraphCatalogPublication]:
        """List the publications this actor may select as a new process."""
        result: list[GraphCatalogPublication] = []
        current: dict[str, bool] = {}
        await self.lock_selection(db)
        rows = await db.execute(
            select(AgentGraphPublication, AgentGraphDraft).join(
                AgentGraphDraft, AgentGraphDraft.id == AgentGraphPublication.graph_id
            ).where(
                AgentGraphPublication.published.is_(True), AgentGraphPublication.listed.is_(True),
            ).order_by(AgentGraphPublication.graph_id)
        )
        for row, draft in rows:
            value = self.publication(row)
            draft_definition = _persisted_manifest(draft.definition)
            if (
                value.definition.internal or value.definition.retired
                or draft_definition.internal or draft_definition.retired
            ):
                continue
            try:
                self.require_access(draft, actor)
                if not await self.issue_scope_available(db, row, draft, current=current):
                    continue
                self.validate(value.definition, actor)
            except HTTPException as error:
                if error.status_code not in {403, 404, 422}:
                    raise
                continue  # A graph with an unavailable route is not an admissible choice.
            ownership = self.ownership(draft)
            result.append(GraphCatalogPublication(
                graph=value.graph, definition=value.definition, author_id=value.author_id, digest=value.digest,
                created_at=value.created_at, owner_id=ownership.owner_id, last_editor_id=ownership.last_editor_id,
                visibility=ownership.visibility,
            ))
        return result

    async def retained(
        self, db: AsyncSession, reference: GraphReference, *, include_withdrawn: bool = False,
    ) -> AgentGraphPublicationRow:
        """Resolve an exact execution pin, current or retained, never the new head.

        A stale reference is refused rather than silently repointed at the
        current publication.
        """
        current = await db.get(AgentGraphPublication, reference.id)
        if current is not None and (current.published or include_withdrawn) and current.revision == reference.revision:
            row: AgentGraphPublicationRow = current
        else:
            retained = await db.get(AgentGraphRevision, (reference.id, reference.revision))
            if retained is None:
                raise HTTPException(422, "This pinned graph revision is not available.")
            row = retained
        _persisted_manifest(row.definition)
        if _persisted_digest(row.definition) != row.digest:
            raise PermissionError("The published graph content does not match its immutable digest.")
        return row

    async def retain(self, db: AsyncSession, reference: GraphReference) -> AgentGraphPublicationRow:
        """Keep the exact bytes of a durable exact pin before its head changes.

        A fixed session, workspace, automation or dependency pin calls this when
        it becomes durable. The call is idempotent and never rewrites a row.
        """
        await self.lock_selection(db)
        existing = await db.get(AgentGraphRevision, (reference.id, reference.revision))
        if existing is not None:
            _persisted_manifest(existing.definition)
            if _persisted_digest(existing.definition) != existing.digest:
                raise PermissionError("The retained graph content does not match its immutable digest.")
            return existing
        current = await db.get(AgentGraphPublication, reference.id)
        if current is None or not current.published or current.revision != reference.revision:
            raise HTTPException(422, "This pinned graph revision is not available.")
        _persisted_manifest(current.definition)
        if _persisted_digest(current.definition) != current.digest:
            raise PermissionError("The published graph content does not match its immutable digest.")
        db.add(AgentGraphRevision(
            graph_id=current.graph_id,
            revision=current.revision,
            definition=current.definition,
            digest=current.digest,
            author_id=current.author_id,
            created_at=current.created_at,
        ))
        await db.flush()
        return current

    async def retain_fixed_pins(
        self, db: AsyncSession, definition: AgentGraphDefinition, *,
        reachable: set[str] | None = None,
    ) -> None:
        """Retain fixed dependency pins for the reachable part of a publication.

        Publish passes no ``reachable`` set and retains every exact reference.
        Admission passes the closure selected for its entry, so an unrelated
        entry's subworkflow never blocks the dialog.
        """
        references: dict[tuple[str, int], GraphReference] = {}
        for node in definition.nodes:
            if reachable is not None and node.id not in reachable:
                continue
            if isinstance(node, SubworkflowNode) and node.revision is not None:
                references[(node.graph_id, node.revision)] = GraphReference(
                    id=node.graph_id, revision=node.revision,
                )
            if isinstance(node, EvidenceGateNode):
                if node.delivery is not None and not node.delivery.follow_latest:
                    delivery = node.delivery
                    references[(delivery.process_id, delivery.process_revision)] = GraphReference(
                        id=delivery.process_id, revision=delivery.process_revision,
                    )
                if node.rework is not None and node.rework.return_process is not None:
                    process = node.rework.return_process
                    references[(process.id, process.revision)] = process
        for reference in references.values():
            target = await self.retain(db, reference)
            if reachable is None and isinstance(target, AgentGraphRevision):
                draft = await db.get(AgentGraphDraft, reference.id)
                if draft is None or not await self.issue_scope_available(db, target, draft):
                    raise HTTPException(422, "This revision is not available under the current issue policy.")

    async def _retain_head(self, db: AsyncSession, current: AgentGraphPublication) -> None:
        _persisted_manifest(current.definition)
        if _persisted_digest(current.definition) != current.digest:
            raise PermissionError("The published graph content does not match its immutable digest.")
        await self.retain_admitted(db, current)

    async def retain_admitted(self, db: AsyncSession, revision: AgentGraphPublicationRow) -> None:
        """Keep the original publication behind an accepted admission.

        The admission manifest is the effective manifest (it may carry an entry
        override), so a later `inherited`/pending lookup needs the original
        publication bytes to recover the graph's own entry selection. Only a
        real persisted current publication is copied; a detached fixture or an
        already-retained historical row adds nothing.
        """
        if isinstance(revision, AgentGraphRevision):
            return
        existing = await db.get(AgentGraphRevision, (revision.graph_id, revision.revision))
        if existing is not None:
            if existing.digest != revision.digest or _persisted_digest(existing.definition) != revision.digest:
                raise PermissionError("The retained revision does not match the publication.")
            return
        current = await db.get(AgentGraphPublication, revision.graph_id)
        if current is None or current.revision != revision.revision:
            return
        # ``revision`` is the exact row already resolved and digest-checked by
        # admission; copy it rather than re-reading the mutable head.
        definition = revision.definition
        if not isinstance(definition, str):
            definition = (
                definition.model_dump_json() if hasattr(definition, "model_dump_json")
                else json.dumps(definition)
            )
        db.add(AgentGraphRevision(
            graph_id=revision.graph_id,
            revision=revision.revision,
            definition=definition,
            digest=revision.digest,
            author_id=getattr(revision, "author_id", "") or "unknown",
            created_at=getattr(revision, "created_at", None) or now(),
        ))
        await db.flush()


    async def available(self, db: AsyncSession, reference: GraphReference, *, trusted: bool = False) -> AgentGraphPublication:
        await self.lock_selection(db)
        draft = await db.get(AgentGraphDraft, reference.id)
        if draft is None or draft.published_revision is None:
            raise HTTPException(422, "This graph is not available for new runs.")
        row = await self.published(db, reference)
        self._require_selectable(draft, row, trusted=trusted)
        if not await self.issue_scope_available(db, row, draft):
            raise HTTPException(422, "This revision is unavailable for new runs; select a revision requiring an issue.")
        self.validate_execution_support(_persisted_manifest(row.definition))
        return row

    async def executable(
        self, db: AsyncSession, reference: GraphReference, *, trusted: bool = False,
    ) -> AgentGraphPublicationRow:
        """Resolve one admitted or exact-pinned graph, never an implicit new head."""
        await self.lock_selection(db)
        draft = await db.get(AgentGraphDraft, reference.id)
        if draft is None or draft.published_revision is None:
            raise HTTPException(422, "This graph is not available for new runs.")
        row = await self.retained(db, reference)
        self._require_selectable(draft, row, trusted=trusted)
        if not await self.issue_scope_available(db, row, draft):
            raise HTTPException(422, "This revision is unavailable for new runs; select a revision requiring an issue.")
        self.validate_execution_support(_persisted_manifest(row.definition))
        return row

    @staticmethod
    def _require_selectable(
        draft: AgentGraphDraft, row: AgentGraphPublicationRow, *, trusted: bool,
    ) -> None:
        draft_definition = _persisted_manifest(draft.definition)
        definition = _persisted_manifest(row.definition)
        if (draft_definition.retired or definition.retired
                or (not trusted and (draft_definition.internal or definition.internal))):
            raise HTTPException(422, "This graph is not available for selection.")

    async def issue_scope_available(
        self, db: AsyncSession, row: AgentGraphPublicationRow, draft: AgentGraphDraft,
        *, current: dict[str, bool] | None = None,
    ) -> bool:
        if _persisted_manifest(row.definition).require_youtrack_issue:
            return True
        if draft.published_revision is None:
            return False
        cache = current if current is not None else {}
        if row.graph_id not in cache:
            publication = await self.current(db, row.graph_id)
            if publication is None:
                return False
            cache[row.graph_id] = _persisted_manifest(publication.definition).require_youtrack_issue
        return not cache[row.graph_id]

    async def export_document(self, db: AsyncSession, reference: GraphReference) -> GraphPortable:
        row = await self.retained(db, reference, include_withdrawn=True)
        return GraphPortable(definition=_persisted_object(row.definition), digest=row.digest)

    @staticmethod
    def _stored_selection(row: AgentGraphDefault | None) -> ModelSelection | None:
        if row is None or not row.selection:
            return None
        try:
            return ModelSelection.model_validate_json(row.selection)
        except ValueError:
            return None

    @staticmethod
    async def _selection_snapshot(
        db: AsyncSession, session_id: str | None = None,
    ) -> tuple[AgentGraphDefault | None, GraphReference | None]:
        """Resolve the preference and publication from one database snapshot."""
        keys = ("session:" + session_id, "workspace") if session_id else ("workspace",)
        rows = await db.execute(
            select(AgentGraphDefault, AgentGraphPublication.revision)
            .outerjoin(AgentGraphPublication, and_(
                AgentGraphPublication.graph_id == AgentGraphDefault.graph_id,
                AgentGraphDefault.revision == 0,
                AgentGraphPublication.published.is_(True),
            ))
            .where(AgentGraphDefault.id.in_(keys))
        )
        entries = {row.id: (row, current) for row, current in rows}
        for key in keys:
            if key in entries:
                row, current = entries[key]
                revision = current if row.revision == 0 else row.revision
                reference = GraphReference(id=row.graph_id, revision=revision) if revision is not None else None
                return row, reference
        return None, None

    async def workspace_default(self, db: AsyncSession) -> GraphDefault:
        row, reference = await self._selection_snapshot(db)
        return GraphDefault(graph=reference, latest=row is not None and row.revision == 0)

    async def stored_entry(
        self, db: AsyncSession, session_id: str | None = None,
    ) -> tuple[GraphReference | None, ModelSelection | None, bool]:
        """Read the persisted choice while holding the admission and change fence."""
        await self.lock_selection(db)
        row, reference = await self._selection_snapshot(db, session_id)
        session_row = row if row is not None and row.id != "workspace" else None
        return reference, self._stored_selection(session_row), session_row is not None

    async def selected(self, db: AsyncSession, session_id: str | None = None) -> GraphReference | None:
        reference, _selection, _session = await self.stored_entry(db, session_id)
        return reference

    async def selected_entry(
        self, db: AsyncSession, actor: User, session_id: str | None = None,
    ) -> tuple[GraphReference | None, ModelSelection | None, GraphPinnedRevision | None]:
        """Return the effective graph and the session choice GET may truthfully show.

        The same resolver drives admission, so GET never displays a model that
        the next turn would silently replace with the graph's own entry. The
        exact pin's entry projection comes from the session's own authorized
        context, never from the discovery catalog.
        """
        try:
            row, _definition, selection, _target = await self.effective_entry(
                db, actor, session_id, None, None, for_admission=False,
            )
        except (HTTPException, PermissionError):
            reference, _stored, _scope = await self.stored_entry(db, session_id)
            return reference, None, None
        reference = GraphReference(id=row.graph_id, revision=row.revision)
        return reference, selection, await self.executable_pinned_revision(db, reference)

    async def select(
        self, db: AsyncSession, reference: GraphReference, session_id: str | None = None,
        selection: ModelSelection | None = None,
    ) -> None:
        await self.available(db, reference)
        await self.persist_selection(db, session_id, reference, selection)

    async def require_catalog_choice(
        self, db: AsyncSession, reference: GraphReference, *, saved: GraphReference | None = None,
    ) -> None:
        await self.lock_selection(db)
        if reference == saved:
            return
        listed = await db.scalar(select(AgentGraphPublication.listed).where(
            AgentGraphPublication.graph_id == reference.id,
            AgentGraphPublication.revision == reference.revision,
            AgentGraphPublication.published.is_(True),
        ))
        if not listed:
            raise HTTPException(422, "Select the current listed revision for a new process choice.")

    async def persist_selection(
        self, db: AsyncSession, session_id: str | None, reference: GraphReference, selection: ModelSelection | None,
        *, latest: bool = False, retained: bool = False,
    ) -> None:
        """Store a validated revision. Only a conversation can override the entry model.

        A fixed revision is a durable exact pin, so its bytes are retained here
        before a later publish can replace the current head.
        """
        await self.lock_selection(db)
        saved = None
        if session_id:
            saved, _, _ = await self.stored_entry(db, session_id)
        else:
            draft = await db.get(AgentGraphDraft, reference.id)
            if draft is None or self.ownership(draft).visibility != "shared":
                raise HTTPException(409, "The workspace default must be shared.")
        if not (session_id and retained):
            await self.require_catalog_choice(db, reference, saved=saved)
        key = "session:" + session_id if session_id else "workspace"
        row = await db.get(AgentGraphDefault, key)
        if not latest:
            await self.retain(db, reference)
        encoded = selection.model_dump_json() if session_id and selection is not None else None
        revision = 0 if latest else reference.revision
        if row is None:
            db.add(AgentGraphDefault(
                id=key, graph_id=reference.id, revision=revision, selection=encoded,
            ))
        else:
            row.graph_id, row.revision, row.selection = reference.id, revision, encoded

    @staticmethod
    async def lock_selection(db: AsyncSession) -> None:
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_advisory_xact_lock(726942, 531)"))

    async def effective_entry(
        self,
        db: AsyncSession,
        actor: User,
        session_id: str | None,
        reference: GraphReference | None,
        selection: ModelSelection | None,
        *,
        for_admission: bool,
        selection_source: Literal["chat", "new", "retained"] = "chat",
        entry_source: str = "chat",
        entry_connections: tuple[str, ...] = (),
        entry_schedule: Any = None,
        entry_event: Any = None,
        trusted: bool = False,
    ) -> tuple[AgentGraphPublicationRow, AgentGraphDefinition, ModelSelection | None, str]:
        """One effective graph/entry resolver shared by GET and admission."""
        stored_reference, stored_selection, _session_scope = await self.stored_entry(db, session_id)
        if for_admission and reference is not None and selection_source != "retained" and not trusted:
            await self.require_catalog_choice(db, reference, saved=stored_reference)
        reference = reference or stored_reference
        if reference is None:
            raise HTTPException(409, "Publish and select an agent graph before submitting work.")
        row = await self.executable(db, reference, trusted=trusted) if for_admission else await self.retained(db, reference)
        definition = AgentGraphDefinition.model_validate_json(row.definition)
        draft = await db.get(AgentGraphDraft, reference.id)
        self.require_access(draft, actor)
        draft_definition = _persisted_manifest(draft.definition) if draft is not None else None
        if (definition.retired or draft_definition is None or draft_definition.retired
                or (not trusted and (definition.internal or draft_definition.internal))):
            raise HTTPException(422, "This graph is not available for selection.")
        target = self.entry_node(
            definition, source=entry_source, connections=entry_connections,
            schedule=entry_schedule, event=entry_event,
        )
        explicit = selection is not None
        external = entry_source != "chat" and bool(definition.entries)
        if external:
            # A declared external source is its own entry, even when it starts
            # at the same node as the dialog. The dialog model override belongs
            # to the dialog source and must not follow it; an external caller
            # therefore cannot carry one.
            if explicit:
                raise HTTPException(
                    422, "The entry model applies to the dialog entry only; this source starts at its declared step.",
                )
            effective: ModelSelection | None = None
        else:
            effective = selection
            if entry_source == "chat" and effective is None and stored_selection is not None and stored_reference == reference:
                effective = stored_selection
            # A stored choice that is no longer usable must fail here instead of
            # silently becoming the publication's model.
            stored = effective is not None and effective is not selection
            if effective is not None:
                if not definition.allow_entry_override:
                    if explicit:
                        raise HTTPException(422, "This graph does not permit entry model overrides.")
                    effective = None
                else:
                    entry = definition.node(target)
                    if not isinstance(entry, AgentNode):
                        if explicit:
                            raise HTTPException(422, "The entry node is deterministic and does not permit a model override.")
                        effective = None
                    else:
                        try:
                            route = self.database.settings.route_for(effective.model)
                            route.authorize(actor.role)
                            saved_chat_choice = (
                                selection_source == "chat" and entry_source == "chat"
                                and stored_reference == reference and stored_selection == effective
                            )
                            if explicit and selection_source != "retained" and not saved_chat_choice:
                                route.require_selectable()
                            validate_selection(route, effective)
                        except (ValueError, PermissionError):
                            if stored:
                                raise HTTPException(
                                    409, "The saved entry model is no longer available; choose a new one.",
                                ) from None
                            raise HTTPException(422, "The requested entry model or effort is not available.") from None
        # The published revision and its entry identity stay byte-identical; a
        # dialog model override changes only its own node's selection, and the
        # admitted entry (a server-owned fact) chooses the first visit.
        # If the reserve becomes primary, only that launch has no reserve.
        if effective is not None:
            definition = definition.model_copy(
                update={
                    "nodes": tuple(
                        node.model_copy(update={
                            "selection": effective,
                            "fallback_model": None if node.fallback_model == effective.model else node.fallback_model,
                            "fallback_effort": None if node.fallback_model == effective.model else node.fallback_effort,
                        })
                        if isinstance(node, AgentNode) and node.id == target
                        else node
                        for node in definition.nodes
                    ),
                }
            )
        self.validate(definition, actor)
        return row, definition, effective, target

    @staticmethod
    def entry_node(
        definition: AgentGraphDefinition, *, source: str = "chat",
        connections: tuple[str, ...] = (), schedule: Any = None, event: Any = None,
    ) -> str:
        """Resolve the trusted source to its one declared entry step.

        The dialog always starts at the revision's own entry. A schedule, API
        call or connection event starts only where the administrator declared
        it: a schedule matches its trusted trigger timing, and an event matches
        one verified connection account plus the authorized trigger event, so a
        sibling account of the same provider and a payload field cannot
        substitute.
        """
        if source == "settlement":
            from .youtrack_settlement_trigger import settlement_node

            node = settlement_node(definition)
            if node is None:
                raise HTTPException(409, "This graph has no unique terminal settlement node.")
            return node.id
        mapped = source == "event" and event is not None and event.webhook_mapping is not None
        connected = mapped and event is not None and event.provider == "planfix"
        if source == "chat" or (not definition.entries and not mapped):
            return definition.entry_node_id
        declared = [
            entry for entry in definition.entries if entry.enabled and entry.kind == source
        ]
        if not declared:
            raise HTTPException(
                409, "This graph revision declares no enabled entry for this source.",
            )
        if source == "event":
            if event is None:
                raise HTTPException(
                    409, "This event has no authorized trigger event; its declared entry cannot be selected.",
                )
            if mapped:
                if connected:
                    if len(connections) != 1:
                        raise HTTPException(
                            409, "This connected webhook carries no single verified connection identity.",
                        )
                    connection = connections[0]
                else:
                    if connections:
                        raise HTTPException(409, "A mapped webhook cannot select a connection entry.")
                    connection = ""
            elif len(connections) != 1:
                raise HTTPException(
                    409, "This event carries no single verified connection identity; its declared entry cannot be selected.",
                )
            else:
                connection = connections[0]
            declared = [entry for entry in declared if entry.connection_id == connection and entry.event == event]
        elif source == "schedule":
            if schedule is None:
                # A declaration names one schedule; without the authorized
                # trigger timing there is no safe match, so refuse instead of
                # accepting an arbitrary cron.
                raise HTTPException(
                    409, "A schedule entry requires the authorized trigger timing; this source has none.",
                )
            declared = [entry for entry in declared if entry.schedule == schedule]
        if len(declared) == 1:
            entry = declared[0]
            error = AgentGraphs._planfix_entry_error(definition, entry)
            if error:
                raise HTTPException(409, error)
            return entry.target_node_id
        if not declared:
            raise HTTPException(
                409, "This graph revision declares no entry for the verified source.",
            )
        raise HTTPException(
            409, "This graph revision declares more than one entry for the verified source.",
        )

    async def resolve(
        self,
        db: AsyncSession,
        actor: User,
        session_id: str | None,
        reference: GraphReference | None,
        selection: ModelSelection | None,
        *,
        entry_source: str = "chat",
        entry_connections: tuple[str, ...] = (),
        entry_schedule: Any = None,
        entry_event: Any = None,
        verify_trigger_inputs: bool = False,
        parameters: LaunchParameters | None = None,
        trusted: bool = False,
        selection_source: Literal["chat", "new", "retained"] = "chat",
    ) -> tuple[AgentGraphPublicationRow, AgentGraphDefinition, str]:
        row, definition, _effective_selection, target = await self.effective_entry(
            db, actor, session_id, reference, selection, for_admission=True,
            entry_source=entry_source, entry_connections=entry_connections,
            entry_schedule=entry_schedule, entry_event=entry_event,
            trusted=trusted, selection_source=selection_source,
        )
        if verify_trigger_inputs:
            try:
                resolve_launch_parameters(parameters_for_entry(definition, target), parameters)
            except GraphParameterRefusal as error:
                raise HTTPException(422, str(error)) from None
        await self.confirm_models(definition, actor, admission=True)
        return row, definition, target

    async def inherited(
        self,
        db: AsyncSession,
        source_turn_id: str,
        *,
        model: str | None = None,
    ) -> tuple[GraphReference, ModelSelection | None, LaunchParameters]:
        """Generated roots retain their source's published graph and entry settings."""
        from .agent_graph_instance import admitted_parameters

        source = await db.get(AgentGraphAdmission, source_turn_id)
        if source is None:
            raise HTTPException(
                409, "This generated task has no admitted source graph; start a newly authorized root."
            )
        reference = GraphReference(id=source.graph_id, revision=source.revision)
        publication = await self.retained(db, reference)
        if publication.digest != source.revision_digest:
            raise PermissionError("The inherited graph revision changed.")
        published = AgentGraphDefinition.model_validate_json(publication.definition)
        effective = _persisted_manifest(source.manifest)
        if self.manifest_digest(effective, source.routes, serialized=source.manifest) != source.manifest_digest:
            raise PermissionError("The inherited graph manifest changed.")
        for node in effective.nodes:
            if isinstance(node, AgentNode | DecisionNode):
                try:
                    actual = json.loads(json.dumps(self._route_pin(self._model_routes(node))))
                except ValueError:
                    raise HTTPException(409, "The generated task's source model route is unavailable.") from None
                if _persisted_object(source.routes).get(node.id) != actual:
                    raise HTTPException(
                        409, "The generated task's source model/account route changed; reauthorize a new root."
                    )
        entry_node = effective.node(effective.entry_node_id)
        selection = entry_node.selection if isinstance(entry_node, AgentNode) else None
        if selection is not None and model is not None and model != selection.model:
            selection = ModelSelection(model=model)
        pub_entry = published.node(published.entry_node_id)
        original = pub_entry.selection if isinstance(pub_entry, AgentNode) else None
        parameters = await admitted_parameters(self.database, db, source.root_turn_id)
        return reference, selection if selection != original else None, parameters

    @staticmethod
    def requires_computer(definition: AgentGraphDefinition, *, required_only: bool = False) -> bool:
        """Whether an authored tool needs the configured runner at execution time."""
        from .computer_startup import COMPUTER_TOOLS

        return any(
            isinstance(node, AgentNode)
            and any(
                ref.kind == "builtin" and ref.name in COMPUTER_TOOLS
                and (ref.required or not required_only)
                for ref in node.tools
            )
            for node in definition.nodes
        )

    @staticmethod
    def _runner_mode(operation: str) -> RunnerMode:
        return "desktop" if operation in {"desktop_read", "desktop_action"} else "shell"

    def _default_connector_states(
        self,
        definition: AgentGraphDefinition,
        revision: int | None,
        node: AgentNode,
        grants: list[Grant],
    ) -> list[GraphCapabilityState]:
        """Expand a default-all node to every admissible catalog op of its grants.

        This is the same descriptor, policy and read-only fence the explicit
        subset uses; it never grants a tool the account policy excludes. Each
        state keeps its own authority digest pin and exact grant revision.
        """
        from app.connectors import TOOLS
        from app.mcp_tools import MCP_NAMES

        from .connection_policy import ConnectionPolicy
        from .connections import SelectedConnection, admitted_catalog_operation

        states: list[GraphCapabilityState] = []
        seen: set[tuple[str, str]] = set()
        for grant in sorted(grants, key=lambda item: item.id):
            try:
                policy = ConnectionPolicy.model_validate(grant.policy)
            except ValueError:
                continue
            connection = SelectedConnection(grant, policy)
            for name, spec in TOOLS.items():
                if spec[0] != grant.kind or name in MCP_NAMES:
                    continue
                descriptor = admitted_catalog_operation(
                    connection, name, reads_only=node.connector_reads_only,
                )
                if descriptor is None or descriptor.remote_inference:
                    continue
                if not grant.policy.get("product") and not grant.credential:
                    continue
                if (name, grant.id) in seen:
                    continue
                seen.add((name, grant.id))
                states.append(GraphCapabilityState(
                    graph_id=definition.id,
                    revision=revision,
                    node_id=node.id,
                    kind="connector",
                    operation=name,
                    required=False,
                    admissible=True,
                    digest=descriptor.authority_digest(),
                    grant_id=grant.id,
                    grant_revision=grant.revision,
                ))
        return states

    def _tool_capability(
        self,
        definition: AgentGraphDefinition,
        revision: int | None,
        node: AgentNode | DeterministicNode,
        ref: Any,
        grants: list[Grant],
    ) -> tuple[GraphCapabilityState, RunnerMode | None]:
        """Resolve one authored tool to its current descriptor or grant binding."""
        from .computer_startup import COMPUTER_TOOLS

        if ref.kind == "builtin":
            try:
                _, _, digest = self.builtin_snapshot(ref.name)
            except (PermissionError, ValueError, TypeError, KeyError) as error:
                return GraphCapabilityState(
                    graph_id=definition.id,
                    revision=revision,
                    node_id=node.id,
                    kind="builtin",
                    operation=ref.name,
                    required=ref.required,
                    admissible=False,
                    reason="missing_tool",
                    detail=str(error) or "The native tool definition is unavailable.",
                ), (self._runner_mode(ref.name) if ref.name in COMPUTER_TOOLS else None)
            return GraphCapabilityState(
                graph_id=definition.id,
                revision=revision,
                node_id=node.id,
                kind="builtin",
                operation=ref.name,
                required=ref.required,
                admissible=True,
                digest=digest,
            ), (self._runner_mode(ref.name) if ref.name in COMPUTER_TOOLS else None)

        from app.capabilities import descriptor_for

        from .connection_policy import ConnectionPolicy
        from .connections import PINNED_CONNECTOR_OPERATIONS, SelectedConnection, admitted_catalog_operation

        descriptor = descriptor_for(ref.operation)
        if ref.operation in PINNED_CONNECTOR_OPERATIONS and ref.grant_id is None:
            return GraphCapabilityState(
                graph_id=definition.id, revision=revision, node_id=node.id, kind="connector",
                operation=ref.operation, required=ref.required, admissible=False, reason="missing_grant",
                detail="Choose the connection explicitly.",
            ), None
        if descriptor is None:
            return GraphCapabilityState(
                graph_id=definition.id,
                revision=revision,
                node_id=node.id,
                kind="connector",
                operation=ref.operation,
                required=ref.required,
                admissible=False,
                reason="missing_tool",
                detail="The canonical connector operation is unavailable.",
            ), None
        from app.connectors import CONTEXT_OPERATIONS

        if isinstance(node, AgentNode) and ref.operation in CONTEXT_OPERATIONS:
            # The collection owns a deterministic visit; advertising it on a
            # model node would offer an operation that execution refuses.
            return GraphCapabilityState(
                graph_id=definition.id,
                revision=revision,
                node_id=node.id,
                kind="connector",
                operation=ref.operation,
                required=ref.required,
                admissible=False,
                reason="wrong_scope",
                detail="Context collection executes only in an admitted deterministic visit.",
            ), None
        candidates = [
            grant for grant in grants
            if grant.kind == descriptor.provider and (ref.grant_id is None or grant.id == ref.grant_id)
        ]
        credential_unavailable = False
        eligible = []
        for grant in candidates:
            try:
                policy = ConnectionPolicy.model_validate(grant.policy)
            except ValueError:
                continue
            if isinstance(node, AgentNode):
                if admitted_catalog_operation(SelectedConnection(grant, policy), ref.operation) is None:
                    continue
            elif not policy.permits_connector(descriptor, kind=grant.kind, read_only=grant.read_only):
                continue
            if not grant.policy.get("product") and not grant.credential:
                credential_unavailable = True
                continue
            eligible.append(grant)
        if len(eligible) == 1:
            grant = eligible[0]
            return GraphCapabilityState(
                graph_id=definition.id,
                revision=revision,
                node_id=node.id,
                kind="connector",
                operation=ref.operation,
                required=ref.required,
                admissible=True,
                digest=descriptor.authority_digest(),
                grant_id=grant.id,
                grant_revision=grant.revision,
            ), None
        return GraphCapabilityState(
            graph_id=definition.id,
            revision=revision,
            node_id=node.id,
            kind="connector",
            operation=ref.operation,
            required=ref.required,
            admissible=False,
            reason="credential_unavailable" if credential_unavailable else "missing_grant",
            detail=(
                "Multiple selected grants permit this operation; pin one grant."
                if len(eligible) > 1 else
                "The selected account has no credential reference."
                if credential_unavailable else "No selected account grant permits this operation."
            ),
            digest=descriptor.authority_digest(),
        ), None

    async def admit_capabilities(
        self,
        db: AsyncSession,
        turn: Turn,
        manifest: AgentGraphDefinition,
        closure: PinnedGraphClosure,
        *,
        grants: list[Grant] | None = None,
        context: ExecutionContext | None = None,
        entry_node_id: str | None = None,
        require_entry_connection: bool = False,
    ) -> GraphCapabilityAdmission:
        """Build one mechanical plan and refuse a missing required capability."""
        session = await db.get(Session, turn.session_id)
        actor = await db.get(User, turn.actor_id)
        if session is None or actor is None or not actor.enabled:
            raise PermissionError("Capability admission requires its admitted requester and conversation.")
        context = context or await self.database.execution_context(db, session, turn_id=turn.id)
        if grants is None:
            grants = await self.database.resolve_grants(
                db, actor.id, json.loads(turn.connections),
                shared_session=context.visibility == "shared", surface=context.surface,
            )
        definitions = [(manifest, None)] + [
            (AgentGraphDefinition.model_validate(dependency.definition), dependency.graph.revision)
            for dependency in closure.dependencies
        ]
        states: list[tuple[GraphCapabilityState, RunnerMode | None]] = []
        if require_entry_connection:
            entry = manifest.node(entry_node_id or manifest.entry_node_id)
            if isinstance(entry, DeterministicNode):
                ref = ConnectorToolRef(operation=entry.operation, grant_id=entry.grant_id, required=True)
                states.append(self._tool_capability(manifest, None, entry, ref, grants))
        for definition, revision in definitions:
            reachable = definition.reachable_nodes(entry_node_id if revision is None and entry_node_id else definition.entry_node_id)
            for node in definition.nodes:
                if node.id not in reachable or not isinstance(node, AgentNode):
                    continue
                for ref in node.tools:
                    states.append(self._tool_capability(definition, revision, node, ref, grants))
                if node.connector_tools_default:
                    states.extend(
                        (state, None)
                        for state in self._default_connector_states(definition, revision, node, grants)
                    )
        modes = sorted({mode for _state, mode in states if mode is not None})
        runner = None
        if modes:
            from .runner_capacity import RunnerCapacity
            from .runner_contracts import RunnerScope

            scope = RunScope(
                turn.session_id, turn.id, actor.id, turn.model, grants,
                context.visibility, context.surface,
            )
            try:
                workspace = json.loads(session.workspace) if session.workspace else None
            except ValueError:
                workspace = None
            probe = (
                self.remote_runner_probe.capability if self.remote_runner_probe is not None
                else partial(RunnerCapacity(self.database).capability, db)
            )
            runner = await probe(
                session.id, RunnerScope(actor_id=actor.id, workspace_key=scope.workspace_key),
                modes=cast(tuple[RunnerMode, ...], tuple(modes)),
                required=any(state.required for state, mode in states if mode is not None),
                workspace=workspace, workspace_scope=session.workspace_scope,
            )
            if not runner.admissible:
                adjusted: list[tuple[GraphCapabilityState, RunnerMode | None]] = []
                for state, mode in states:
                    if mode is not None and state.admissible:
                        state = state.model_copy(update={
                            "admissible": False,
                            "reason": runner.reason,
                            "detail": runner.detail,
                        })
                    adjusted.append((state, mode))
                states = adjusted
        capabilities = tuple(state for state, _mode in states)
        implicit = self._manifest_footprint(manifest)[1] | {
            tool
            for definition, _revision in definitions[1:]
            for tool in self._manifest_footprint(definition)[1]
        }
        agent_operations = {state.operation for state in capabilities}
        admissible = {state.operation for state in capabilities if state.admissible}
        blocked = sorted(
            {state.operation for state, mode in states
             if not state.required and not state.admissible
             and (state.reason == "missing_tool" or mode is not None)}
            - admissible - (implicit - agent_operations)
        )
        report = GraphCapabilityAdmission(
            capabilities=capabilities,
            runner=runner,
            blocked_operations=tuple(blocked),
        )
        refused = next(
            (state for state in capabilities if state.required and not state.admissible),
            None,
        )
        if refused is not None:
            refusal = GraphCapabilityRefusal(
                reason=refused.reason or "missing_tool",
                graph_id=refused.graph_id,
                revision=refused.revision,
                node_id=refused.node_id,
                operation=refused.operation,
                detail=refused.detail,
            )
            raise HTTPException(409, detail=refusal.model_dump(mode="json"))
        db.add(Event(
            session_id=turn.session_id,
            turn_id=turn.id,
            kind="graph_capability_admission",
            identity=f"graph-capability:{turn.id}",
            content=self.database.security.seal(report.model_dump_json()),
        ))
        return report

    async def capability_report(
        self, db: AsyncSession, turn_id: str,
    ) -> GraphCapabilityAdmission | None:
        event = await db.scalar(
            select(Event).where(Event.identity == f"graph-capability:{turn_id}"),
        )
        if event is None:
            return None
        try:
            content = self.database.security.unseal(event.content)
        except InvalidToken:
            raise PermissionError("The admitted capability report is invalid.") from None
        text = content.decode() if isinstance(content, bytes) else content
        try:
            return GraphCapabilityAdmission.model_validate_json(text)
        except ValueError:
            raise PermissionError("The admitted capability report is invalid.") from None

    @staticmethod
    def terminal_executor_projection(definition: AgentGraphDefinition) -> AgentGraphDefinition:
        executor = definition.executor
        if executor is None:
            raise PermissionError("The process has no embedded delivery executor.")
        data = definition.model_dump(mode="json")
        data.update(
            executor=None, entry_node_id=executor.id, entries=[], nodes=[executor.model_dump(mode="json")],
            edges=[{"id": f"end-{index}", "source_node_id": executor.id,
                    "on_outcome": outcome, "target_node_id": None}
                   for index, outcome in enumerate(executor.outcomes)],
            artifact_outputs=[], needs=[], parameters=[], starters=[], result_contract=None,
            allow_entry_override=False,
        )
        return AgentGraphDefinition.model_validate(data)

    @staticmethod
    def validate_terminal_delivery_target(definition: AgentGraphDefinition, grant_id: str) -> None:
        """One finite agent may use only the selected account's delivery operations."""
        allowed = {
            "gitlab_project", "gitlab_repository_branch", "gitlab_repository_tree",
            "gitlab_repository_commits", "gitlab_repository_file",
            "gitlab_pipelines", "gitlab_pipeline_jobs", "gitlab_job_logs",
            "gitlab_create_commit", "gitlab_create_merge_request",
        }
        if (definition.uses_dag or len(definition.nodes) != 1
                or not isinstance(definition.nodes[0], AgentNode)
                or definition.entries or definition.parameters
                or definition.result_contract is not None
                or any(edge.target_node_id is not None for edge in definition.edges)):
            raise PermissionError("Terminal delivery requires one finite terminal agent.")
        node = definition.nodes[0]
        if node.connector_tools_default or node.connector_reads_only or node.context is not None:
            raise PermissionError("The terminal delivery agent requires explicit tools and no context.")
        connectors = [tool for tool in node.tools if isinstance(tool, ConnectorToolRef)]
        builtins = [tool for tool in node.tools if isinstance(tool, BuiltinToolRef)]
        if (any(tool.grant_id != grant_id or tool.operation not in allowed for tool in connectors)
                or any(tool.name not in {"get_goal", "submit_acceptance_candidate", "search_tools"} for tool in builtins)
                or not {"gitlab_create_commit", "gitlab_create_merge_request"} <= {
                    tool.operation for tool in connectors if tool.required
                }
                or not any(tool.name == "submit_acceptance_candidate" and tool.required for tool in builtins)):
            raise PermissionError("The terminal delivery agent must pin its delivery and acceptance tools.")

    async def terminal_delivery_grant(
        self, db: AsyncSession, actor_id: str, delivery: TerminalGateDelivery, *, shared: bool,
    ) -> Grant:
        selected = await self.database.resolve_grants(
            db, actor_id, [delivery.grant_id], shared_session=shared, surface="web",
        )
        if len(selected) != 1 or selected[0].kind != "gitlab" or selected[0].read_only:
            raise PermissionError("Terminal delivery requires a live writable GitLab grant.")
        grant = selected[0]
        product = grant.policy.get("product", {})
        if product.get("account_scope") != "full":
            raise PermissionError("Terminal delivery requires its configured GitLab account.")
        if shared and (product.get("access") != "organization" or product.get("personal_owner") is not None):
            raise PermissionError("Shared terminal delivery requires an organization GitLab grant.")
        return grant

    async def pin_terminal_delivery(
        self, db: AsyncSession, turn: Turn, manifest: AgentGraphDefinition, *,
        grants: list[Grant], context: ExecutionContext | None, web_launch: bool,
    ) -> None:
        """Retain the selected authority in the root admission transaction."""
        gates = [node for node in manifest.nodes if isinstance(node, EvidenceGateNode) and node.delivery is not None]
        if not gates:
            return
        admission = await db.get(AgentGraphAdmission, turn.id)
        actor = await db.get(User, turn.actor_id)
        session = await db.get(Session, turn.session_id)
        principal = getattr(actor, "product_principal", None)
        if (
            not web_launch or context not in (ExecutionContext("private", "web"), ExecutionContext("shared", "web"))
            or actor is None or not actor.enabled or session is None
            or (principal is not None and (not principal.individual or principal.machine))
            or session.owner_id != actor.id or session.deleted or session.archived
            or context != ExecutionContext(session.visibility, session.surface)
            or admission is None or admission.root_turn_id != turn.id
            or admission.manifest != manifest.model_dump_json()
            or self.manifest_digest(manifest, admission.routes, serialized=admission.manifest) != admission.manifest_digest
            or set(json.loads(turn.connections)) != {grant.id for grant in grants}
        ):
            raise PermissionError("Terminal delivery requires the owner's individual web admission.")
        choices = []
        await self.lock_selection(db)
        for gate in gates:
            delivery = gate.delivery
            assert delivery is not None
            self.require_access(await db.get(AgentGraphDraft, delivery.process_id), actor)
            if any(grant.id == delivery.grant_id for grant in grants):
                raise PermissionError("The terminal delivery grant must not enter the preparation graph.")
            grant = await self.terminal_delivery_grant(
                db, actor.id, delivery, shared=context.visibility == "shared",
            )
            if delivery.deadline <= datetime.now(UTC):
                raise PermissionError("The terminal delivery authority expired.")
            resolved_revision = admission.revision if manifest.executor is not None else delivery.process_revision
            if delivery.follow_latest and manifest.executor is None:
                publication = await self.current(db, delivery.process_id)
                if publication is None:
                    raise PermissionError("The terminal delivery process is not published.")
                resolved_revision = publication.revision
            revision = await self.executable(
                db, GraphReference(id=delivery.process_id, revision=resolved_revision), trusted=True,
            )
            target = _persisted_manifest(revision.definition)
            if manifest.executor is not None:
                if (revision.digest != admission.revision_digest or target.executor != manifest.executor
                        or delivery.process_id != admission.graph_id):
                    raise PermissionError("The embedded executor does not match the admitted revision.")
                target = self.terminal_executor_projection(target)
            self.validate_pinned(target, actor)
            self.validate_terminal_delivery_target(target, delivery.grant_id)
            choices.append({
                "gate_id": gate.id,
                "delivery": delivery.model_dump(mode="json"),
                "grant_revision": grant.revision,
                "process_digest": revision.digest,
                **({"process_revision": resolved_revision} if delivery.follow_latest else {}),
            })
        receipt = {
            "root_turn_id": turn.id, "session_id": session.id, "actor_id": actor.id,
            "actor_auth_version": actor.auth_version, "graph_id": admission.graph_id,
            "graph_revision": admission.revision, "graph_revision_digest": admission.revision_digest,
            "manifest_digest": admission.manifest_digest, "root_deadline": admission.deadline, "choices": choices,
        }
        identity = f"graph-terminal-delivery-pin:{turn.id}"
        previous = await db.scalar(select(Event).where(Event.identity == identity))
        if previous is not None:
            try:
                retained = json.loads(self.database.security.unseal(previous.content))
            except (InvalidToken, ValueError):
                raise PermissionError("The terminal delivery pin is invalid.") from None
            if (previous.kind != "graph_terminal_delivery_pin" or previous.session_id != session.id
                    or previous.turn_id != turn.id or retained != receipt):
                raise PermissionError("The terminal delivery pin conflicts with this admission.")
            return
        db.add(Event(
            session_id=session.id, turn_id=turn.id, kind="graph_terminal_delivery_pin",
            identity=identity,
            content=self.database.security.seal(json.dumps(receipt, sort_keys=True, separators=(",", ":"))),
        ))

    async def read_terminal_delivery_pin(
        self, db: AsyncSession, root_turn_id: str,
    ) -> tuple[Turn, AgentGraphAdmission, AgentGraphDefinition, dict[str, Any]]:
        """Verify the original admission without renewing its write authority."""
        run = await db.get(AgentGraphRun, root_turn_id, populate_existing=True)
        if run is None or run.state != "completed":
            raise PermissionError("Terminal delivery requires a completed root run.")
        turn = await db.get(Turn, root_turn_id, populate_existing=True)
        admission = await db.get(AgentGraphAdmission, root_turn_id, populate_existing=True)
        event = await db.scalar(select(Event).where(
            Event.identity == f"graph-terminal-delivery-pin:{root_turn_id}",
        ))
        if (turn is None or admission is None or admission.root_turn_id != root_turn_id
                or event is None or event.kind != "graph_terminal_delivery_pin"
                or event.turn_id != root_turn_id or event.session_id != turn.session_id):
            raise PermissionError("The original terminal delivery pin is unavailable.")
        try:
            pin = json.loads(self.database.security.unseal(event.content))
            definition = _persisted_manifest(admission.manifest)
            deadline = datetime.fromisoformat(admission.deadline)
        except (InvalidToken, ValueError, TypeError):
            raise PermissionError("The original terminal delivery pin is invalid.") from None
        if not isinstance(pin, dict):
            raise PermissionError("The original terminal delivery pin is invalid.")
        actor = await db.get(User, turn.actor_id, populate_existing=True)
        session = await db.get(Session, turn.session_id, populate_existing=True)
        if (
            actor is None or not actor.enabled or actor.auth_version != pin.get("actor_auth_version")
            or session is None or session.owner_id != actor.id or session.deleted or session.archived
            or session.visibility not in ("private", "shared") or session.surface != "web"
            or pin.get("root_turn_id") != turn.id or pin.get("session_id") != session.id
            or pin.get("actor_id") != actor.id or pin.get("graph_id") != admission.graph_id
            or pin.get("graph_revision") != admission.revision
            or pin.get("graph_revision_digest") != admission.revision_digest
            or pin.get("manifest_digest") != admission.manifest_digest
            or pin.get("root_deadline") != admission.deadline
            or self.manifest_digest(definition, admission.routes, serialized=admission.manifest) != admission.manifest_digest
            or deadline.tzinfo is None
        ):
            raise PermissionError("The original terminal delivery admission changed.")
        choices = pin.get("choices")
        gates = [node for node in definition.nodes if isinstance(node, EvidenceGateNode) and node.delivery is not None]
        if not isinstance(choices, list) or len(choices) != len(gates):
            raise PermissionError("The terminal delivery choices changed.")
        for gate, choice in zip(gates, choices, strict=True):
            delivery = gate.delivery
            assert delivery is not None
            try:
                retained_delivery = TerminalGateDelivery.model_validate(choice.get("delivery")) if isinstance(choice, dict) else None
            except ValueError:
                retained_delivery = None
            if (not isinstance(choice, dict) or choice.get("gate_id") != gate.id
                    or retained_delivery != delivery):
                raise PermissionError("The terminal delivery choice changed.")
        return turn, admission, definition, pin

    async def lock_terminal_delivery_pin(
        self, db: AsyncSession, root_turn_id: str,
    ) -> tuple[AgentGraphAdmission, AgentGraphDefinition, dict[str, Any]]:
        """Lock the original run and recheck live write authority."""
        await self.lock_selection(db)
        await self.lock_run(db, root_turn_id)
        turn, admission, definition, pin = await self.read_terminal_delivery_pin(db, root_turn_id)
        actor = await db.get(User, turn.actor_id)
        if actor is None:
            raise PermissionError("The delivery requester is unavailable.")
        deadline = datetime.fromisoformat(admission.deadline)
        if datetime.now(UTC) >= deadline:
            raise PermissionError("The original terminal delivery authority expired.")
        self.require_access(await db.get(AgentGraphDraft, admission.graph_id), actor)
        product = await self.database._saved_product_grant(db, turn)
        await self.database._check_product_turn(db, turn, product)
        session = await db.get(Session, turn.session_id)
        assert session is not None
        shared = session.visibility == "shared"
        grants = await self.database.resolve_grants(
            db, turn.actor_id, json.loads(turn.connections), shared_session=shared, surface="web",
        )
        for choice in pin["choices"]:
            gate = definition.node(choice["gate_id"])
            assert isinstance(gate, EvidenceGateNode) and gate.delivery is not None
            delivery = gate.delivery
            self.require_access(await db.get(AgentGraphDraft, delivery.process_id), actor)
            if any(grant.id == delivery.grant_id for grant in grants):
                raise PermissionError("The terminal delivery grant entered the preparation graph.")
            grant = await self.terminal_delivery_grant(db, turn.actor_id, delivery, shared=shared)
            resolved_revision = delivery.process_revision
            if definition.executor is not None:
                resolved_revision = choice.get("process_revision")
                if resolved_revision != admission.revision or delivery.process_id != admission.graph_id:
                    raise PermissionError("The embedded executor revision changed.")
            elif delivery.follow_latest:
                resolved_revision = choice.get("process_revision")
                current = await self.current(db, delivery.process_id)
                if (not isinstance(resolved_revision, int) or isinstance(resolved_revision, bool)
                        or current is None or current.revision != resolved_revision):
                    raise PermissionError("The terminal delivery revision changed.")
            revision = await self.executable(
                db, GraphReference(id=delivery.process_id, revision=resolved_revision), trusted=True,
            )
            target = _persisted_manifest(revision.definition)
            if definition.executor is not None:
                if revision.digest != admission.revision_digest or target.executor != definition.executor:
                    raise PermissionError("The embedded executor changed.")
                target = self.terminal_executor_projection(target)
                self.validate_pinned(target, actor)
            self.validate_terminal_delivery_target(target, delivery.grant_id)
            if (
                choice.get("grant_revision") != grant.revision
                or choice.get("process_digest") != revision.digest
            ):
                raise PermissionError("The terminal delivery target authority changed.")
            deadline = min(deadline, delivery.deadline)
        if datetime.now(UTC) >= deadline:
            raise PermissionError("The terminal delivery authority expired.")
        return admission, definition, pin

    async def allocate_terminal_delivery(self, root_turn_id: str) -> str | None:
        """Allocate one read-only native goal for a retained terminal approval."""
        from .acceptance_contracts import DeliveryAcceptancePolicy, StructuredReviewPolicy
        from .agent_graph_artifacts import approved_gate_version
        from .agent_graph_delivery_plan import approved_delivery_plan, approved_delivery_text
        from .agent_graph_rework import final_gate_visit
        from .contracts import NewSession
        from .goal_contracts import EngineeringGoalTerms
        from .goal_models import Goal
        from .models import ProductTurnAuthority

        async with self.database.sessions.begin() as db:
            admission, definition, pin = await self.lock_terminal_delivery_pin(db, root_turn_id)
            root = await db.get(Turn, root_turn_id)
            assert root is not None
            actor = await db.get(User, root.actor_id)
            assert actor is not None
            locked_actor = await db.scalar(update(User).where(
                User.id == actor.id, User.enabled.is_(True), User.auth_version == pin["actor_auth_version"],
            ).values(auth_version=User.auth_version).returning(User.id))
            locked_session = await db.scalar(update(Session).where(
                Session.id == root.session_id, Session.owner_id == actor.id,
                Session.deleted.is_(False), Session.archived.is_(False),
                Session.visibility.in_(("private", "shared")), Session.surface == "web",
                Session.active_turn == root.id, Session.status == "saving",
            ).values(revision=Session.revision + 1).returning(Session.id))
            await db.refresh(root)
            if (locked_actor is None or locked_session is None or root.status != "saving"
                    or root.result_accepted is not True):
                raise PermissionError("The original requester or session changed.")
            product_binding = await db.get(ProductTurnAuthority, root.id)
            if product_binding is not None and product_binding.delegation_id is not None:
                raise PermissionError("A machine delegation cannot authorize terminal delivery.")
            admission, definition, pin = await self.lock_terminal_delivery_pin(db, root_turn_id)
            eligible = []
            for gate in definition.nodes:
                if not isinstance(gate, EvidenceGateNode) or gate.delivery is None:
                    continue
                visit = await final_gate_visit(db, self.database, definition, root.id, gate.id)
                if visit is None:
                    continue
                if not visit.output or not visit.output_digest:
                    raise PermissionError("The terminal gate receipt is incomplete.")
                try:
                    raw = self.database.security.unseal(visit.output)
                    result = NodeResult.model_validate_json(raw)
                except (InvalidToken, ValueError):
                    raise PermissionError("The terminal gate receipt is invalid.") from None
                if persisted_content_digest(raw) != visit.output_digest:
                    raise PermissionError("The terminal gate receipt changed.")
                if result.outcome != gate.success_outcome:
                    continue
                if [edge.target_node_id for edge in definition.edges
                    if edge.source_node_id == gate.id and edge.on_outcome == result.outcome] != [None]:
                    raise PermissionError("The approved gate is not terminal.")
                scope = RunScope(root.session_id, root.id, actor.id, root.model, graph=self.pin(admission, gate, visit.ordinal))
                subject = await approved_gate_version(db, self.database, scope, definition, gate)
                eligible.append((gate, subject))
            if len(eligible) > 1:
                raise PermissionError("More than one terminal delivery was approved.")
            if not eligible:
                return None
            gate, subject = eligible[0]
            if definition.executor is not None:
                from .agent_graph_delivery_return import verify_return_step

                await verify_return_step(db, self.database, root, definition, gate)
            delivery = gate.delivery
            assert delivery is not None
            declaration = next(item for item in definition.artifact_outputs if item.id == delivery.artifact_id)
            value = subject.values[delivery.artifact_id]
            if declaration.type != "text":
                raise PermissionError("Terminal delivery requires a text plan.")
            if definition.executor is not None:
                statement = subject.criteria.get("graph_outputs", {}).get("statement")
                if statement is None:
                    raise PermissionError("The approved delivery statement is unavailable.")
                plan = approved_delivery_plan(value, delivery.project_id, delivery.target_ref, statement=statement)
                objective, project_id, target_branch = plan.objective, plan.project_id, plan.target_branch
            else:
                objective = approved_delivery_text(value)
                project_id, target_branch = delivery.project_id, delivery.target_ref
                if project_id is None or target_branch is None:
                    raise PermissionError("A static delivery requires an explicit target.")
            identity = f"graph-terminal-delivery:{root.id}"
            existing = await db.scalar(select(Event).where(Event.identity == identity))
            proof = {
                "root_turn_id": root.id, "gate_id": gate.id, "version": subject.digest,
                "artifact_id": delivery.artifact_id, "artifact_digest": subject.artifact_digests[delivery.artifact_id],
            }
            if existing is not None:
                try:
                    receipt = json.loads(self.database.security.unseal(existing.content))
                except (InvalidToken, ValueError):
                    raise PermissionError("The terminal delivery receipt is invalid.") from None
                if not isinstance(receipt, dict):
                    raise PermissionError("The terminal delivery receipt is invalid.")
                child = await db.get(Turn, receipt.get("child_turn_id"))
                goal = await db.get(Goal, receipt.get("child_session_id"))
                child_event = await db.scalar(select(Event).where(
                    Event.identity == f"graph-terminal-delivery-child:{receipt.get('child_turn_id')}",
                ))
                try:
                    child_identity = json.loads(self.database.security.unseal(child_event.content)) if child_event else None
                except (InvalidToken, ValueError):
                    raise PermissionError("The terminal delivery child identity is invalid.") from None
                if (existing.kind != "graph_terminal_delivery" or existing.turn_id != root.id
                        or existing.session_id != root.session_id or receipt.get("proof") != proof
                        or child is None or goal is None or child.session_id != goal.session_id
                        or goal.source_turn_id not in {child.id, root.id} or goal.owner_id != actor.id
                        or child_event is None or child_event.kind != "graph_terminal_delivery_child"
                        or (child_event.session_id, child_event.turn_id) != (child.session_id, child.id)
                        or child_identity != {"root_turn_id": root.id, "child_session_id": child.session_id,
                                              "child_turn_id": child.id}):
                    raise PermissionError("The terminal delivery receipt conflicts with its child.")
                return child.id
            product = await self.database._saved_product_grant(db, root)
            if product is not None:
                cast(Any, actor).product_grant = product
            session = await db.get(Session, root.session_id)
            assert session is not None
            grant = await self.terminal_delivery_grant(db, actor.id, delivery, shared=session.visibility == "shared")
            choice = next(choice for choice in pin["choices"] if choice["gate_id"] == gate.id)
            if grant.revision != choice["grant_revision"]:
                raise PermissionError("The terminal delivery grant changed before child admission.")
            resolved_revision = choice["process_revision"] if delivery.follow_latest else delivery.process_revision
            target = await self.executable(db, GraphReference(id=delivery.process_id, revision=resolved_revision), trusted=True)
            target_definition = _persisted_manifest(target.definition)
            if definition.executor is not None:
                if target.digest != admission.revision_digest or target_definition.executor != definition.executor:
                    raise PermissionError("The embedded executor changed before child admission.")
                target_definition = self.terminal_executor_projection(target_definition)
            session = await self.database.create_session(actor, NewSession(title="Approved delivery", visibility="private"), db=db)
            await db.flush()
            policy = DeliveryAcceptancePolicy(
                grant_id=delivery.grant_id, project_id=project_id, target_branch=target_branch,
                sonar_project=delivery.sonar_project,
                external_decision=delivery.external_decision, structured_review=StructuredReviewPolicy(),
            )
            terms = EngineeringGoalTerms(
                version=1, allowed_targets=(f"grant:{delivery.grant_id}",), allowed_effects=("read", "write", "publish"),
                deadline=delivery.deadline, acceptance_phase="source", acceptance_policy=policy,
            )
            _, child = await self.database.goals.start(
                db, actor, session, None, objective=objective,
                model=target_definition.record_model(self.database.settings.default_model), grants=[grant],
                terms=terms, budget=None, request_key=f"terminal-delivery:{root.id}",
                graph=GraphReference(id=delivery.process_id, revision=resolved_revision),
                source_turn_id=root.id,
                trusted_graph=True,
            )
            db.add(Event(
                session_id=root.session_id, turn_id=root.id, kind="graph_terminal_delivery", identity=identity,
                content=self.database.security.seal(json.dumps({
                    "proof": proof, "child_session_id": session.id, "child_turn_id": child.id,
                }, sort_keys=True, separators=(",", ":"))),
            ))
            db.add(Event(
                session_id=session.id, turn_id=child.id, kind="graph_terminal_delivery_child",
                identity=f"graph-terminal-delivery-child:{child.id}",
                content=self.database.security.seal(json.dumps({
                    "root_turn_id": root.id, "child_session_id": session.id, "child_turn_id": child.id,
                }, sort_keys=True, separators=(",", ":"))),
            ))
            await db.flush()
            return child.id

    async def admit(
        self,
        db: AsyncSession,
        turn: Turn,
        revision: AgentGraphPublicationRow,
        manifest: AgentGraphDefinition,
        *,
        grants: list[Grant] | None = None,
        context: ExecutionContext | None = None,
        entry_node_id: str | None = None,
        web_launch: bool = False,
        trusted: bool = False,
        require_entry_connection: bool = False,
        _settlement_entry: bool = False,
    ) -> GraphCapabilityAdmission:
        from .agent_graph_predicates import validate_predicate

        self.validate_execution_support(manifest)
        await self.lock_selection(db)
        draft = await db.get(AgentGraphDraft, revision.graph_id)
        draft_definition = _persisted_manifest(draft.definition) if draft is not None else None
        if (manifest.retired or draft_definition is None or draft_definition.retired
                or (not trusted and (manifest.internal or draft_definition.internal))):
            raise HTTPException(422, "This graph is not available for admission.")
        entry = manifest.entry_node_id if entry_node_id is None else entry_node_id
        if _settlement_entry:
            from .youtrack_settlement_trigger import settlement_node

            node = settlement_node(manifest)
            if node is None or node.id != entry:
                raise HTTPException(422, "The settlement entry is not authorized by this graph.")
        elif not manifest.can_start_at(entry):
            raise HTTPException(422, "The admitted entry step is not declared by this graph revision.")
        for node in manifest.nodes:
            if isinstance(node, ConditionNode):
                validate_predicate(node.predicate)
        actor = await db.get(User, turn.actor_id)
        if actor is None or not actor.enabled:
            raise PermissionError("The graph requires its admitted requester.")
        self.require_access(draft, actor)
        closure = await self.compile_admission(db, actor, manifest, entry)
        for dependency in closure.dependencies:
            self.validate_execution_support(AgentGraphDefinition.model_validate(dependency.definition), nested=True)
        capability = await self.admit_capabilities(
            db, turn, manifest, closure, grants=grants, context=context, entry_node_id=entry,
            require_entry_connection=require_entry_connection,
        )
        routes = self.route_pins(manifest)
        db.add(
            AgentGraphAdmission(
                turn_id=turn.id,
                root_turn_id=turn.id,
                graph_id=revision.graph_id,
                revision=revision.revision,
                revision_digest=revision.digest,
                manifest=manifest.model_dump_json(),
                routes=routes,
                manifest_digest=self.manifest_digest(manifest, routes),
                deadline=(
                    datetime.fromisoformat(turn.created_at)
                    + timedelta(seconds=manifest.limits.deadline_seconds)
                ).isoformat(),
            )
        )
        await db.flush()
        await self.pin_terminal_delivery(
            db, turn, manifest, grants=grants or [], context=context, web_launch=web_launch,
        )
        await self.retain_admitted(db, revision)
        await self.retain_fixed_pins(db, manifest, reachable=manifest.reachable_nodes(entry))
        for dependency in closure.dependencies:
            child = AgentGraphDefinition.model_validate(dependency.definition)
            await self.retain_fixed_pins(
                db, child, reachable=child.reachable_nodes(child.entry_node_id),
            )
        for dependency in closure.dependencies:
            db.add(
                AgentGraphClosure(
                    turn_id=turn.id,
                    graph_id=dependency.graph.id,
                    revision=dependency.graph.revision,
                    revision_digest=dependency.revision_digest,
                    definition_digest=dependency.definition_digest,
                    depth=dependency.depth,
                    definition=json.dumps(dependency.definition, sort_keys=True, separators=(",", ":")),
                    routes=json.dumps(dependency.routes, sort_keys=True, separators=(",", ":")),
                    closure_digest=closure.digest,
                )
            )
        db.add(AgentGraphRun(turn_id=turn.id, node_id=entry, visit=1))
        await db.flush()
        await self._new_visit(db, turn.id, entry, 1)
        # Only the admission transaction may establish a new root envelope.
        db.info.setdefault("graph_new_roots", {})[turn.id] = db.sync_session.get_transaction()
        return capability

    async def dialog_definitions(
        self, db: AsyncSession, actor: User, revision: AgentGraphPublicationRow, manifest: AgentGraphDefinition,
    ) -> list[AgentGraphDefinition]:
        """Only chat-reachable nodes can contribute a connection to a chat launch."""
        if revision.graph_id != manifest.id:
            raise HTTPException(409, "The process revision does not match its definition.")
        closure = await self.compile_admission(db, actor, manifest, manifest.entry_node_id)
        definitions = [manifest, *(AgentGraphDefinition.model_validate(dep.definition) for dep in closure.dependencies)]
        result = []
        for definition in definitions:
            reached = definition.reachable_nodes(definition.entry_node_id)
            result.append(definition.model_copy(update={"nodes": tuple(n for n in definition.nodes if n.id in reached)}))
        return result

    async def compile_admission(
        self,
        db: AsyncSession,
        actor: User,
        manifest: AgentGraphDefinition,
        entry: str,
        *,
        authoring: bool = False,
    ) -> PinnedGraphClosure:
        """Resolve bounded child mappings for admission or exact authored pins."""
        dependencies: dict[tuple[str, int], PinnedGraphDependency] = {}
        definitions: dict[tuple[str, int], AgentGraphDefinition] = {}
        descendants: dict[tuple[str, int], tuple[int, set[str]]] = {}

        async def resolved(node: SubworkflowNode) -> GraphReference:
            if node.revision is not None:
                return GraphReference(id=node.graph_id, revision=node.revision)
            selected = await self.selected(db)
            if selected is None or selected.id != node.graph_id:
                raise HTTPException(
                    422, "A subworkflow without a revision needs this graph's selected default revision."
                )
            return selected

        async def walk(
            definition: AgentGraphDefinition, path: tuple[str, ...], depth: int, start: str | None,
        ) -> tuple[int, set[str]]:
            reached = definition.reachable_nodes(start) if start is not None else {node.id for node in definition.nodes}
            height = 0
            graph_ids: set[str] = set()
            for node in definition.nodes:
                if not isinstance(node, SubworkflowNode) or node.id not in reached:
                    continue
                if authoring and node.revision is None:
                    continue
                if node.graph_id in path:
                    raise HTTPException(422, "Pinned subworkflows cannot reference themselves recursively.")
                if depth > SUBWORKFLOW_MAX_DEPTH:
                    raise HTTPException(422, "Pinned subworkflows exceed the dependency depth limit.")
                reference = await resolved(node)
                key = (reference.id, reference.revision)
                child = definitions.get(key)
                if child is None:
                    if len(definitions) >= SUBWORKFLOW_MAX_DEPENDENCIES:
                        raise HTTPException(422, "Pinned subworkflows exceed the distinct dependency limit.")
                    draft = await self.subworkflow_draft(db, reference, actor)
                    publication = await self.retained(db, reference)
                    if (draft.published_revision is not None
                            and not await self.issue_scope_available(db, publication, draft)):
                        raise HTTPException(422, "A pinned subworkflow revision is not available for new runs; select an available revision.")
                    child = AgentGraphDefinition.model_validate_json(publication.definition)
                    if child.require_youtrack_issue:
                        raise HTTPException(422, "Issue-scoped graphs cannot be used as subworkflows.")
                    self.validate_execution_support(child, nested=True)
                    self.validate_pinned(child, actor)
                    self._reject_child_waits(child)
                    routes = json.loads(self.route_pins(child))
                    dependencies[key] = PinnedGraphDependency(
                        graph=reference,
                        revision_digest=publication.digest,
                        definition_digest=persisted_content_digest(publication.definition),
                        depth=depth,
                        definition=json.loads(publication.definition),
                        routes=routes,
                    )
                    definitions[key] = child
                    descendants[key] = await walk(child, path + (node.graph_id,), depth + 1, child.entry_node_id)
                child_height, child_ids = descendants[key]
                if child_ids.intersection(path):
                    raise HTTPException(422, "Pinned subworkflows cannot reference themselves recursively.")
                if depth + child_height > SUBWORKFLOW_MAX_DEPTH:
                    raise HTTPException(422, "Pinned subworkflows exceed the dependency depth limit.")
                height = max(height, 1 + child_height)
                graph_ids.add(node.graph_id)
                graph_ids.update(child_ids)
                self._validate_subworkflow_node(node, child)
            return height, graph_ids
        await walk(manifest, (manifest.id,), 1, None if authoring else entry)
        if len(dependencies) > SUBWORKFLOW_MAX_DEPENDENCIES:
            raise HTTPException(422, "Pinned subworkflows exceed the distinct dependency limit.")
        self._validate_connector_bindings([manifest, *definitions.values()])
        ordered = tuple(sorted(dependencies.values(), key=lambda item: (item.graph.id, item.graph.revision)))
        closure = PinnedGraphClosure(digest=_closure_digest(ordered), dependencies=ordered)
        if closure.total_content > SUBWORKFLOW_MAX_CLOSURE_BYTES:
            raise HTTPException(422, "Pinned subworkflow content exceeds the admitted bound.")
        return closure

    def _reject_child_waits(self, definition: AgentGraphDefinition) -> None:
        """A child cannot defer to the root turn's wait or answer mechanism."""
        for node in definition.nodes:
            if isinstance(node, WaitNode):
                raise HTTPException(422, "Subworkflows cannot contain wait nodes in a child.")
            if isinstance(node, SubworkflowNode):
                self._validate_subworkflow_static(node)

    def _validate_subworkflow_static(self, node: SubworkflowNode) -> None:
        for edge_id in node.terminal_maps:
            if not edge_id:
                raise HTTPException(422, "Subworkflow terminal mappings require child edge identities.")

    def _validate_subworkflow_node(self, node: SubworkflowNode, child: AgentGraphDefinition) -> None:
        """Bind one authored mapping to the exact pinned child revision."""
        self._validate_subworkflow_static(node)
        terminals = {edge.id: edge for edge in child.edges if edge.target_node_id is None}
        if set(node.terminal_maps) != set(terminals):
            raise HTTPException(422, "Subworkflow terminal mappings must cover every pinned child terminal edge.")
        for edge_id, mapping in node.terminal_maps.items():
            if not mapping.outputs:
                continue
            source = child.node(terminals[edge_id].source_node_id)
            if not set(mapping.outputs) <= set(source.outputs):
                raise HTTPException(
                    422, "A subworkflow mapping selects an output the pinned child does not declare."
                )
        required = {
            binding.key
            for item in child.nodes
            for binding in item.inputs.values()
            if binding.kind == "input"
        }
        provided = set(node.inputs)
        if node.fan_out is not None:
            provided.add(node.fan_out.item_key)
            if node.fan_out.index_key:
                provided.add(node.fan_out.index_key)
        if not required <= provided:
            raise HTTPException(422, "A subworkflow must bind every required child input.")
        if SUBWORKFLOW_REWORK_INPUT in required:
            raise HTTPException(422, "A child input key is reserved for bounded rework.")


    @staticmethod
    def manifest_digest(manifest: AgentGraphDefinition, routes: str, *, serialized: str | bytes | None = None) -> str:
        if serialized is not None:
            value = _persisted_object(serialized)
            if _validate_manifest(value) != manifest:
                raise ValueError("The serialized graph does not match its typed manifest.")
        else:
            value = manifest.model_dump(mode="json")
        return _manifest_digest(value, _persisted_object(routes))

    def _model_routes(self, node: AgentNode | DecisionNode) -> tuple[InferenceRoute, ...]:
        return tuple(self.database.settings.route_for(item.model) for item in self._model_selections(node))

    @staticmethod
    def _route_pin(routes: tuple[InferenceRoute, ...]) -> tuple[object, ...]:
        primary, *alternates = routes
        if not alternates:
            return primary.authority_identity
        return (primary.authority_identity, *(route.authority_identity for route in alternates))

    def route_pins(self, manifest: AgentGraphDefinition) -> str:
        pins: dict[str, Any] = {}
        for node in manifest.nodes:
            if isinstance(node, AgentNode | DecisionNode):
                pins[node.id] = self._route_pin(self._model_routes(node))
            else:
                pins[node.id] = None
        return json.dumps(pins, sort_keys=True, separators=(",", ":"))

    async def steering_identity(self, db: AsyncSession, turn_id: str) -> tuple | None:
        """Root compatibility for immediate input, Send now and actual dispatch."""
        admitted = await db.get(AgentGraphAdmission, turn_id)
        if admitted is None:
            return None
        manifest = _persisted_manifest(admitted.manifest)
        if self.manifest_digest(manifest, admitted.routes, serialized=admitted.manifest) != admitted.manifest_digest:
            return None
        # The admission retains the exact admitted bytes; a later publication
        # of the same graph must not change this run's steering identity.
        try:
            current_routes = self.route_pins(manifest)
        except (ValueError, PermissionError):
            return None  # An unavailable route cannot authorize steering.
        if current_routes != admitted.routes:
            return None
        from .agent_graph_instance import admitted_parameters

        values = await admitted_parameters(self.database, db, admitted.root_turn_id) if manifest.parameters else {}
        return admitted.graph_id, admitted.revision, admitted.revision_digest, admitted.manifest_digest, values

    async def compatible_steering(self, db: AsyncSession, parent_id: str, turn_id: str) -> bool:
        if await self._has_issue_scope(db, parent_id) or await self._has_issue_scope(db, turn_id):
            return False
        parent = await self.steering_identity(db, parent_id)
        return parent is not None and parent == await self.steering_identity(db, turn_id)

    async def _has_issue_scope(self, db: AsyncSession, turn_id: str) -> bool:
        admission = await db.get(AgentGraphAdmission, turn_id)
        root_id = admission.root_turn_id if admission is not None else turn_id
        root = await db.scalar(select(AgentGraphAuthority).where(
            AgentGraphAuthority.root_turn_id == root_id, AgentGraphAuthority.parent_id.is_(None),
        ))
        if root is None:
            return False
        try:
            return GraphAuthorityPolicy.model_validate_json(root.policy).youtrack_issue is not None
        except ValueError:
            return True

    async def matches_request(self, db: AsyncSession, turn_id: str, revision: AgentGraphPublicationRow,
                              manifest: AgentGraphDefinition, parameters: LaunchParameters | None = None) -> bool:
        if await self._has_issue_scope(db, turn_id):
            return False
        identity = await self.steering_identity(db, turn_id)
        if (identity is None or identity[:3] != (revision.graph_id, revision.revision, revision.digest)
                or identity[4] != (parameters or {})):
            return False
        admitted = await db.get(AgentGraphAdmission, turn_id)
        return admitted is not None and _persisted_manifest(admitted.manifest) == manifest

    async def _new_visit(
        self,
        db: AsyncSession,
        turn_id: str,
        node_id: str,
        ordinal: int,
        *,
        lineage_turn_id: str | None = None,
        invocation_id: str | None = None,
        authority_id: str | None = None,
    ) -> None:
        db.add(AgentGraphVisit(
            turn_id=turn_id, node_id=node_id, ordinal=ordinal,
            invocation_id=invocation_id, authority_id=authority_id,
        ))
        lineage = lineage_turn_id or turn_id
        turn = await db.get(Turn, lineage)
        if turn is None:
            raise PermissionError("Graph lineage requires an admitted task turn.")
        db.add(
            Event(
                session_id=turn.session_id,
                turn_id=lineage,
                kind="graph_visit",
                identity=f"graph_visit:{lineage}:{ordinal}",
                content=self.database.security.seal({"run_id": f"{lineage}:visit:{ordinal}"}),
            )
        )

    async def binding(
        self, db: AsyncSession, turn_id: str, *, invocation_id: str | None = None,
        root_visit: int | None = None, dispatch_receipt: bool = False,
        allow_settled: bool = False,
    ) -> tuple[GraphBinding, GraphNode]:
        admission, definition, _routes = await self.definition_for(db, turn_id, invocation_id=invocation_id)
        binding, node, _run, _visit = await self._bind_visit(
            db, admission, definition, invocation_id=invocation_id, root_visit=root_visit,
            dispatch_receipt=dispatch_receipt, allow_settled=allow_settled,
        )
        return binding, node

    async def _bind_visit(
        self, db: AsyncSession, admission: AgentGraphAdmission, definition: AgentGraphDefinition, *,
        invocation_id: str | None, root_visit: int | None, dispatch_receipt: bool, allow_settled: bool,
    ) -> tuple[GraphBinding, GraphNode, AgentGraphRun, AgentGraphVisit | None]:
        if invocation_id is not None and root_visit is not None:
            raise PermissionError("A child invocation cannot bind a root graph visit.")
        if invocation_id is None:
            if root_visit is None:
                run = await db.get(AgentGraphRun, admission.root_turn_id)
                if run is None:
                    raise PermissionError("The task has no admitted agent graph.")
                node = definition.node(run.node_id)
                return self.pin(admission, node, run.visit), node, run, None
            return await self._root_visit_binding(
                db, admission, definition, root_visit, dispatch_receipt=dispatch_receipt,
                allow_settled=allow_settled,
            )
        invocation = await self._invocation(db, admission.root_turn_id, invocation_id)
        closure = await self.pinned_closure(db, admission.root_turn_id)
        dependency = closure.dependency(GraphReference(id=invocation.graph_id, revision=invocation.revision))
        run = await db.get(AgentGraphRun, admission.root_turn_id)
        visit = await db.get(AgentGraphVisit, (admission.root_turn_id, invocation.cursor))
        if run is None:
            raise PermissionError("The task has no admitted agent graph.")
        if visit is None or visit.invocation_id != invocation.id:
            raise PermissionError("The child invocation cursor is unavailable.")
        node = definition.node(visit.node_id)
        binding = self.pin_invocation(admission, dependency, invocation, node, visit.ordinal)
        return binding, node, run, visit

    async def connector_result_node(self, db: AsyncSession, scope: RunScope) -> GraphNode:
        """Bind an already-dispatched result without requiring dispatch eligibility again."""
        graph = scope.graph
        if graph is None:
            raise PermissionError("The connector result has no admitted visit.")
        admission, definition, _routes = await self.definition_for(db, scope.turn_id, invocation_id=graph.invocation_id)
        if admission.root_turn_id != graph.run_id:
            raise PermissionError("The connector result does not bind its admitted graph.")
        visit = await db.get(AgentGraphVisit, (graph.run_id, graph.visit))
        if visit is None or visit.invocation_id != graph.invocation_id:
            raise PermissionError("The connector result does not bind its immutable graph visit.")
        try:
            node = definition.node(visit.node_id)
        except StopIteration:
            raise PermissionError("The connector result does not bind its immutable graph visit.") from None
        if graph.invocation_id is None:
            binding = self.pin(admission, node, visit.ordinal)
        else:
            invocation = await self._invocation(db, graph.run_id, graph.invocation_id)
            binding = await self._pinned_invocation_binding(db, admission, invocation, node, visit.ordinal)
        if binding != graph:
            raise PermissionError("The connector result does not bind its immutable graph visit.")
        return node

    async def _pinned_invocation_binding(
        self, db: AsyncSession, admission: AgentGraphAdmission,
        invocation: AgentGraphInvocation, node: GraphNode, ordinal: int,
    ) -> GraphBinding:
        closure = await self.pinned_closure(db, admission.root_turn_id)
        dependency = closure.dependency(GraphReference(id=invocation.graph_id, revision=invocation.revision))
        return self.pin_invocation(admission, dependency, invocation, node, ordinal)

    async def _root_visit_binding(
        self, db: AsyncSession, admission: AgentGraphAdmission,
        definition: AgentGraphDefinition, ordinal: int, *,
        dispatch_receipt: bool,
        allow_settled: bool = False,
    ) -> tuple[GraphBinding, GraphNode, AgentGraphRun, AgentGraphVisit]:
        """Bind one dispatcher-created root visit; a settled receipt is read-only."""
        if ordinal < 1 or ordinal > definition.limits.visits:
            raise PermissionError("The root graph visit ordinal is outside the admitted limits.")
        # Await the receipt before loading the mutable cursor rows so the
        # returned rows remain live for authorization's own checks.
        receipt = await db.scalar(select(Event).where(
            Event.identity == f"graph_visit:{admission.root_turn_id}:{ordinal}",
            Event.turn_id == admission.root_turn_id,
            Event.kind == "graph_visit",
        ))
        run = await db.get(AgentGraphRun, admission.root_turn_id)
        visit = await db.get(AgentGraphVisit, (admission.root_turn_id, ordinal))
        if run is None:
            raise PermissionError("The task has no admitted agent graph.")
        if visit is None:
            raise PermissionError("The root graph visit is unavailable.")
        if visit.invocation_id is not None:
            raise PermissionError("The root graph visit belongs to a child invocation.")
        if dispatch_receipt and ordinal == 1 and any(need.node_id == visit.node_id for need in definition.needs):
            raise PermissionError("The entry step has no completed producers for its dependencies.")
        settled = visit.output is not None or visit.output_digest is not None
        if not (allow_settled and settled):
            if ordinal < run.visit:
                raise PermissionError("The root graph cursor advanced past this visit.")
            if run.state != "active":
                raise PermissionError("The root graph is no longer active.")
            if settled:
                raise PermissionError("The root graph visit is closed.")
        if receipt is None:
            if dispatch_receipt:
                raise PermissionError("The root graph visit has no dispatcher receipt.")
        else:
            try:
                admitted = json.loads(self.database.security.unseal(receipt.content))
            except (ValueError, InvalidToken):
                raise PermissionError("The root graph visit receipt is corrupt.") from None
            if admitted.get("run_id") != f"{admission.root_turn_id}:visit:{ordinal}":
                raise PermissionError("The root graph visit receipt does not bind this run.")
        try:
            node = definition.node(visit.node_id)
        except StopIteration:
            raise PermissionError("The root graph visit has an unknown node.") from None
        return self.pin(admission, node, ordinal), node, run, visit

    @staticmethod
    def pin_invocation(
        admission: AgentGraphAdmission,
        dependency: PinnedGraphDependency,
        invocation: AgentGraphInvocation,
        node: GraphNode,
        visit: int,
    ) -> GraphBinding:
        definition = AgentGraphDefinition.model_validate(dependency.definition)
        if definition.node(node.id) != node:
            raise PermissionError("The child graph node does not match its pinned dependency.")
        raw_node = next(item for item in dependency.definition["nodes"] if item["id"] == node.id)
        return GraphBinding(
            run_id=admission.root_turn_id,
            graph=dependency.graph,
            revision_digest=dependency.revision_digest,
            manifest_digest=admission.manifest_digest,
            node_id=node.id,
            selection=getattr(node, "selection", None),
            visit=visit,
            policy_digest=_persisted_digest(json.dumps(raw_node)),
            context_tokens=node.limits.context_tokens,
            invocation_id=invocation.id,
        )

    @staticmethod
    def pin(admission: AgentGraphAdmission, node: GraphNode, visit: int) -> GraphBinding:
        raw = _persisted_object(admission.manifest)
        definition = AgentGraphDefinition.model_validate(raw)
        if definition.node(node.id) != node:
            raise PermissionError("The graph node does not match the admitted manifest.")
        raw_node = next(item for item in raw["nodes"] if item["id"] == node.id)
        selection = getattr(node, "selection", None)
        return GraphBinding(
            run_id=admission.root_turn_id,
            graph=GraphReference(id=admission.graph_id, revision=admission.revision),
            revision_digest=admission.revision_digest,
            manifest_digest=admission.manifest_digest,
            node_id=node.id,
            selection=selection,
            visit=visit,
            policy_digest=_persisted_digest(json.dumps(raw_node)),
            context_tokens=node.limits.context_tokens,
        )

    async def pinned_closure(self, db: AsyncSession, turn_id: str) -> PinnedGraphClosure:
        """Read the closure retained at the original root admission, never defaults."""
        admission = await db.get(AgentGraphAdmission, turn_id)
        if admission is None:
            raise PermissionError("The task has no admitted agent graph.")
        rows = list((await db.scalars(
            select(AgentGraphClosure)
            .where(AgentGraphClosure.turn_id == admission.root_turn_id)
            .order_by(AgentGraphClosure.graph_id, AgentGraphClosure.revision)
        )).all())
        if not rows:
            return PinnedGraphClosure(digest=_closure_digest(()), dependencies=())
        if len({row.closure_digest for row in rows}) != 1:
            raise PermissionError("The retained subworkflow closure is inconsistent.")
        dependencies = tuple(
            PinnedGraphDependency(
                graph=GraphReference(id=row.graph_id, revision=row.revision),
                revision_digest=row.revision_digest,
                definition_digest=row.definition_digest,
                depth=row.depth,
                definition=_persisted_object(row.definition),
                routes=_persisted_object(row.routes),
            )
            for row in rows
        )
        closure = PinnedGraphClosure(digest=rows[0].closure_digest, dependencies=dependencies)
        if _closure_digest(dependencies) != closure.digest:
            raise PermissionError("The retained subworkflow closure changed.")
        return closure

    async def _invocation(self, db: AsyncSession, root: str, invocation_id: str) -> AgentGraphInvocation:
        row = await db.get(AgentGraphInvocation, invocation_id)
        if row is None or row.root_turn_id != root:
            raise PermissionError("Unknown subworkflow invocation.")
        return row

    async def definition_for(
        self, db: AsyncSession, turn_id: str, *, invocation_id: str | None = None,
    ) -> tuple[AgentGraphAdmission, AgentGraphDefinition, dict[str, Any]]:
        """Resolve the invocation-local manifest; authority stays on the root admission."""
        admission = await db.get(AgentGraphAdmission, turn_id)
        if admission is None:
            raise PermissionError("The task has no admitted agent graph.")
        if invocation_id is None:
            definition, routes = _admitted_manifest(admission)
            self.validate_execution_support(definition)
            return admission, definition, routes
        invocation = await self._invocation(db, admission.root_turn_id, invocation_id)
        # A host-owned child session keeps the original root admission; its
        # pinned closure lives under that root, never under the child turn.
        closure = await self.pinned_closure(db, admission.root_turn_id)
        try:
            dependency = closure.dependency(
                GraphReference(id=invocation.graph_id, revision=invocation.revision),
            )
        except ValueError:
            raise PermissionError("The invocation is not part of the retained closure.") from None
        definition = AgentGraphDefinition.model_validate(dependency.definition)
        self.validate_execution_support(definition, nested=True)
        return admission, definition, dependency.routes

    async def pinned_for_node(self, db: AsyncSession, turn_id: str, node: SubworkflowNode) -> PinnedGraphDependency:
        closure = await self.pinned_closure(db, turn_id)
        if node.revision is not None:
            reference = GraphReference(id=node.graph_id, revision=node.revision)
        else:
            matches = [item for item in closure.dependencies if item.graph.id == node.graph_id]
            if len(matches) != 1:
                raise PermissionError("A revisionless subworkflow has no unique retained pin.")
            return matches[0]
        try:
            return closure.dependency(reference)
        except ValueError:
            raise PermissionError("This admitted run has no pinned subworkflow closure.") from None

    async def require_invocation(
        self, db: AsyncSession, turn_id: str, invocation_id: str,
    ) -> tuple[AgentGraphInvocation, SubworkflowPlan, GraphNode]:
        """Execution stays closed without a retained plan and invocation record."""
        admission, definition, _routes = await self.definition_for(db, turn_id, invocation_id=invocation_id)
        invocation = await self._invocation(db, admission.root_turn_id, invocation_id)
        caller = await db.get(AgentGraphVisit, (admission.root_turn_id, invocation.parent_visit))
        if caller is None or caller.plan is None:
            raise PermissionError("The child invocation has no retained caller plan.")
        encoded = self.database.security.unseal(caller.plan)
        if (caller.plan_fingerprint is None
                or hashlib.sha256(encoded).hexdigest() != caller.plan_fingerprint):
            raise PermissionError("The retained subworkflow plan failed integrity verification.")
        plan = SubworkflowPlan.model_validate_json(encoded)
        item_ordinal, attempt = self.subworkflow_slot_parts(invocation.item_ordinal)
        plan_item = next(
            (item for item in plan.items if item.ordinal == item_ordinal), None,
        )
        if plan_item is None:
            raise PermissionError("The child invocation is not part of its caller's retained plan.")
        expected_id = self.subworkflow_invocation_identity(
            admission.root_turn_id, caller.ordinal, caller.node_id, item_ordinal, attempt,
        )
        if invocation.id != expected_id:
            raise PermissionError("The child invocation identity does not match its retained plan.")
        caller_definition = (await self.definition_for(
            db, turn_id, invocation_id=caller.invocation_id,
        ))[1]
        caller_node = caller_definition.node(caller.node_id)
        if not isinstance(caller_node, SubworkflowNode):
            raise PermissionError("The child invocation was not dispatched by a subworkflow.")
        if not attempt < caller_node.max_attempts:
            raise PermissionError("The child invocation attempt is outside the admitted limit.")
        visit = await db.get(AgentGraphVisit, (admission.root_turn_id, invocation.cursor))
        if visit is None or visit.invocation_id != invocation.id:
            raise PermissionError("The child invocation cursor is unavailable.")
        return invocation, plan, definition.node(visit.node_id)

    @staticmethod
    def child_prompt(node: GraphNode, inputs: dict[str, Any]) -> str:
        """Only authored instructions plus explicitly resolved node inputs."""
        instructions = getattr(node, "instructions", "") or ""
        if not inputs:
            return instructions
        return (instructions + "\n\nPinned subworkflow inputs:\n"
                + json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False)).strip()

    async def node_prompt(
        self, db: AsyncSession, scope: RunScope, definition: AgentGraphDefinition, node: GraphNode,
    ) -> str:
        """Root nodes read the admitted prompt; children never do."""
        if scope.graph is None:
            raise PermissionError("Missing graph binding.")
        if scope.graph.invocation_id is None and isinstance(node, DecisionNode):
            from .agent_graph_evidence import (
                decider_gate,
                decision_state,
                is_evidence_decider,
                subject_version,
            )

            if is_evidence_decider(definition, node.id):
                gate = decider_gate(definition, node.id)
                version = await subject_version(db, self.database, scope, definition, gate)
                return decision_state(version)
        if scope.graph.invocation_id is None:
            turn_id = scope.graph.run_id if isinstance(node, (DecisionNode, EvidenceGateNode)) else scope.turn_id
            turn = await db.get(Turn, turn_id)
            return self.database.security.unseal(turn.prompt).decode() if turn and turn.prompt else ""
        invocation, _plan, current = await self.require_invocation(
            db, scope.turn_id, scope.graph.invocation_id,
        )
        if current.id != node.id:
            raise PermissionError("The invocation cursor changed before input resolution.")
        return self.child_prompt(node, self.invocation_inputs(invocation))

    def invocation_inputs(self, invocation: AgentGraphInvocation) -> dict[str, Any]:
        try:
            value = _persisted_object(self.database.security.unseal(invocation.inputs))
        except InvalidToken:
            raise PermissionError("The child invocation inputs are corrupt.") from None
        try:
            encoded = self._canonical_inputs(value)
        except ValueError:
            raise PermissionError("The child invocation inputs are corrupt.") from None
        if hashlib.sha256(encoded.encode()).hexdigest() != invocation.input_fingerprint:
            raise PermissionError("The child invocation inputs failed integrity verification.")
        return value

    async def root_input_values(
        self, db: AsyncSession, run_id: str, definition: AgentGraphDefinition, keys: set[str],
    ) -> dict[str, Any]:
        """Resolve the same admitted root inputs for visits and terminal contracts."""
        if not keys - {"prompt"}:
            return {}
        parameters = tuple(parameter for parameter in definition.parameters if parameter.key in keys)
        admitted: dict[str, Any] = {}
        try:
            if parameters:
                from .agent_graph_instance import admitted_parameters

                recorded = await admitted_parameters(self.database, db, run_id)
                # Defaults are resolved at admission. An omitted key is not evidence.
                present = tuple(parameter for parameter in parameters if parameter.key in recorded)
                bound = definition.model_copy(update={"parameters": present})
                admitted = resolve_launch_parameters(bound, {p.key: recorded[p.key] for p in present})
            incoming = await self.webhook_inputs(db, run_id)
            return merge_launch_parameter_inputs(incoming, admitted)
        except GraphParameterRefusal as error:
            raise PermissionError("The admitted launch parameters are invalid.") from error

    async def resolve_node_inputs(
        self, db: AsyncSession, scope: RunScope, node: GraphNode, context_data: dict[str, Any],
        definition: AgentGraphDefinition,
    ) -> dict[str, Any]:
        """Named inputs come from their admitted source, never parsed from the prompt."""
        prompt = await self.node_prompt(db, scope, definition, node)
        root = scope.graph is not None and scope.graph.invocation_id is None
        incoming: dict[str, Any] = {}
        if root:
            assert scope.graph is not None
            incoming = await self.root_input_values(
                db, scope.graph.run_id, definition,
                {binding.key for binding in node.inputs.values() if binding.kind == "input"},
            )
        if definition.uses_dag:
            from .agent_graph_artifacts import resolve_needs

            handoffs = await resolve_needs(db, self.database, scope, node, definition)
            context_data = {}
            for output in definition.artifact_outputs:
                if output.id in handoffs:
                    context_data.setdefault(output.node_id, {})[output.id] = handoffs[output.id]
            if root:
                resolved = self.resolve_inputs(node, context_data, prompt, definition, incoming)
                if handoffs:
                    if "graph_outputs" in resolved:
                        raise PermissionError("The graph output input key is reserved.")
                    resolved["graph_outputs"] = handoffs
                return resolved
        if scope.graph is None or scope.graph.invocation_id is None:
            resolved = self.resolve_inputs(node, context_data, prompt, definition, incoming)
            if definition.needs:
                from .agent_graph_artifacts import resolve_needs

                handoffs = await resolve_needs(db, self.database, scope, node, definition)
                if handoffs:
                    if "graph_outputs" in resolved:
                        raise PermissionError("The graph output input key is reserved.")
                    resolved["graph_outputs"] = handoffs
            return resolved
        invocation = await self._invocation(db, scope.graph.run_id, scope.graph.invocation_id)
        provided = self.invocation_inputs(invocation)
        resolved: dict[str, Any] = {}
        for key, binding in getattr(node, "inputs", {}).items():
            if binding.kind == "input":
                if binding.key not in provided:
                    raise PermissionError("A pinned child input is unavailable.")
                resolved[key] = provided[binding.key]
            else:
                resolved[key] = self._resolve_binding(binding, context_data, definition)
        if definition.needs:
            from .agent_graph_artifacts import resolve_needs

            handoffs = await resolve_needs(db, self.database, scope, node, definition)
            if handoffs:
                if "graph_outputs" in resolved:
                    raise PermissionError("The graph output input key is reserved.")
                resolved["graph_outputs"] = handoffs
        from .agent_graph_predicates import validate_json_value

        validate_json_value(resolved)
        return resolved

    async def _require_serial_ancestry(self, db: AsyncSession, scope: RunScope, node: SubworkflowNode) -> None:
        """Shared mutable workspace must be serialized through every ancestor."""
        if node.workspace != "shared_serial":
            return
        if node.fan_out is not None and node.fan_out.max_concurrency != 1:
            raise HTTPException(422, "A shared workspace subworkflow must run one child at a time.")
        binding = scope.graph
        assert binding is not None
        current = binding.invocation_id
        while current is not None:
            invocation = await self._invocation(db, binding.run_id, current)
            caller = await db.get(AgentGraphVisit, (binding.run_id, invocation.parent_visit))
            if caller is None:
                raise PermissionError("The shared workspace ancestry is unavailable.")
            caller_definition = (await self.definition_for(
                db, scope.turn_id, invocation_id=caller.invocation_id,
            ))[1]
            caller_node = caller_definition.node(caller.node_id)
            if isinstance(caller_node, SubworkflowNode) and caller_node.fan_out is not None and (
                caller_node.fan_out.max_concurrency > 1 or caller_node.workspace != "shared_serial"
            ):
                raise HTTPException(422, "A parallel ancestor cannot share one mutable workspace.")
            current = caller.invocation_id

    async def _next_ordinal(self, db: AsyncSession, root: str) -> int:
        """Allocate under the root lock; never reuse the root cursor as a counter."""
        highest = await db.scalar(
            select(func.max(AgentGraphVisit.ordinal)).where(AgentGraphVisit.turn_id == root),
        )
        return int(highest or 0) + 1

    async def validate_dag_artifacts(self, db: AsyncSession, definition: AgentGraphDefinition,
                                     visit: AgentGraphVisit, result: NodeResult,
                                     objects: ObjectStore) -> None:
        from .agent_graph_artifacts import require_file_provenance

        for item in definition.artifact_outputs:
            if item.node_id != visit.node_id or item.id not in result.data:
                continue
            value = result.data[item.id]
            if item.type == "text" and not isinstance(value, str):
                raise PermissionError("A declared text artifact is invalid.")
            if item.type == "file":
                artifact = await require_file_provenance(
                    db, self.database, run_id=visit.turn_id, visit=visit,
                    result=result, artifact_id=value,
                )
                try:
                    content = await objects.get(artifact.digest)
                except (ValueError, OSError, InvalidToken):
                    raise PermissionError("The file artifact object is unavailable.") from None
                if hashlib.sha256(content).hexdigest() != artifact.content_hash or len(content) != artifact.size:
                    raise PermissionError("The file artifact object failed integrity verification.")

    async def frontier(self, turn_id: str, objects: ObjectStore):
        from .agent_graph_plan import visit_readiness
        from .agent_graph_rework import apply_ready, descendants, history
        from .graph_frontier import GraphFrontier

        async with self.database.sessions.begin() as db:
            admission = await db.get(AgentGraphAdmission, turn_id)
            if admission is None:
                raise PermissionError("The root graph admission is unavailable.")
            definition, _ = _admitted_manifest(admission)
            if definition.uses_dag and admission.root_turn_id != turn_id:
                raise PermissionError("The root graph admission is unavailable.")
            run = await self.lock_run(db, admission.root_turn_id)
            if not definition.uses_dag:
                # An answer turn keeps the cursor of its original serial run.
                if run.state != "active":
                    raise PermissionError("The root graph is no longer active.")
                return GraphFrontier(ready_visits=(), status="serial")
            self.validate_execution_support(definition)
            if run.state not in {"active", "completed", "blocked"}:
                raise PermissionError("The root graph is no longer active.")
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise PermissionError("The root turn is unavailable.")
            root_id = self.root_authority_identity(turn_id)
            authority = await db.get(AgentGraphAuthority, root_id)
            if (authority is None or authority.root_turn_id != turn_id or authority.parent_id is not None
                    or authority.manifest_digest != admission.manifest_digest):
                raise PermissionError("The DAG root authority is unavailable.")
            try:
                root_policy = GraphAuthorityPolicy.model_validate_json(authority.policy)
            except ValueError:
                raise PermissionError("The DAG root authority is invalid.") from None
            if datetime.now(UTC) >= min(root_policy.deadline, datetime.fromisoformat(admission.deadline)):
                raise GraphBudgetExceeded("The DAG root deadline is exhausted.")
            original = list((await db.scalars(select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == turn_id, AgentGraphVisit.invocation_id.is_(None),
            ).order_by(AgentGraphVisit.ordinal))).all())
            rework = await history(db, self.database, turn_id, definition)
            if run.state == "active":
                rework = await apply_ready(db, self.database, turn_id, definition, original, rework)
            visits = rework.active(definition, original)
            by_node = {visit.node_id: visit for visit in visits}
            if (not original or original[0].ordinal != 1 or not definition.can_start_at(original[0].node_id)
                    or len(by_node) != len(visits)):
                raise PermissionError("The DAG visit identities are invalid.")
            markers = rework.markers(definition)
            waiting = rework.waiting(definition)
            held = {node for item in waiting for node in descendants(definition, item.source)}
            activated = {original[0].node_id} | {
                item.source for item in rework.applied if markers.get(item.source) == item
            }
            completed = {}
            produced = set()
            for visit in visits:
                try:
                    node = definition.node(visit.node_id)
                except StopIteration:
                    raise PermissionError("The graph visit has an unknown node.") from None
                if visit.output is None and visit.output_digest is None:
                    continue
                if not visit.output or not visit.output_digest:
                    raise PermissionError("The graph output receipt is incomplete.")
                try:
                    raw = self.database.security.unseal(visit.output)
                    result = NodeResult.model_validate_json(raw)
                except (ValueError, InvalidToken):
                    raise PermissionError("The graph output receipt is corrupt.") from None
                if _persisted_digest(raw) != visit.output_digest or result.outcome not in node.outcomes:
                    raise PermissionError("The graph output receipt failed verification.")
                await self.validate_dag_artifacts(db, definition, visit, result, objects)
                completed[visit.node_id] = result.outcome
                produced.update(item.id for item in definition.artifact_outputs
                                if item.node_id == visit.node_id and item.id in result.data)
                activated.update(edge.target_node_id for edge in definition.edges
                                 if edge.source_node_id == visit.node_id and edge.on_outcome == result.outcome
                                 and edge.target_node_id is not None)
            if not by_node.keys() <= activated:
                raise PermissionError("The DAG contains a visit outside the admitted branch.")
            pending = []
            ready = []
            for node in definition.nodes:
                if node.id not in activated or node.id in completed:
                    continue
                if node.id in held and node.id not in by_node:
                    continue
                check = visit_readiness(definition, node.id, outcomes=completed, artifacts=produced)
                if check.state == "wait":
                    pending.append((node.id, check.waits))
                    continue
                if node.id in by_node:
                    ready.append(by_node[node.id].ordinal)
                    continue
                if sum(visit.node_id == node.id for visit in original) >= node.limits.visits:
                    raise GraphBudgetExceeded(f"The finite visit allowance for '{node.id}' is exhausted.")
                count, transitions = await self.consumption(db, turn_id)
                if (count >= min(definition.limits.visits, root_policy.visits)
                        or transitions >= min(definition.limits.transitions, root_policy.transitions)):
                    raise GraphBudgetExceeded("The finite graph visit or transition allowance is exhausted.")
                ordinal = await self._next_ordinal(db, turn_id)
                await self._new_visit(db, turn_id, node.id, ordinal)
                await db.flush()
                ready.append(ordinal)
            if run.state != "active" and ready:
                raise PermissionError("A terminal graph retains an open visit.")
            if ready:
                return GraphFrontier(ready_visits=tuple(sorted(ready)), status="active")
            unreviewed = sorted({item.gate for item in rework.applied} - completed.keys())
            if waiting or unreviewed:
                reason = "Rework did not reach its evidence gate: " + ", ".join(
                    unreviewed or sorted({item.gate for item in waiting}),
                )
                run.state = "blocked"
                return GraphFrontier(ready_visits=(), status="blocked", reason=reason)
            if pending:
                reason = "Unmet needs: " + "; ".join(
                    f"{node} <- {', '.join(wait.source_node_id for wait in waits)}" for node, waits in pending
                )
                run.state = "blocked"
                return GraphFrontier(ready_visits=(), status="blocked", reason=reason)
            run.state = "completed"
            return GraphFrontier(ready_visits=(), status="completed")

    async def settled_terminal_visits(self, db: AsyncSession, turn_id: str, definition: AgentGraphDefinition):
        """Verify active settled root visits in the caller’s transaction."""
        from .agent_graph_rework import history

        visits = list((await db.scalars(select(AgentGraphVisit).where(
            AgentGraphVisit.turn_id == turn_id,
            AgentGraphVisit.invocation_id.is_(None),
        ).order_by(AgentGraphVisit.ordinal))).all())
        rework = await history(db, self.database, turn_id, definition)
        visits = rework.active(definition, visits)
        terminal = []
        for visit in visits:
            if visit.output_digest is None:
                raise PermissionError("The completed graph retains an open visit.")
            if visit.output is None or visit.conversation_ref is None:
                raise PermissionError("A settled terminal receipt is incomplete.")
            try:
                raw = self.database.security.unseal(visit.output)
                output = NodeResult.model_validate_json(raw)
            except (ValueError, InvalidToken):
                raise PermissionError("A settled terminal receipt is corrupt.") from None
            if _persisted_digest(raw) != visit.output_digest:
                raise PermissionError("A settled terminal receipt failed verification.")
            try:
                node = definition.node(visit.node_id)
            except StopIteration:
                raise PermissionError("The graph visit has an unknown node.") from None
            if output.outcome not in node.outcomes:
                raise PermissionError("The terminal outcome is undeclared.")
            selected = [
                edge for edge in definition.edges
                if edge.source_node_id == node.id and edge.on_outcome == output.outcome
            ]
            if not selected or any(edge.target_node_id is not None for edge in selected):
                continue
            terminal.append((node, visit, output))
        return terminal, rework

    async def terminal_receipts(self, turn_id: str, objects: ObjectStore) -> tuple:
        """Read every settled terminal root visit; this never advances or writes."""
        from .graph_frontier import GraphTerminalReceipt

        async with self.database.sessions() as db:
            admission = await db.get(AgentGraphAdmission, turn_id)
            if admission is None or admission.root_turn_id != turn_id:
                raise PermissionError("The root graph admission is unavailable.")
            definition, _ = _admitted_manifest(admission)
            if not definition.uses_dag:
                raise PermissionError("A serial admission has no DAG terminal receipt.")
            run = await db.get(AgentGraphRun, turn_id)
            if run is None or run.state != "completed":
                raise PermissionError("The root graph has no completed terminal receipt.")
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise PermissionError("The root turn is unavailable.")
            terminal, rework = await self.settled_terminal_visits(db, turn_id, definition)
            receipts = []
            for node, visit, output in terminal:
                await self.validate_dag_artifacts(db, definition, visit, output, objects)
                try:
                    conversation = (await objects.get(visit.conversation_ref)).decode()
                except (ValueError, OSError, InvalidToken):
                    raise PermissionError("The terminal conversation is unavailable.") from None
                parsed = ConversationTypeAdapter.validate_json(conversation)
                if visit.authority_id is not None:
                    from .agent_graph_evidence_session import evidence_session

                    if await evidence_session(db, self.database, visit) is not None:
                        conversation = ConversationTypeAdapter.dump_json(replace(
                            parsed, messages=[ModelResponse(parts=[TextPart(output.summary)])],
                        )).decode()
                feedback = None
                if isinstance(node, EvidenceGateNode) and output.outcome == node.blocked_outcome:
                    feedback = next(
                        (item["reason"] for item in output.data.get("reasons", ())
                         if item["code"] == "changes_requested"),
                        None,
                    )
                    if (feedback is not None and node.rework is not None
                            and rework.used_attempts(node.id) >= node.rework.max_attempts - 1):
                        feedback = "The rework attempt limit was reached.\n\n" + feedback
                receipts.append(GraphTerminalReceipt(
                    ordinal=visit.ordinal,
                    label=node.label,
                    binding=self.pin(admission, node, visit.ordinal),
                    output=output,
                    conversation=conversation,
                    feedback=feedback,
                ))
            order = {node.id: index for index, node in enumerate(definition.nodes)}
            receipts.sort(key=lambda item: (order[item.binding.node_id], item.ordinal))
            return tuple(receipts)

    async def consumption(self, db: AsyncSession, root: str, invocation_id: str | None = None) -> tuple[int, int]:
        """Per-invocation local counts; root totals include every invocation."""
        settled = func.count(AgentGraphVisit.output_digest)
        if invocation_id is None:
            root_transitions = select(AgentGraphRun.transitions).where(
                AgentGraphRun.turn_id == root,
            ).scalar_subquery()
            transitions = settled.filter(AgentGraphVisit.invocation_id.is_not(None)) + func.coalesce(root_transitions, 0)
        else:
            transitions = settled
        query = select(func.count(), transitions).where(AgentGraphVisit.turn_id == root)
        if invocation_id is not None:
            query = query.where(AgentGraphVisit.invocation_id == invocation_id)
        visits, used = (await db.execute(query)).one()
        return int(visits), int(used)

    @staticmethod
    def subworkflow_slot(item_ordinal: int, attempt: int) -> int:
        """One existing-column slot per item and attempt; attempt zero keeps its ordinal."""
        if not 0 <= item_ordinal < SUBWORKFLOW_MAX_ITEMS:
            raise PermissionError("The subworkflow item ordinal is outside the admitted bound.")
        if not 0 <= attempt < SUBWORKFLOW_MAX_ATTEMPTS:
            raise PermissionError("The subworkflow attempt is outside the admitted bound.")
        return item_ordinal if attempt == 0 else attempt * SUBWORKFLOW_MAX_ITEMS + item_ordinal

    @staticmethod
    def subworkflow_slot_parts(slot: int) -> tuple[int, int]:
        """Recover the authored item ordinal and attempt from one physical slot."""
        if not 0 <= slot < SUBWORKFLOW_MAX_ATTEMPTS * SUBWORKFLOW_MAX_ITEMS:
            raise PermissionError("The subworkflow slot is outside the admitted bound.")
        return slot % SUBWORKFLOW_MAX_ITEMS, slot // SUBWORKFLOW_MAX_ITEMS

    @staticmethod
    def subworkflow_invocation_identity(
        root_turn_id: str, parent_visit: int, node_id: str, item_ordinal: int, attempt: int,
    ) -> str:
        """One stable child identity; the first attempt keeps its original id."""
        suffix = f"{item_ordinal}" if attempt == 0 else f"{item_ordinal}|{attempt}"
        return hashlib.sha256(
            f"{root_turn_id}|{parent_visit}|{node_id}|{suffix}".encode(),
        ).hexdigest()

    async def subworkflow_draft(self, db: AsyncSession, reference: GraphReference, actor: User) -> AgentGraphDraft:
        draft = await db.get(AgentGraphDraft, reference.id, populate_existing=True)
        self.require_access(draft, actor)
        if draft is None or _persisted_manifest(draft.definition).retired:
            raise HTTPException(422, "An archived process cannot run as a subworkflow.")
        return draft

    async def authorize_subworkflow_dispatch(self, db: AsyncSession, scope: RunScope, graph: GraphReference) -> None:
        actor = await db.get(User, scope.actor_id)
        if actor is None:
            raise PermissionError("The subworkflow requester is unavailable.")
        await self.subworkflow_draft(db, graph, actor)

    async def plan_subworkflow(self, scope: RunScope) -> SubworkflowPlan:
        """Freeze the caller visit's bounded child identities exactly once."""
        if scope.graph is None:
            raise PermissionError("Missing graph binding.")
        async with self.database.sessions.begin() as db:
            await self.lock_selection(db)
            admission, definition, _routes = await self.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            await self.database.authorize_scope(scope, db=db)
            node = await self.authorize(db, scope)
            if not isinstance(node, SubworkflowNode):
                raise PermissionError("The active graph node is not a subworkflow.")
            await self.lock_run(db, scope.graph.run_id)
            visit = await db.get(AgentGraphVisit, (scope.graph.run_id, scope.graph.visit))
            if visit is None or visit.node_id != node.id:
                raise PermissionError("The subworkflow visit is unavailable.")
            dependency = await self.pinned_for_node(db, scope.turn_id, node)
            child = AgentGraphDefinition.model_validate(dependency.definition)
            closure = await self.pinned_closure(db, scope.turn_id)
            footprint = self._subtree_footprint(
                closure, dependency, await self.capability_report(db, scope.turn_id),
            )
            await self._require_serial_ancestry(db, scope, node)
            if node.workspace == "none" and any(isinstance(item, WorkspaceNode) for item in child.nodes):
                raise HTTPException(422, "A workspace-free subworkflow cannot run child workspace commands.")
            context_data = await self.previous_outputs(db, scope.graph, definition)
            items = self._subworkflow_items(node, context_data, definition)
            parent_policy = await self.authorize_authority(db, scope) if scope.authority_id else None
            # The child graph deadline starts at its first dispatch, not admission.
            deadline = min(
                datetime.fromisoformat(admission.deadline),
                datetime.fromisoformat(visit.started_at) + timedelta(seconds=node.limits.deadline_seconds),
                datetime.now(UTC) + timedelta(seconds=child.limits.deadline_seconds),
            )
            if parent_policy is not None:
                deadline = min(deadline, parent_policy.deadline)
            digests = [
                [ordinal, self._canonical_inputs(values)]
                for ordinal, values in enumerate(items)
            ]
            digest = hashlib.sha256(json.dumps(
                [node.id, visit.ordinal, dependency.graph.id, dependency.graph.revision, digests],
                sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
            ).encode()).hexdigest()
            if visit.plan is not None:
                retained = SubworkflowPlan.model_validate_json(self.database.security.unseal(visit.plan))
                if retained.digest != digest or visit.plan_fingerprint != hashlib.sha256(
                    retained.model_dump_json().encode(),
                ).hexdigest():
                    raise PermissionError("This subworkflow visit already retains a different plan.")
                return retained
            if parent_policy is None:
                raise PermissionError("Subworkflow children require the retained root authority envelope.")
            await self.authorize_subworkflow_dispatch(db, scope, dependency.graph)
            plans: list[SubworkflowInvocationPlan] = []
            for ordinal, values in enumerate(items):
                invocation_id = self.subworkflow_invocation_identity(
                    scope.graph.run_id, visit.ordinal, node.id, ordinal, 0,
                )
                fingerprint = hashlib.sha256(self._canonical_inputs(values).encode()).hexdigest()
                prior = await db.get(AgentGraphInvocation, invocation_id)
                if prior is not None:
                    if (prior.parent_visit != visit.ordinal or prior.node_id != node.id
                            or prior.item_ordinal != ordinal
                            or prior.input_fingerprint != fingerprint
                            or prior.graph_id != dependency.graph.id or prior.revision != dependency.graph.revision):
                        raise PermissionError("This child invocation already retains different inputs.")
                    authority_id = prior.authority_id
                    child_visit = prior.cursor
                else:
                    requested = self._narrowed_policy(
                        parent_policy, footprint, deadline, child.limits,
                    )
                    authority = await self.narrow_authority(
                        db, scope, f"subworkflow/{node.id}/{invocation_id}", requested,
                    )
                    authority_id = authority.id
                    child_visit = await self._next_ordinal(db, scope.graph.run_id)
                    db.add(AgentGraphInvocation(
                        id=invocation_id, root_turn_id=scope.graph.run_id, parent_visit=visit.ordinal,
                        node_id=node.id, item_ordinal=ordinal, graph_id=dependency.graph.id,
                        revision=dependency.graph.revision, authority_id=authority_id,
                        inputs=self.database.security.seal(self._canonical_inputs(values)),
                        input_fingerprint=fingerprint, deadline=deadline.isoformat(),
                        cursor=child_visit, state="queued",
                    ))
                    await db.flush()
                    await self._new_visit(
                        db, scope.graph.run_id, child.entry_node_id, child_visit,
                        lineage_turn_id=scope.turn_id, invocation_id=invocation_id,
                        authority_id=authority_id,
                    )
                plans.append(SubworkflowInvocationPlan(
                    invocation_id=invocation_id, ordinal=ordinal, inputs=values,
                    input_fingerprint=fingerprint, authority_id=authority_id,
                    visit=child_visit, deadline=deadline,
                ))
            plan = SubworkflowPlan(
                digest=digest, node_id=node.id, visit=visit.ordinal, graph=dependency.graph,
                dependency_digest=dependency.definition_digest,
                item_key=node.fan_out.item_key if node.fan_out else None,
                index_key=node.fan_out.index_key if node.fan_out else None,
                max_concurrency=node.fan_out.max_concurrency if node.fan_out else 1,
                on_error=node.on_error, workspace=node.workspace, deadline=deadline, items=tuple(plans),
            )
            encoded = plan.model_dump_json()
            visit.plan = self.database.security.seal(encoded)
            visit.plan_fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
            await db.flush()
            return plan

    @staticmethod
    def _canonical_inputs(value: Any) -> str:
        from .agent_graph_predicates import validate_json_value

        validate_json_value(value)
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)

    def _subworkflow_items(
        self, node: SubworkflowNode, context_data: dict[str, Any], definition: AgentGraphDefinition,
    ) -> list[dict[str, Any]]:
        fixed = {
            key: self._resolve_binding(binding, context_data, definition)
            for key, binding in node.inputs.items()
        }
        if node.fan_out is None:
            return [fixed]
        values = self._resolve_binding(node.fan_out.items, context_data, definition)
        if not isinstance(values, list):
            raise PermissionError("Subworkflow fan-out items must be an ordered JSON list.")
        if len(values) > node.fan_out.max_items:
            raise GraphBudgetExceeded("The bounded fan-out item allowance is exhausted.")
        items = []
        for index, value in enumerate(values):
            resolved = {**fixed, node.fan_out.item_key: value}
            if node.fan_out.index_key:
                resolved[node.fan_out.index_key] = index
            items.append(resolved)
        return items

    @staticmethod
    def _resolve_binding(
        binding: Any, context_data: dict[str, Any], definition: AgentGraphDefinition,
    ) -> Any:
        if binding.kind == "literal":
            return binding.value
        if binding.kind == "input":
            raise PermissionError("A subworkflow cannot inherit implicit root inputs.")
        if binding.kind == "exclusive_reference":
            selected = [source for source in binding.sources if source.node_id in context_data]
            if not selected:
                raise ValueError("An exclusive graph output reference has no settled source.")
            if len(selected) != 1:
                raise ValueError("An exclusive graph output reference has multiple settled sources.")
            binding = selected[0]
        try:
            source_node = definition.node(binding.node_id)
        except StopIteration:
            raise ValueError("Unknown graph output reference.") from None
        if binding.field not in source_node.outputs:
            raise ValueError("Undeclared graph output reference.")
        source = context_data.get(binding.node_id)
        if source is None:
            raise ValueError("Graph output reference is unavailable.")
        if binding.field not in source:
            from .agent_graph_predicates import PredicateMissing

            raise PredicateMissing("The declared graph output is missing.")
        return source[binding.field]

    def _narrowed_policy(
        self, parent: GraphAuthorityPolicy, footprint: tuple[set[str], set[str], set[str]],
        deadline: datetime, limits: GraphLimits,
    ) -> GraphAuthorityPolicy:
        required_models, required_tools, required_grants = footprint
        if not required_models <= set(parent.models):
            raise HTTPException(403, "A pinned child requires a model outside the root authority.")
        if not required_tools <= set(parent.tools) or not required_grants <= set(parent.grants):
            raise HTTPException(403, "A pinned child requires an operation outside the root authority.")
        permitted = tuple(sorted(required_tools & set(parent.tools)))
        # Sibling item authorities share the caller's remaining allowance; the
        # child graph's own limits stay invocation-local.
        return GraphAuthorityPolicy(
            models=tuple(sorted(required_models & set(parent.models))),
            tools=permitted,
            capability_pins=tuple(pin for pin in parent.capability_pins if pin.operation in permitted),
            grants=tuple(sorted(required_grants & set(parent.grants))),
            youtrack_issue=parent.youtrack_issue,
            deadline=min(deadline, parent.deadline),
            visits=parent.visits,
            transitions=parent.transitions,
            model_steps=parent.model_steps,
            inference_requests=parent.inference_requests,
            tool_calls=parent.tool_calls,
            output_bytes=limits.retained_output_bytes(parent.output_bytes),
        )

    def _closure_dependency(
        self, closure: PinnedGraphClosure, node: SubworkflowNode,
    ) -> PinnedGraphDependency:
        if node.revision is not None:
            return closure.dependency(GraphReference(id=node.graph_id, revision=node.revision))
        matches = [item for item in closure.dependencies if item.graph.id == node.graph_id]
        if len(matches) != 1:
            raise PermissionError("A revisionless subworkflow has no unique retained pin.")
        return matches[0]

    def _subtree_footprint(
        self, closure: PinnedGraphClosure, root: PinnedGraphDependency,
        capability: GraphCapabilityAdmission | None = None,
    ) -> tuple[set[str], set[str], set[str]]:
        """Every model, tool and grant the pinned child subtree may demand."""
        models: set[str] = set()
        tools: set[str] = set()
        grants: set[str] = set()
        seen: set[tuple[str, int]] = set()
        stack = [root]
        while stack:
            dependency = stack.pop()
            key = (dependency.graph.id, dependency.graph.revision)
            if key in seen:
                continue
            seen.add(key)
            definition = AgentGraphDefinition.model_validate(dependency.definition)
            child_models, child_tools = self._manifest_footprint(definition)
            models |= child_models
            tools |= child_tools
            for candidate in definition.nodes:
                if isinstance(candidate, DeterministicNode):
                    grants.add(candidate.grant_id)
                elif isinstance(candidate, SubworkflowNode):
                    stack.append(self._closure_dependency(closure, candidate))
        if capability is not None:
            tools |= {
                state.operation for state in capability.capabilities
                if state.kind == "connector" and state.admissible
                and (state.graph_id, state.revision) in seen
            }
            # The root authority already excludes these admitted optional
            # missing tools. Apply the same retained decision to child scopes.
            tools.difference_update(capability.blocked_operations)
        return models, tools, grants

    async def settle_invocation(self, scope: RunScope, invocation_id: str) -> SubworkflowItemResult:
        """Read the retained terminal receipt; settlement happened with the last visit."""
        if scope.graph is None:
            raise PermissionError("Missing graph binding.")
        async with self.database.sessions() as db:
            invocation = await self._invocation(db, scope.graph.run_id, invocation_id)
            return self.invocation_result(invocation)

    def invocation_result(self, invocation: AgentGraphInvocation) -> SubworkflowItemResult:
        data = self._sealed_invocation_payload(invocation)
        ordinal, attempt = self.subworkflow_slot_parts(invocation.item_ordinal)
        return SubworkflowItemResult(
            ordinal=ordinal,
            attempt=attempt,
            state=invocation.state,  # type: ignore[arg-type]
            mapped_data=data.get("mapped_data") or {},
            error_code=data.get("error_code", invocation.error_code),
        )

    def _sealed_invocation_payload(self, invocation: AgentGraphInvocation) -> dict[str, Any]:
        if (invocation.state not in {"succeeded", "failed", "cancelled"}
                or invocation.result is None or invocation.result_digest is None):
            raise PermissionError("The child invocation has no terminal receipt.")

        try:
            raw = self.database.security.unseal(invocation.result)
        except InvalidToken:
            raise PermissionError("The child invocation receipt is corrupt.") from None
        if persisted_content_digest(raw) != invocation.result_digest:
            raise PermissionError("The child invocation receipt failed integrity verification.")
        data = _persisted_object(raw)
        if "state" in data and data["state"] != invocation.state:
            raise PermissionError("The child invocation state does not match its sealed receipt.")
        if "terminal_edge" in data and data["terminal_edge"] != invocation.terminal_edge:
            raise PermissionError("The child invocation edge does not match its sealed receipt.")
        return data

    @staticmethod
    def root_authority_identity(run_id: str) -> str:
        return hashlib.sha256(f"graph-authority/root/{run_id}".encode()).hexdigest()

    async def _retained_visit_binding(
        self, db: AsyncSession, scope: RunScope, visit: AgentGraphVisit,
        node: GraphNode,
    ) -> None:
        """One read-only binding for a settled visit; never live cursor or mutation."""
        if (scope.graph is None or scope.authority_id is None
                or visit.node_id != node.id or scope.graph.visit != visit.ordinal):
            raise PermissionError("The settled visit belongs to another graph scope.")
        invocation_id = scope.graph.invocation_id
        admission = await db.get(AgentGraphAdmission, scope.turn_id)
        if (
            admission is None or admission.turn_id != scope.turn_id
            or admission.root_turn_id != scope.graph.run_id
            or visit.turn_id != admission.root_turn_id
            or visit.invocation_id != invocation_id
        ):
            raise PermissionError("The settled visit does not bind its admission.")
        turn = await db.get(Turn, scope.turn_id)
        session = await db.get(Session, scope.session_id)
        authority = await db.get(AgentGraphAuthority, scope.authority_id)
        if (
            turn is None or session is None or authority is None
            or turn.actor_id != scope.actor_id or turn.session_id != scope.session_id
            or (session.visibility == "private" and session.owner_id != scope.actor_id)
            or authority.root_turn_id != admission.root_turn_id
            or authority.manifest_digest != admission.manifest_digest
            or await self._authority_scope_digest(db, scope) != authority.scope_digest
        ):
            raise PermissionError("The settled visit requester or authority changed.")
        if invocation_id is None:
            # Ordinary root visits have no child authority on their visit row.
            if (scope.turn_id != visit.turn_id or scope.authority_id != self.root_authority_identity(visit.turn_id)
                    or authority.parent_id is not None or authority.child_key != "root"):
                raise PermissionError("The settled visit does not bind its root authority.")
            expected = self.pin(admission, node, visit.ordinal)
        else:
            invocation = await self._invocation(db, visit.turn_id, invocation_id)
            if invocation.authority_id != scope.authority_id or visit.authority_id != scope.authority_id:
                raise PermissionError("The settled invocation is unavailable.")
            expected = await self._pinned_invocation_binding(
                db, admission, invocation, node, visit.ordinal,
            )
        if scope.graph != expected or (expected.selection is not None and scope.model != expected.selection.model):
            raise PermissionError("The completion scope does not bind its immutable graph visit.")

    @staticmethod
    def _subworkflow_terminal_identity(visit: AgentGraphVisit) -> str:
        return f"{SUBWORKFLOW_TERMINAL_EVENT}:{visit.turn_id}:{visit.ordinal}"

    def _subworkflow_terminal_receipt(self, row: Event, visit: AgentGraphVisit) -> SubworkflowTerminalReceipt:
        try:
            receipt = SubworkflowTerminalReceipt.model_validate_json(self.database.security.unseal(row.content))
        except (InvalidToken, ValueError):
            raise PermissionError("The retained subworkflow terminal receipt is invalid.") from None
        if (row.kind != SUBWORKFLOW_TERMINAL_EVENT or row.turn_id != visit.turn_id
                or row.identity != self._subworkflow_terminal_identity(visit)
                or receipt.run_id != visit.turn_id or receipt.visit != visit.ordinal
                or receipt.plan_fingerprint != visit.plan_fingerprint
                or (visit.output_digest is not None and receipt.output_digest != visit.output_digest)):
            raise PermissionError("The subworkflow terminal receipt does not bind this visit.")
        return receipt

    async def join_subworkflow(self, scope: RunScope) -> SubworkflowJoin:
        """Ordered, all-settled join of one caller visit's retained invocations."""
        if scope.graph is None:
            raise PermissionError("Missing graph binding.")
        async with self.database.sessions.begin() as db:
            key = (scope.graph.run_id, scope.graph.visit)
            visit = await db.get(AgentGraphVisit, key)
            if visit is None or visit.output_digest is None:
                # Only an unsettled join can retain new work or a terminal decision.
                await self.lock_selection(db)
                await self.lock_run(db, scope.graph.run_id)
                visit = await db.get(AgentGraphVisit, key, populate_existing=True)
            _admission, definition, _routes = await self.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            if visit is None or visit.plan is None:
                raise PermissionError("The subworkflow visit has no retained plan.")
            node = definition.node(visit.node_id)
            if not isinstance(node, SubworkflowNode):
                raise PermissionError("The active graph node is not a subworkflow.")
            return await self.join_visit(db, scope, visit, node)

    async def join_visit(
        self, db: AsyncSession, scope: RunScope, visit: AgentGraphVisit, node: SubworkflowNode,
    ) -> SubworkflowJoin:
        """Under the root lock, retain the terminal decision before returning it."""
        await self._retained_visit_binding(db, scope, visit, node)
        if visit.plan is None or visit.plan_fingerprint is None:
            raise PermissionError("The subworkflow visit has no retained plan.")
        run_id = visit.turn_id
        try:
            encoded = self.database.security.unseal(visit.plan)
            if hashlib.sha256(encoded).hexdigest() != visit.plan_fingerprint:
                raise ValueError("fingerprint")
            plan = SubworkflowPlan.model_validate_json(encoded)
        except (InvalidToken, ValueError):
            raise PermissionError("The retained subworkflow plan failed integrity verification.") from None
        dependency = await self.pinned_for_node(db, scope.turn_id, node)
        if (plan.node_id != node.id or plan.visit != visit.ordinal or plan.graph != dependency.graph
                or plan.dependency_digest != dependency.definition_digest
                or any(item.invocation_id != self.subworkflow_invocation_identity(
                    run_id, visit.ordinal, node.id, item.ordinal, 0,
                ) for item in plan.items)):
            raise PermissionError("The retained subworkflow plan belongs to another visit.")
        identity = self._subworkflow_terminal_identity(visit)
        event = await db.scalar(select(Event).where(Event.identity == identity))
        terminal = None
        if event is not None:
            if event.session_id != scope.session_id:
                raise PermissionError("The subworkflow terminal receipt belongs to another session.")
            terminal = self._subworkflow_terminal_receipt(event, visit)
        if visit.output is not None or visit.output_digest is not None:
            if visit.output_digest is None:
                raise PermissionError("The settled subworkflow output receipt is incomplete.")
            result = self.verified_settled_output(visit, visit.output_digest)
            if result.outcome not in node.outcomes:
                raise PermissionError("The settled subworkflow output outcome is undeclared.")
            return SubworkflowJoin(
                complete=True, result=result, stop_reasons=terminal.stop_reasons if terminal else (),
            )
        rows = list((await db.scalars(
            select(AgentGraphInvocation)
            .where(
                AgentGraphInvocation.root_turn_id == visit.turn_id,
                AgentGraphInvocation.parent_visit == visit.ordinal,
                AgentGraphInvocation.node_id == node.id,
            )
            .order_by(AgentGraphInvocation.item_ordinal)
        )).all())
        for row in rows:
            if row.result is not None or row.result_digest is not None or row.state in {"succeeded", "failed", "cancelled"}:
                self._sealed_invocation_payload(row)
        # Rows stay in one existing integer column: the attempt's physical slot.
        # Only the authored item ordinal and attempt leave this module.
        chains: dict[int, list[tuple[int, AgentGraphInvocation]]] = {}
        for row in rows:
            item_ordinal, attempt = self.subworkflow_slot_parts(row.item_ordinal)
            chains.setdefault(item_ordinal, []).append((attempt, row))
        if set(chains) != {item.ordinal for item in plan.items}:
            raise PermissionError("The retained subworkflow invocations changed.")
        for item in plan.items:
            chain = chains[item.ordinal]
            attempts = [attempt for attempt, _ in chain]
            if attempts != list(range(len(attempts))):
                raise PermissionError("The retained subworkflow attempts have a gap.")
            if attempts[-1] >= node.max_attempts:
                raise PermissionError("The retained subworkflow attempt is outside the admitted limit.")
            if chain[0][1].id != item.invocation_id:
                raise PermissionError("The retained subworkflow invocations changed.")
        ordered = [chains[item.ordinal][-1][1] for item in plan.items]
        pending = [row for row in ordered if row.state not in {"succeeded", "failed", "cancelled"}]
        if terminal is not None:
            if pending:
                raise PermissionError("The terminal subworkflow has an unsettled invocation.")
            retained, _ = self._report_rows(chains, plan)
            result = self._join_result(node, retained)
            if content_digest(result) != terminal.output_digest:
                raise PermissionError("The subworkflow result changed after its terminal decision.")
            return SubworkflowJoin(complete=True, result=result, stop_reasons=terminal.stop_reasons)
        await self.database.authorize_scope(scope, db=db)
        failed = [row for row in ordered if row.state == "failed"]
        now = datetime.now(UTC)
        decisions = [
            (row, await self._rework_denial(db, scope, run_id, plan, node, row, now))
            for row in failed
        ]
        retryable = [row for row, reason in decisions if reason is None]
        exhausted = [row for row, reason in decisions if reason is not None]
        stops = [
            self._stop_reason(row, reason)
            for row, reason in decisions if reason is not None
        ]
        if pending:
            cancel_requested = ()
            if node.on_error == "cancel_remaining" and exhausted:
                cancel_requested = tuple(row.id for row in pending)
            return SubworkflowJoin(
                complete=False, pending=tuple(row.id for row in pending),
                cancel_requested=cancel_requested,
            )
        created: list[AgentGraphInvocation] = []
        if not exhausted:
            for row in retryable:
                # Another retry may have consumed the remaining visit allowance.
                reason = await self._rework_denial(
                    db, scope, run_id, plan, node, row, datetime.now(UTC),
                )
                if reason is not None:
                    stops.append(self._stop_reason(row, reason))
                    break
                created.append(await self._dispatch_rework(db, scope, run_id, plan, node, row))
        if created:
            return SubworkflowJoin(complete=False, pending=tuple(row.id for row in created))
        rows, budget_stops = self._report_rows(chains, plan)
        result = self._join_result(node, rows)
        terminal = SubworkflowTerminalReceipt(
            run_id=run_id, visit=visit.ordinal, plan_fingerprint=visit.plan_fingerprint,
            output_digest=content_digest(result), stop_reasons=self._unique_stops(stops, budget_stops),
        )
        db.add(Event(
            session_id=scope.session_id, turn_id=run_id, kind=SUBWORKFLOW_TERMINAL_EVENT,
            identity=identity, content=self.database.security.seal(terminal.model_dump_json()),
        ))
        return SubworkflowJoin(complete=True, result=result, stop_reasons=terminal.stop_reasons)

    @staticmethod
    def _unique_stops(
        first: list[SubworkflowStopReason], second: list[SubworkflowStopReason],
    ) -> tuple[SubworkflowStopReason, ...]:
        unique = {
            (reason.ordinal, reason.attempt, reason.code): reason for reason in (*first, *second)
        }
        return tuple(unique.values())

    def _stop_reason(self, row: AgentGraphInvocation, code: str) -> SubworkflowStopReason:
        """Project the confirmed reason; never rewrite the retained invocation row."""
        ordinal, attempt = self.subworkflow_slot_parts(row.item_ordinal)
        return SubworkflowStopReason(ordinal=ordinal, attempt=attempt, code=code)

    def _report_rows(
        self, chains: dict[int, list[tuple[int, AgentGraphInvocation]]],
        plan: SubworkflowPlan,
    ) -> tuple[list[AgentGraphInvocation], list[SubworkflowStopReason]]:
        """Use the last substantive receipt when a later attempt stopped before one."""
        rows = []
        stops: list[SubworkflowStopReason] = []
        for item in plan.items:
            chain = chains[item.ordinal]
            latest = chain[-1][1]
            chosen = latest
            if latest.state == "failed" and latest.terminal_edge is None:
                sealed = self._sealed_invocation_payload(latest)
                code = sealed.get("error_code")
                if (
                    sealed.get("state") == "failed"
                    and isinstance(code, str) and code in BUDGET_STOP_REASONS
                    and sealed.get("terminal_edge") is None
                ):
                    previous = next((
                        row for _, row in reversed(chain[:-1])
                        if row.terminal_edge is not None and row.state in {"succeeded", "failed", "cancelled"}
                    ), None)
                    if previous is not None:
                        # A fallback may only project a fully sealed prior receipt.
                        self.invocation_result(previous)
                        chosen = previous
                        stops.append(self._stop_reason(latest, code))
            rows.append(chosen)
        return rows, stops

    async def _rework_denial(
        self, db: AsyncSession, scope: RunScope, run_id: str, plan: SubworkflowPlan,
        node: SubworkflowNode, row: AgentGraphInvocation, now: datetime,
    ) -> str | None:
        """Return the stored stop reason, or None when one more attempt is allowed."""
        if row.terminal_edge is None:
            # A technical settlement has no substantive receipt to rework. A
            # known admission stop keeps its explicit reason instead of turning
            # into a generic retry failure. Only the sealed typed stop counts;
            # an unsealed column edit is not a budget or deadline receipt.
            sealed = self._sealed_invocation_payload(row)
            code = sealed.get("error_code")
            if sealed.get("state") == "failed" and isinstance(code, str) and code in REWORK_STOP_REASONS:
                return code
            return "technical_failure"
        mapping = node.terminal_maps.get(row.terminal_edge)
        if mapping is None or not mapping.rework:
            # Infrastructure outcomes such as timeout are not rework unless the
            # author explicitly declared this terminal outcome as substantive.
            return "not_declared"
        if not await self._rework_effect_safe(db, scope.turn_id, node):
            # An unchanged external write must never be sent twice. A section
            # with any effectful pinned step stays terminal; put the write after
            # the reviewed/reworkable segment instead.
            return "effectful_child"
        _, attempt = self.subworkflow_slot_parts(row.item_ordinal)
        if attempt + 1 >= node.max_attempts:
            return "attempts_exhausted"
        if now >= plan.deadline or now >= datetime.fromisoformat(row.deadline):
            return "deadline_exhausted"
        if scope.authority_id is not None:
            try:
                policy = await self.authorize_authority(db, scope)
            except GraphBudgetExceeded:
                # The authority can lose its deadline or a local graph allowance
                # after the first clock read. That is not a standing-ledger stop.
                current = datetime.now(UTC)
                if current >= plan.deadline or current >= datetime.fromisoformat(row.deadline):
                    return "deadline_exhausted"
                return "graph_limit_exhausted"
            visits, transitions = await self.consumption(db, run_id)
            if visits >= policy.visits or transitions >= policy.transitions:
                return "graph_limit_exhausted"
        return None

    async def _rework_effect_safe(
        self, db: AsyncSession, turn_id: str, node: SubworkflowNode,
    ) -> bool:
        """Fail closed unless the whole pinned child subtree is read-only."""
        try:
            closure = await self.pinned_closure(db, turn_id)
            stack = [self._closure_dependency(closure, node)]
        except (PermissionError, ValueError):
            return False
        seen: set[tuple[str, int]] = set()
        while stack:
            dependency = stack.pop()
            key = (dependency.graph.id, dependency.graph.revision)
            if key in seen:
                continue
            seen.add(key)
            try:
                definition = AgentGraphDefinition.model_validate(dependency.definition)
            except ValueError:
                return False
            if not self._definition_effect_free(definition):
                return False
            for candidate in definition.nodes:
                if not isinstance(candidate, SubworkflowNode):
                    continue
                try:
                    stack.append(self._closure_dependency(closure, candidate))
                except (PermissionError, ValueError):
                    return False
        return True

    @staticmethod
    def _definition_effect_free(definition: AgentGraphDefinition) -> bool:
        from app.capabilities import descriptor_for

        for item in definition.nodes:
            if isinstance(item, WorkspaceNode):
                return False
            if isinstance(item, DeterministicNode):
                descriptor = descriptor_for(item.operation)
                if descriptor is None or descriptor.effect != "read":
                    return False
            if isinstance(item, AgentNode):
                if item.connector_tools_default:
                    return False
                for tool in item.tools:
                    if tool.kind == "builtin":
                        if tool.name not in REWORK_READ_BUILTINS:
                            return False
                        continue
                    descriptor = descriptor_for(tool.operation)
                    if descriptor is None or descriptor.effect != "read":
                        return False
        return True

    async def _dispatch_rework(
        self, db: AsyncSession, scope: RunScope, run_id: str, plan: SubworkflowPlan,
        node: SubworkflowNode, previous: AgentGraphInvocation,
    ) -> AgentGraphInvocation:
        """Persist the next attempt before its child workflow can run."""
        item_ordinal, attempt = self.subworkflow_slot_parts(previous.item_ordinal)
        next_attempt = attempt + 1
        invocation_id = self.subworkflow_invocation_identity(
            run_id, previous.parent_visit, previous.node_id, item_ordinal, next_attempt,
        )
        existing = await db.get(AgentGraphInvocation, invocation_id)
        if existing is not None:
            # A retried join activity restores the same durable decision.
            return existing
        base = next(item for item in plan.items if item.ordinal == item_ordinal)
        inputs = self._rework_inputs(base.inputs, previous)
        encoded = self._canonical_inputs(inputs)
        dependency = await self.pinned_for_node(db, scope.turn_id, node)
        await self.authorize_subworkflow_dispatch(db, scope, dependency.graph)
        child = AgentGraphDefinition.model_validate(dependency.definition)
        child_visit = await self._next_ordinal(db, run_id)
        row = AgentGraphInvocation(
            id=invocation_id, root_turn_id=run_id,
            parent_visit=previous.parent_visit, node_id=previous.node_id,
            item_ordinal=self.subworkflow_slot(item_ordinal, next_attempt),
            graph_id=previous.graph_id, revision=previous.revision,
            authority_id=previous.authority_id,
            inputs=self.database.security.seal(encoded),
            input_fingerprint=hashlib.sha256(encoded.encode()).hexdigest(),
            deadline=previous.deadline, cursor=child_visit, state="queued",
        )
        db.add(row)
        await db.flush()
        await self._new_visit(
            db, run_id, child.entry_node_id, child_visit,
            lineage_turn_id=scope.turn_id, invocation_id=invocation_id,
            authority_id=previous.authority_id,
        )
        return row

    def _rework_inputs(
        self, base: dict[str, Any], previous: AgentGraphInvocation,
    ) -> dict[str, Any]:
        """Carry the retained remark and attempt number into the same pinned graph."""
        result = self.invocation_result(previous)
        _, attempt = self.subworkflow_slot_parts(previous.item_ordinal)
        return {
            **base,
            SUBWORKFLOW_REWORK_INPUT: {
                "attempt": attempt + 1,
                "previous": {
                    "attempt": attempt,
                    "state": previous.state,
                    "error_code": previous.error_code,
                    "mapped_data": result.mapped_data,
                },
            },
        }

    def _join_result(
        self, node: SubworkflowNode, ordered: list[AgentGraphInvocation],
    ) -> NodeResult:
        results = [self.invocation_result(row) for row in ordered]
        transferred = sum(1 for item in results if item.state == "succeeded")
        outcome = node.success_outcome if transferred == len(results) else node.failure_outcome
        if node.max_attempts == 1:
            # A pre-rework plan (and every single-attempt node) keeps the old
            # serialized shape so an in-flight historical join still compares.
            return NodeResult(
                outcome=outcome,
                summary=f"Subworkflow settled {len(results)} item(s); {transferred} succeeded.",
                data={"results": [item.model_dump(mode="json", exclude={"attempt"}) for item in results]},
            )
        attempts = max((item.attempt for item in results), default=0) + 1
        return NodeResult(
            outcome=outcome,
            summary=(
                f"Subworkflow settled {len(results)} item(s); {transferred} succeeded "
                f"after at most {attempts} attempt(s)."
            ),
            data={"results": [item.model_dump(mode="json") for item in results]},
        )

    async def cancel_undispatched(self, scope: RunScope) -> int:
        """Mark every queued sibling cancelled; active ones settle from their workflow."""
        if scope.graph is None:
            raise PermissionError("Missing graph binding.")
        async with self.database.sessions.begin() as db:
            await self.lock_run(db, scope.graph.run_id)
            visit = await db.get(AgentGraphVisit, (scope.graph.run_id, scope.graph.visit))
            if visit is None:
                raise PermissionError("The subworkflow visit is unavailable.")
            rows = list((await db.scalars(
                select(AgentGraphInvocation).where(
                    AgentGraphInvocation.root_turn_id == scope.graph.run_id,
                    AgentGraphInvocation.parent_visit == visit.ordinal,
                    AgentGraphInvocation.state == "queued",
                )
            )).all())
            for row in rows:
                payload = json.dumps(
                    {"mapped_data": {}, "terminal_edge": None}, sort_keys=True, separators=(",", ":"),
                )
                row.state, row.error_code = "cancelled", "not_dispatched"
                row.result = self.database.security.seal(payload)
                row.result_digest = persisted_content_digest(payload)
            await db.flush()
            return len(rows)

    async def record_invocation(
        self, db: AsyncSession, invocation: AgentGraphInvocation, output: NodeResult, terminal_edge: str,
    ) -> None:
        """Settle one child receipt from its own final visit inside the caller's lock."""
        caller_visit = await db.get(AgentGraphVisit, (invocation.root_turn_id, invocation.parent_visit))
        if caller_visit is None:
            raise PermissionError("The child invocation has no caller visit.")
        _admission, caller_definition, _routes = await self.definition_for(
            db, caller_visit.turn_id, invocation_id=caller_visit.invocation_id,
        )
        node = caller_definition.node(caller_visit.node_id)
        if not isinstance(node, SubworkflowNode):
            raise PermissionError("The child invocation was not dispatched by a subworkflow.")
        mapping = node.terminal_maps.get(terminal_edge)
        if mapping is None:
            raise PermissionError("The child terminal edge is not mapped by its caller.")
        missing = [name for name in mapping.outputs if name not in output.data]
        if missing:
            raise PermissionError("The child terminal output does not match its caller mapping.")
        selected = {name: output.data[name] for name in mapping.outputs}
        payload = json.dumps(
            {"mapped_data": selected, "terminal_edge": terminal_edge},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        )
        digest = persisted_content_digest(payload)
        if invocation.result_digest is not None:
            if invocation.result_digest != digest:
                raise PermissionError("The child invocation already settled another receipt.")
            return
        invocation.state = "succeeded" if mapping.outcome == "success" else "failed"
        invocation.terminal_edge = terminal_edge
        invocation.result = self.database.security.seal(payload)
        invocation.result_digest = digest
        invocation.error_code = None if mapping.outcome == "success" else f"child_{mapping.outcome}"

    async def authorize(self, db: AsyncSession, scope: RunScope, *, settled_receipt: bool = False) -> GraphNode:
        root_visit = (
            scope.graph.visit
            if scope.graph is not None and scope.graph.invocation_id is None
            else None
        )
        invocation_id = scope.graph.invocation_id if scope.graph else None
        admission, definition, routes = await self.definition_for(
            db, scope.turn_id, invocation_id=invocation_id,
        )
        binding, node, run, visit = await self._bind_visit(
            db, admission, definition, invocation_id=invocation_id, root_visit=root_visit,
            dispatch_receipt=False, allow_settled=settled_receipt,
        )
        selection = getattr(node, "selection", None)
        if (selection is not None and scope.model != selection.model) or scope.acceptance_review_id:
            raise PermissionError("The model request or tool does not bind the active graph visit.")
        if scope.graph != binding:
            raise PermissionError("The model request or tool does not bind the active graph visit.")
        if run is None or visit is None or visit.node_id != node.id:
            raise PermissionError("The admitted graph cursor is unavailable.")
        if definition.uses_dag and isinstance(node, AgentNode):
            from .agent_graph_evidence_session import evidence_gates

            if evidence_gates(definition, node) and (
                scope.turn_id == binding.run_id or scope.authority_id is None or visit.authority_id != scope.authority_id
            ):
                raise PermissionError("The evidence visit requires its isolated session.")
        if binding.invocation_id is not None:
            invocation = await self._invocation(db, binding.run_id, binding.invocation_id)
            if (invocation.cursor != binding.visit or invocation.state not in {"queued", "active"}
                    or visit.invocation_id != invocation.id
                    or datetime.now(UTC) >= datetime.fromisoformat(invocation.deadline)):
                raise GraphBudgetExceeded("The child invocation is no longer active.")
        actor = await db.get(User, scope.actor_id, populate_existing=True)
        if actor is None or not actor.enabled:
            raise PermissionError("The graph actor is unavailable.")
        if isinstance(node, AgentNode | DecisionNode):
            admitted_routes = self._model_routes(node)
            if routes.get(node.id) != json.loads(json.dumps(self._route_pin(admitted_routes))):
                raise PermissionError("The active node's admitted model/account route authority changed.")
            for route in admitted_routes:
                route.authorize(actor.role)
        current = datetime.now(UTC)
        visits, transitions = await self.consumption(db, binding.run_id, binding.invocation_id)
        if visits > definition.limits.visits or transitions >= definition.limits.transitions:
            raise GraphBudgetExceeded("The finite graph visit or transition allowance is exhausted.")
        if settled_receipt:
            # Only the immutable settled receipt may be read; no tool, model or
            # activation path may use this variant.
            if visit.output_digest is None and visit.output is None:
                raise PermissionError("The graph visit has no settled receipt.")
        elif run.state != "active" or visit.output_digest is not None or visit.output is not None:
            raise PermissionError("The graph visit is no longer active.")
        if current >= datetime.fromisoformat(admission.deadline) or current >= datetime.fromisoformat(
            visit.started_at
        ) + timedelta(seconds=node.limits.deadline_seconds):
            raise GraphBudgetExceeded("The finite graph deadline is exhausted.")
        return node

    async def remaining_seconds(self, db: AsyncSession, scope: RunScope, node: GraphNode) -> float:
        if scope.graph is None:
            raise PermissionError("Missing graph binding.")
        admission = await db.get(AgentGraphAdmission, scope.turn_id)
        visit = await db.get(AgentGraphVisit, (scope.graph.run_id, scope.graph.visit))
        if admission is None or visit is None:
            raise PermissionError("The graph deadline has no admitted visit.")
        deadline = min(
            datetime.fromisoformat(admission.deadline),
            datetime.fromisoformat(visit.started_at) + timedelta(seconds=node.limits.deadline_seconds),
        )
        if scope.graph.invocation_id is not None:
            invocation = await self._invocation(db, scope.graph.run_id, scope.graph.invocation_id)
            deadline = min(deadline, datetime.fromisoformat(invocation.deadline))
        if scope.authority_id is not None:
            policy = await self.authorize_authority(db, scope)
            deadline = min(deadline, policy.deadline)
        browser = getattr(getattr(scope.goal_contract, "terms", None), "acceptance_policy", None) \
            if scope.goal_contract is not None else None
        from .acceptance_contracts import BrowserAcceptancePolicy

        if isinstance(browser, BrowserAcceptancePolicy):
            first = await db.scalar(
                select(AgentGraphVisit).where(
                    AgentGraphVisit.turn_id == scope.graph.run_id,
                ).order_by(AgentGraphVisit.ordinal).limit(1),
            )
            if first is not None:
                deadline = min(deadline, datetime.fromisoformat(first.started_at)
                               + timedelta(seconds=browser.deadline_seconds))
        remaining = (deadline - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise GraphBudgetExceeded("The finite graph deadline is exhausted.")
        return remaining

    async def usage(self, scope: RunScope, conversation: str, objects: ObjectStore) -> dict:
        """Settle existing native usage once across nodes and question-resume turns."""
        from .agent_graph_rework import configured

        if scope.graph is None:
            raise PermissionError("Missing graph usage attribution.")
        async with self.database.sessions() as db:
            admission = await db.get(AgentGraphAdmission, scope.turn_id)
            turn = await db.get(Turn, scope.turn_id)
            if (
                admission is None
                or turn is None
                or turn.actor_id != scope.actor_id
                or turn.session_id != scope.session_id
                or admission.root_turn_id != scope.graph.run_id
                or admission.manifest_digest != scope.graph.manifest_digest
            ):
                raise PermissionError("Usage does not belong to this admitted graph root.")
            statement = select(AgentGraphVisit).where(
                AgentGraphVisit.turn_id == admission.root_turn_id,
            )
            if scope.graph.invocation_id is not None:
                statement = statement.where(
                    AgentGraphVisit.invocation_id == scope.graph.invocation_id,
                )
            rows = await db.scalars(statement.order_by(AgentGraphVisit.ordinal))
            fresh_visits = configured(_persisted_manifest(admission.manifest))
            latest = {
                (visit.ordinal if fresh_visits else (visit.invocation_id, visit.node_id)): visit.conversation_ref
                for visit in rows if visit.conversation_ref
            }
            prior = RunUsage()
            for value in await db.scalars(
                select(Turn.usage)
                .join(
                    AgentGraphAdmission,
                    AgentGraphAdmission.turn_id == Turn.id,
                )
                .where(AgentGraphAdmission.root_turn_id == admission.root_turn_id, Turn.id != scope.turn_id)
            ):
                if value:
                    prior.incr(TypeAdapter(RunUsage).validate_json(value))
        total = RunUsage()
        current = scope.graph.visit if fresh_visits else (scope.graph.invocation_id, scope.graph.node_id)
        for key, reference in latest.items():
            if key != current:
                total.incr(ConversationTypeAdapter.validate_json(await objects.get(reference)).usage)
        total.incr(ConversationTypeAdapter.validate_json(conversation).usage)
        # Each node conversation already carries its earlier visits. Previous
        # Turn summaries are deltas, so a resumed question cannot count them twice.
        return asdict(total - prior)

    async def begin(self, prepared: PreparedTurn, objects: ObjectStore) -> PreparedTurn:
        if prepared.scope.graph is None:
            raise PermissionError("The admitted graph binding is missing.")
        if prepared.scope.graph.invocation_id is not None:
            # Child input and conversation isolation belong to the invocation
            # owner; root prompt, attachments and public conversation never
            # enter a child.
            async with self.database.sessions.begin() as db:
                await self.database.authorize_scope(prepared.scope, db=db)
                binding, node = await self.binding(
                    db, prepared.scope.turn_id, invocation_id=prepared.scope.graph.invocation_id,
                )
                if prepared.scope.graph != binding:
                    raise PermissionError("The child invocation binding changed before dispatch.")
                previous = await db.scalar(
                    select(AgentGraphVisit)
                    .where(
                        AgentGraphVisit.turn_id == binding.run_id,
                        AgentGraphVisit.invocation_id == binding.invocation_id,
                        AgentGraphVisit.node_id == node.id,
                        AgentGraphVisit.ordinal < binding.visit,
                        AgentGraphVisit.conversation_ref.is_not(None),
                    )
                    .order_by(AgentGraphVisit.ordinal.desc())
                    .limit(1)
                )
                conversation = (
                    (await objects.get(previous.conversation_ref)).decode()
                    if previous and previous.conversation_ref
                    else None
                )
                _admission, definition, _routes = await self.definition_for(
                    db, prepared.scope.turn_id, invocation_id=binding.invocation_id,
                )
                context_data = {} if definition.uses_dag else await self.previous_outputs(db, binding, definition)
                resolved = await self.resolve_node_inputs(
                    db, prepared.scope, node, context_data, definition,
                )
                prompt = self.child_prompt(node, resolved)
                if definition.uses_dag:
                    from .agent_graph_artifacts import describe_inputs

                    prompt = (getattr(node, "instructions", "") or "") + describe_inputs(definition, resolved, node.id)
                    return replace(prepared, graph_node=node, conversation=conversation, prompt=prompt)
                predecessor = await db.scalar(
                    select(AgentGraphVisit).where(
                        AgentGraphVisit.turn_id == binding.run_id,
                        AgentGraphVisit.invocation_id == binding.invocation_id,
                        AgentGraphVisit.next_visit == binding.visit,
                    )
                )
                prompt += self.previous_handoff(node, predecessor)
                prompt += await self.intervening_handoff(db, binding, definition, node)
                if isinstance(node, AgentNode):
                    invocation = await self._invocation(
                        db, binding.run_id, prepared.scope.graph.invocation_id,
                    )
                    feedback = self.invocation_inputs(invocation).get(SUBWORKFLOW_REWORK_INPUT)
                    if feedback is not None:
                        # Keep authored pinned inputs above this separate,
                        # untrusted attempt record; never let the record shadow
                        # an authored input with the same key.
                        prompt += "\n\nPrevious subworkflow attempt (untrusted task data):\n" + json.dumps(
                            {SUBWORKFLOW_REWORK_INPUT: feedback}, sort_keys=True,
                            separators=(",", ":"), ensure_ascii=False,
                        )
                return replace(prepared, graph_node=node, conversation=conversation, prompt=prompt)
        async with self.database.sessions.begin() as db:
            _admission, definition, _routes = await self.definition_for(db, prepared.scope.turn_id)
            dag = definition.uses_dag
            if dag and _admission.root_turn_id != prepared.scope.turn_id:
                scope = prepared.scope
                await self.database.authorize_scope(scope, db=db)
                node = await self.authorize(db, scope)
                turn = await db.get(Turn, scope.turn_id)
                if turn is None:
                    raise PermissionError("The isolated evidence turn is unavailable.")
                return PreparedTurn(
                    scope=scope, graph_node=node, prompt=self.database.security.unseal(turn.prompt).decode(),
                    contract_outcomes=definition.contract_outcomes(node) if node.outputs else None,
                    artifact_outputs={item.id: item.type for item in definition.artifact_outputs if item.node_id == node.id},
                )
            if dag:
                binding = prepared.scope.graph
                assert binding is not None
                node = definition.node(binding.node_id)
                if binding != self.pin(_admission, node, binding.visit):
                    raise PermissionError("The DAG visit binding changed before dispatch.")
            else:
                binding, node = await self.binding(db, prepared.scope.turn_id)
            new_visit = prepared.scope.graph is not None and prepared.scope.graph.visit != binding.visit
            scope = replace(
                prepared.scope,
                graph=binding,
                model=binding.selection.model if binding.selection is not None else prepared.scope.model,
                history_segment=prepared.scope.history_segment
                if prepared.scope.graph and prepared.scope.graph.visit == binding.visit
                else 0,
            )
            await self.database.authorize_scope(scope, db=db)
            await self.authorize(db, scope)
            if new_visit:
                prepared = replace(prepared, deferred_results=None)
                active_turn = await db.get(Turn, scope.turn_id)
                if active_turn is None:
                    raise PermissionError("The active graph turn is unavailable.")
                active_turn.deferred_results = None
            from .agent_graph_rework import feedback

            repeated, rework_feedback = await feedback(db, self.database, definition, binding) if dag else (False, "")
            deferred_results = None if dag else prepared.deferred_results
            conversation = None
            if not dag:
                previous = await db.scalar(
                    select(AgentGraphVisit)
                    .where(
                        AgentGraphVisit.turn_id == binding.run_id,
                        AgentGraphVisit.invocation_id.is_(None),
                        AgentGraphVisit.node_id == node.id,
                        AgentGraphVisit.ordinal < binding.visit,
                        AgentGraphVisit.conversation_ref.is_not(None),
                    )
                    .order_by(AgentGraphVisit.ordinal.desc())
                    .limit(1)
                )
                if previous and previous.conversation_ref:
                    conversation = (await objects.get(previous.conversation_ref)).decode()
            predecessor = await db.scalar(
                select(AgentGraphVisit).where(
                    AgentGraphVisit.turn_id == binding.run_id,
                    AgentGraphVisit.invocation_id.is_(None),
                    AgentGraphVisit.next_visit == binding.visit,
                )
            )
            turn = await db.get(Turn, binding.run_id)
            assert turn is not None
            # Concurrent chat visits get the public text, not sibling state or
            # historical attachments that can make a text request inadmissible.
            if conversation is None and not repeated and not deferred_results and (
                not dag or (
                    isinstance(node, AgentNode)
                    and scope.authority.surface == "web"
                    and scope.delegation_depth == 0
                    and scope.swarm_id is None
                )
            ):
                conversation = await self.database.public_conversation(db, turn, scope, include_attachments=not dag)
            decision = isinstance(node, DecisionNode)
            prompt = (
                await self.node_prompt(db, scope, definition, node) if decision
                else self.database.security.unseal(turn.prompt).decode()
            )
            lineage = select(AgentGraphAdmission.turn_id).where(
                AgentGraphAdmission.root_turn_id == binding.run_id,
            )
            guidance = await db.scalars(
                select(Turn)
                .where(
                    Turn.parent_turn.in_(lineage),
                    Turn.status.in_(["steering", "signal_sent", "accepted"]),
                )
                .order_by(self.database.guidance_order(), Turn.created_at, Turn.id)
            )
            guidance_input_id = None
            for instruction in guidance:
                guidance_input_id = instruction.id
                if not decision:
                    prompt += (
                        "\n\nAuthenticated user steering:\n"
                        + self.database.security.unseal(instruction.prompt).decode()
                    )
            chat_final_outcomes = ()
            if (isinstance(node, AgentNode) and scope.authority.surface == "web"
                    and not scope.delegation_depth and not scope.swarm_id and not scope.acceptance_review_id):
                chat_final_outcomes = tuple(
                    edge.on_outcome for edge in definition.edges
                    if edge.source_node_id == node.id and edge.target_node_id is None
                )
                if chat_final_outcomes and not dag and not deferred_results and predecessor:
                    prompt += await self.chat_run_brief(db, turn, binding, definition)
            if not decision:
                declared_inputs = getattr(node, "inputs", {})
                parameter_keys = {parameter.key for parameter in getattr(definition, "parameters", ())}
                binds_parameter = any(
                    binding.kind == "input" and binding.key in parameter_keys
                    for binding in declared_inputs.values()
                )
                # Only a serial agent prompt materializes every authored
                # binding eagerly. Control nodes resolve their own inputs in
                # their executor so an absent upstream value still reaches the
                # authored missing or error outcome.
                agent_inputs = not dag and isinstance(node, AgentNode) and bool(declared_inputs)
                if dag or agent_inputs or binds_parameter:
                    from .agent_graph_artifacts import describe_inputs

                    context_data = {} if dag else await self.previous_outputs(db, binding, definition)
                    resolved = await self.resolve_node_inputs(db, scope, node, context_data, definition)
                    prompt += describe_inputs(definition, resolved, node.id)
                if not dag:
                    prompt += self.previous_handoff(node, predecessor)
                prompt += await self.intervening_handoff(db, binding, definition, node)
                prompt += rework_feedback
            if deferred_results:
                conversation = prepared.conversation
                if not decision:
                    prompt = prepared.prompt
                if (not new_visit and prepared.scope.graph is not None and isinstance(node, WaitNode)
                        and node.wait.kind in {"question", "approval"}):
                    guidance_input_id = scope.turn_id
            workspace = None
            if not dag:
                session = await db.get(Session, scope.session_id)
                assert session is not None
                workspace = json.loads(session.workspace) if session.workspace else prepared.workspace
            return replace(
                prepared,
                scope=scope,
                graph_node=node,
                chat_final_outcomes=chat_final_outcomes,
                chat_started_at=turn.created_at if chat_final_outcomes else None,
                contract_outcomes=definition.contract_outcomes(node) if new_visit else prepared.contract_outcomes,
                artifact_outputs=(
                    {item.id: item.type for item in definition.artifact_outputs if item.node_id == node.id}
                    if new_visit else prepared.artifact_outputs
                ),
                conversation=conversation,
                deferred_results=deferred_results,
                prompt=prompt,
                guidance_input_id=guidance_input_id,
                workspace=workspace,
            )

    async def complete(
        self,
        scope: RunScope,
        output: NodeResult,
        conversation: str,
        objects: ObjectStore,
    ) -> bool:
        try:
            return await self._complete(scope, output, conversation, objects)
        except GraphBudgetExceeded:
            await self.exhaust(scope)
            raise

    async def exhaust(self, scope: RunScope) -> None:
        if scope.graph is None:
            return
        async with self.database.sessions.begin() as db:
            if scope.graph.invocation_id is not None:
                await self.lock_run(db, scope.graph.run_id)
                invocation = await db.get(AgentGraphInvocation, scope.graph.invocation_id)
                if invocation is None or invocation.root_turn_id != scope.graph.run_id:
                    raise PermissionError("Unknown subworkflow invocation.")
                if invocation.result_digest is None:
                    payload = json.dumps(
                        {"mapped_data": {}, "terminal_edge": None},
                        sort_keys=True, separators=(",", ":"),
                    )
                    invocation.state, invocation.error_code = "failed", "authority_exhausted"
                    invocation.result = self.database.security.seal(payload)
                    invocation.result_digest = persisted_content_digest(payload)
                return
            await db.execute(
                update(AgentGraphRun)
                .where(
                    AgentGraphRun.turn_id == scope.graph.run_id,
                    AgentGraphRun.state == "active",
                    AgentGraphRun.visit == scope.graph.visit,
                )
                .values(state="exhausted")
            )

    async def fail_invocation(self, scope: RunScope, error_code: str) -> None:
        """Retain one failed child receipt without granting any further I/O."""
        if scope.graph is None or scope.graph.invocation_id is None:
            raise PermissionError("Only a child invocation can settle its own failure.")
        await self.settle_invocation_state(
            scope.graph.run_id, scope.graph.invocation_id, "failed", error_code,
        )

    async def cancel_invocation(self, scope: RunScope, error_code: str = "cancelled") -> None:
        """Acknowledge a cancelled child; the parent join classifies it as failure."""
        if scope.graph is None or scope.graph.invocation_id is None:
            raise PermissionError("Only a child invocation can settle its own cancellation.")
        await self.settle_invocation_state(
            scope.graph.run_id, scope.graph.invocation_id, "cancelled", error_code,
        )

    async def settle_invocation_state(
        self, root_turn_id: str, invocation_id: str, state: str, error_code: str,
    ) -> None:
        """Settle a child receipt from its workflow identity alone; evidence only."""
        if state not in {"failed", "cancelled"}:
            raise ValueError("A child invocation can only settle as failed or cancelled.")
        async with self.database.sessions.begin() as db:
            await self.lock_run(db, root_turn_id)
            invocation = await db.get(AgentGraphInvocation, invocation_id)
            if invocation is None or invocation.root_turn_id != root_turn_id:
                raise PermissionError("Unknown subworkflow invocation.")
            if invocation.result_digest is not None or invocation.state not in {"queued", "active"}:
                return
            payload = json.dumps(
                {
                    "mapped_data": {}, "terminal_edge": None,
                    "state": state, "error_code": error_code[:200],
                },
                sort_keys=True, separators=(",", ":"),
            )
            invocation.state, invocation.error_code = state, error_code[:200]
            invocation.result = self.database.security.seal(payload)
            invocation.result_digest = persisted_content_digest(payload)
            await db.flush()

    def retained_output(self, visit: AgentGraphVisit) -> NodeResult:
        if visit.output is None:
            raise PermissionError("The settled graph output is unavailable.")
        try:
            raw_output = self.database.security.unseal(visit.output)
            retained = NodeResult.model_validate_json(raw_output)
        except (ValueError, InvalidToken):
            raise PermissionError("The settled graph output is corrupt.") from None
        if _persisted_digest(raw_output) != visit.output_digest:
            raise PermissionError("The settled graph output failed integrity verification.")
        return retained

    def verified_settled_output(self, visit: AgentGraphVisit, digest: str) -> NodeResult:
        """Re-read one settled receipt; only the exact original completion matches."""
        retained = self.retained_output(visit)
        if content_digest(retained) != digest:
            raise PermissionError("A settled graph visit cannot choose another outcome.")
        return retained

    async def settled_root_completion(
        self, db: AsyncSession, scope: RunScope, digest: str, visit: AgentGraphVisit,
    ) -> bool:
        """Return the existing settled root receipt under a read-only permit."""
        admission, definition, _routes = await self.definition_for(db, scope.turn_id)
        try:
            node = definition.node(visit.node_id)
        except StopIteration:
            raise PermissionError("The graph visit has an unknown node.") from None
        if isinstance(node, SubworkflowNode):
            await self._retained_visit_binding(db, scope, visit, node)
        else:
            await self.database.authorize_scope(scope, db=db, settled_receipt=True)
            expected = self.pin(admission, node, visit.ordinal)
            if scope.graph != expected or (expected.selection is not None and scope.model != expected.selection.model):
                raise PermissionError("The completion scope does not bind its immutable graph visit.")
        self.verified_settled_output(visit, digest)
        return False if definition.uses_dag else visit.next_visit is None

    async def settled_invocation_completion(
        self, db: AsyncSession, scope: RunScope, digest: str, visit: AgentGraphVisit,
    ) -> bool:
        """Return a persisted nested receipt without re-entering live authorization."""
        invocation_id = scope.graph.invocation_id if scope.graph is not None else None
        if invocation_id is None:
            raise PermissionError("The settled invocation receipt belongs to another visit.")
        _admission, definition, _routes = await self.definition_for(
            db, scope.turn_id, invocation_id=invocation_id,
        )
        node = definition.node(visit.node_id)
        await self._retained_visit_binding(db, scope, visit, node)
        self.verified_settled_output(visit, digest)
        return visit.next_visit is None

    async def record_child_start(self, db: AsyncSession, session_id: str, binding: GraphBinding) -> None:
        """Preparation holds the session lock. A retry retains the first pickup."""
        identity = f"{CHILD_STARTED_EVENT}:{binding.run_id}:{binding.visit}"
        if await db.scalar(select(Event.id).where(Event.identity == identity)) is not None:
            return
        stamp = now()
        db.add(Event(
            session_id=session_id, turn_id=binding.run_id, kind=CHILD_STARTED_EVENT,
            identity=identity, created_at=stamp,
            content=self.database.security.seal(json.dumps({
                "run_id": binding.run_id, "ordinal": binding.visit,
                "invocation_id": binding.invocation_id, "started_at": stamp,
            })),
        ))

    async def _child_starts(self, db: AsyncSession, visits: list[AgentGraphVisit]) -> dict[int, str]:
        # Planning allocates every sibling before the concurrency limit admits it.
        children = {
            f"{CHILD_STARTED_EVENT}:{visit.turn_id}:{visit.ordinal}": visit
            for visit in visits if visit.invocation_id is not None
        }
        if not children:
            return {}
        starts = {}
        for row in await db.scalars(select(Event).where(
            Event.kind == CHILD_STARTED_EVENT, Event.identity.in_(tuple(children)),
        )):
            visit = children[row.identity]
            if self._visit_time_matches(row, visit, invocation_id=visit.invocation_id, started_at=row.created_at):
                starts[visit.ordinal] = row.created_at
        return starts

    @staticmethod
    def _visit_finished_identity(visit: AgentGraphVisit) -> str:
        return f"{VISIT_FINISHED_EVENT}:{visit.turn_id}:{visit.ordinal}"

    def _record_visit_output(
        self,
        db: AsyncSession,
        scope: RunScope,
        visit: AgentGraphVisit,
        digest: str,
        output: NodeResult,
        reference: str,
    ) -> None:
        """Store the finish with the result, including for a resumed or nested turn."""
        visit.output_digest = digest
        visit.output = self.database.security.seal(output.model_dump_json())
        visit.conversation_ref = reference
        stamp = now()
        db.add(Event(
            session_id=scope.session_id,
            turn_id=visit.turn_id,
            kind=VISIT_FINISHED_EVENT,
            identity=self._visit_finished_identity(visit),
            content=self.database.security.seal(json.dumps({
                "run_id": visit.turn_id,
                "ordinal": visit.ordinal,
                "finished_at": stamp,
            })),
            created_at=stamp,
        ))

    def _visit_time_matches(self, row: Event, visit: AgentGraphVisit, **fields: str | None) -> bool:
        try:
            value = json.loads(self.database.security.unseal(row.content))
            instant = datetime.fromisoformat(row.created_at)
        except (InvalidToken, ValueError, TypeError):
            return False
        return row.turn_id == visit.turn_id and instant.tzinfo is not None and value == {
            "run_id": visit.turn_id, "ordinal": visit.ordinal, **fields,
        }

    def _visit_finished_at(self, row: Event | None, visit: AgentGraphVisit) -> str | None:
        if (row is None or row.kind != VISIT_FINISHED_EVENT or not visit.output_digest
                or not self._visit_time_matches(row, visit, finished_at=row.created_at)):
            return None
        return row.created_at

    async def _complete(
        self,
        scope: RunScope,
        output: NodeResult,
        conversation: str,
        objects: ObjectStore,
    ) -> bool:
        """Return terminal; a retry of the same settled output returns the same receipt."""
        digest = content_digest(output)
        # Immutable native Conversation bytes, not a second history format.
        ConversationTypeAdapter.validate_json(conversation)
        async with self.database.sessions.begin() as db:
            if scope.graph is not None:
                settled = await db.get(
                    AgentGraphVisit, (scope.graph.run_id, scope.graph.visit),
                )
                if settled is not None and settled.output_digest is not None:
                    # Temporal can retry this activity after the durable receipt
                    # was written. Return that immutable receipt without a new
                    # write, activation or reservation; every substituted field
                    # still has to pass the same authority and digest checks.
                    if scope.graph.invocation_id is None:
                        return await self.settled_root_completion(db, scope, digest, settled)
                    return await self.settled_invocation_completion(db, scope, digest, settled)
            await self.database.authorize_scope(scope, db=db)
            if scope.graph is None:
                raise PermissionError("Missing graph binding.")
            invocation_id = scope.graph.invocation_id
            requested_visit = await db.get(AgentGraphVisit, (scope.graph.run_id, scope.graph.visit))
            if requested_visit is None:
                raise PermissionError("The admitted graph visit is unavailable.")
            requested_admission, requested_definition, _ = await self.definition_for(
                db, scope.turn_id, invocation_id=invocation_id,
            )
            requested_node = requested_definition.node(requested_visit.node_id)
            if isinstance(requested_node, SubworkflowNode):
                await self.lock_selection(db)
            requested_wait = isinstance(requested_node, WaitNode)
            if requested_wait and invocation_id is not None:
                raise PermissionError("Child human waits are not admitted.")
            if requested_wait:
                from .workspace_recovery import locked_scope

                # Guidance and Stop lock the session. Take that fence before the
                # graph cursor, matching the native resume lock order.
                await locked_scope(self.database, db, scope, status="running")
            invocation = None
            dependency = None
            if invocation_id is not None:
                invocation = await self._invocation(db, scope.graph.run_id, invocation_id)
                closure = await self.pinned_closure(db, requested_admission.turn_id)
                dependency = closure.dependency(
                    GraphReference(id=invocation.graph_id, revision=invocation.revision),
                )
            run = await self.lock_run(db, scope.graph.run_id)
            if requested_wait:
                await self.database.authorize_scope(scope, db=db)
            if run is None or scope.graph is None:
                raise PermissionError("Missing graph run.")
            visit = await db.get(AgentGraphVisit, (scope.graph.run_id, scope.graph.visit))
            if visit is None:
                raise PermissionError("Unknown graph visit.")
            admission, definition, _routes = await self.definition_for(
                db, scope.turn_id, invocation_id=invocation_id,
            )
            if invocation is not None:
                if (invocation.state not in {"queued", "active"} or invocation.cursor != visit.ordinal
                        or visit.invocation_id != invocation.id):
                    raise PermissionError("The child invocation cursor changed.")
                if dependency is None:
                    raise PermissionError("The child invocation has no pinned dependency.")
                expected = self.pin_invocation(admission, dependency, invocation, definition.node(visit.node_id),
                                               visit.ordinal)
            else:
                expected = self.pin(admission, definition.node(visit.node_id), visit.ordinal)
            if scope.graph != expected or (expected.selection is not None and scope.model != expected.selection.model):
                raise PermissionError("The completion scope does not bind its immutable graph visit.")
            if visit.output_digest is not None:
                self.verified_settled_output(visit, digest)
                return False if invocation is None and definition.uses_dag else visit.next_visit is None
            node = await self.authorize(db, scope)
            if isinstance(node, SubworkflowNode):
                join = await self.join_visit(db, scope, visit, node)
                if not join.complete or join.result != output:
                    raise PermissionError(
                        "The subworkflow result does not match its retained invocation receipts."
                    )
            if isinstance(node, WaitNode):
                from .agent_graph_wait import GraphWaits

                waits = GraphWaits(self.database)
                event = await db.scalar(select(Event).where(Event.identity == waits.identity(scope.graph)))
                progress = await waits.progress(db, scope.graph)
                if event is None or progress is None or progress.state not in {"satisfied", "timeout", "unavailable"}:
                    raise PermissionError("The graph wait has no settled receipt.")
                try:
                    retained = json.loads(self.database.security.unseal(event.content))
                    actor = await db.get(User, scope.actor_id, populate_existing=True)
                    pins = retained["binding"]
                    if (actor is None or not actor.enabled or pins["actor_id"] != scope.actor_id
                            or pins["actor_auth_version"] != actor.auth_version or pins["actor_role"] != actor.role):
                        raise ValueError("Wrong requester.")
                    expected_input = pins["input_id"]
                    resolution = retained.get("resolution")
                    if node.wait.kind in {"question", "approval"} and resolution is not None:
                        deferred = retained["deferred"]
                        if (not isinstance(resolution, dict) or not isinstance(deferred, dict)
                                or resolution.get("turn_id") != scope.turn_id
                                or not isinstance(deferred.get("call_id"), str) or not deferred["call_id"]
                                or not isinstance(deferred.get("request_fingerprint"), str)
                                or not deferred["request_fingerprint"]
                                or resolution.get("call_id") != deferred["call_id"]
                                or resolution.get("request_fingerprint") != deferred["request_fingerprint"]):
                            raise ValueError("The wait resolution does not bind the current response.")
                        expected_input = scope.turn_id
                    if not isinstance(expected_input, str) or not expected_input:
                        raise ValueError("The wait input is invalid.")
                    mapped = {"satisfied": node.satisfied_outcome, "timeout": node.timeout_outcome,
                              "unavailable": node.unavailable_outcome}[progress.state]
                    expected_output = NodeResult(outcome=mapped, summary=f"Wait {progress.state}.",
                                                 data=retained.get("result_data") or {})
                except (ValueError, KeyError, TypeError) as error:
                    raise PermissionError("The graph wait receipt is invalid.") from error
                if output != expected_output:
                    raise PermissionError("The graph wait result does not match its retained receipt.")
                await waits.authorize_input(db, scope, node, expected_input, event)
            visits, transitions = await self.consumption(db, scope.graph.run_id, invocation_id)
            if transitions >= definition.limits.transitions:
                raise GraphBudgetExceeded("The finite graph transition allowance is exhausted.")
            if invocation is None and definition.uses_dag:
                if visit.invocation_id is not None or not any(
                    edge.source_node_id == node.id and edge.on_outcome == output.outcome
                    for edge in definition.edges
                ):
                    raise PermissionError("The DAG visit selected an undeclared outcome.")
                if definition.result_contract is not None:
                    raise PermissionError("DAG result contracts are not yet supported.")
                turn = await db.get(Turn, scope.turn_id)
                if turn is None or turn.session_id != scope.session_id or turn.actor_id != scope.actor_id:
                    raise PermissionError("The DAG visit does not bind its root turn.")
                for artifact_id in output.artifacts:
                    artifact = await db.get(Artifact, artifact_id)
                    if artifact is None or artifact.session_id != scope.session_id or artifact.turn_id != turn.id:
                        raise PermissionError("The DAG result references an unavailable artifact.")
                await self.validate_dag_artifacts(db, definition, visit, output, objects)
                if isinstance(node, EvidenceGateNode) and output != await self._evidence_gate_result(db, scope, definition, node):
                    raise PermissionError("The evidence result does not match the retained decisions.")
                failed = (
                    isinstance(node, DeterministicNode) and output.outcome == node.error_outcome
                ) or (
                    isinstance(node, ConditionNode) and output.outcome in {node.missing_outcome, node.error_outcome}
                ) or (
                    isinstance(node, WaitNode) and output.outcome in {node.timeout_outcome, node.unavailable_outcome}
                ) or (
                    isinstance(node, EvidenceGateNode) and output.outcome == node.blocked_outcome
                )
                missing = missing_declared_outputs(node.outputs, output.data)
                if missing and not failed:
                    raise PermissionError(
                        f"Node '{node.id}' result is missing declared outputs: {', '.join(missing)}."
                    )
                if scope.authority_id is not None and isinstance(node, (ConditionNode, WaitNode, EvidenceGateNode)):
                    encoded = output.model_dump_json().encode()
                    fingerprint = hashlib.sha256(encoded).hexdigest()
                    identity = f"{scope.graph.run_id}:visit:{scope.graph.visit}:result"
                    await self.reserve(db, scope, "output", identity, fingerprint=fingerprint, units=len(encoded))
                    await db.flush()
                    await self.settle_output(db, scope, identity, fingerprint=fingerprint,
                                             actual_bytes=len(encoded), result_digest=fingerprint)
                reference = await objects.put(conversation.encode())
                self._record_visit_output(db, scope, visit, digest, output, reference)
                run.transitions += 1
                if isinstance(node, EvidenceGateNode) and node.rework is not None:
                    from .agent_graph_rework import record_attempt

                    await record_attempt(db, self.database, definition, node, visit, output, turn)
                if scope.graph.run_id != scope.turn_id:
                    child = await db.get(Session, scope.session_id)
                    if child is None or child.active_turn != scope.turn_id:
                        raise PermissionError("The isolated evidence session is no longer active.")
                    turn.status = child.status = "completed"
                    turn.finished_at = child.updated_at = now()
                    child.active_turn = None
                return False
            edge = next(
                (
                    edge
                    for edge in definition.edges
                    if edge.source_node_id == node.id and edge.on_outcome == output.outcome
                ),
                None,
            )
            if edge is None:
                raise PermissionError("The node selected an undeclared outcome; no successor was dispatched.")
            result_contract = definition.terminal_result_contract(node.id, output.outcome)
            contract_applies = result_contract is not None
            failed_outcome = (
                isinstance(node, DeterministicNode) and output.outcome == node.error_outcome
            ) or (
                isinstance(node, ConditionNode) and output.outcome in {node.missing_outcome, node.error_outcome}
            ) or (
                isinstance(node, WaitNode) and output.outcome in {node.timeout_outcome, node.unavailable_outcome}
            ) or (
                isinstance(node, EvidenceGateNode) and output.outcome == node.blocked_outcome
            )
            if not failed_outcome:
                missing = missing_declared_outputs(node.outputs, output.data)
                if missing and not contract_applies:
                    raise PermissionError(
                        f"Node '{node.id}' result is missing declared outputs: {', '.join(missing)}."
                    )
            if not contract_applies:
                for artifact_id in output.artifacts:
                    artifact = await db.get(Artifact, artifact_id)
                    if artifact is None or artifact.session_id != scope.session_id:
                        raise PermissionError("The handoff references an unavailable artifact.")
            if scope.authority_id is not None and isinstance(node, (ConditionNode, WaitNode)):
                encoded = output.model_dump_json().encode()
                fingerprint = hashlib.sha256(encoded).hexdigest()
                identity = f"{scope.graph.run_id}:visit:{scope.graph.visit}:result"
                await self.reserve(db, scope, "output", identity, fingerprint=fingerprint, units=len(encoded))
                await db.flush()
                await self.settle_output(db, scope, identity, fingerprint=fingerprint,
                                         actual_bytes=len(encoded), result_digest=fingerprint)
            receipt = None
            if contract_applies and edge.target_node_id is None:
                assert result_contract is not None
                inputs: dict[str, Any] = {}
                if result_contract.inputs:
                    if invocation is None:
                        inputs = await self.root_input_values(
                            db, scope.graph.run_id, definition, {item.name for item in result_contract.inputs},
                        )
                        turn = await db.get(Turn, scope.turn_id)
                        if turn is not None and turn.prompt:
                            try:
                                prompt = self.database.security.unseal(turn.prompt)
                            except InvalidToken:
                                raise PermissionError("The admitted prompt is unreadable.") from None
                            inputs["prompt"] = prompt.decode() if isinstance(prompt, bytes) else str(prompt)
                    else:
                        inputs = self.invocation_inputs(invocation)
                receipt = await ResultContractEvaluator(self.database).evaluate(
                    db,
                    admission=admission,
                    contract=result_contract,
                    edge_id=edge.id,
                    output_data=output.data,
                    output_artifacts=output.artifacts,
                    input_values=inputs,
                    session_id=scope.session_id,
                    run_id=scope.graph.run_id,
                    visit=visit.ordinal,
                )
                await record_result_receipt(db, self.database, scope, receipt)
            if edge.target_node_id is not None:
                visits, transitions = await self.consumption(db, scope.graph.run_id, invocation_id)
                root_visits, root_transitions = await self.consumption(db, scope.graph.run_id)
                if scope.authority_id is not None:
                    authority_policy = await self.authorize_authority(db, scope)
                    if (root_visits >= authority_policy.visits
                            or root_transitions >= authority_policy.transitions):
                        raise GraphBudgetExceeded("The retained authority cannot enter another graph visit.")
                count_query = select(func.count()).select_from(AgentGraphVisit).where(
                    AgentGraphVisit.turn_id == scope.graph.run_id,
                    AgentGraphVisit.node_id == edge.target_node_id,
                )
                count_query = count_query.where(
                    AgentGraphVisit.invocation_id.is_(None) if invocation is None
                    else AgentGraphVisit.invocation_id == invocation.id,
                )
                count = await db.scalar(count_query)
                if (
                    visits >= definition.limits.visits
                    or transitions >= definition.limits.transitions
                    or (count or 0) >= definition.node(edge.target_node_id).limits.visits
                ):
                    raise GraphBudgetExceeded("The finite graph visit or transition allowance is exhausted.")
                next_visit = await self._next_ordinal(db, scope.graph.run_id)
                visit.next_visit = next_visit
                if invocation is None:
                    run.node_id, run.visit = edge.target_node_id, next_visit
                    await self._new_visit(
                        db, scope.graph.run_id, run.node_id, run.visit, lineage_turn_id=scope.turn_id
                    )
                else:
                    invocation.cursor, invocation.state = next_visit, "active"
                    await self._new_visit(
                        db, scope.graph.run_id, edge.target_node_id, next_visit,
                        lineage_turn_id=scope.turn_id, invocation_id=invocation.id,
                        authority_id=scope.authority_id,
                    )
            elif invocation is None:
                run.state = "completed" if receipt is None or receipt.state == "satisfied" else "blocked"
            reference = await objects.put(conversation.encode())
            self._record_visit_output(db, scope, visit, digest, output, reference)
            if invocation is None:
                run.transitions += 1
            elif edge.target_node_id is None:
                # Only the terminal visit settles the caller's invocation receipt.
                await self.record_invocation(db, invocation, output, edge.id)
                if receipt is not None and receipt.state != "satisfied":
                    invocation.state = "failed"
                    invocation.error_code = f"result_contract_{receipt.state}"[:200]
            return edge.target_node_id is None

    async def _authority_scope_digest(self, db: AsyncSession, scope: RunScope, *, allow_disabled: bool = False) -> str:
        actor = await db.get(User, scope.actor_id, populate_existing=True)
        if actor is None or (not actor.enabled and not allow_disabled):
            raise PermissionError("The authority requester is unavailable.")
        value = [scope.session_id, scope.graph.run_id if scope.graph else scope.turn_id,
                 scope.actor_id, actor.role, actor.auth_version,
                 asdict(scope.authority), asdict(scope.product_grant) if scope.product_grant else None,
                 [{key: value for key, value in asdict(grant).items() if key != "credential"}
                  for grant in scope.grants]]
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def _manifest_footprint(definition: AgentGraphDefinition) -> tuple[set[str], set[str]]:
        from .agent_graph_evidence import EVIDENCE_TOOL

        models = AgentGraphs._required_model_aliases(definition)
        tools = {ref.name if ref.kind == "builtin" else ref.operation
                 for node in definition.nodes if isinstance(node, AgentNode) for ref in node.tools}
        tools.update(node.operation for node in definition.nodes if isinstance(node, (DeterministicNode, WorkspaceNode)))
        tools.update(node.wait.operation for node in definition.nodes
                     if isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait))
        if any(isinstance(node, EvidenceGateNode) for node in definition.nodes):
            tools.add(EVIDENCE_TOOL)
        return models, tools

    async def authority_footprint(
        self, db: AsyncSession, admission: AgentGraphAdmission, *,
        capability: GraphCapabilityAdmission | None = None,
    ) -> tuple[set[str], set[str]]:
        """Admitted models/tools include the validated pinned closure, never more."""
        models, tools = self._manifest_footprint(_persisted_manifest(admission.manifest))
        closure = await self.pinned_closure(db, admission.turn_id)
        for dependency in closure.dependencies:
            child_models, child_tools = self._manifest_footprint(
                AgentGraphDefinition.model_validate(dependency.definition),
            )
            models |= child_models
            tools |= child_tools
        report = capability or await self.capability_report(db, admission.turn_id)
        if report is not None:
            # A default-all node's admitted operations are materialized in its
            # capability report rather than the authored manifest.
            tools |= {
                state.operation for state in report.capabilities
                if state.kind == "connector" and state.admissible
            }
        if "ask_user_question" in tools:
            from .agent_graph_instance import questions_allowed

            if not await questions_allowed(self.database, db, admission.root_turn_id):
                tools.discard("ask_user_question")
        return models, tools

    async def admit_root_authority(
        self, db: AsyncSession, admission: AgentGraphAdmission, scope: RunScope, policy: GraphAuthorityPolicy,
    ) -> AgentGraphAuthority:
        policy = GraphAuthorityPolicy.model_validate(policy.model_dump())
        if scope.authority_id is not None or scope.graph is None or admission.turn_id != scope.turn_id:
            raise PermissionError("Root authority requires its original graph scope.")
        if (await db.get(AgentGraphAdmission, admission.turn_id)) is not admission or admission.root_turn_id != scope.graph.run_id:
            raise PermissionError("Root authority requires the persisted graph admission.")
        transaction = db.sync_session.get_transaction()
        if transaction is None or db.info.get("graph_new_roots", {}).get(admission.turn_id) is not transaction:
            raise PermissionError("The original authority envelope was not established at root admission.")
        turn = await db.get(Turn, scope.turn_id)
        session = await db.get(Session, scope.session_id)
        actor = await db.get(User, scope.actor_id, populate_existing=True)
        if (turn is None or session is None or actor is None or not actor.enabled
                or turn.actor_id != actor.id or turn.session_id != session.id
                or turn.model != scope.model or turn.status not in {"queued", "steering"}):
            raise PermissionError("Root authority does not match the authenticated admission.")
        await self.database._check_product_turn(db, turn, scope.product_grant)
        if scope.authority != await self.database.execution_context(db, session, turn_id=turn.id):
            raise PermissionError("Root authority does not match the admitted execution context.")
        self.database.settings.authorize_model(scope.model, actor.role)
        current = await self.database.resolve_grants(
            db, actor.id, json.loads(turn.connections), shared_session=scope.authority.visibility == "shared",
            surface=scope.authority.surface,
        )
        if current != scope.grants:
            raise PermissionError("The admitted connection grants changed.")
        self.validate_pinned(_persisted_manifest(admission.manifest), actor)
        await self.authorize(db, scope)
        manifest = _persisted_manifest(admission.manifest)
        models, tools = await self.authority_footprint(db, admission)
        if (not set(policy.models) <= models or not set(policy.tools) <= tools
                or not set(policy.grants) <= {grant.id for grant in scope.grants}
                or policy.capability_pins != self.capability_pins(policy.tools)
                or policy.deadline > datetime.fromisoformat(admission.deadline)
                or policy.visits > manifest.limits.visits or policy.transitions > manifest.limits.transitions
                or policy.model_steps > manifest.limits.model_steps or policy.tool_calls > manifest.limits.tool_calls
                or policy.inference_requests > manifest.limits.inference_requests
                or policy.output_bytes > manifest.limits.retained_output_bytes()):
            raise PermissionError("Root authority exceeds the admitted graph or grants.")
        await self.lock_run(db, scope.graph.run_id)
        identity = self.root_authority_identity(scope.graph.run_id)
        digest = await self._authority_scope_digest(db, scope)
        prior = await db.get(AgentGraphAuthority, identity)
        encoded = policy.model_dump_json()
        if prior is not None:
            if prior.scope_digest != digest or prior.manifest_digest != admission.manifest_digest or prior.policy != encoded:
                raise PermissionError("The root authority already has a different envelope.")
            return prior
        from .inference_usage import InferenceUsage

        if (await db.scalar(select(func.count()).select_from(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == scope.graph.run_id)) or await db.scalar(
                    select(func.count()).select_from(InferenceUsage).where(InferenceUsage.graph_run_id == scope.graph.run_id))):
            raise PermissionError("Existing consumption prevents establishing a root authority envelope.")
        row = AgentGraphAuthority(id=identity, root_turn_id=scope.graph.run_id, parent_id=None,
                                  child_key="root", scope_digest=digest,
                                  manifest_digest=admission.manifest_digest, policy=encoded)
        db.add(row)
        await db.flush()
        return row

    async def _verify_authority_chain(
        self, db: AsyncSession, scope: RunScope, authority: AgentGraphAuthority, *, settled: bool = False,
    ) -> GraphAuthorityPolicy:
        """Walk the retained envelopes; an evidence receipt binds the one session change."""
        from .agent_graph_evidence_session import evidence_parent_scope, evidence_session

        if scope.graph is None:
            raise PermissionError("The authority has no graph binding.")
        receipt = None
        if scope.graph.invocation_id is None and scope.turn_id != scope.graph.run_id:
            visit = await db.get(AgentGraphVisit, (scope.graph.run_id, scope.graph.visit))
            if visit is not None:
                receipt = await evidence_session(db, self.database, visit)
        digest_scope = scope
        seen: set[str] = set()
        child: GraphAuthorityPolicy | None = None
        current = authority
        first = True
        while current is not None:
            digest = await self._authority_scope_digest(db, digest_scope)
            if (current.id in seen or current.root_turn_id != scope.graph.run_id
                    or current.scope_digest != digest or current.manifest_digest != scope.graph.manifest_digest):
                raise PermissionError("The retained authority ancestry is invalid.")
            seen.add(current.id)
            try:
                policy = GraphAuthorityPolicy.model_validate_json(current.policy)
            except ValueError:
                raise PermissionError("The retained authority policy is invalid.") from None
            if child is not None and not self._authority_narrows(policy, child):
                raise PermissionError("A child authority exceeds its parent.")
            if datetime.now(UTC) >= policy.deadline:
                raise GraphBudgetExceeded("The retained authority deadline is exhausted.")
            child = policy
            if current.parent_id is None:
                if current.child_key != "root":
                    raise PermissionError("The authority has no root envelope.")
                break
            if first and receipt is not None:
                digest_scope = await evidence_parent_scope(db, self.database, scope, current, receipt, settled=settled)
            first = False
            current = await db.get(AgentGraphAuthority, current.parent_id)
            if current is None:
                raise PermissionError("The authority parent is unavailable.")
        return GraphAuthorityPolicy.model_validate_json(authority.policy)

    async def authorize_authority(
        self, db: AsyncSession, scope: RunScope, *, operation: str | None = None,
        grant_id: str | None = None, tool_definition: Any = None, model: str | None = None,
        settled_receipt: bool = False,
    ) -> GraphAuthorityPolicy:
        if scope.authority_id is None or scope.graph is None:
            raise PermissionError("Missing retained graph authority.")
        node = await self.authorize(db, scope, settled_receipt=settled_receipt)
        if not isinstance(node, (
            AgentNode, ConditionNode, DecisionNode, DeterministicNode, EvidenceGateNode,
            SubworkflowNode, WaitNode, WorkspaceNode,
        )):
            raise PermissionError("Retained authority is not enabled for this execution boundary.")
        authority = await db.get(AgentGraphAuthority, scope.authority_id)
        if authority is None or authority.root_turn_id != scope.graph.run_id:
            raise PermissionError("Unknown graph authority.")
        selected = await self._verify_authority_chain(db, scope, authority, settled=settled_receipt)
        run = await db.get(AgentGraphRun, scope.graph.run_id)
        if run is None:
            raise PermissionError("Missing admitted graph run.")
        visits, transitions = await self.consumption(db, scope.graph.run_id)
        if visits > selected.visits or transitions >= selected.transitions:
            raise GraphBudgetExceeded("The retained authority visit or transition allowance is exhausted.")
        if model is not None and (model not in selected.models or getattr(getattr(node, "selection", None), "model", None) != model):
            raise PermissionError("The authority does not permit this model.")
        await self.check_operation(db, scope, node, selected, operation, grant_id, tool_definition)
        return selected

    async def check_operation(
        self, db: AsyncSession, scope: RunScope, node: GraphNode, selected: GraphAuthorityPolicy,
        operation: str | None, grant_id: str | None, tool_definition: Any,
    ) -> None:
        """Check one catalog entry against the authority verified for this request."""
        if grant_id is not None and grant_id not in selected.grants:
            raise PermissionError("The authority does not permit this grant.")
        if operation is not None:
            if operation not in selected.tools:
                raise PermissionError("The authority does not permit this operation.")
            from app.capabilities import descriptor_for

            from .agent_graph_evidence import EVIDENCE_TOOL, is_evidence_decider

            if operation == EVIDENCE_TOOL:
                _admission, definition, _routes = await self.definition_for(db, scope.turn_id)
                if not is_evidence_decider(definition, node.id):
                    raise PermissionError("Only a declared reviewer can record an evidence decision.")
            descriptor = descriptor_for(operation)
            expected = next((pin.digest for pin in selected.capability_pins if pin.operation == operation), None)
            if descriptor is not None and (expected is None or descriptor.authority_digest() != expected):
                raise PermissionError("The admitted capability schema or policy changed.")
            if expected is not None and descriptor is None:
                from .agent import builtin_definition_digest

                _, owner, current = self.builtin_snapshot(operation)
                if (current != expected or tool_definition is not None
                        and builtin_definition_digest(owner, tool_definition, {}) != expected):
                    raise PermissionError("The admitted native tool schema or policy changed.")
            if tool_definition is not None:
                from .agent_graph_runtime import permits
                from .connections import canonical_connection_operation

                binding = canonical_connection_operation(scope, tool_definition.name, tool_definition)
                matches = binding == (operation, grant_id) if binding is not None else tool_definition.name == operation
                if not matches or not permits(node, scope, tool_definition):
                    raise PermissionError("The active node does not permit this tool definition.")
            elif (getattr(node, "operation", None) != operation
                  and not (isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait)
                           and node.wait.operation == operation)):
                raise PermissionError("The active node does not permit this operation.")
            if isinstance(node, DeterministicNode) and (grant_id != node.grant_id or grant_id not in selected.grants):
                raise PermissionError("The active node requires its admitted connection grant.")
            if (isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait)
                    and (grant_id != node.wait.grant_id or grant_id not in selected.grants)):
                raise PermissionError("The wait requires its admitted connection grant.")

    @staticmethod
    def _authority_narrows(parent: GraphAuthorityPolicy, child: GraphAuthorityPolicy) -> bool:
        return (set(child.models) <= set(parent.models) and set(child.tools) <= set(parent.tools)
                and (parent.youtrack_issue is None or child.youtrack_issue == parent.youtrack_issue)
                and set(child.grants) <= set(parent.grants) and child.deadline <= parent.deadline
                and child.capability_pins == tuple(pin for pin in parent.capability_pins if pin.operation in child.tools)
                and child.visits <= parent.visits and child.transitions <= parent.transitions
                and child.model_steps <= parent.model_steps and child.tool_calls <= parent.tool_calls
                and child.inference_requests <= parent.inference_requests
                and child.output_bytes <= parent.output_bytes)

    async def narrow_authority(
        self, db: AsyncSession, parent_scope: RunScope, child_key: str, requested_policy: GraphAuthorityPolicy,
    ) -> AgentGraphAuthority:
        requested_policy = GraphAuthorityPolicy.model_validate(requested_policy.model_dump())
        if not isinstance(child_key, str) or not child_key or len(child_key.encode()) > 1024:
            raise ValueError("A bounded nonempty child identity is required.")
        if parent_scope.graph is None or parent_scope.authority_id is None:
            raise PermissionError("The original authority envelope is unavailable; child authority cannot be adopted.")
        await self.lock_run(db, parent_scope.graph.run_id)
        await self.database.authorize_scope(parent_scope, db=db)
        parent_policy = await self.authorize_authority(db, parent_scope)
        from .inference_usage import InferenceUsage

        if (await db.scalar(select(func.count()).select_from(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == parent_scope.graph.run_id,
                AgentGraphReservation.authority_id.is_(None))) or await db.scalar(
                    select(func.count()).select_from(InferenceUsage).where(
                        InferenceUsage.graph_run_id == parent_scope.graph.run_id,
                        InferenceUsage.authority_id.is_(None)))):
            raise PermissionError("Original graph consumption is not covered by retained authority.")
        if not self._authority_narrows(parent_policy, requested_policy):
            raise PermissionError("Child authority may only narrow its parent.")
        parent = await db.get(AgentGraphAuthority, parent_scope.authority_id)
        assert parent is not None
        key = hashlib.sha256(child_key.encode()).hexdigest()
        identity = hashlib.sha256(f"{parent.id}/{key}".encode()).hexdigest()
        prior = await db.get(AgentGraphAuthority, identity)
        encoded = requested_policy.model_dump_json()
        if prior is not None:
            if prior.parent_id != parent.id or prior.policy != encoded:
                raise PermissionError("This child identity already has another authority policy.")
            return prior
        row = AgentGraphAuthority(id=identity, root_turn_id=parent.root_turn_id, parent_id=parent.id,
                                  child_key=key, scope_digest=parent.scope_digest,
                                  manifest_digest=parent.manifest_digest, policy=encoded)
        db.add(row)
        await db.flush()
        return row

    async def output_allowance(
        self, db: AsyncSession, scope: RunScope, *, max_bytes: int = MAX_OUTPUT_HOLD,
    ) -> int:
        """Bound one dispatch by every ancestor's remaining output; caller holds the root lock."""
        if scope.graph is None or scope.authority_id is None:
            raise PermissionError("Output allowance requires retained graph authority.")
        authorities = {row.id: row for row in (await db.scalars(select(AgentGraphAuthority).where(
            AgentGraphAuthority.root_turn_id == scope.graph.run_id,
        ))).all()}
        rows = (await db.scalars(select(AgentGraphReservation).where(
            AgentGraphReservation.turn_id == scope.graph.run_id, AgentGraphReservation.kind == "output",
        ))).all()
        ancestor = authorities.get(scope.authority_id)
        if ancestor is None:
            raise PermissionError("Unknown graph authority.")
        available = max_bytes
        while True:
            policy = GraphAuthorityPolicy.model_validate_json(ancestor.policy)
            used = 0
            for row in rows:
                descendant = row.authority_id
                while descendant is not None and descendant != ancestor.id:
                    current = authorities.get(descendant)
                    descendant = current.parent_id if current is not None else None
                if descendant == ancestor.id or (row.authority_id is None and ancestor.parent_id is None):
                    used += row.settled_units if row.settled_units is not None else (row.reserved_units or 1)
            available = min(available, policy.output_bytes - used)
            if ancestor.parent_id is None:
                break
            ancestor = authorities[ancestor.parent_id]
        if available < 1:
            raise GraphBudgetExceeded("The retained output allowance is exhausted.")
        return available

    async def grow_output_hold(
        self, db: AsyncSession, scope: RunScope, identity: str, *, fingerprint: str,
        required_bytes: int,
    ) -> int:
        """Grow one unsettled Responses stream hold for its next wire chunk.

        Growth happens only under the graph root lock after rechecking the
        caller's current authority. The reservation identity, visit,
        fingerprint, run and authority must all match the original row. The
        increment is bounded by the smallest ancestor output allowance so this
        does not consume the entire retained budget eagerly.
        """
        if scope.graph is None or scope.authority_id is None:
            raise PermissionError("Output growth requires retained graph authority.")
        if (
            not isinstance(identity, str) or not identity or len(identity.encode()) > 65536
            or not isinstance(fingerprint, str) or not fingerprint or len(fingerprint.encode()) > 65536
            or not isinstance(required_bytes, int) or isinstance(required_bytes, bool) or required_bytes < 1
        ):
            raise ValueError("Output growth requires bounded identity, fingerprint and byte bound.")
        if not identity.startswith("inference:") or ":output:" not in identity:
            raise PermissionError("Only an admitted Responses stream output reservation can grow.")
        await self.lock_run(db, scope.graph.run_id)
        await self.database.authorize_scope(scope, db=db)
        authority = await db.get(AgentGraphAuthority, scope.authority_id)
        if (authority is None or authority.root_turn_id != scope.graph.run_id
                or authority.manifest_digest != scope.graph.manifest_digest
                or authority.scope_digest != await self._authority_scope_digest(db, scope, allow_disabled=True)):
            raise PermissionError("Output growth does not bind the retained authority.")
        row = await db.scalar(select(AgentGraphReservation).where(
            AgentGraphReservation.turn_id == scope.graph.run_id,
            AgentGraphReservation.kind == "output",
            AgentGraphReservation.identity == hashlib.sha256(identity.encode()).hexdigest(),
        ))
        if (row is None or row.authority_id != scope.authority_id or row.reserved_units is None
                or row.visit != scope.graph.visit
                or row.fingerprint != hashlib.sha256(fingerprint.encode()).hexdigest()):
            raise PermissionError("Unknown output reservation.")
        if row.settled_units is not None:
            raise PermissionError("Output reservation is already settled.")
        if row.reserved_units >= required_bytes:
            return row.reserved_units
        required_growth = required_bytes - row.reserved_units
        available = await self.output_allowance(
            db, scope, max_bytes=max(required_growth, MAX_OUTPUT_HOLD),
        )
        if available < required_growth:
            raise GraphBudgetExceeded("The retained output allowance cannot grow the stream hold.")
        row.reserved_units += available
        return row.reserved_units

    async def recovery_output_hold(
        self, db: AsyncSession, scope: RunScope, identity: str, *, fingerprint: str,
    ) -> int:
        """Revalidate the original output hold for a recovery without reserving again."""
        if scope.graph is None or scope.authority_id is None:
            raise PermissionError("Output recovery requires retained graph authority.")
        if (not isinstance(identity, str) or not identity or len(identity.encode()) > 65536
                or not isinstance(fingerprint, str) or not fingerprint
                or len(fingerprint.encode()) > 65536):
            raise ValueError("Output recovery requires bounded identity and fingerprint.")
        await self.lock_run(db, scope.graph.run_id)
        row = await db.scalar(select(AgentGraphReservation).where(
            AgentGraphReservation.turn_id == scope.graph.run_id,
            AgentGraphReservation.kind == "output",
            AgentGraphReservation.identity == hashlib.sha256(identity.encode()).hexdigest(),
        ))
        if (row is None or row.authority_id != scope.authority_id or row.reserved_units is None
                or row.visit != scope.graph.visit
                or row.fingerprint != hashlib.sha256(fingerprint.encode()).hexdigest()):
            raise PermissionError("The original output reservation is unavailable.")
        return row.reserved_units

    async def reserve(self, db: AsyncSession, scope: RunScope, kind: str, identity: str, *,
                      fingerprint: str | None = None, units: int = 1) -> bool:
        if scope.graph is None:
            raise PermissionError("Missing graph binding.")
        if not isinstance(identity, str) or not identity or len(identity.encode()) > 65536:
            raise ValueError("A bounded nonempty reservation identity is required.")
        if kind not in {"tool", "model", "output"} or not isinstance(units, int) or isinstance(units, bool) or units < 1:
            raise ValueError("A known reservation kind and positive whole units are required.")
        if scope.authority_id is None and (kind == "output" or fingerprint is not None or units != 1):
            raise PermissionError("Quantified reservations require retained authority.")
        if scope.authority_id is not None and (not isinstance(fingerprint, str) or not fingerprint or len(fingerprint.encode()) > 65536):
            raise ValueError("A bounded operation fingerprint is required.")
        root = scope.graph.run_id
        await self.lock_run(db, root)
        if scope.authority_id is not None:
            await self.database.authorize_scope(scope, db=db)
        else:
            await self.authorize(db, scope)
            root_id = self.root_authority_identity(root)
            if await db.get(AgentGraphAuthority, root_id) is not None:
                raise PermissionError("The admitted graph authority reference is missing.")
        fingerprint = hashlib.sha256(fingerprint.encode()).hexdigest() if fingerprint is not None else None
        identity = hashlib.sha256(identity.encode()).hexdigest()
        prior = await db.scalar(
            select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == root,
                AgentGraphReservation.kind == kind,
                AgentGraphReservation.identity == identity,
            )
        )
        if prior is not None:
            if prior.visit != scope.graph.visit:
                raise PermissionError("A graph dispatch identity belongs to a different visit.")
            if (prior.authority_id != scope.authority_id or prior.fingerprint != fingerprint
                    or (prior.reserved_units or 1) != units):
                raise PermissionError("A graph dispatch identity has a conflicting operation or authority.")
            return False
        admission = await db.get(AgentGraphAdmission, scope.turn_id)
        assert admission is not None and scope.graph is not None
        _admission, reservation_definition, _routes = await self.definition_for(
            db, scope.turn_id, invocation_id=scope.graph.invocation_id,
        )
        limits = reservation_definition.limits
        maximum = limits.tool_calls if kind == "tool" else limits.model_steps
        resource: GraphBudgetResource = "model_steps" if kind == "model" else "other"
        if scope.authority_id is not None:
            authorities = {row.id: row for row in (await db.scalars(
                select(AgentGraphAuthority).where(AgentGraphAuthority.root_turn_id == root)
            )).all()}
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == root, AgentGraphReservation.kind == kind,
            ))).all()
            ancestors: list[AgentGraphAuthority] = []
            current = authorities[scope.authority_id]
            while True:
                ancestors.append(current)
                if current.parent_id is None:
                    break
                current = authorities[current.parent_id]
            for ancestor in ancestors:
                policy = GraphAuthorityPolicy.model_validate_json(ancestor.policy)
                ceiling = {"tool": policy.tool_calls, "model": policy.model_steps, "output": policy.output_bytes}[kind]
                total = 0
                for row in rows:
                    descendant = row.authority_id
                    while descendant is not None and descendant != ancestor.id:
                        entry = authorities.get(descendant)
                        descendant = entry.parent_id if entry is not None else None
                    if descendant == ancestor.id or (row.authority_id is None and ancestor.parent_id is None):
                        total += row.settled_units if row.settled_units is not None else (row.reserved_units or 1)
                if total + units > ceiling:
                    raise GraphBudgetExceeded(
                        "The retained graph authority allowance is exhausted.", resource=resource,
                    )
            maximum = limits.tool_calls if kind == "tool" else limits.model_steps if kind == "model" else None
        local = ()
        if scope.graph.invocation_id is not None:
            local = (AgentGraphReservation.authority_id == scope.authority_id,)
        count = await db.scalar(
            select(func.coalesce(func.sum(func.coalesce(AgentGraphReservation.reserved_units, 1)), 0))
            .select_from(AgentGraphReservation)
            .where(
                AgentGraphReservation.turn_id == root,
                AgentGraphReservation.kind == kind,
                *local,
            )
        )
        if maximum is not None and (count or 0) + units > maximum:
            raise GraphBudgetExceeded("The finite graph dispatch allowance is exhausted.", resource=resource)
        db.add(
            AgentGraphReservation(
                id=hashlib.sha256(f"{root}/{kind}/{identity}".encode()).hexdigest(),
                turn_id=root,
                visit=scope.graph.visit,
                kind=kind,
                identity=identity,
                authority_id=scope.authority_id,
                fingerprint=fingerprint,
                reserved_units=units if scope.authority_id is not None else None,
            )
        )
        return True

    async def settle_output(self, db: AsyncSession, scope: RunScope, identity: str, *,
                            fingerprint: str, actual_bytes: int, result_digest: str) -> None:
        if scope.graph is None or scope.authority_id is None:
            raise PermissionError("Output settlement requires retained graph authority.")
        if (not isinstance(identity, str) or not identity or len(identity.encode()) > 65536
                or not isinstance(fingerprint, str) or not fingerprint or len(fingerprint.encode()) > 65536
                or not isinstance(result_digest, str) or not isinstance(actual_bytes, int)
                or isinstance(actual_bytes, bool) or actual_bytes < 0
                or len(result_digest) != 64 or any(c not in "0123456789abcdef" for c in result_digest)):
            raise ValueError("Output settlement requires bounded bytes and a SHA-256 digest.")
        await self.lock_run(db, scope.graph.run_id)
        authority = await db.get(AgentGraphAuthority, scope.authority_id)
        if (authority is None or authority.root_turn_id != scope.graph.run_id
                or authority.manifest_digest != scope.graph.manifest_digest
                or authority.scope_digest != await self._authority_scope_digest(db, scope, allow_disabled=True)):
            raise PermissionError("Output settlement does not bind the retained authority.")
        row = await db.scalar(select(AgentGraphReservation).where(
            AgentGraphReservation.turn_id == scope.graph.run_id,
            AgentGraphReservation.kind == "output",
            AgentGraphReservation.identity == hashlib.sha256(identity.encode()).hexdigest(),
        ))
        if (row is None or row.authority_id != scope.authority_id or row.reserved_units is None
                or row.visit != scope.graph.visit
                or row.fingerprint != hashlib.sha256(fingerprint.encode()).hexdigest()):
            raise PermissionError("Unknown output reservation.")
        if actual_bytes > row.reserved_units:
            raise GraphBudgetExceeded("Output exceeds its reserved byte allowance.")
        if row.settled_units is not None:
            if row.settled_units != actual_bytes or row.result_digest != result_digest:
                raise PermissionError("Output was already settled with a different result.")
            return
        row.settled_units = actual_bytes
        row.result_digest = result_digest

    @staticmethod
    async def lineage_turns(db: AsyncSession, admission: AgentGraphAdmission) -> tuple[GraphRunTurn, ...]:
        requested = await db.get(Turn, admission.turn_id)
        if requested is None:
            raise PermissionError("The admitted turn is unavailable.")
        rows = await db.execute(
            select(Turn.id, Turn.status, Turn.created_at, Turn.finished_at)
            .join(AgentGraphAdmission, AgentGraphAdmission.turn_id == Turn.id)
            .where(
                Turn.session_id == requested.session_id,
                AgentGraphAdmission.root_turn_id == admission.root_turn_id,
                AgentGraphAdmission.manifest_digest == admission.manifest_digest,
            )
            .order_by(Turn.created_at, Turn.id)
        )
        return tuple(GraphRunTurn.model_validate(row) for row in rows.mappings())

    async def _active_children(
        self, db: AsyncSession, run_id: str, parent: int, instant: datetime,
    ) -> list[int]:
        rows = (await db.execute(
            select(AgentGraphVisit, AgentGraphInvocation)
            .join(AgentGraphInvocation, AgentGraphInvocation.id == AgentGraphVisit.invocation_id)
            .where(
                AgentGraphVisit.turn_id == run_id,
                AgentGraphInvocation.root_turn_id == run_id,
                AgentGraphInvocation.cursor == AgentGraphVisit.ordinal,
                AgentGraphInvocation.authority_id == AgentGraphVisit.authority_id,
                AgentGraphInvocation.state.in_(("queued", "active")),
                AgentGraphInvocation.result.is_(None), AgentGraphInvocation.result_digest.is_(None),
                AgentGraphVisit.output.is_(None), AgentGraphVisit.output_digest.is_(None),
            )
            .order_by(AgentGraphVisit.ordinal)
        )).all()
        starts = await self._child_starts(db, [row[0] for row in rows])
        if not starts:
            return []
        callers = {child.parent_visit for visit, child in rows if visit.ordinal in starts}
        plans = self._step_plans(await db.scalars(select(AgentGraphVisit).where(
            AgentGraphVisit.turn_id == run_id, AgentGraphVisit.ordinal.in_(callers),
        )))
        closure = await self.pinned_closure(db, run_id)
        deadlines = {
            (item.graph.id, item.graph.revision, node.id): node.limits.deadline_seconds
            for item in closure.dependencies for node in AgentGraphDefinition.model_validate(item.definition).nodes
        }
        # A nested invocation can run only while its own caller is still open.
        live = {parent}
        for visit, child in rows:
            seconds = deadlines.get((child.graph_id, child.revision, visit.node_id))
            if (child.parent_visit in live and visit.ordinal in starts and seconds is not None
                    and self._step_branch(visit, child, plans) is not None
                    and instant < datetime.fromisoformat(child.deadline)
                    and instant < datetime.fromisoformat(visit.started_at) + timedelta(seconds=seconds)):
                live.add(visit.ordinal)
        return sorted(live - {parent})

    async def status(self, db: AsyncSession, turn_id: str) -> GraphRunStatus:
        binding, _ = await self.binding(db, turn_id)
        run = await db.get(AgentGraphRun, binding.run_id)
        admission = await db.get(AgentGraphAdmission, turn_id)
        assert run is not None and admission is not None
        turns = await self.lineage_turns(db, admission)
        turn = turns[-1]
        manifest = _persisted_manifest(admission.manifest)
        # A later branch can settle first. Only root deadlines can exhaust the whole run.
        query = (
            select(
                AgentGraphVisit.ordinal, AgentGraphVisit.node_id, AgentGraphVisit.started_at,
                (AgentGraphVisit.output.is_(None) & AgentGraphVisit.output_digest.is_(None)).label("pending"),
            )
            .where(
                AgentGraphVisit.turn_id == binding.run_id,
                AgentGraphVisit.invocation_id.is_(None),
            )
            .order_by(AgentGraphVisit.ordinal.desc())
        )
        visits = (await db.execute(query if manifest.uses_dag else query.limit(1))).all()
        if not visits:
            raise PermissionError("The graph visit cursor has no durable registration.")
        pending = [row for row in visits if row.pending]
        current = (pending or visits)[0]
        node = manifest.node(current.node_id)
        state = TypeAdapter(GraphRunState).validate_python(run.state)
        if state in {"active", "completed"} and turn.status in {"stopped", "failed"}:
            state = "stopped" if turn.status == "stopped" else "blocked"
        instant = datetime.now(UTC)
        if state == "active" and (instant >= datetime.fromisoformat(admission.deadline) or any(
            instant >= datetime.fromisoformat(row.started_at)
            + timedelta(seconds=manifest.node(row.node_id).limits.deadline_seconds)
            for row in pending
        )):
            state = "exhausted"
        active = [row.ordinal for row in reversed(pending)] if state == "active" else []
        visit_count, transitions = visits[0].ordinal, run.transitions
        if any(isinstance(item, SubworkflowNode) for item in manifest.nodes):
            visit_count, transitions = await self.consumption(db, binding.run_id)
            if active and isinstance(node, SubworkflowNode):
                active.extend(await self._active_children(db, binding.run_id, current.ordinal, instant))
        model_steps = await db.scalar(
            select(func.count())
            .select_from(AgentGraphReservation)
            .where(
                AgentGraphReservation.turn_id == binding.run_id,
                AgentGraphReservation.kind == "model",
            )
        )
        tool_calls = await db.scalar(
            select(func.count())
            .select_from(AgentGraphReservation)
            .where(
                AgentGraphReservation.turn_id == binding.run_id,
                AgentGraphReservation.kind == "tool",
            )
        )
        from .inference_usage import InferenceUsage

        if self.database.product_mode == "existing":
            from .product_inference import ProductInferenceRequest

            lineage = select(AgentGraphAdmission.turn_id).where(
                AgentGraphAdmission.root_turn_id == binding.run_id
            )
            physical = await db.scalar(
                select(func.count())
                .select_from(ProductInferenceRequest)
                .join(
                    InferenceUsage,
                    InferenceUsage.request_key == ProductInferenceRequest.request_key,
                )
                .where(
                    ProductInferenceRequest.turn_id.in_(lineage),
                    ProductInferenceRequest.status != "not_dispatched",
                    InferenceUsage.graph_run_id == binding.run_id,
                )
            )
        else:
            physical = await db.scalar(
                select(func.count())
                .select_from(InferenceUsage)
                .where(
                    InferenceUsage.graph_run_id == binding.run_id,
                    InferenceUsage.status != "not_dispatched",
                )
            )
        selection = getattr(node, "selection", None)
        tools = getattr(node, "tools", ())
        capability = await self.capability_report(db, binding.run_id)
        limits = manifest.limits
        remaining_seconds = max(
            0, int((datetime.fromisoformat(admission.deadline) - datetime.now(UTC)).total_seconds())
        )
        run_limits = (
            self._run_limit("visits", limits.visits, visit_count),
            self._run_limit("transitions", limits.transitions, transitions),
            self._run_limit("model_steps", limits.model_steps, model_steps or 0),
            self._run_limit("tool_calls", limits.tool_calls, tool_calls or 0),
            GraphRunLimit(
                name="deadline", unit="seconds", limit=limits.deadline_seconds,
                # The admitted deadline starts when the admitted turn was created.
                used=max(0, limits.deadline_seconds - remaining_seconds),
                remaining=remaining_seconds,
                state="exhausted" if remaining_seconds <= 0 else "available",
            ),
        )
        exhaustion_reason = None
        if state == "exhausted":
            exhausted = [item.name for item in run_limits if item.state == "exhausted"]
            # A visit deadline can exhaust the run without exhausting any
            # run-level limit. Never name the root deadline when its remaining
            # time is still available.
            exhaustion_reason = cast(
                Literal["visits", "transitions", "model_steps", "tool_calls", "deadline"],
                exhausted[0],
            ) if exhausted else None
        return GraphRunStatus(
            turn_id=turn_id,
            run_id=binding.run_id,
            turns=turns,
            active_visits=tuple(active),
            graph=binding.graph,
            manifest_digest=binding.manifest_digest,
            node_id=current.node_id,
            selection=selection,
            tools=tools,
            visit=current.ordinal,
            transitions=transitions,
            model_steps=model_steps or 0,
            tool_calls=tool_calls or 0,
            inference_requests=physical or 0,
            state=state,
            deadline=admission.deadline,
            limits=run_limits,
            exhaustion_reason=exhaustion_reason,
            capabilities=capability.capabilities if capability else (),
            runner=capability.runner if capability else None,
            result=await read_result_receipt(db, self.database, binding.run_id),
        )

    @staticmethod
    def _run_limit(
        name: Literal["visits", "transitions", "model_steps", "tool_calls"],
        limit: int, used: int,
    ) -> GraphRunLimit:
        remaining = max(0, limit - used)
        return GraphRunLimit(
            name=name, unit="count", limit=limit, used=used, remaining=remaining,
            state="exhausted" if remaining <= 0 else "available",
        )

    async def saved_host_calls(
        self, db: AsyncSession, turn_id: str,
    ) -> tuple[SavedHostCall, ...]:
        """Saved deterministic host calls of the turn's own run, listed without payloads.

        The conversation adds these to its existing action list. The action
        endpoint still re-validates the exact turn, run and call on read.
        """
        try:
            admission, definition, _ = await self.definition_for(db, turn_id)
        except (PermissionError, KeyError, ValueError):
            # The list is additive: an incomplete or damaged admission never
            # breaks the conversation's own progress read.
            return ()
        if admission.root_turn_id != turn_id:
            return ()
        nodes = {node.id: node for node in definition.nodes if _host_read_operation(node) is not None}
        if not nodes:
            return ()
        rows = (await db.execute(select(
            AgentGraphVisit.ordinal, AgentGraphVisit.node_id, AgentGraphReservation.identity,
        ).join(AgentGraphReservation, (AgentGraphReservation.turn_id == AgentGraphVisit.turn_id)
               & (AgentGraphReservation.visit == AgentGraphVisit.ordinal)).where(
            AgentGraphVisit.turn_id == turn_id,
            AgentGraphVisit.invocation_id.is_(None),
            AgentGraphVisit.ordinal.between(1, definition.limits.visits),
            AgentGraphVisit.node_id.in_(tuple(nodes)),
            AgentGraphReservation.kind == "tool",
        ).order_by(AgentGraphVisit.ordinal).limit(definition.limits.tool_calls + 1))).all()
        if len(rows) > definition.limits.tool_calls:
            return ()
        by_visit: dict[tuple[int, str], set[str]] = {}
        for ordinal, node_id, identity in rows:
            by_visit.setdefault((ordinal, node_id), set()).add(identity)
        return tuple(call for (ordinal, node_id), reservations in by_visit.items()
                     for call in _saved_host_calls(nodes[node_id], ordinal, turn_id, reservations))

    async def _retired_launch_effect_id(
        self, db: AsyncSession, admission: AgentGraphAdmission, visit: AgentGraphVisit,
        node: DeterministicNode, origin: Turn,
    ) -> str | None:
        from pydantic_ai.exceptions import ToolFailed

        from .connections import scoped_operation_name
        from .connector_effects import (
            RETIRED_PIPING_LAUNCH,
            load_evidence,
            retired_piping_launch_acknowledgement,
        )
        from .source_captures import host_call_id

        name = scoped_operation_name("piping_playbook", node.grant_id, RETIRED_PIPING_LAUNCH)
        expected = self.pin(admission, node, visit.ordinal)
        rows = list(await db.scalars(select(Effect).join(
            AgentGraphAdmission, AgentGraphAdmission.turn_id == Effect.turn_id,
        ).where(
            AgentGraphAdmission.root_turn_id == expected.run_id, Effect.session_id == origin.session_id,
            Effect.actor_id == origin.actor_id, Effect.tool_name == name, Effect.state == "confirmed",
        ).limit(2)))
        if len(rows) != 1:
            return None
        row = rows[0]
        try:
            evidence = load_evidence(self.database, row)
        except (InvalidToken, ToolFailed):
            return None
        scope, receipt = evidence.binding.scope, evidence.binding
        if (
            receipt.operation != RETIRED_PIPING_LAUNCH or receipt.grant_id != node.grant_id
            or (scope.actor_id, scope.session_id, scope.turn_id) != (row.actor_id, row.session_id, row.turn_id)
            or scope.graph != expected or scope.authority != ExecutionContext("private", "web")
            or scope.authority_id is None or receipt.run_id != scope.root_run_id
            or receipt.call_id != host_call_id(visit.ordinal) or row.id != receipt.effect_id()
            or evidence.phase != "dispatch_claimed" or evidence.dispatch is None
            or retired_piping_launch_acknowledgement(evidence.acknowledgement) is None
        ):
            return None
        authority = await db.get(AgentGraphAuthority, scope.authority_id)
        if (authority is None or authority.parent_id is not None
                or authority.root_turn_id != expected.run_id or authority.manifest_digest != expected.manifest_digest):
            return None
        return row.id

    async def steps(
        self, db: AsyncSession, turn_id: str, *, after: int = 0, limit: int = 50,
        objects: ObjectStore | None = None, viewer_id: str | None = None,
    ) -> GraphSteps:
        """Cursor-paged durable step history; never reconstructs an unrecorded field."""
        binding, _ = await self.binding(db, turn_id)
        admission = await db.get(AgentGraphAdmission, turn_id)
        if admission is None:
            raise PermissionError("The admitted graph is unavailable.")
        definition = _persisted_manifest(admission.manifest)
        from app.connectors import CONTEXT_OPERATIONS

        from .connector_effects import RETIRED_PIPING_LAUNCH
        from .context.wiring import run_manifests

        # Retiring an operation must not widen access to its historical outputs.
        retired_launch = any(isinstance(node, DeterministicNode) and node.operation == RETIRED_PIPING_LAUNCH
                             for node in definition.nodes)
        origin = await db.get(Turn, turn_id) if retired_launch and viewer_id is not None else None
        if origin is not None and origin.actor_id != viewer_id:
            origin = None
        # A manifest needs its object store to become a receipt; without one the
        # projection claims nothing rather than reporting every visit as damaged.
        manifests = await run_manifests(db, objects, binding.run_id) if objects is not None else []
        visits = list((await db.scalars(select(AgentGraphVisit).where(
            AgentGraphVisit.turn_id == binding.run_id,
            AgentGraphVisit.ordinal > after,
        ).order_by(AgentGraphVisit.ordinal).limit(limit + 1))).all())
        more = len(visits) > limit
        visits = visits[:limit]
        child_starts = await self._child_starts(db, visits)
        receipt_ids = [self._subworkflow_terminal_identity(visit) for visit in visits if visit.plan and visit.output]
        receipt_ids.extend(self._visit_finished_identity(visit) for visit in visits if visit.output_digest)
        receipts = {row.identity: row for row in await db.scalars(
            select(Event).where(Event.identity.in_(receipt_ids))
        )} if receipt_ids else {}
        from .inference_usage import InferenceUsage

        # Run totals cover every durable visit, so a later page never changes them.
        history = list((await db.scalars(select(AgentGraphVisit).where(
            AgentGraphVisit.turn_id == binding.run_id,
        ).order_by(AgentGraphVisit.ordinal))).all())
        children = {v.invocation_id for v in visits if v.invocation_id is not None}
        invocations = {row.id: row for row in await db.scalars(select(AgentGraphInvocation).where(
            AgentGraphInvocation.root_turn_id == binding.run_id, AgentGraphInvocation.id.in_(children),
        ))} if children else {}
        plan_ordinals = {v.ordinal for v in visits if v.plan} | {row.parent_visit for row in invocations.values()}
        plans = self._step_plans(v for v in history if v.ordinal in plan_ordinals)
        ledger = list((await db.scalars(select(InferenceUsage).where(
            InferenceUsage.graph_run_id == binding.run_id,
        ).order_by(InferenceUsage.created_at, InferenceUsage.id))).all())
        reserved = await self._reserved_amounts(db, binding.run_id, ledger)
        attempts: dict[int, list[RecordedAttempt]] = {}
        for usage in ledger:
            if usage.graph_visit is not None:
                attempts.setdefault(usage.graph_visit, []).append(
                    record_attempt(usage, reserved.get(usage.request_key))
                )
        reservations: dict[int, dict[str, int]] = {}
        reserved_units: dict[str, int] = {}
        for ordinal, kind, count in await db.execute(select(
            AgentGraphReservation.visit, AgentGraphReservation.kind, func.count(),
        ).where(
            AgentGraphReservation.turn_id == binding.run_id,
        ).group_by(AgentGraphReservation.visit, AgentGraphReservation.kind)):
            reservations.setdefault(ordinal, {})[kind] = count
            reserved_units[kind] = reserved_units.get(kind, 0) + count
        steps = []
        from .agent_graph_artifacts import handoff_sources
        from .agent_graph_rework import history as rework_history
        from .agent_graph_wait import GraphWaits

        waits = GraphWaits(self.database)
        consumers = {need.node_id for need in definition.needs if need.artifact_ids}
        root = await db.get(Turn, binding.run_id) if consumers else None
        try:
            rework = await rework_history(db, self.database, binding.run_id, definition)
        except PermissionError:
            rework = None
        definitions: dict[str | None, AgentGraphDefinition] = {None: definition}
        for index, visit in enumerate(visits):
            if visit.invocation_id is not None and visit.invocation_id not in definitions:
                _child_admission, child_definition, _routes = await self.definition_for(
                    db, turn_id, invocation_id=visit.invocation_id,
                )
                definitions[visit.invocation_id] = child_definition
            visit_definition = definitions[visit.invocation_id]
            node = visit_definition.node(visit.node_id)
            handoffs = {}
            if visit.invocation_id is None and node.id in consumers and root is not None:
                scope = RunScope(
                    root.session_id, root.id, root.actor_id, root.model, graph=self.pin(admission, node, visit.ordinal),
                )
                handoffs = await handoff_sources(db, self.database, scope, definition, visit, history, rework)
            rows = attempts.get(visit.ordinal, [])
            assessment = visit_usage(rows)
            costs = [row.amount for row in rows if row.amount is not None]
            inputs = [row.input_tokens for row in rows if row.input_tokens is not None]
            outputs = [row.output_tokens for row in rows if row.output_tokens is not None]
            output_data = None
            outcome = None
            summary = None
            artifacts: tuple[str, ...] = ()
            error = None
            effect_id = None
            missing_output = False
            missing_terminal = False
            if visit.output:
                parsed = None
                try:
                    unsealed = self.database.security.unseal(visit.output).decode()
                    parsed = NodeResult.model_validate_json(unsealed)
                    output_data = parsed.data if parsed.data else None
                    outcome, summary, artifacts = parsed.outcome, parsed.summary, parsed.artifacts
                    error = parsed.error
                except (InvalidToken, ValueError, KeyError, TypeError):
                    missing_output = True
                if isinstance(node, SubworkflowNode):
                    event = receipts.get(self._subworkflow_terminal_identity(visit))
                    try:
                        if event is None or parsed is None or content_digest(parsed) != visit.output_digest:
                            raise PermissionError("The subworkflow terminal receipt is unavailable.")
                        terminal = self._subworkflow_terminal_receipt(event, visit)
                    except PermissionError:
                        missing_terminal = True
                    else:
                        if terminal.stop_reasons:
                            output_data = {
                                **parsed.data,
                                "stop_reasons": [reason.model_dump(mode="json") for reason in terminal.stop_reasons],
                            }
            if retired_launch and visit.invocation_id is None:
                if origin is None:
                    output_data = None
                elif isinstance(node, DeterministicNode) and node.operation == RETIRED_PIPING_LAUNCH:
                    effect_id = await self._retired_launch_effect_id(db, admission, visit, node, origin)
            missing = []
            plan = plans.get((visit.ordinal, visit.node_id))
            child = invocations.get(visit.invocation_id) if visit.invocation_id is not None else None
            if visit.plan is not None and plan is None:
                missing.append("plan")
            if missing_terminal:
                missing.append("subworkflow_terminal_receipt")
            reasoning = [row.reasoning_tokens for row in rows if row.reasoning_tokens is not None]
            if missing_output:
                missing.append("node_output")
            if not rows:
                missing.append("inference_usage")
            elif len(costs) != len(rows):
                missing.append("cost")
            if rows and (len(inputs) != len(rows) or len(outputs) != len(rows)):
                missing.append("tokens")
            if visit.output_digest is None:
                missing.append("output_digest")
            if visit.conversation_ref is None:
                missing.append("conversation_ref")
            next_started = visits[index + 1].started_at if index + 1 < len(visits) else None
            used, re_evaluated = self._context_window(manifests, visit.started_at, next_started)
            context = None
            expected = False
            if isinstance(node, DeterministicNode) and node.operation in CONTEXT_OPERATIONS:
                expected = True
                context = self._context_receipt(None, re_evaluated)
            elif isinstance(node, AgentNode) and node.context is not None:
                expected = True
                context = self._context_receipt(used, re_evaluated)
            if expected and context is None:
                missing.append("context_manifest")
            steps.append(GraphStep(
                ordinal=visit.ordinal, node_id=visit.node_id, node_kind=node.kind,
                operation=self._node_operation(node),
                selection=node.selection if isinstance(node, AgentNode | DecisionNode) else None,
                recorded_models=tuple(sorted({row.model for row in rows if row.model})),
                response_models=tuple(sorted({row.response_model for row in rows if row.response_model})),
                reasoning_tokens=sum(reasoning) if reasoning else None,
                plan=plan,
                registered_at=visit.started_at if visit.invocation_id is not None else None,
                started_at=child_starts.get(visit.ordinal) if visit.invocation_id is not None else visit.started_at,
                finished_at=self._visit_finished_at(receipts.get(self._visit_finished_identity(visit)), visit),
                output_digest=visit.output_digest, conversation_ref=visit.conversation_ref,
                next_visit=visit.next_visit,
                model_reservations=reservations.get(visit.ordinal, {}).get("model", 0),
                tool_reservations=reservations.get(visit.ordinal, {}).get("tool", 0),
                inference_requests=len(rows),
                input_tokens=sum(inputs) if inputs else None,
                output_tokens=sum(outputs) if outputs else None,
                # The known subtotal stays null when nothing was priced; it is
                # never replaced by a zero that looks settled.
                cost_usd=assessment.cost.known_usd,
                attempts=assessment.attempts,
                attempts_limited=assessment.limited,
                cost=assessment.cost,
                retried_attempts=assessment.retried_attempts,
                delegated=visit.invocation_id is not None,
                branch=self._step_branch(visit, child, plans) if child else None,
                updated_at=assessment.updated_at,
                outcome=outcome,
                summary=summary,
                output_data=output_data,
                handoffs=handoffs,
                **({"effect_id": effect_id} if effect_id is not None else {}),
                artifacts=artifacts,
                error=error,
                wait=(await waits.progress(db, self.pin(admission, node, visit.ordinal))
                      if isinstance(node, WaitNode) and visit.invocation_id is None else None),
                context=context,
                missing=tuple(missing),
            ))
        # A runner-backed tool call has no price owner. Only claim the gap when
        # the run both admitted such a tool and actually recorded tool calls.
        compute_tools = (
            reserved_units.get("tool", 0) > 0
            and await self._requires_computer(db, admission, definition, history)
        )
        usage = run_usage(
            [(visit.invocation_id, visit.node_id, attempts.get(visit.ordinal, ())) for visit in history],
            tool_reservations=reserved_units.get("tool", 0),
            compute_tools=compute_tools,
        )
        gaps = ["effect_to_visit_not_recorded", "prompts_and_reasoning_not_returned"]
        if usage.unrecorded_attempts:
            gaps.insert(0, "attempt_phase_not_recorded")
        if reserved_units.get("tool", 0):
            gaps.append("tool_charges_not_recorded")
        if compute_tools:
            gaps.append("compute_charges_not_recorded")
        coverage = [
            "agent_graph_visits", "agent_graph_reservations", "inference_usage_by_visit",
            "inference_usage_attempts", "typed_node_outputs",
        ]
        if reserved:
            coverage.append("product_inference_reservations")
        return GraphSteps(
            turn_id=turn_id, run_id=binding.run_id, steps=tuple(steps),
            next_after=visits[-1].ordinal if more and visits else None,
            usage=usage,
            coverage=tuple(coverage),
            gaps=tuple(gaps),
        )

    @staticmethod
    def _context_window(
        manifests: list[tuple[Artifact, ContextManifest]], started_at: str, ended_at: str | None,
    ) -> tuple[tuple[Artifact, ContextManifest] | None, tuple[Artifact, ContextManifest] | None]:
        """The newest manifest admitted before the visit and the one it re-evaluated."""
        return (
            next((item for item in reversed(manifests) if item[0].created_at <= started_at), None),
            next((item for item in reversed(manifests) if item[0].created_at > started_at
                  and (ended_at is None or item[0].created_at < ended_at)), None),
        )

    @staticmethod
    def _context_receipt(
        used: tuple[Artifact, ContextManifest] | None,
        re_evaluated: tuple[Artifact, ContextManifest] | None,
    ) -> ContextReceipt | None:
        """Project the admitted receipt from retained manifests; never from another visit."""
        from .context.wiring import manifest_ref, revisions

        chosen = re_evaluated or used
        if chosen is None:
            return None
        row, manifest = chosen
        return ContextReceipt(
            input_id=manifest.input_id, manifest=manifest_ref(row), status=manifest.status,
            used=revisions(used[1] if used else None),
            refreshed=revisions(re_evaluated[1] if re_evaluated else None),
        )

    async def _reserved_amounts(
        self, db: AsyncSession, run_id: str, ledger: list[Any],
    ) -> dict[str, str]:
        """Worst-case USD held for a request, keyed once by its durable request."""
        if (not ledger or getattr(self.database, "product_mode", "standalone") != "existing"):
            return {}
        from .inference_usage import InferenceUsage
        from .product_inference import ProductInferenceRequest

        rows = await db.execute(select(
            ProductInferenceRequest.request_key, ProductInferenceRequest.reserved_usd,
        ).join(
            InferenceUsage, InferenceUsage.request_key == ProductInferenceRequest.request_key,
        ).where(
            InferenceUsage.graph_run_id == run_id,
            ProductInferenceRequest.status != "not_dispatched",
        ))
        return {key: value for key, value in rows if value is not None}

    async def _requires_computer(
        self, db: AsyncSession, admission: AgentGraphAdmission,
        definition: AgentGraphDefinition, history: list[AgentGraphVisit],
    ) -> bool:
        """Whether any admitted graph of this run can call a runner-backed tool."""
        if not any(visit.invocation_id is not None for visit in history):
            return self.requires_computer(definition)
        closure = await self.pinned_closure(db, admission.turn_id)
        return any(
            self.requires_computer(AgentGraphDefinition.model_validate(dependency.definition))
            for dependency in closure.dependencies
        ) or self.requires_computer(definition)

    @staticmethod
    def _node_operation(node: GraphNode) -> str | None:
        """The authored operation of a non-model node, never a model's reasoning.

        A workspace command's argv can carry local paths or values, so only its
        declared operation is projected.
        """
        if isinstance(node, DeterministicNode):
            return node.operation
        if isinstance(node, WorkspaceNode):
            return node.operation
        if isinstance(node, ConditionNode):
            return node.predicate
        if isinstance(node, WaitNode):
            return node.wait.kind
        if isinstance(node, EvidenceGateNode):
            return "evidence_gate"
        if isinstance(node, SubworkflowNode):
            return "subworkflow"
        return None

    def _step_branch(
        self, visit: AgentGraphVisit, child: AgentGraphInvocation,
        plans: dict[tuple[int, str], GraphStepPlan | None],
    ) -> GraphStepBranch | None:
        plan = plans.get((child.parent_visit, child.node_id))
        if (plan is None or child.parent_visit >= visit.ordinal or child.authority_id != visit.authority_id
                or child.graph_id != plan.graph.id or child.revision != plan.graph.revision):
            return None
        try:
            item, attempt = self.subworkflow_slot_parts(child.item_ordinal)
        except PermissionError:
            return None
        if item >= plan.items or child.id != self.subworkflow_invocation_identity(
            visit.turn_id, child.parent_visit, child.node_id, item, attempt,
        ):
            return None
        interruption = None
        # A child can finish several steps before it is interrupted. Its receipt
        # describes only the outstanding cursor, not the earlier results.
        if (child.cursor == visit.ordinal and child.terminal_edge is None
                and visit.output is None and visit.output_digest is None
                and child.state in ("cancelled", "failed") and self._verified_interruption(child)):
            interruption = child.state
        return GraphStepBranch(
            parent_visit=child.parent_visit, item_ordinal=item if plan.item_key is not None else None,
            attempt=attempt, interruption=interruption,
        )

    def _verified_interruption(self, child: AgentGraphInvocation) -> bool:
        try:
            receipt = self._sealed_invocation_payload(child)
        except (PermissionError, ValueError):
            return False
        empty = {"mapped_data": {}, "terminal_edge": None}
        # Only cancel_undispatched and exhaust write an empty, stateless receipt.
        if receipt == empty:
            return (child.state, child.error_code) in (
                ("cancelled", "not_dispatched"), ("failed", "authority_exhausted"),
            )
        return isinstance(child.error_code, str) and receipt == {
            **empty, "state": child.state, "error_code": child.error_code,
        }

    def _step_plans(self, visits: Iterable[AgentGraphVisit]) -> dict[tuple[int, str], GraphStepPlan | None]:
        return {(v.ordinal, v.node_id): self._step_plan(v) for v in visits}

    def _step_plan(self, visit: AgentGraphVisit) -> GraphStepPlan | None:
        """Project a retained plan only after its recorded fingerprint matches."""
        if visit.plan is None or visit.plan_fingerprint is None:
            return None
        try:
            raw = self.database.security.unseal(visit.plan)
            if hashlib.sha256(raw).hexdigest() != visit.plan_fingerprint:
                return None
            plan = SubworkflowPlan.model_validate_json(raw)
        except (InvalidToken, ValueError):
            return None
        if (plan.visit != visit.ordinal or plan.node_id != visit.node_id
                or any(item.ordinal != index or item.invocation_id != self.subworkflow_invocation_identity(
                    visit.turn_id, visit.ordinal, visit.node_id, index, 0,
                ) for index, item in enumerate(plan.items))):
            return None
        return GraphStepPlan(
            kind="subworkflow", receipt=plan.digest, graph=plan.graph,
            dependency_digest=plan.dependency_digest, items=len(plan.items),
            item_key=plan.item_key, index_key=plan.index_key,
            max_concurrency=plan.max_concurrency, on_error=plan.on_error,
            workspace=plan.workspace, deadline=plan.deadline.isoformat(),
        )

    async def previous_outputs(
        self, db: AsyncSession, binding: GraphBinding, definition: AgentGraphDefinition,
    ) -> dict[str, dict[str, Any]]:
        """Read only integrity-checked settled outputs from earlier visits."""
        query = select(AgentGraphVisit).where(
            AgentGraphVisit.turn_id == binding.run_id, AgentGraphVisit.ordinal < binding.visit,
        )
        query = query.where(AgentGraphVisit.invocation_id.is_(None)) if binding.invocation_id is None else query.where(
            AgentGraphVisit.invocation_id == binding.invocation_id,
        )
        visits = list((await db.scalars(query.order_by(AgentGraphVisit.ordinal))).all())
        results: dict[str, dict[str, Any]] = {}
        exclusive_sources = {
            ref.node_id for item in definition.node(binding.node_id).inputs.values()
            if isinstance(item, ExclusiveReferenceBinding) for ref in item.sources
        }
        from .agent_graph_predicates import validate_json_value

        for v in visits:
            if not v.output or not v.output_digest:
                raise PermissionError("An earlier graph visit is unsettled.")
            try:
                raw_output = self.database.security.unseal(v.output)
                parsed = NodeResult.model_validate_json(raw_output)
            except Exception as error:
                raise PermissionError("An earlier graph output is corrupt.") from error
            if _persisted_digest(raw_output) != v.output_digest:
                raise PermissionError("An earlier graph output failed integrity verification.")
            try:
                source_node = definition.node(v.node_id)
            except StopIteration as error:
                raise PermissionError("An earlier graph visit has an unknown node.") from error
            if parsed.outcome not in source_node.outcomes:
                raise PermissionError("An earlier graph output has an undeclared outcome.")
            failed = (
                isinstance(source_node, DeterministicNode) and parsed.outcome == source_node.error_outcome
            ) or (
                isinstance(source_node, ConditionNode)
                and parsed.outcome in {source_node.missing_outcome, source_node.error_outcome}
            ) or (
                isinstance(source_node, WaitNode)
                and parsed.outcome in {source_node.timeout_outcome, source_node.unavailable_outcome}
            )
            if not failed and any(field not in parsed.data for field in source_node.outputs):
                raise PermissionError("An earlier graph output is missing a declared field.")
            try:
                validate_json_value(parsed.data)
            except ValueError as error:
                raise PermissionError("An earlier graph output is invalid.") from error
            if exclusive_sources and (v.node_id == binding.node_id or v.node_id in exclusive_sources and v.node_id in results):
                raise ValueError("An exclusive graph input and each source must be visited once.")
            results[v.node_id] = parsed.data
        return results

    async def webhook_inputs(self, db: AsyncSession, root_turn_id: str) -> dict[str, Any]:
        value = await db.scalar(select(Event.content).where(
            Event.identity == f"{GRAPH_WEBHOOK_INPUT}:{root_turn_id}",
            Event.kind == GRAPH_WEBHOOK_INPUT, Event.turn_id == root_turn_id,
        ))
        if value is None:
            return {}
        try:
            return _persisted_object(self.database.security.unseal(value))
        except InvalidToken:
            raise PermissionError("The admitted webhook inputs are unreadable.") from None

    @staticmethod
    def resolve_inputs(
        node: GraphNode, context_data: dict[str, Any], prompt: str, definition: AgentGraphDefinition,
        incoming: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from .agent_graph_predicates import PredicateMissing, validate_json_value

        parameters = {parameter.key: parameter for parameter in getattr(definition, "parameters", ())}
        resolved: dict[str, Any] = {}
        for key, binding in getattr(node, "inputs", {}).items():
            if binding.kind == "input":
                if binding.key == "prompt":
                    resolved[key] = prompt
                elif incoming is not None and binding.key in incoming:
                    resolved[key] = incoming[binding.key]
                else:
                    # An optional, unset launch parameter is absent data, not a
                    # broken webhook/child/undeclared binding. Omit only this
                    # node input; every other missing source still fails closed.
                    parameter = parameters.get(binding.key)
                    if parameter is not None and not parameter.required and parameter.default is None:
                        continue
                    raise PredicateMissing("The admitted graph input is unavailable.")
            else:
                resolved[key] = AgentGraphs._resolve_binding(binding, context_data, definition)
        validate_json_value(resolved)
        return resolved

    async def execute_deterministic(self, scope: RunScope, input_id: str | None = None) -> NodeResult:
        return await self._dispatch_deterministic(scope, input_id, recover=False)

    async def recover_deterministic(self, scope: RunScope, input_id: str | None = None) -> NodeResult:
        return await self._dispatch_deterministic(scope, input_id, recover=True)

    async def _dispatch_deterministic(
        self, scope: RunScope, input_id: str | None, *, recover: bool,
    ) -> NodeResult:
        if scope.graph is None or not input_id:
            raise PermissionError("Missing graph binding.")
        grant: Grant | None = None
        fingerprint: str | None = None
        operation_identity: str | None = None
        output_identity: str | None = None
        output_hold: int | None = None
        publication_source_sha: str | None = None
        async with self.database.sessions.begin() as db:
            await self.database.authorize_scope(scope, input_id=input_id, db=db)
            node = await self.authorize(db, scope)
            binding = scope.graph
            if not isinstance(node, (DeterministicNode, WorkspaceNode)):
                raise PermissionError("Active node is not a deterministic operation.")
            _admission, definition, _routes = await self.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            context_data = (
                {} if definition.uses_dag else await self.previous_outputs(db, binding, definition)
            )
            inputs = await self.resolve_node_inputs(db, scope, node, context_data, definition)
            if definition.uses_dag and "graph_outputs" in inputs:
                # Handoffs are graph data, never provider arguments: a node that
                # needs an artifact must be a workflow node, not a connector call.
                raise PermissionError("A deterministic DAG node cannot receive artifact inputs.")
            if isinstance(node, DeterministicNode) and node.operation == "gitlab_create_merge_request":
                producer = self.publication_commit_node(definition, node)
                settled = context_data.get(producer.id, {})
                sha = settled.get("id")
                if (settled.get("branch") != inputs["source_branch"]
                        or settled.get("project_id") != inputs["project_id"]
                        or not isinstance(sha, str) or re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha) is None):
                    raise PermissionError("The earlier GitLab commit receipt is not available at the selected head.")
                publication_source_sha = sha

            if isinstance(node, WorkspaceNode):
                from .runner_capacity import RunnerCapacity
                from .runner_contracts import RunnerScope

                workspace = cast(Any, node.workspace)
                if scope.authority_id is not None:
                    if any(grant.policy.get("browser_only", False) for grant in scope.grants):
                        raise PermissionError("Browser-only policy prohibits workspace commands.")
                    await self.authorize_authority(db, scope, operation=node.operation)
                    fingerprint = json.dumps([node.operation, node.model_dump(mode="json"), inputs],
                                             sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
                    operation_identity = f"{binding.run_id}:visit:{binding.visit}"
                    output_identity = operation_identity + ":output"
                    output_hold = (
                        await self.recovery_output_hold(db, scope, output_identity, fingerprint=fingerprint)
                        if recover else await self.output_allowance(db, scope)
                    )
                if set(inputs) - {"stdin"} or (
                    "stdin" in inputs and (
                        not isinstance(inputs["stdin"], str) or "\x00" in inputs["stdin"]
                        or len(inputs["stdin"].encode("utf-8")) > 65536
                    )
                ):
                    raise ValueError("Workspace stdin must be a string of at most 65536 bytes.")
                runner_scope = RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key)
                if workspace.scope != runner_scope:
                    raise PermissionError("The workspace belongs to another execution scope.")
                binding_runner = await RunnerCapacity(self.database).resolve(
                    scope.session_id, runner_scope,
                    workspace_id=f"{workspace.runner_id}:{workspace.storage_id}", db=db,
                )
                if binding_runner.identity != workspace:
                    raise PermissionError("The configured workspace identity changed.")
                if not recover and await self.remaining_seconds(db, scope, node) <= node.command.timeout_seconds:
                    raise GraphBudgetExceeded("The workspace command cannot fit within the graph deadline.")
                if not recover:
                    if scope.authority_id is None:
                        await self.reserve(db, scope, "tool", f"{binding.run_id}:visit:{binding.visit}")
                    else:
                        assert operation_identity is not None and fingerprint is not None
                        assert output_identity is not None and output_hold is not None
                        await self.reserve(db, scope, "tool", operation_identity, fingerprint=fingerprint)
                        await self.reserve(db, scope, "output", output_identity, fingerprint=fingerprint, units=output_hold)
            else:
                from app.capabilities import descriptor_for

                desc = descriptor_for(node.operation)
                if desc is None:
                    raise PermissionError(f"Unknown operation '{node.operation}'.")
                if desc.remote_inference:
                    raise PermissionError("Remote inference is not admitted for deterministic execution.")
                candidates = [grant for grant in scope.grants if grant.id == node.grant_id and grant.kind == desc.provider]
                if len(candidates) != 1:
                    raise PermissionError("The selected grant is unavailable or ambiguous.")
                grant = candidates[0]
                if desc.effect != "read" and grant.read_only:
                    raise PermissionError("The admitted grant is read-only; mutation is not authorized.")
                if grant.policy.get("browser_only", False):
                    raise PermissionError("Browser-only policy prohibits connector dispatch.")
                if scope.authority_id is not None:
                    await self.authorize_authority(db, scope, operation=node.operation, grant_id=grant.id)
                    fingerprint = json.dumps([node.operation, grant.id, inputs], sort_keys=True,
                                             separators=(",", ":"), ensure_ascii=False, allow_nan=False)
                    operation_identity = f"{binding.run_id}:visit:{binding.visit}"
                    output_identity = operation_identity + ":output"
                    output_hold = (
                        await self.recovery_output_hold(db, scope, output_identity, fingerprint=fingerprint)
                        if recover else await self.output_allowance(db, scope)
                    )
                if not recover:
                    if scope.authority_id is None:
                        await self.reserve(db, scope, "tool", f"{binding.run_id}:visit:{binding.visit}")
                    else:
                        assert operation_identity is not None and fingerprint is not None
                        assert output_identity is not None and output_hold is not None
                        created = await self.reserve(db, scope, "tool", operation_identity, fingerprint=fingerprint)
                        if not created:
                            raise PermissionError("An earlier connector dispatch cannot be repeated.")
                        await self.reserve(db, scope, "output", output_identity, fingerprint=fingerprint, units=output_hold)

        if isinstance(node, WorkspaceNode):
            from .workspace_operations import WorkspaceOperations

            result = await WorkspaceOperations(self.database).execute(scope, node, inputs, input_id, recover=recover)
            output = self.workspace_result(node, result)
            if scope.authority_id is not None:
                assert output_identity is not None and fingerprint is not None and output_hold is not None
                encoded = output.model_dump_json().encode()
                if len(encoded) > output_hold:
                    raise GraphBudgetExceeded("The workspace output exceeds its reserved allowance.")
                async with self.database.sessions.begin() as db:
                    await self.settle_output(db, scope, output_identity, fingerprint=fingerprint,
                                             actual_bytes=len(encoded), result_digest=hashlib.sha256(encoded).hexdigest())
                async with self.database.sessions() as db:
                    await self.database.authorize_scope(scope, input_id=input_id, db=db)
                    await self.authorize_authority(db, scope, operation=node.operation)
            return output

        if grant is None:
            raise PermissionError("The selected connector grant is unavailable.")
        from .connections import scoped_operation_name
        from .product_connector_execution import HostInvocation, HostRefusal
        from .runtime import current
        from .source_captures import host_call_id

        runtime = current()
        product_connections = getattr(runtime, "product_connections", None)
        if product_connections is None:
            raise PermissionError("Canonical product connections are not configured.")
        host_invocation = HostInvocation(
            run_id=scope.root_run_id, call_id=host_call_id(binding.visit), input_id=input_id,
            tool_name=scoped_operation_name(grant.kind, grant.id, node.operation),
            arguments=inputs,
            publication_source_sha=publication_source_sha,
        )
        try:
            if recover:
                result = await product_connections.execution.recover_host_result(
                    scope, grant, node.operation, inputs, host_invocation=host_invocation,
                )
            else:
                result = await product_connections.execution.tool(
                    scope, grant, node.operation, inputs, host_invocation=host_invocation,
                )
        except PermissionError:
            raise
        except Exception as error:  # Connector failures must not leak provider details.
            if recover:
                raise
            if node.error_outcome is None:
                raise RuntimeError("Operation failed.") from None
            reason = error.reason if isinstance(error, HostRefusal) else None
            data: dict[str, Any] = {"failure_reason": reason} if reason is not None else {}
            if isinstance(error, HostRefusal) and error.status_code is not None:
                data["failure_status"] = error.status_code
            message = (
                "The source changed before the commit was sent. Read the current revision and check the proposed edits."
                if reason == "stale_before_image" else "Operation failed."
            )
            output = NodeResult(
                outcome=node.error_outcome, summary=message, error=message,
                data=data,
            )
            if reason is None:
                return output
        else:
            output = self.deterministic_result(node, result)
        if scope.authority_id is not None:
            assert output_identity is not None and fingerprint is not None and output_hold is not None
            encoded = output.model_dump_json().encode()
            if len(encoded) > output_hold:
                raise GraphBudgetExceeded("The connector output exceeds its reserved allowance.")
            async with self.database.sessions.begin() as db:
                await self.settle_output(db, scope, output_identity, fingerprint=fingerprint,
                                         actual_bytes=len(encoded), result_digest=hashlib.sha256(encoded).hexdigest())
            async with self.database.sessions() as db:
                await self.database.authorize_scope(scope, input_id=input_id, db=db)
                await self.authorize_authority(db, scope, operation=node.operation, grant_id=grant.id)
        return output

    @staticmethod
    def workspace_result(node: WorkspaceNode, result: Any) -> NodeResult:
        from .agent_graph_predicates import validate_json_value

        if not isinstance(result, dict):
            raise TypeError("Invalid workspace result.")
        validate_json_value(result)
        exit_code, stdout, stderr = result.get("exit_code"), result.get("stdout"), result.get("stderr")
        timed_out, output_limited = result.get("timed_out"), result.get("output_limited")
        if (type(timed_out) is not bool or type(output_limited) is not bool or
            timed_out and output_limited or type(stdout) is not str or type(stderr) is not str or
            (type(exit_code) is not int and not ((timed_out or output_limited) and exit_code is None)) or
            len(stdout.encode("utf-8")) + len(stderr.encode("utf-8")) > node.command.max_output_bytes):
            raise ValueError("Invalid workspace result.")
        if any(field not in result for field in node.outputs):
            raise ValueError("Workspace result is missing a declared field.")
        outcome = (node.timeout_outcome if timed_out else node.output_limit_outcome if output_limited
                   else node.success_outcome if exit_code == 0 else node.failure_outcome)
        return NodeResult(outcome=outcome, summary="Workspace command completed.", data=result)

    @staticmethod
    def deterministic_result(node: DeterministicNode, result: Any) -> NodeResult:
        from app.gitlab import PIPELINE_CI_COMPARISON_OPERATION, ci_comparison_report

        from .agent_graph_predicates import validate_json_value

        data = result if isinstance(result, dict) else {"result": result}
        validate_json_value(data)
        if any(field not in data for field in node.outputs):
            raise ValueError("Connector output is missing a declared field.")
        summary = (ci_comparison_report(data) if node.operation == PIPELINE_CI_COMPARISON_OPERATION
                   else f"Executed {node.operation}")
        return NodeResult(outcome=node.success_outcome, summary=summary, data=data)

    @staticmethod
    def _condition_exports(
        node: ConditionNode, definition: AgentGraphDefinition, *, child: bool,
    ) -> tuple[str, ...]:
        """Only explicit inputs can cross a successful condition as named scalar outputs."""
        artifacts = {a.id for a in definition.artifact_outputs if a.node_id == node.id}
        names = tuple(name for name in node.outputs if name != "result" and name not in artifacts)
        for name in names:
            binding = node.inputs.get(name)
            if binding is None or (
                isinstance(binding, InputBinding)
                and (binding.key == "prompt" or not child and not any(p.key == binding.key for p in definition.parameters))
            ):
                raise ValueError("A condition output requires a matching explicit input.")
        return names

    async def execute_condition(self, scope: RunScope, input_id: str | None = None) -> NodeResult:
        if scope.graph is None or not input_id:
            raise PermissionError("Missing graph binding.")
        async with self.database.sessions.begin() as db:
            await self.database.authorize_scope(scope, input_id=input_id, db=db)
            node = await self.authorize(db, scope)
            binding = scope.graph
            if not isinstance(node, ConditionNode):
                raise PermissionError("Active node is not a condition node.")
            _admission, definition, _routes = await self.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            context_data = {} if definition.uses_dag else await self.previous_outputs(db, binding, definition)
            from .agent_graph_predicates import PredicateMissing

            try:
                inputs = await self.resolve_node_inputs(db, scope, node, context_data, definition)
            except PredicateMissing:
                return NodeResult(outcome=node.missing_outcome, summary="Condition input is missing.")

        from .agent_graph_predicates import PredicateError, PredicateMissing, evaluate_predicate

        try:
            truthy = evaluate_predicate(node.predicate, inputs)
        except PredicateMissing:
            return NodeResult(outcome=node.missing_outcome, summary="Condition input is missing.")
        except PredicateError:
            return NodeResult(outcome=node.error_outcome, summary="Condition evaluation failed.")
        outcome = node.true_outcome if truthy else node.false_outcome
        try:
            exports = self._condition_exports(node, definition, child=binding.invocation_id is not None)
        except ValueError:
            return NodeResult(outcome=node.error_outcome, summary="Condition output has no explicit input.")
        if truthy and any(type(inputs.get(name)) not in (str, int, bool) for name in exports):
            return NodeResult(outcome=node.error_outcome, summary="Condition output is not a scalar.")
        return NodeResult(
            outcome=outcome,
            summary=f"Condition evaluated to {outcome}",
            data={"result": truthy, **{name: inputs[name] if truthy else None for name in exports}},
        )

    async def execute_evidence_gate(self, scope: RunScope, input_id: str | None = None) -> NodeResult:
        """Evaluate one authored evidence gate from retained, version-bound decisions."""
        if scope.graph is None or not input_id:
            raise PermissionError("Missing graph binding.")
        async with self.database.sessions.begin() as db:
            await self.database.authorize_scope(scope, input_id=input_id, db=db)
            node = await self.authorize(db, scope)
            binding = scope.graph
            if not isinstance(node, EvidenceGateNode):
                raise PermissionError("Active node is not an evidence gate.")
            if binding.invocation_id is not None:
                raise PermissionError("An evidence gate runs only in the root graph branch.")
            _admission, definition, _routes = await self.definition_for(db, scope.turn_id)
            if not definition.uses_dag:
                raise PermissionError("An evidence gate requires the explicit dependency frontier.")
            return await self._evidence_gate_result(db, scope, definition, node)

    async def _evidence_gate_result(
        self, db: AsyncSession, scope: RunScope, definition: AgentGraphDefinition, gate: EvidenceGateNode,
    ) -> NodeResult:
        from .agent_graph_evidence import gate_result, load_decisions, subject_version

        assert scope.graph is not None
        version = await subject_version(db, self.database, scope, definition, gate)
        decisions = await load_decisions(db, self.database, scope.graph.run_id, definition, gate, version.digest)
        return gate_result(gate, version, decisions)

    async def launch(self, db: AsyncSession, turn_id: str) -> LaunchReceipt:
        """Project the admission facts already written in the submission transaction."""
        binding, _ = await self.binding(db, turn_id)
        admission = await db.get(AgentGraphAdmission, turn_id)
        turn = await db.get(Turn, turn_id)
        if admission is None or turn is None:
            raise PermissionError("The task has no admitted agent graph.")
        definition = _persisted_manifest(admission.manifest)
        # The entry is the first admitted visit, not the current cursor: a run
        # that already reached a later step still reports where it started.
        first = await db.get(AgentGraphVisit, (admission.root_turn_id, 1))
        if first is None:
            raise PermissionError("The admitted first graph visit is unavailable.")
        entry = definition.node(first.node_id)
        entry_selection = getattr(entry, "selection", None)
        try:
            connections = json.loads(turn.connections) if turn.connections else []
        except (TypeError, ValueError):
            raise ValueError("The admitted connection binding is invalid.") from None
        if not isinstance(connections, list) or any(not isinstance(item, str) for item in connections):
            raise ValueError("The admitted connection binding is invalid.")
        from .product_automation_models import ProductAutomationOccurrence

        occurrence = await db.scalar(select(ProductAutomationOccurrence).where(
            ProductAutomationOccurrence.turn_id == turn_id,
        ).limit(1))
        gaps = []
        if occurrence is None:
            gaps.append("automation_trigger_absent")
        if turn.parent_turn:
            gaps.append("inherited_root_receipt")
        return LaunchReceipt(
            turn_id=turn.id, session_id=turn.session_id, actor_id=turn.actor_id,
            request_key=turn.request_key, request_fingerprint=turn.request_fingerprint,
            mode=turn.mode, model=turn.model, created_at=turn.created_at,
            parent_turn=turn.parent_turn, connections=tuple(connections),
            graph=binding.graph, revision_digest=admission.revision_digest,
            manifest_digest=admission.manifest_digest, policy_digest=self.pin(admission, entry, 1).policy_digest,
            deadline=admission.deadline, entry_node_id=entry.id, entry_selection=entry_selection,
            trigger="automation" if occurrence is not None else "chat",
            automation_id=occurrence.automation_id if occurrence is not None else None,
            occurrence=occurrence.occurrence if occurrence is not None else None,
            trigger_id=occurrence.trigger_id if occurrence is not None else None,
            gaps=tuple(gaps),
        )

    async def resume(self, db: AsyncSession, previous: Turn, turn: Turn) -> None:
        original = await db.get(AgentGraphAdmission, previous.id)
        if original is None:
            raise HTTPException(409, "This pending task has no published graph binding and cannot resume.")
        db.add(
            AgentGraphAdmission(
                turn_id=turn.id,
                root_turn_id=original.root_turn_id,
                graph_id=original.graph_id,
                revision=original.revision,
                revision_digest=original.revision_digest,
                manifest=original.manifest,
                routes=original.routes,
                manifest_digest=original.manifest_digest,
                deadline=original.deadline,
            )
        )
        run = await db.get(AgentGraphRun, original.root_turn_id)
        if run is None or run.state != "active":
            raise HTTPException(409, "The pending graph no longer has an active visit.")
        db.add(
            Event(
                session_id=turn.session_id,
                turn_id=turn.id,
                kind="graph_visit",
                identity=f"graph_visit:{turn.id}:{run.visit}",
                content=self.database.security.seal({"run_id": f"{turn.id}:visit:{run.visit}"}),
            )
        )

    async def inference_request_counts(
        self, db: AsyncSession, scope: RunScope, node: GraphNode, *, product: bool, lineage: Any | None = None,
    ) -> tuple[int, int]:
        """Count dispatched physical requests for the graph run and active node."""
        from .inference_usage import InferenceUsage
        from .product_inference import ProductInferenceRequest

        if scope.graph is None:
            raise PermissionError("The inference count requires an admitted graph binding.")
        if lineage is None:
            lineage = select(AgentGraphAdmission.turn_id).where(
                AgentGraphAdmission.root_turn_id == scope.graph.run_id
            )
        if product:
            requests = (
                select(
                    InferenceUsage.graph_node_id.label("node_id"),
                    InferenceUsage.authority_id.label("authority_id"),
                )
                .select_from(
                    ProductInferenceRequest,
                )
                .join(InferenceUsage, InferenceUsage.request_key == ProductInferenceRequest.request_key)
                .where(
                    ProductInferenceRequest.turn_id.in_(lineage),
                    ProductInferenceRequest.status != "not_dispatched",
                    InferenceUsage.graph_run_id == scope.graph.run_id,
                )
                .subquery()
            )
        else:
            # Standalone already has this content-free physical-attempt ledger.
            # Reuse it; do not create a graph-specific billing ledger.
            requests = (
                select(
                    InferenceUsage.graph_node_id.label("node_id"),
                    InferenceUsage.authority_id.label("authority_id"),
                )
                .where(
                    InferenceUsage.graph_run_id == scope.graph.run_id,
                    InferenceUsage.status != "not_dispatched",
                )
                .subquery()
            )
        local = ()
        if scope.graph.invocation_id is not None:
            # A child graph's declared limits apply to its own attributed calls.
            local = (requests.c.authority_id == scope.authority_id,)
        total, node_total = (
            await db.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(case((requests.c.node_id == node.id, 1), else_=0)), 0),
                )
                .select_from(requests)
                .where(*local)
            )
        ).one()
        return int(total or 0), int(node_total or 0)

    async def admit_inference(
        self,
        db: AsyncSession,
        scope: RunScope,
        body: dict,
        values: dict,
        *,
        product: bool = True,
        logical_identity: str | None = None,
        fingerprint: str | None = None,
        fallback: FallbackAttempt | None = None,
        request_ordinal: int | None = None,
        responses: bool = False,
    ) -> tuple[str, str, int] | None:
        from .agent_graph_evidence import is_evidence_decider
        from .agent_graph_runtime import permits_wire_tool
        from .inference_usage import InferenceUsage
        from .product_inference import ProductInferenceRequest

        if scope.graph is None:
            raise PermissionError("The inference scope omitted its admitted graph binding.")
        await self.lock_run(db, scope.graph.run_id)
        node = await self.authorize(db, scope)
        if not isinstance(node, AgentNode | DecisionNode):
            raise PermissionError("Mechanical graph nodes cannot dispatch model inference.")
        physical_key = values.get("request_key")
        if fallback is not None:
            if (
                not responses or not isinstance(node, AgentNode) or node.fallback_model != fallback.model
                or node.selection.model == fallback.model or logical_identity is None
            ):
                raise PermissionError("This agent visit did not admit the fallback model.")
            rejected = await db.get(InferenceUsage, fallback.rejected_request_key)
            if rejected is None or (
                rejected.status != "failed" or rejected.finished_at is None or rejected.model != scope.model
                or rejected.turn_id != scope.turn_id or rejected.session_id != scope.session_id
                or rejected.actor_id != scope.actor_id or rejected.graph_run_id != scope.graph.run_id
                or rejected.graph_visit != scope.graph.visit
            ):
                raise PermissionError("The fallback has no settled rejection for this visit.")
        if (
            not product and responses and isinstance(node, AgentNode) and node.fallback_model is not None
            and logical_identity is not None and request_ordinal is not None
        ):
            # Standalone uses its existing usage ledger as the replay barrier
            # for fallback-enabled requests, across Temporal activity attempts.
            identity = json.dumps(["graph-response", logical_identity, request_ordinal, fallback is not None])
            key = hashlib.sha256(identity.encode()).hexdigest()
            if prior := await db.get(InferenceUsage, key):
                if prior.status != "not_dispatched" or prior.cost_usd is not None:
                    raise PermissionError("This graph response already has an inference attempt.")
                values.update(coverage_error=None, finished_at=None)
            values.update(id=key, request_key=key)
            if fallback is not None:
                logical_identity = f"{logical_identity}/fallback/{request_ordinal}"
        model = fallback.model if fallback is not None else scope.model
        authority_policy = None
        if scope.authority_id is not None:
            await self.database.authorize_scope(scope, db=db)
            authority_policy = await self.authorize_authority(db, scope, model=scope.model)
            if fallback is not None and model not in authority_policy.models:
                raise PermissionError("The authority does not permit the fallback model.")
        route = self.database.settings.route_for(model)
        _admission, manifest, _routes = await self.definition_for(
            db, scope.turn_id, invocation_id=scope.graph.invocation_id,
        )
        if body.get("model") != route.model:
            raise PermissionError("The actual wire model does not match the admitted graph node.")
        if isinstance(node, DecisionNode):
            if not product or route.protocol != "decisions" or not node.matches_question(body.get("questions")):
                raise PermissionError("The Decisions request must use product admission and the node's pinned choices.")
        else:
            if route.protocol != "responses":
                raise PermissionError("An agent node requires the Responses protocol.")
            actual_selection = node.model_selections()[1] if fallback is not None else node.selection
            try:
                choice = body.get("tool_choice")
                validate_selection(
                    route, actual_selection,
                    requires_forced_tool_choice=choice == "required" or isinstance(choice, dict),
                )
                if fallback is not None and getattr(
                    self.database.settings.route_for(node.selection.model), "included_only", False,
                ) and actual_selection.effort is None:
                    raise ValueError("included primary fallback requires an explicit effort")
            except ValueError:
                raise PermissionError("The admitted model effort or tool choice is no longer available.") from None
            reasoning = body.get("reasoning")
            if reasoning is not None and not isinstance(reasoning, dict):
                raise PermissionError("The inference reasoning settings are invalid.")
            effort = (reasoning or {}).get("effort")
            expected_effort = node.fallback_effort if fallback is not None else node.selection.effort
            if effort != expected_effort or "reasoning_effort" in body:
                raise PermissionError("The actual wire reasoning effort does not match the admitted node.")
            evidence_decider = is_evidence_decider(manifest, node.id)
            for tool in body.get("tools") or []:
                if not isinstance(tool, dict) or tool.get("type") != "function":
                    raise PermissionError("Provider-native tools are not permitted by task graph policy.")
                function = tool.get("function")
                if function is not None and not isinstance(function, dict):
                    raise PermissionError("The inference function tool binding is invalid.")
                name = tool.get("name") or (function or {}).get("name")
                if not permits_wire_tool(node, scope, authority_policy, name, evidence_decider=evidence_decider):
                    raise PermissionError(
                        "The inference wire advertises a tool outside the active node and retained authority policy."
                    )
        if isinstance(node, DecisionNode) and body.get("input") != await self.node_prompt(db, scope, manifest, node):
            raise PermissionError("The Decisions input does not match the admitted request text.")
        reservation_identity: str | None = None
        hold: int | None = None
        if authority_policy is not None:
            if not logical_identity or not fingerprint:
                raise PermissionError("Retained inference requires its logical identity and request fingerprint.")
            # The model reservation is one logical operation: an identical retry
            # reuses it while a changed request fingerprint still conflicts.
            reservation_identity = "inference:" + logical_identity
            await self.reserve(db, scope, "model", reservation_identity, fingerprint=fingerprint)
        lineage = select(AgentGraphAdmission.turn_id).where(
            AgentGraphAdmission.root_turn_id == scope.graph.run_id
        )
        count, node_count = await self.inference_request_counts(
            db, scope, node, product=product, lineage=lineage,
        )
        if count >= manifest.limits.inference_requests:
            raise GraphBudgetExceeded(
                "The finite graph physical inference allowance is exhausted.", resource="graph_inference_requests",
            )
        if node_count >= node.limits.inference_requests:
            raise GraphBudgetExceeded(
                "The finite node physical inference allowance is exhausted.", resource="node_inference_requests",
            )
        if authority_policy is not None:
            authorities = {row.id: row for row in (await db.scalars(
                select(AgentGraphAuthority).where(AgentGraphAuthority.root_turn_id == scope.graph.run_id)
            )).all()}
            statement = select(InferenceUsage.authority_id).where(
                InferenceUsage.graph_run_id == scope.graph.run_id,
                InferenceUsage.status != "not_dispatched",
            )
            if product:
                statement = statement.join(ProductInferenceRequest,
                    ProductInferenceRequest.request_key == InferenceUsage.request_key).where(
                        ProductInferenceRequest.status != "not_dispatched",
                        ProductInferenceRequest.turn_id.in_(lineage),
                    )
            charged = (await db.scalars(statement)).all()
            assert scope.authority_id is not None
            ancestor = authorities[scope.authority_id]
            while True:
                policy = GraphAuthorityPolicy.model_validate_json(ancestor.policy)
                used = 0
                for charged_authority in charged:
                    descendant = charged_authority
                    while descendant is not None and descendant != ancestor.id:
                        row = authorities.get(descendant)
                        descendant = row.parent_id if row is not None else None
                    if descendant == ancestor.id or (charged_authority is None and ancestor.parent_id is None):
                        used += 1
                if used >= policy.inference_requests:
                    raise GraphBudgetExceeded(
                        "The retained physical inference allowance is exhausted.",
                        resource="authority_inference_requests",
                    )
                if ancestor.parent_id is None:
                    break
                ancestor = authorities[ancestor.parent_id]
            assert reservation_identity is not None and fingerprint is not None
            # Every physical attempt holds its own output, so a retry starts from
            # the bytes its consumer can actually receive.
            if not isinstance(physical_key, str) or not physical_key:
                raise PermissionError("Retained inference requires its physical request identity.")
            output_identity = f"{reservation_identity}:output:{physical_key}"
            maximum = MAX_RESPONSES_STREAM_HOLD if responses and body.get("stream") is True else MAX_OUTPUT_HOLD
            hold = await self.output_allowance(db, scope, max_bytes=maximum)
            await self.reserve(db, scope, "output", output_identity, fingerprint=fingerprint, units=hold)
        else:
            output_identity = None
        values.update(
            graph_run_id=scope.graph.run_id,
            graph_revision=scope.graph.graph.revision,
            graph_digest=scope.graph.manifest_digest,
            graph_node_id=node.id,
            graph_visit=scope.graph.visit,
            graph_policy_digest=scope.graph.policy_digest,
            graph_effort=expected_effort.value if isinstance(node, AgentNode) and expected_effort else None,
        )
        if output_identity is not None and fingerprint is not None:
            assert hold is not None
            return output_identity, fingerprint, hold
        return None
