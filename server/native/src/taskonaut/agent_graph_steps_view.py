"""Read-only run status, step-history projection and saved host-call helpers."""

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

from cryptography.fernet import InvalidToken
from pydantic import TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import (
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    ContextReceipt,
    DecisionNode,
    DeterministicNode,
    EvidenceGateNode,
    GraphNode,
    GraphReference,
    GraphRunLimit,
    GraphRunState,
    GraphRunStatus,
    GraphRunTurn,
    GraphStep,
    GraphStepBranch,
    GraphStepPlan,
    GraphSteps,
    NodeResult,
    PinnedGraphClosure,
    PredicateWait,
    SubworkflowNode,
    SubworkflowPlan,
    WaitNode,
    WorkspaceNode,
    content_digest,
    parse_persisted_content,
    validate_pinned_definition,
)
from .agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphInvocation,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from .agent_graph_result import read_result_receipt
from .contracts import ExecutionContext, RunScope
from .models import Artifact, Effect, Event, Turn
from .usage_attribution import RecordedAttempt
from .usage_attribution import record as record_attempt
from .usage_attribution import run as run_usage
from .usage_attribution import visit as visit_usage

if TYPE_CHECKING:
    from .agent_graph_service import AgentGraphs
    from .context.contracts import ContextManifest
    from .storage import ObjectStore

_GRAPH_RUN_STATE = TypeAdapter(GraphRunState)
INVOCATION_OUTSIDE_RETAINED_CLOSURE = "The invocation is not part of the retained closure."


def _persisted_manifest(serialized: str | bytes) -> AgentGraphDefinition:
    try:
        value = parse_persisted_content(serialized)
    except ValueError:
        raise PermissionError("Persisted graph content is invalid.") from None
    try:
        return AgentGraphDefinition.model_validate(value)
    except ValueError:
        raise PermissionError("Persisted graph manifest is invalid.") from None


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


def run_limit(
    name: Literal["visits", "transitions", "model_steps", "tool_calls"],
    limit: int, used: int,
) -> GraphRunLimit:
    remaining = max(0, limit - used)
    return GraphRunLimit(
        name=name, unit="count", limit=limit, used=used, remaining=remaining,
        state="exhausted" if remaining <= 0 else "available",
    )


def context_window(
    manifests: list[tuple[Artifact, ContextManifest]], started_at: str, ended_at: str | None,
) -> tuple[tuple[Artifact, ContextManifest] | None, tuple[Artifact, ContextManifest] | None]:
    """The newest manifest admitted before the visit and the one it re-evaluated."""
    return (
        next((item for item in reversed(manifests) if item[0].created_at <= started_at), None),
        next((item for item in reversed(manifests) if item[0].created_at > started_at
              and (ended_at is None or item[0].created_at < ended_at)), None),
    )


