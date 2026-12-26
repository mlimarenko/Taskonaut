"""Immutable fork/replay of finite agent graph runs from a verified prefix."""

import hashlib
import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.capabilities import descriptor_for
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select

from .agent_graph_artifacts import settled_visit_result
from .agent_graph_contracts import (
    AgentGraphDefinition,
    AgentNode,
    DecisionNode,
    DeterministicNode,
    GraphAuthorityPolicy,
    GraphContract,
    GraphId,
    GraphNode,
    SubworkflowNode,
    WorkspaceNode,
)
from .agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphClosure,
    AgentGraphDraft,
    AgentGraphRun,
    AgentGraphVisit,
)
from .agent_graph_predicates import validate_json_value
from .agent_graph_rework import descendants
from .agent_graph_rework import history as rework_history
from .agent_graph_service import REWORK_READ_BUILTINS, _admitted_manifest
from .contracts import RunScope
from .models import Event, Turn, User, new_id, now

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .agent_graph_service import AgentGraphs

FORK_ORIGIN_KIND = "graph_fork_origin"
MAX_FORK_REQUEST_KEY_LENGTH = 160


class GraphForkReceipt(GraphContract):
    """Durable receipt returned when a graph run is forked from a verified prefix."""

    source_turn_id: str
    new_turn_id: str
    session_id: str
    target_node_id: GraphId
    target_visit: int | None = Field(default=None, strict=True, ge=1)
    fork_ordinal: int = Field(strict=True, ge=1)
    open_ordinal: int = Field(strict=True, ge=1)
    copied_visits: tuple[int, ...] = ()
    override_inputs_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    request_key: str | None = None
    reused: bool = False


class _ForkOriginRecord(GraphForkReceipt):
    override_inputs: dict[str, Any] | None = None


def _ancestors(definition: AgentGraphDefinition, target: str) -> frozenset[str]:
    """Return every node with a directed edge or need path to ``target`` (including ``target``)."""
    reached = {target}
    frontier = [target]
    while frontier:
        current = frontier.pop()
        parents = {need.source_node_id for need in definition.needs if need.node_id == current}
        parents.update(
            edge.source_node_id for edge in definition.edges
            if edge.target_node_id == current
        )
        frontier.extend(parents - reached)
        reached.update(parents)
    return frozenset(reached)


