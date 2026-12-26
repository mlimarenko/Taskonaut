"""Settled agent checkpoints between executions of the same Temporal workflow.

Only a completed tool batch may cross this boundary. This is not crash recovery:
an interrupted or uncertain external action is never replayed from a snapshot.
"""

import asyncio
import json
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from fastapi import HTTPException
from pydantic import TypeAdapter
from pydantic_ai import ConversationTypeAdapter
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai_harness.step_persistence import ContinuableSnapshot, StepEvent, is_provider_valid
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from temporalio import activity
from temporalio.contrib.workflow_streams import WorkflowStreamState
from temporalio.exceptions import ApplicationError

from .contracts import PreparedTurn, RunScope
from .deployment_handoff import DeploymentHandoff
from .models import Effect, Event, Turn

if TYPE_CHECKING:
    from .runtime import Runtime

VERSION = "taskonaut-agent-history-handoff-v1"


def retained_failed(part: object) -> bool:
    """Retries and refused or interrupted tools are not completed actions."""
    return isinstance(part, ToolReturnPart) and part.outcome != "success"


@dataclass
class HistoryLimits:
    max_bytes: int
    max_events: int


@dataclass
class CheckpointSave:
    """A refused checkpoint leaves the paused agent alive in this execution."""

    reference: str | None = None
    # None identifies recorded results from the original handoff protocol.
    # New saves explicitly distinguish a history-only rollover from an upgrade.
    deployment_allowed: bool | None = None


@dataclass
class AgentCheckpoint:
    prepared: PreparedTurn
    conversation: str
    workspace: dict | None
    run_step: int
    output_retries_used: int
    tool_retries: dict[str, int] = field(default_factory=dict)
    deployment_handoff: DeploymentHandoff | None = None
    allow_history_only: bool = False
    correct_handoff: bool = False


@dataclass
class HistoryHandoff:
    checkpoint: str
    stream_state: WorkflowStreamState | None = None
    steered: list[str] = field(default_factory=list)
    pending_steering: list[str] = field(default_factory=list)
    pending_agent_mail: list[int] = field(default_factory=list)
    deployment_handoff: DeploymentHandoff | None = None
    pending_deployment_handoff: DeploymentHandoff | None = None
    maintenance_workspace: bool = False


AGENT_CHECKPOINT = TypeAdapter(AgentCheckpoint)
HISTORY_HANDOFF = TypeAdapter(HistoryHandoff)


def is_turn_run(run_id: str | None, turn_id: str) -> bool:
    if run_id == turn_id:
        return True
    if run_id and run_id.startswith(f"{turn_id}:visit:"):
        components = run_id.removeprefix(f"{turn_id}:visit:").split(":")
        if len(components) == 1:
            return components[0].isascii() and components[0].isdecimal() and 0 < int(components[0]) <= 256
        if len(components) == 3 and components[1] == "segment":
            return all(part.isascii() and part.isdecimal() and int(part) > 0
                       for part in (components[0], components[2])) and int(components[0]) <= 256
        return False
    suffix = (run_id or "").removeprefix(f"{turn_id}:segment:")
    return run_id != suffix and suffix.isascii() and suffix.isdecimal() and int(suffix) > 0


async def turn_run_ids(runtime: Runtime, turn_id: str) -> list[str]:
    """Only server-recorded continuations of this authorized turn."""
    return (await turn_run_ids_many(runtime, [turn_id]))[turn_id]


async def turn_run_ids_many(runtime: Runtime, turn_ids: list[str]) -> dict[str, list[str]]:
    """Batch lineage roots for turns the caller has already authorized."""
    run_ids = {turn_id: [turn_id] for turn_id in turn_ids}
    if not run_ids:
        return run_ids
    async with runtime.database.sessions() as db:
        rows = (await db.execute(select(Event.turn_id, Event.content).where(
            Event.turn_id.in_(run_ids), Event.kind.in_(["history_segment", "graph_visit"]),
        ).order_by(Event.id))).all()
    for turn_id, content in rows:
        run_id = json.loads(runtime.security.unseal(content))["run_id"]
        if is_turn_run(run_id, turn_id):
            run_ids[turn_id].append(run_id)
    return {turn_id: list(dict.fromkeys(values)) for turn_id, values in run_ids.items()}