def context_receipt(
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


def node_operation(node: GraphNode) -> str | None:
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


def verified_interruption(graphs: AgentGraphs, child: AgentGraphInvocation) -> bool:
    try:
        receipt = graphs._sealed_invocation_payload(child)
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


def step_branch(
    graphs: AgentGraphs,
    visit: AgentGraphVisit, child: AgentGraphInvocation,
    plans: dict[tuple[int, str], GraphStepPlan | None],
) -> GraphStepBranch | None:
    plan = plans.get((child.parent_visit, child.node_id))
    if (plan is None or child.parent_visit >= visit.ordinal or child.authority_id != visit.authority_id
            or child.graph_id != plan.graph.id or child.revision != plan.graph.revision):
        return None
    try:
        item, attempt = graphs.subworkflow_slot_parts(child.item_ordinal)
    except PermissionError:
        return None
    if item >= plan.items or child.id != graphs.subworkflow_invocation_identity(
        visit.turn_id, child.parent_visit, child.node_id, item, attempt,
    ):
        return None
    interruption = None
    # A child can finish several steps before it is interrupted. Its receipt
    # describes only the outstanding cursor, not the earlier results.
    if (child.cursor == visit.ordinal and child.terminal_edge is None
            and visit.output is None and visit.output_digest is None
            and child.state in ("cancelled", "failed") and verified_interruption(graphs, child)):
        interruption = child.state
    return GraphStepBranch(
        parent_visit=child.parent_visit, item_ordinal=item if plan.item_key is not None else None,
        attempt=attempt, interruption=interruption,
    )


def step_plan(graphs: AgentGraphs, visit: AgentGraphVisit) -> GraphStepPlan | None:
    """Project a retained plan only after its recorded fingerprint matches."""
    if visit.plan is None or visit.plan_fingerprint is None:
        return None
    try:
        raw = graphs.database.security.unseal(visit.plan)
        if hashlib.sha256(raw).hexdigest() != visit.plan_fingerprint:
            return None
        plan = SubworkflowPlan.model_validate_json(raw)
    except (InvalidToken, ValueError):
        return None
    if (plan.visit != visit.ordinal or plan.node_id != visit.node_id
            or any(item.ordinal != index or item.invocation_id != graphs.subworkflow_invocation_identity(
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


def step_plans(graphs: AgentGraphs, visits: Iterable[AgentGraphVisit]) -> dict[tuple[int, str], GraphStepPlan | None]:
    return {(v.ordinal, v.node_id): step_plan(graphs, v) for v in visits}


async def active_children(
    graphs: AgentGraphs, db: AsyncSession, run_id: str, parent: int, instant: datetime,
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
    starts = await graphs._child_starts(db, [row[0] for row in rows])
    if not starts:
        return []
    callers = {child.parent_visit for visit, child in rows if visit.ordinal in starts}
    plans = step_plans(graphs, await db.scalars(select(AgentGraphVisit).where(
        AgentGraphVisit.turn_id == run_id, AgentGraphVisit.ordinal.in_(callers),
    )))
    closure = await graphs.pinned_closure(db, run_id)
    deadlines = {
        (item.graph.id, item.graph.revision, node.id): node.limits.deadline_seconds
        for item in closure.dependencies for node in AgentGraphDefinition.model_validate(item.definition).nodes
    }
    # A nested invocation can run only while its own caller is still open.
    live = {parent}
    for visit, child in rows:
        seconds = deadlines.get((child.graph_id, child.revision, visit.node_id))
        if (child.parent_visit in live and visit.ordinal in starts and seconds is not None
                and step_branch(graphs, visit, child, plans) is not None
                and instant < datetime.fromisoformat(child.deadline)
                and instant < datetime.fromisoformat(visit.started_at) + timedelta(seconds=seconds)):
            live.add(visit.ordinal)
    return sorted(live - {parent})


async def status(
    graphs: AgentGraphs, db: AsyncSession, turn_id: str,
    *, clock: Callable[[], datetime] | None = None,
) -> GraphRunStatus:
    now_fn = clock if clock is not None else lambda: datetime.now(UTC)
    binding, _ = await graphs.binding(db, turn_id)
    run = await db.get(AgentGraphRun, binding.run_id)
    admission = await db.get(AgentGraphAdmission, turn_id)
    assert run is not None and admission is not None
    turns = await lineage_turns(db, admission)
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
    state = _GRAPH_RUN_STATE.validate_python(run.state)
    if state in {"active", "completed"} and turn.status in {"stopped", "failed"}:
        state = "stopped" if turn.status == "stopped" else "blocked"
    instant = now_fn()
    if state == "active" and (instant >= datetime.fromisoformat(admission.deadline) or any(
        instant >= datetime.fromisoformat(row.started_at)
        + timedelta(seconds=manifest.node(row.node_id).limits.deadline_seconds)
        for row in pending
    )):
        state = "exhausted"
    active = [row.ordinal for row in reversed(pending)] if state == "active" else []
    visit_count, transitions = visits[0].ordinal, run.transitions
    if any(isinstance(item, SubworkflowNode) for item in manifest.nodes):
        visit_count, transitions = await graphs.consumption(db, binding.run_id)
        if active and isinstance(node, SubworkflowNode):
            active.extend(await active_children(graphs, db, binding.run_id, current.ordinal, instant))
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

    if graphs.database.product_mode == "existing":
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
    capability = await graphs.capability_report(db, binding.run_id)
    limits = manifest.limits
    remaining_seconds = max(
        0, int((datetime.fromisoformat(admission.deadline) - now_fn()).total_seconds())
    )
    run_limits = (
        run_limit("visits", limits.visits, visit_count),
        run_limit("transitions", limits.transitions, transitions),
        run_limit("model_steps", limits.model_steps, model_steps or 0),
        run_limit("tool_calls", limits.tool_calls, tool_calls or 0),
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
        result=await read_result_receipt(db, graphs.database, binding.run_id),
    )


async def saved_host_calls(
    graphs: AgentGraphs, db: AsyncSession, turn_id: str,
) -> tuple[SavedHostCall, ...]:
    """Saved deterministic host calls of the turn's own run, listed without payloads.

    The conversation adds these to its existing action list. The action
    endpoint still re-validates the exact turn, run and call on read.
    """
    try:
        admission, definition, _ = await graphs.definition_for(db, turn_id)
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


async def retired_launch_effect_id(
    graphs: AgentGraphs, db: AsyncSession, admission: AgentGraphAdmission, visit: AgentGraphVisit,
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
    expected = graphs.pin(admission, node, visit.ordinal)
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
        evidence = load_evidence(graphs.database, row)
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


async def reserved_amounts(
    graphs: AgentGraphs, db: AsyncSession, run_id: str, ledger: list[Any],
) -> dict[str, str]:
    """Worst-case USD held for a request, keyed once by its durable request."""
    if (not ledger or getattr(graphs.database, "product_mode", "standalone") != "existing"):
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


async def run_requires_computer(
    graphs: AgentGraphs, db: AsyncSession, admission: AgentGraphAdmission,
    definition: AgentGraphDefinition, history: list[AgentGraphVisit],
) -> bool:
    """Whether any admitted graph of this run can call a runner-backed tool."""
    if not any(visit.invocation_id is not None for visit in history):
        return graphs.requires_computer(definition)
    closure = await graphs.pinned_closure(db, admission.turn_id)
    return any(
        graphs.requires_computer(AgentGraphDefinition.model_validate(dependency.definition))
        for dependency in closure.dependencies
    ) or graphs.requires_computer(definition)


async def steps(
    graphs: AgentGraphs, db: AsyncSession, turn_id: str, *, after: int = 0, limit: int = 50,
    objects: ObjectStore | None = None, viewer_id: str | None = None,
) -> GraphSteps:
    """Cursor-paged durable step history; never reconstructs an unrecorded field."""
    binding, _ = await graphs.binding(db, turn_id)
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
    child_starts = await graphs._child_starts(db, visits)
    receipt_ids = [graphs._subworkflow_terminal_identity(visit) for visit in visits if visit.plan and visit.output]
    receipt_ids.extend(graphs._visit_finished_identity(visit) for visit in visits if visit.output_digest)
    receipts = {row.identity: row for row in await db.scalars(
        select(Event).where(Event.identity.in_(receipt_ids))
    )} if receipt_ids else {}
    from .inference_usage import InferenceUsage

    # Run totals cover every durable visit, so a later page never changes them.
    history = list(visits) if after == 0 and not more else list((await db.scalars(select(AgentGraphVisit).where(
        AgentGraphVisit.turn_id == binding.run_id,
    ).order_by(AgentGraphVisit.ordinal))).all())
    children = {v.invocation_id for v in visits if v.invocation_id is not None}
    invocations = {row.id: row for row in await db.scalars(select(AgentGraphInvocation).where(
        AgentGraphInvocation.root_turn_id == binding.run_id, AgentGraphInvocation.id.in_(children),
    ))} if children else {}
    plan_ordinals = {v.ordinal for v in visits if v.plan} | {row.parent_visit for row in invocations.values()}
    plans = step_plans(graphs, (v for v in history if v.ordinal in plan_ordinals))
    ledger = list((await db.scalars(select(InferenceUsage).where(
        InferenceUsage.graph_run_id == binding.run_id,
    ).order_by(InferenceUsage.created_at, InferenceUsage.id))).all())
    reserved = await reserved_amounts(graphs, db, binding.run_id, ledger)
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
    steps_out = []
    from .agent_graph_artifacts import handoff_sources
    from .agent_graph_retry import history as retry_history
    from .agent_graph_rework import history as rework_history
    from .agent_graph_wait import GraphWaits

    waits = GraphWaits(graphs.database)
    connector_attempts = await retry_history(db, graphs.database, binding.run_id, visits)
    consumers = {need.node_id for need in definition.needs if need.artifact_ids}
    root = await db.get(Turn, binding.run_id) if consumers else None
    try:
        rework = await rework_history(db, graphs.database, binding.run_id, definition)
    except PermissionError:
        rework = None
    closure: PinnedGraphClosure | None = None
    definitions: dict[str | None, AgentGraphDefinition] = {None: definition}
    for index, visit in enumerate(visits):
        if visit.invocation_id is not None and visit.invocation_id not in definitions:
            child_inv = invocations.get(visit.invocation_id)
            if child_inv is None or child_inv.root_turn_id != admission.root_turn_id:
                raise PermissionError("Unknown subworkflow invocation.")
            if closure is None:
                closure = await graphs.pinned_closure(db, admission.root_turn_id)
            try:
                dependency = closure.dependency(
                    GraphReference(id=child_inv.graph_id, revision=child_inv.revision),
                )
            except ValueError:
                raise PermissionError(INVOCATION_OUTSIDE_RETAINED_CLOSURE) from None
            child_definition = validate_pinned_definition(dependency.definition, dependency.definition_digest)
            graphs.validate_execution_support(child_definition, nested=True)
            definitions[visit.invocation_id] = child_definition
        visit_definition = definitions[visit.invocation_id]
        node = visit_definition.node(visit.node_id)
        handoffs = {}
        if visit.invocation_id is None and node.id in consumers and root is not None:
            scope = RunScope(
                root.session_id, root.id, root.actor_id, root.model, graph=graphs.pin(admission, node, visit.ordinal),
            )
            handoffs = await handoff_sources(db, graphs.database, scope, definition, visit, history, rework)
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
                unsealed = graphs.database.security.unseal(visit.output).decode()
                parsed = NodeResult.model_validate_json(unsealed)
                output_data = parsed.data if parsed.data else None
                outcome, summary, artifacts = parsed.outcome, parsed.summary, parsed.artifacts
                error = parsed.error
            except (InvalidToken, ValueError, KeyError, TypeError):
                missing_output = True
            if isinstance(node, SubworkflowNode):
                event = receipts.get(graphs._subworkflow_terminal_identity(visit))
                try:
                    if event is None or parsed is None or content_digest(parsed) != visit.output_digest:
                        raise PermissionError("The subworkflow terminal receipt is unavailable.")
                    terminal = graphs._subworkflow_terminal_receipt(event, visit)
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
                effect_id = await retired_launch_effect_id(graphs, db, admission, visit, node, origin)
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
        used, re_evaluated = context_window(manifests, visit.started_at, next_started)
        context = None
        expected = False
        if isinstance(node, DeterministicNode) and node.operation in CONTEXT_OPERATIONS:
            expected = True
            context = context_receipt(None, re_evaluated)
        elif isinstance(node, AgentNode) and node.context is not None:
            expected = True
            context = context_receipt(used, re_evaluated)
        if expected and context is None:
            missing.append("context_manifest")
        steps_out.append(GraphStep(
            ordinal=visit.ordinal, node_id=visit.node_id, node_kind=node.kind,
            operation=node_operation(node),
            connector_attempts=tuple(connector_attempts.get(visit.ordinal, ())),
            selection=node.selection if isinstance(node, AgentNode | DecisionNode) else None,
            recorded_models=tuple(sorted({row.model for row in rows if row.model})),
            response_models=tuple(sorted({row.response_model for row in rows if row.response_model})),
            reasoning_tokens=sum(reasoning) if reasoning else None,
            plan=plan,
            registered_at=visit.started_at if visit.invocation_id is not None else None,
            started_at=child_starts.get(visit.ordinal) if visit.invocation_id is not None else visit.started_at,
            finished_at=graphs._visit_finished_at(receipts.get(graphs._visit_finished_identity(visit)), visit),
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
            branch=step_branch(graphs, visit, child, plans) if child else None,
            updated_at=assessment.updated_at,
            outcome=outcome,
            summary=summary,
            output_data=output_data,
            handoffs=handoffs,
            **({"effect_id": effect_id} if effect_id is not None else {}),
            artifacts=artifacts,
            error=error,
            wait=(await waits.progress(db, graphs.pin(admission, node, visit.ordinal))
                  if isinstance(node, WaitNode) and visit.invocation_id is None else None),
            context=context,
            missing=tuple(missing),
        ))
    # A runner-backed tool call has no price owner. Only claim the gap when
    # the run both admitted such a tool and actually recorded tool calls.
    compute_tools = (
        reserved_units.get("tool", 0) > 0
        and await run_requires_computer(graphs, db, admission, definition, history)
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
        turn_id=turn_id, run_id=binding.run_id, steps=tuple(steps_out),
        next_after=visits[-1].ordinal if more and visits else None,
        usage=usage,
        coverage=tuple(coverage),
        gaps=tuple(gaps),
    )