def _canonical_override_inputs(override_inputs: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
    if override_inputs is None:
        return None, None
    if not isinstance(override_inputs, dict):
        raise HTTPException(422, "override_inputs must be a JSON object.")
    try:
        validate_json_value(override_inputs)
        encoded = json.dumps(override_inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as error:
        raise HTTPException(422, "override_inputs must be valid JSON data.") from error
    return override_inputs, hashlib.sha256(encoded.encode()).hexdigest()


def _request_event_identity(source_turn_id: str, actor_id: str, request_key: str | None, new_turn_id: str) -> str:
    if request_key is None:
        return f"{FORK_ORIGIN_KIND}:{new_turn_id}"
    digest = hashlib.sha256(f"{source_turn_id}:{actor_id}:{request_key}".encode()).hexdigest()
    return f"{FORK_ORIGIN_KIND}:{digest}"


async def _node_effect_safe(
    graphs: AgentGraphs, db: AsyncSession, source_turn_id: str, node: GraphNode,
) -> bool:
    """Fail closed unless a replayed node cannot repeat an external write."""
    if isinstance(node, WorkspaceNode):
        return False
    if isinstance(node, SubworkflowNode):
        return await graphs._rework_effect_safe(db, source_turn_id, node)
    if isinstance(node, DeterministicNode):
        descriptor = descriptor_for(node.operation)
        return descriptor is not None and descriptor.effect == "read"
    if isinstance(node, AgentNode):
        if node.connector_tools_default:
            return False
        for tool in node.tools:
            if tool.kind == "builtin":
                if tool.name not in REWORK_READ_BUILTINS:
                    return False
                continue
            descriptor = descriptor_for(tool.operation)
            if descriptor is None or descriptor.effect != "read":
                return False
        return True
    return True


def _add_visit_event(
    graphs: AgentGraphs, db: AsyncSession, session_id: str, turn_id: str, ordinal: int,
) -> None:
    db.add(Event(
        session_id=session_id,
        turn_id=turn_id,
        kind="graph_visit",
        identity=f"graph_visit:{turn_id}:{ordinal}",
        content=graphs.database.security.seal({"run_id": f"{turn_id}:visit:{ordinal}"}),
    ))


def _load_existing_receipt(
    graphs: AgentGraphs,
    event: Event,
    *,
    source_turn_id: str,
    target_node_id: str,
    target_visit: int | None,
    override_inputs_digest: str | None,
    request_key: str,
) -> GraphForkReceipt:
    try:
        stored = _ForkOriginRecord.model_validate_json(graphs.database.security.unseal(event.content))
    except (InvalidToken, ValueError) as error:
        raise HTTPException(409, "The saved fork receipt is unreadable.") from error
    if (
        stored.source_turn_id != source_turn_id
        or stored.target_node_id != target_node_id
        or stored.target_visit != target_visit
        or stored.override_inputs_digest != override_inputs_digest
        or stored.request_key != request_key
    ):
        raise HTTPException(409, "Fork request key was already used with different parameters.")
    return GraphForkReceipt(
        **stored.model_dump(exclude={"override_inputs", "reused"}),
        reused=True,
    )


async def fork_run(
    graphs: AgentGraphs,
    db: AsyncSession,
    actor: User,
    source_turn_id: str,
    *,
    target_node_id: str,
    target_visit: int | None = None,
    override_inputs: dict[str, Any] | None = None,
    request_key: str | None = None,
) -> GraphForkReceipt:
    """Create a new graph run by cloning a verified immutable prefix of ``source_turn_id``.

    Existing immutable rows (``AgentGraphAdmission``, ``AgentGraphAuthority``,
    ``AgentGraphClosure``, ``AgentGraphRevision``, ``AgentGraphVisit``) are
    never updated or deleted.
    """
    if request_key is not None and (
        not isinstance(request_key, str) or not request_key.strip() or len(request_key) > MAX_FORK_REQUEST_KEY_LENGTH
    ):
        raise HTTPException(422, f"request_key must be non-empty and at most {MAX_FORK_REQUEST_KEY_LENGTH} characters.")
    if target_visit is not None and (type(target_visit) is not int or target_visit < 1):
        raise HTTPException(422, "target_visit must be a positive integer.")

    source_turn = await db.get(Turn, source_turn_id)
    if source_turn is None:
        raise HTTPException(404, "Turn not found.")
    session = await graphs.database.allowed_session(db, source_turn.session_id, actor)
    if not actor.enabled or (actor.role != "admin" and source_turn.actor_id != actor.id):
        raise HTTPException(403, "Only the run owner or an administrator may fork this graph run.")

    admission = await db.get(AgentGraphAdmission, source_turn_id)
    if admission is None:
        raise HTTPException(404, "This turn has no admitted agent graph run.")

    draft = await db.get(AgentGraphDraft, admission.graph_id)
    if draft is not None and actor.role != "admin":
        graphs.require_access(draft, actor, "run")

    overrides, override_digest = _canonical_override_inputs(override_inputs)

    # Idempotent lookup by request_key happens after authorization so callers
    # cannot probe receipts belonging to another owner.
    if request_key is not None:
        event_identity = _request_event_identity(source_turn_id, actor.id, request_key, "")
        existing = await db.scalar(select(Event).where(
            Event.kind == FORK_ORIGIN_KIND,
            Event.identity == event_identity,
        ))
        if existing is not None:
            return _load_existing_receipt(
                graphs,
                existing,
                source_turn_id=source_turn_id,
                target_node_id=target_node_id,
                target_visit=target_visit,
                override_inputs_digest=override_digest,
                request_key=request_key,
            )

    definition, _routes = _admitted_manifest(admission)
    try:
        target_node = definition.node(target_node_id)
    except StopIteration:
        raise HTTPException(422, f"Unknown graph node '{target_node_id}'.") from None

    try:
        await graphs.pinned_closure(db, source_turn_id)
    except PermissionError as error:
        raise HTTPException(409, str(error)) from error
    closure_rows = list((await db.scalars(
        select(AgentGraphClosure)
        .where(AgentGraphClosure.turn_id == admission.root_turn_id)
        .order_by(AgentGraphClosure.graph_id, AgentGraphClosure.revision)
    )).all())

    root_visits = list((await db.scalars(
        select(AgentGraphVisit)
        .where(
            AgentGraphVisit.turn_id == admission.root_turn_id,
            AgentGraphVisit.invocation_id.is_(None),
        )
        .order_by(AgentGraphVisit.ordinal)
    )).all())
    if not root_visits:
        raise HTTPException(409, "The source graph run has no recorded visits to fork.")

    if target_visit is not None:
        matched = [visit for visit in root_visits if visit.ordinal == target_visit]
        if not matched or matched[0].node_id != target_node_id:
            raise HTTPException(422, f"Visit {target_visit} does not match node '{target_node_id}' in the source run.")
        fork_ordinal = target_visit
    else:
        matched = [visit for visit in root_visits if visit.node_id == target_node_id]
        if not matched:
            raise HTTPException(422, f"Node '{target_node_id}' has no recorded visit in the source run.")
        fork_ordinal = matched[-1].ordinal

    if definition.uses_dag:
        excluded_nodes = descendants(definition, target_node_id)
        keep_nodes = _ancestors(definition, target_node_id) - excluded_nodes
        retained = await rework_history(db, graphs.database, admission.root_turn_id, definition, before=fork_ordinal)
        active = retained.active(definition, [visit for visit in root_visits if visit.ordinal < fork_ordinal])
        prefix = [visit for visit in active if visit.node_id in keep_nodes]
        # Keep the latest active visit per kept ancestor node in ordinal order.
        latest_by_node: dict[str, AgentGraphVisit] = {}
        for visit in prefix:
            latest_by_node[visit.node_id] = visit
        prefix = sorted(latest_by_node.values(), key=lambda item: item.ordinal)
    else:
        prefix = [visit for visit in root_visits if visit.ordinal < fork_ordinal]

    prefix_ordinals = {visit.ordinal for visit in prefix}
    tail = [visit for visit in root_visits if visit.ordinal not in prefix_ordinals]

    # Verify every copied visit is settled, digest-valid, and carries a conversation_ref.
    for visit in prefix:
        if not visit.output or not visit.output_digest:
            raise HTTPException(409, f"Predecessor visit {visit.ordinal} ('{visit.node_id}') is not settled.")
        try:
            settled_visit_result(graphs.database, visit)
        except PermissionError as error:
            raise HTTPException(
                409, f"Predecessor visit {visit.ordinal} ('{visit.node_id}') failed output integrity verification.",
            ) from error
        if not visit.conversation_ref:
            raise HTTPException(
                409, f"Predecessor visit {visit.ordinal} ('{visit.node_id}') has no retained conversation reference.",
            )

    # Refuse forks that would replay past unreplayable external writes in the tail.
    for visit in tail:
        try:
            tail_node = definition.node(visit.node_id)
        except StopIteration:
            raise HTTPException(409, f"Tail visit {visit.ordinal} references unknown node '{visit.node_id}'.") from None
        if not await _node_effect_safe(graphs, db, source_turn_id, tail_node):
            raise HTTPException(
                409,
                f"Cannot fork before unreplayable external write at node '{visit.node_id}' (visit {visit.ordinal}).",
            )

    open_ordinal = len(prefix) + 1
    if open_ordinal > definition.limits.visits:
        raise HTTPException(409, "Forking at this node would exceed the graph visit limit.")

    new_turn_id = new_id()
    event_identity = _request_event_identity(source_turn_id, actor.id, request_key, new_turn_id)
    turn_request_key = (
        f"graph-fork:{event_identity.split(':', 1)[1]}"
        if request_key is not None
        else f"graph-fork:{new_turn_id}"
    )
    fingerprint_payload = json.dumps(
        {
            "source_turn_id": source_turn_id,
            "target_node_id": target_node_id,
            "target_visit": target_visit,
            "fork_ordinal": fork_ordinal,
            "override_inputs_digest": override_digest,
            "request_key": request_key,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    request_fingerprint = hashlib.sha256(fingerprint_payload.encode()).hexdigest()
    turn_model = (
        target_node.selection.model
        if isinstance(target_node, (AgentNode, DecisionNode))
        else source_turn.model
    )
    created_at = now()
    new_turn = Turn(
        id=new_turn_id,
        session_id=source_turn.session_id,
        actor_id=actor.id,
        request_key=turn_request_key,
        request_fingerprint=request_fingerprint,
        prompt=source_turn.prompt,
        model=turn_model,
        status="queued",
        mode=source_turn.mode,
        parent_turn=source_turn.id,
        connections=source_turn.connections,
        preparation=source_turn.preparation,
        workflow_id=f"turn-{new_turn_id}",
        created_at=created_at,
    )
    db.add(new_turn)
    await db.flush()

    new_deadline = (
        datetime.fromisoformat(created_at) + timedelta(seconds=definition.limits.deadline_seconds)
    ).isoformat()
    new_admission = AgentGraphAdmission(
        turn_id=new_turn_id,
        root_turn_id=new_turn_id,
        graph_id=admission.graph_id,
        revision=admission.revision,
        revision_digest=admission.revision_digest,
        manifest=admission.manifest,
        routes=admission.routes,
        manifest_digest=admission.manifest_digest,
        deadline=new_deadline,
    )
    db.add(new_admission)
    await db.flush()

    for row in closure_rows:
        db.add(AgentGraphClosure(
            turn_id=new_turn_id,
            graph_id=row.graph_id,
            revision=row.revision,
            revision_digest=row.revision_digest,
            definition_digest=row.definition_digest,
            depth=row.depth,
            definition=row.definition,
            routes=row.routes,
            closure_digest=row.closure_digest,
        ))
    await db.flush()

    db.add(AgentGraphRun(
        turn_id=new_turn_id,
        node_id=target_node_id,
        visit=open_ordinal,
        transitions=len(prefix),
        state="active",
    ))
    await db.flush()

    ordinal_map = {visit.ordinal: index for index, visit in enumerate(prefix, start=1)}
    for index, visit in enumerate(prefix, start=1):
        if not definition.uses_dag and index == len(prefix):
            mapped_next: int | None = open_ordinal
        elif visit.next_visit is not None:
            mapped_next = ordinal_map.get(visit.next_visit)
        else:
            mapped_next = None
        db.add(AgentGraphVisit(
            turn_id=new_turn_id,
            ordinal=index,
            node_id=visit.node_id,
            started_at=visit.started_at,
            output_digest=visit.output_digest,
            output=visit.output,
            conversation_ref=visit.conversation_ref,
            next_visit=mapped_next,
            invocation_id=None,
            authority_id=None,
            plan=visit.plan,
            plan_fingerprint=visit.plan_fingerprint,
        ))
        _add_visit_event(graphs, db, source_turn.session_id, new_turn_id, index)

    # Fresh open visit at target_node_id ready for TurnWorkflow.run(new_turn.id).
    db.add(AgentGraphVisit(
        turn_id=new_turn_id,
        ordinal=open_ordinal,
        node_id=target_node_id,
        started_at=created_at,
        output_digest=None,
        output=None,
        conversation_ref=None,
        next_visit=None,
        invocation_id=None,
        authority_id=None,
    ))
    _add_visit_event(graphs, db, source_turn.session_id, new_turn_id, open_ordinal)
    await db.flush()

    # Establish a fresh root authority envelope without touching the source run's authority.
    connection_ids = json.loads(source_turn.connections)
    execution_context = await graphs.database.execution_context(db, session, turn_id=new_turn_id)
    grants = await graphs.database.resolve_grants(
        db,
        actor.id,
        connection_ids,
        shared_session=execution_context.visibility == "shared",
        surface=execution_context.surface,
    )
    source_authority = await db.get(
        AgentGraphAuthority,
        graphs.root_authority_identity(admission.root_turn_id),
    )
    youtrack_issue = None
    if source_authority is not None:
        source_policy = GraphAuthorityPolicy.model_validate_json(source_authority.policy)
        youtrack_issue = source_policy.youtrack_issue

    models, tools = await graphs.authority_footprint(db, new_admission)
    sorted_tools = tuple(sorted(tools))
    policy = GraphAuthorityPolicy(
        models=tuple(sorted(models)),
        tools=sorted_tools,
        capability_pins=graphs.capability_pins(sorted_tools),
        grants=tuple(sorted(grant.id for grant in grants)),
        youtrack_issue=youtrack_issue,
        deadline=datetime.fromisoformat(new_deadline),
        visits=definition.limits.visits,
        transitions=definition.limits.transitions,
        model_steps=definition.limits.model_steps,
        inference_requests=definition.limits.inference_requests,
        tool_calls=definition.limits.tool_calls,
        output_bytes=definition.limits.retained_output_bytes(),
    )
    new_scope = RunScope(
        session_id=source_turn.session_id,
        turn_id=new_turn_id,
        actor_id=actor.id,
        model=turn_model,
        visibility=execution_context.visibility,
        surface=execution_context.surface,
        execution_context=execution_context,
        grants=grants,
        graph=graphs.pin(new_admission, target_node, open_ordinal),
    )
    scope_digest = await graphs._authority_scope_digest(db, new_scope)
    db.add(AgentGraphAuthority(
        id=graphs.root_authority_identity(new_turn_id),
        root_turn_id=new_turn_id,
        parent_id=None,
        child_key="root",
        scope_digest=scope_digest,
        manifest_digest=new_admission.manifest_digest,
        policy=policy.model_dump_json(),
    ))

    # Preserve original process-inputs event if one was recorded for the source turn.
    source_inputs = await db.scalar(select(Event).where(
        Event.turn_id == source_turn.id,
        Event.kind == "process_launch",
    ))
    if source_inputs is not None:
        db.add(Event(
            session_id=source_turn.session_id,
            turn_id=new_turn_id,
            kind="process_launch",
            identity=f"process-inputs:{new_turn_id}",
            content=source_inputs.content,
        ))

    receipt = GraphForkReceipt(
        source_turn_id=source_turn_id,
        new_turn_id=new_turn_id,
        session_id=source_turn.session_id,
        target_node_id=target_node_id,
        target_visit=target_visit,
        fork_ordinal=fork_ordinal,
        open_ordinal=open_ordinal,
        copied_visits=tuple(visit.ordinal for visit in prefix),
        override_inputs_digest=override_digest,
        request_key=request_key,
        reused=False,
    )
    origin_record = _ForkOriginRecord(
        **receipt.model_dump(),
        override_inputs=overrides,
    )
    db.add(Event(
        session_id=source_turn.session_id,
        turn_id=new_turn_id,
        kind=FORK_ORIGIN_KIND,
        identity=event_identity,
        content=graphs.database.security.seal(origin_record.model_dump_json()),
    ))
    await db.flush()
    return receipt
