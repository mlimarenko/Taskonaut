"""Admit the owner-selected deterministic YouTrack settlement entry after goal completion."""

import json
from typing import TYPE_CHECKING

from app.integrations.youtrack import SETTLE_OPERATION, STOP_OPERATION
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from sqlalchemy import select

from ..acceptance_models import AcceptanceRecord
from ..acceptance_service import push_reobservation_record_id
from ..agent_graph_contracts import (
    AgentGraphDefinition,
    ConditionNode,
    DeterministicNode,
    GraphParameterRefusal,
    GraphReference,
    InputBinding,
    LiteralBinding,
    parameters_for_entry,
    resolve_launch_parameters,
)
from ..agent_graph_models import AgentGraphAdmission
from ..contracts import NewMessage
from ..models import Effect, Turn, User
from ..target_claim_models import TargetClaim
from .youtrack_claim import claim_fence, review_completion_fence
from .youtrack_delivery import (
    ReviewCompletionContext,
    direct_reobservation_context,
    direct_settlement_context,
    review_completion_context,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..database import Database
    from ..goal_models import Goal


HOST_ENTRY_SOURCES = frozenset({"settlement", "review_release"})
_ENTRY_PROMPTS = {
    "settlement": "Host deterministic YouTrack settlement.",
    "review_release": "Host deterministic YouTrack review release.",
}


def _terminal_entry_node(
    definition: AgentGraphDefinition, operation: str,
) -> DeterministicNode | None:
    """Select one reachable, condition-routed terminal deterministic operation node."""
    if definition.uses_dag:
        return None
    reachable = definition.reachable_nodes(definition.entry_node_id)
    candidates = []
    for node in definition.nodes:
        if (not isinstance(node, DeterministicNode) or node.operation != operation
                or node.id not in reachable):
            continue
        incoming = [edge for edge in definition.edges if edge.target_node_id == node.id]
        edges = [edge for edge in definition.edges if edge.source_node_id == node.id]
        if (incoming and any(
            edge.source_node_id in reachable and isinstance(definition.node(edge.source_node_id), ConditionNode)
            for edge in incoming
        ) and edges and all(edge.target_node_id is None for edge in edges)):
            candidates.append(node)
    if len(candidates) != 1:
        return None
    return candidates[0]


def settlement_node(definition: AgentGraphDefinition) -> DeterministicNode | None:
    """Select one reachable, condition-routed terminal settlement node."""
    return _terminal_entry_node(definition, SETTLE_OPERATION)


def review_release_node(definition: AgentGraphDefinition) -> DeterministicNode | None:
    """Select one reachable, condition-routed terminal review-release stop node."""
    return _terminal_entry_node(definition, STOP_OPERATION)


def _entry_node_for_source(
    definition: AgentGraphDefinition, entry_source: str,
) -> DeterministicNode | None:
    if entry_source == "settlement":
        return settlement_node(definition)
    if entry_source == "review_release":
        return review_release_node(definition)
    return None


def _entry_parameters(
    definition: AgentGraphDefinition, node: DeterministicNode, *,
    values: dict[str, str], required: frozenset[str], account_scope_full: bool,
) -> dict[str, str] | None:
    """Bind only the exact saved host values to the selected deterministic entry node."""
    if not required <= set(node.inputs) or not set(node.inputs) <= set(values):
        return None
    if account_scope_full and "project" not in node.inputs:
        return None
    parameters = {}
    for field, binding in node.inputs.items():
        value = values[field]
        if isinstance(binding, InputBinding):
            declaration = next(
                (item for item in definition.parameters if item.key == binding.key), None,
            )
            if declaration is None or declaration.type != "string":
                return None
            if binding.key in parameters and parameters[binding.key] != value:
                return None
            parameters[binding.key] = value
        elif isinstance(binding, LiteralBinding):
            if type(binding.value) is not str or binding.value != value:
                return None
        else:
            return None
    return parameters


def _settlement_parameters(definition: AgentGraphDefinition, node: DeterministicNode, *,
                           issue_id: str, project: str, submission_id: str,
                           account_scope_full: bool) -> dict[str, str] | None:
    """Bind only the exact saved claim values to the selected settle node."""
    return _entry_parameters(
        definition, node,
        values={"issue_id": issue_id, "project": project, "submission_id": submission_id},
        required=frozenset({"issue_id", "submission_id"}),
        account_scope_full=account_scope_full,
    )


def review_release_parameters(
    definition: AgentGraphDefinition, node: DeterministicNode, *,
    issue_id: str, project: str, account_scope_full: bool,
) -> dict[str, str] | None:
    """Bind only issue_id and project to the selected review-release stop node."""
    return _entry_parameters(
        definition, node,
        values={"issue_id": issue_id, "project": project},
        required=frozenset({"issue_id"}),
        account_scope_full=account_scope_full,
    )


def _root_connections(root: Turn) -> tuple[str, ...] | None:
    try:
        connections = tuple(json.loads(root.connections))
    except (TypeError, ValueError):
        return None
    if len(connections) != len(set(connections)):
        return None
    return connections


async def _published_host_entry(
    database: Database, db: AsyncSession, root: Turn, entry_source: str,
) -> tuple[GraphReference, AgentGraphDefinition, DeterministicNode] | None:
    admission = await db.get(AgentGraphAdmission, root.id)
    if admission is None or admission.root_turn_id != root.id:
        return None
    try:
        source_admission, definition, _routes = await database.graphs.definition_for(db, root.id)
    except (HTTPException, PermissionError):
        return None
    if source_admission.turn_id != root.id or source_admission.root_turn_id != root.id:
        return None
    source_node = _entry_node_for_source(definition, entry_source)
    if source_node is None:
        return None
    reference = GraphReference(id=source_admission.graph_id, revision=source_admission.revision)
    try:
        publication = await database.graphs.executable(db, reference)
    except (HTTPException, PermissionError):
        return None
    if publication.digest != source_admission.revision_digest:
        return None
    try:
        published = AgentGraphDefinition.model_validate_json(publication.definition)
    except ValueError:
        return None
    node = _entry_node_for_source(published, entry_source)
    if node is None or node != source_node:
        return None
    return reference, published, node


async def _submit_host_entry(
    database: Database, db: AsyncSession, *, root: Turn, actor: User,
    entry_source: str, reference: GraphReference, published: AgentGraphDefinition,
    node: DeterministicNode, parameters: dict[str, str], connections: tuple[str, ...],
    request_key: str,
) -> Turn | None:
    try:
        resolve_launch_parameters(parameters_for_entry(published, node.id), parameters)
    except (GraphParameterRefusal, ValueError):
        return None
    if len(connections) != len(set(connections)):
        return None
    body = NewMessage(
        prompt=_ENTRY_PROMPTS[entry_source],
        request_key=request_key,
        graph=reference,
        connections=list(connections),
        parameters=parameters,
        mode="when_idle",
    )
    try:
        async with db.begin_nested():
            return await database.submit(
                actor, root.session_id, body, db=db, entry_source=entry_source,
                selection_is_retained=True, require_entry_connection=True,
            )
    except (HTTPException, PermissionError):
        return None


async def admit_direct_youtrack_settlement(
    database: Database, db: AsyncSession, goal: Goal, submission_id: str, *,
    actor: User | None = None,
) -> Turn | None:
    """Admit one host-internal turn for the owner-selected settlement entry.

    Absence of an explicit settlement entry or any unmet eligibility condition
    yields no turn. The normal admission path owns authority, graph pinning,
    idempotent request identity and lifecycle; no provider call runs here.
    """
    if not goal.source_turn_id:
        return None
    root = await db.get(Turn, goal.source_turn_id)
    if root is None or root.session_id != goal.session_id:
        return None
    published_entry = await _published_host_entry(database, db, root, "settlement")
    if published_entry is None:
        return None
    reference, published, node = published_entry
    if actor is None:
        try:
            actor = await database.goals.saved_actor(db, goal)
        except (HTTPException, PermissionError):
            return None
    if root.actor_id != actor.id:
        return None

    try:
        reobservation = await db.get(
            AcceptanceRecord, push_reobservation_record_id(submission_id, "success"),
        ) is not None
        contract = database.goals.contract(goal)
        if contract and contract.terms.review_completion is not None:
            if reobservation:
                return None
            context = await review_completion_context(
                database, db, goal.session_id, submission_id, actor,
            )
        elif reobservation:
            context = await direct_reobservation_context(
                database, db, goal.session_id, submission_id, actor,
            )
        else:
            context = await direct_settlement_context(
                database, db, goal.session_id, submission_id, actor,
            )
    except (PermissionError, HTTPException, ValueError, TypeError, KeyError, OSError, InvalidToken):
        return None
    if context.root.id != root.id or context.goal.session_id != goal.session_id:
        return None
    session_ids = {context.session.id, *(item.session_id for item in context.value.implementers)}
    if await db.scalar(select(Effect.id).where(
        Effect.session_id.in_(session_ids), Effect.state.not_in(("confirmed", "not_dispatched")),
    ).limit(1)):
        return None
    if node.grant_id != context.grant.id:
        return None
    if isinstance(context, ReviewCompletionContext):
        fence, _ = review_completion_fence(context.grant.id, context.issue_id, context.source.submission_comment_id)
    else:
        fence, _ = claim_fence(context.grant.id, context.issue_id, context.claim_comment_id)
    if await db.get(TargetClaim, fence) is not None:
        return None
    product = context.grant.policy.get("product") or {}
    parameters = _settlement_parameters(
        published, node, issue_id=context.issue_id, project=context.project,
        submission_id=submission_id, account_scope_full=product.get("account_scope") == "full",
    )
    if parameters is None:
        return None
    connections = _root_connections(root)
    if connections is None or set(connections) != {item.id for item in context.current_grants}:
        return None
    return await _submit_host_entry(
        database, db, root=root, actor=actor, entry_source="settlement",
        reference=reference, published=published, node=node, parameters=parameters,
        connections=connections, request_key=f"youtrack-settlement:{submission_id}",
    )


async def admit_direct_youtrack_review_release(
    database: Database, db: AsyncSession, goal: Goal, *,
    actor: User | None = None, issue_id: str, project: str,
    grant_id: str, account_scope_full: bool, request_key: str,
) -> Turn | None:
    """Admit one host-internal turn for the unique terminal review-release stop entry.

    The caller owns the direct-review rejection decision and its evidence. This
    entry admits only the published graph's condition-routed terminal stop node
    in the original host transaction, retaining selection, connections, manifest
    identity and no authored message.
    """
    if not goal.source_turn_id:
        return None
    root = await db.get(Turn, goal.source_turn_id)
    if root is None or root.session_id != goal.session_id:
        return None
    published_entry = await _published_host_entry(database, db, root, "review_release")
    if published_entry is None or published_entry[2].grant_id != grant_id:
        return None
    reference, published, node = published_entry
    if actor is None:
        try:
            actor = await database.goals.saved_actor(db, goal)
        except (HTTPException, PermissionError):
            return None
    if root.actor_id != actor.id:
        return None
    parameters = review_release_parameters(
        published, node, issue_id=issue_id, project=project,
        account_scope_full=account_scope_full,
    )
    if parameters is None:
        return None
    connections = _root_connections(root)
    if connections is None:
        return None
    return await _submit_host_entry(
        database, db, root=root, actor=actor, entry_source="review_release",
        reference=reference, published=published, node=node, parameters=parameters,
        connections=connections, request_key=request_key,
    )
