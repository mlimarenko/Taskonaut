"""Admit the owner-selected deterministic YouTrack settlement entry after goal completion."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from app.youtrack_tools import SETTLE_OPERATION
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from sqlalchemy import select

from .acceptance_models import AcceptanceRecord
from .acceptance_service import push_reobservation_record_id
from .agent_graph_contracts import (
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
from .agent_graph_models import AgentGraphAdmission
from .contracts import NewMessage
from .models import Effect, Turn, User
from .target_claim_models import TargetClaim
from .youtrack_claim import claim_fence
from .youtrack_delivery import direct_reobservation_context, direct_settlement_context

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database
    from .goal_models import Goal


def settlement_node(definition: AgentGraphDefinition) -> DeterministicNode | None:
    """Select one reachable, condition-routed terminal settlement node."""
    if definition.uses_dag:
        return None
    reachable = definition.reachable_nodes(definition.entry_node_id)
    candidates = [
        node for node in definition.nodes
        if isinstance(node, DeterministicNode) and node.operation == SETTLE_OPERATION
        and node.id in reachable
    ]
    if len(candidates) != 1:
        return None
    node = candidates[0]
    incoming = [edge for edge in definition.edges if edge.target_node_id == node.id]
    edges = [edge for edge in definition.edges if edge.source_node_id == node.id]
    if (not incoming or not any(
        edge.source_node_id in reachable and isinstance(definition.node(edge.source_node_id), ConditionNode)
        for edge in incoming
    ) or not edges or any(edge.target_node_id is not None for edge in edges)):
        return None
    return node


def _settlement_parameters(definition: AgentGraphDefinition, node: DeterministicNode, *,
                           issue_id: str, project: str, submission_id: str,
                           account_scope_full: bool) -> dict[str, str] | None:
    """Bind only the exact saved claim values to the selected settle node."""
    values = {"issue_id": issue_id, "project": project, "submission_id": submission_id}
    if not {"issue_id", "submission_id"} <= set(node.inputs) or not set(node.inputs) <= set(values):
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
    admission = await db.get(AgentGraphAdmission, root.id)
    if admission is None or admission.root_turn_id != root.id:
        return None
    try:
        source_admission, definition, _routes = await database.graphs.definition_for(db, root.id)
    except (HTTPException, PermissionError):
        return None
    if (source_admission.turn_id != root.id or source_admission.root_turn_id != root.id):
        return None
    source_node = settlement_node(definition)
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
    node = settlement_node(published)
    if node is None:
        return None
    if node != source_node:
        return None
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
        if reobservation:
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
    try:
        resolve_launch_parameters(parameters_for_entry(published, node.id), parameters)
    except (GraphParameterRefusal, ValueError):
        return None
    try:
        connections = tuple(json.loads(root.connections))
    except (TypeError, ValueError):
        return None
    if (len(connections) != len(set(connections))
            or set(connections) != {item.id for item in context.current_grants}):
        return None
    body = NewMessage(
        prompt="Host deterministic YouTrack settlement.",
        request_key=f"youtrack-settlement:{submission_id}",
        graph=reference,
        connections=list(connections),
        parameters=parameters,
        mode="when_idle",
    )
    try:
        async with db.begin_nested():
            return await database.submit(
                actor, root.session_id, body, db=db, entry_source="settlement",
                selection_is_retained=True, require_entry_connection=True,
            )
    except (HTTPException, PermissionError):
        return None