async def latest_turn_snapshot(
    runtime: Runtime, turn_id: str, *, include_interrupted: bool = False,
) -> ContinuableSnapshot | None:
    """The new segment may not have written its first snapshot yet."""
    for run_id in reversed(await turn_run_ids(runtime, turn_id)):
        snapshot = await runtime.stores.steps.latest_snapshot(run_id=run_id, include_interrupted=include_interrupted)
        if snapshot is not None:
            return snapshot
    return None


@dataclass(frozen=True)
class TurnSnapshots:
    """Newest snapshot per run lineage plus registered runs without history."""

    snapshots: tuple[ContinuableSnapshot, ...]
    missing_runs: tuple[str, ...] = ()


def _run_lineage(run_id: str) -> str:
    head, separator, tail = run_id.rpartition(":segment:")
    if separator and tail.isascii() and tail.isdecimal() and int(tail) > 0:
        return head
    return run_id


async def turn_snapshots(
    runtime: Runtime, turn_id: str, *, include_interrupted: bool = False,
) -> TurnSnapshots:
    """Latest snapshot for every node and segment lineage of one authorized turn.

    A graph turn executes several visits under separate run ids, and
    continue-as-new adds :segment:N runs of one visit. The newer snapshot of a
    lineage already contains the earlier segment messages, so return one per
    lineage instead of replaying overlapping copies. Only run ids recorded on
    this turn's own events are read.
    """
    latest: dict[str, ContinuableSnapshot] = {}
    missing: list[str] = []
    get_run = getattr(runtime.stores.steps, "get_run", None)
    list_events = getattr(runtime.stores.steps, "list_events", None)
    for run_id in await turn_run_ids(runtime, turn_id):
        try:
            snapshot = await runtime.stores.steps.latest_snapshot(
                run_id=run_id, include_interrupted=include_interrupted,
            )
            if snapshot is None:
                if get_run is not None:
                    recorded = await get_run(run_id=run_id) is not None
                else:
                    recorded = list_events is not None and bool(await list_events(run_id=run_id))
                if recorded:
                    missing.append(run_id)
                continue
        except Exception:  # noqa: BLE001 - a damaged visit must not hide other readable visits.
            missing.append(run_id)
            continue
        lineage = _run_lineage(run_id)
        current = latest.get(lineage)
        if current is None or (
            snapshot.timestamp, snapshot.step_index, len(snapshot.messages)
        ) > (
            current.timestamp, current.step_index, len(current.messages)
        ):
            latest[lineage] = snapshot
    return TurnSnapshots(
        tuple(sorted(latest.values(), key=lambda item: (item.timestamp, item.run_id))),
        tuple(missing),
    )


async def turn_events(runtime: Runtime, turn_id: str) -> list[StepEvent]:
    runs = await turn_run_ids(runtime, turn_id)
    batches = await asyncio.gather(*(runtime.stores.steps.list_events(run_id=run_id) for run_id in runs))
    events = [*batch for batch in batches]
    return sorted(events, key=lambda event: event.timestamp)


async def failed_attempts(runtime: Runtime, turn_id: str, events: list[StepEvent]) -> list[StepEvent]:
    """Recover only failed calls missing from the native lifecycle event log."""
    runs = await turn_run_ids(runtime, turn_id)
    recorded = {event.tool_call_id for event in events if event.tool_call_id}
    # Before-dispatch hooks can reject a call before the SDK emits its lifecycle
    # event. Its saved failed result is still authoritative evidence of an attempt.
    snapshot = await latest_turn_snapshot(runtime, turn_id, include_interrupted=True)
    if snapshot is None:
        return []
    run_id = None
    calls = {}
    missing = []
    for message in snapshot.messages:
        if isinstance(message, ModelResponse):
            run_id = message.run_id if message.run_id in runs else None
            calls = {part.tool_call_id: part.tool_name for part in message.parts if isinstance(part, ToolCallPart)}
        elif isinstance(message, ModelRequest) and run_id:
            for part in message.parts:
                if (
                    isinstance(part, ToolReturnPart) and part.tool_call_id
                    and part.tool_call_id not in recorded and part.tool_name
                    and calls.get(part.tool_call_id) == part.tool_name
                    and retained_failed(part)
                ):
                    missing.append(StepEvent(
                        run_id=run_id, kind="tool_call_failed", step_index=0,
                        tool_call_id=part.tool_call_id, tool_name=part.tool_name,
                        timestamp=message.timestamp or snapshot.timestamp,
                    ))
                    recorded.add(part.tool_call_id)
    return missing


@activity.defn(name="taskonaut_history_limits_v1")
async def history_limits() -> HistoryLimits:
    from .runtime import current

    settings = current().settings
    return HistoryLimits(settings.history_continue_bytes, settings.history_continue_events)


@activity.defn(name="taskonaut_save_history_checkpoint_v1")
async def save_history_checkpoint(checkpoint: AgentCheckpoint) -> CheckpointSave:
    from .runtime import current

    runtime = current()
    scope = checkpoint.prepared.scope
    conversation = ConversationTypeAdapter.validate_json(checkpoint.conversation)
    if not is_provider_valid(conversation.messages) or conversation.deferred_tool_requests is not None:
        return CheckpointSave()
    try:
        await runtime.database.authorize_scope(scope)
    except (PermissionError, HTTPException) as error:
        raise ApplicationError(
            "The turn is no longer authorized to continue.",
            type="TaskonautHistoryAuthorizationDenied", non_retryable=True,
        ) from error
    async with runtime.database.sessions() as db:
        pending = await db.scalar(select(Effect.id).where(
            Effect.turn_id == scope.turn_id, Effect.state == "pending",
        ).limit(1))
    if pending is not None:
        return CheckpointSave()
    deployment_allowed = checkpoint.deployment_handoff is not None
    if deployment_allowed:
        # A graph boundary alone does not establish that a gateway attempt or
        # its billing receipt settled. Retain the source deployment if either
        # ledger still has an unresolved external outcome.
        from .inference_usage import InferenceUsage
        from .product_drain import SETTLED_REQUESTS
        from .product_inference import ProductInferenceRequest

        ledgers: list[type[InferenceUsage | ProductInferenceRequest]] = [InferenceUsage]
        if runtime.product_inference is not None:
            ledgers.append(ProductInferenceRequest)
        async with runtime.database.sessions() as db:
            for ledger in ledgers:
                if await db.scalar(select(ledger.id).where(
                    ledger.turn_id == scope.turn_id,
                    ledger.status.not_in(SETTLED_REQUESTS),
                ).limit(1)) is not None:
                    deployment_allowed = False
                    if not checkpoint.allow_history_only:
                        return CheckpointSave()
                    break
    # No plaintext checkpoint or credentials enter the history. The existing
    # immutable encrypted object store also makes activity redelivery idempotent.
    # Control hints are carried separately by HistoryHandoff. A history-only
    # save must not look like an approved deployment in the agent snapshot.
    snapshot = replace(checkpoint, deployment_handoff=None, allow_history_only=False)
    reference = await runtime.objects.put(AGENT_CHECKPOINT.dump_json(snapshot))
    if scope.agent_messages:
        from .agent_messages import AgentMessages, receipts
        ids, _ = receipts(ConversationTypeAdapter.validate_json(snapshot.conversation).messages)
        await AgentMessages(runtime.database).acknowledge(scope, ids)
    return CheckpointSave(reference, deployment_allowed=deployment_allowed)


@activity.defn(name="taskonaut_load_history_checkpoint_v1")
async def load_history_checkpoint(
    turn_id: str, reference: str, parent_workflow_id: str | None = None,
    check_caller: bool = False,
) -> AgentCheckpoint:
    from .database import activity_workflow_id
    from .runtime import current

    runtime = current()
    checkpoint = AGENT_CHECKPOINT.validate_json(await runtime.objects.get(reference))
    scope = checkpoint.prepared.scope
    if scope.history_segment < 0:
        raise PermissionError("This history checkpoint belongs to another turn.")
    conversation = ConversationTypeAdapter.validate_json(checkpoint.conversation)
    if conversation.conversation_id != scope.conversation_id or conversation.deferred_tool_requests:
        raise PermissionError("This checkpoint is not a settled continuation of this turn.")
    current_workflow = activity_workflow_id()
    if scope.turn_id != turn_id:
        # A serial answer turn keeps the original graph run but owns its own
        # workflow. Only an isolated evidence workflow loads a different turn.
        from .agent_graph_evidence_session import authorize_evidence_workflow

        async with runtime.database.sessions() as db:
            await authorize_evidence_workflow(db, runtime.database, scope, turn_id, current_workflow)
    else:
        await runtime.database.authorize_scope(scope)
    graph = scope.graph
    async with runtime.database.sessions() as db:
        turn = await db.get(Turn, turn_id)
        try:
            _admission, _definition, _routes = await runtime.database.graphs.definition_for(
                db, turn_id,
            )
            uses_dag = _definition.uses_dag
        except PermissionError:
            uses_dag = False
    if current_workflow is not None:
        if graph is not None and graph.invocation_id is not None:
            expected_workflow = f"taskonaut-subworkflow:{graph.run_id}:{graph.invocation_id}"
        elif scope.turn_id != turn_id or scope.caller_workflow_id is not None or uses_dag:
            expected_workflow = (
                f"taskonaut-root-visit:{turn_id}:{graph.visit}" if graph is not None else None
            )
        else:
            expected_workflow = turn.workflow_id if turn is not None else None
        if not expected_workflow or current_workflow != expected_workflow:
            raise PermissionError("The checkpoint loader does not own this workflow.")
    if check_caller:
        if graph is not None and graph.invocation_id is not None:
            from .agent_graph_models import AgentGraphInvocation, AgentGraphVisit

            async with runtime.database.sessions() as db:
                invocation = await db.get(AgentGraphInvocation, graph.invocation_id)
                caller = (
                    await db.get(AgentGraphVisit, (turn_id, invocation.parent_visit))
                    if invocation is not None else None
                )
            if caller is None:
                raise PermissionError("The checkpoint invocation caller is unavailable.")
            expected_parent = (
                turn.workflow_id if caller.invocation_id is None and turn is not None
                else f"taskonaut-subworkflow:{turn_id}:{caller.invocation_id}"
            )
        elif scope.turn_id != turn_id or scope.caller_workflow_id is not None or uses_dag:
            expected_parent = turn.workflow_id if turn is not None else None
        else:
            expected_parent = None
        if parent_workflow_id != expected_parent:
            raise PermissionError("The checkpoint does not match its Temporal parent.")
    scope.history_segment += 1
    await record_segment(runtime, scope)
    return checkpoint


async def record_segment(runtime: Runtime, scope: RunScope) -> None:
    identity = f"history_segment:{scope.root_run_id}"
    try:
        async with runtime.database.sessions.begin() as db:
            db.add(Event(
                session_id=scope.session_id, turn_id=scope.turn_id,
                kind="history_segment", identity=identity,
                content=runtime.security.seal({"run_id": scope.root_run_id}),
            ))
    except IntegrityError:
        async with runtime.database.sessions() as db:
            if await db.scalar(select(Event.id).where(Event.identity == identity)) is None:
                raise


HISTORY_ACTIVITIES = [history_limits, save_history_checkpoint, load_history_checkpoint]
