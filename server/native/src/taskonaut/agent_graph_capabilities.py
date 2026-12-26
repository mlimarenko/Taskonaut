"""Capability admission and report helpers for agent graph execution."""

import json
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import (
    AgentGraphDefinition,
    AgentNode,
    ConnectorToolRef,
    DeterministicNode,
    GraphCapabilityAdmission,
    GraphCapabilityRefusal,
    GraphCapabilityState,
    PinnedGraphClosure,
)
from .contracts import ExecutionContext, Grant, RunScope
from .models import Event, Session, Turn, User
from .runner_contracts import RunnerMode

if TYPE_CHECKING:
    from .agent_graph_service import AgentGraphs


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


def runner_mode(operation: str) -> RunnerMode:
    return "desktop" if operation in {"desktop_read", "desktop_action"} else "shell"


def default_connector_states(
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


def tool_capability(
    graphs: AgentGraphs,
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
            _, _, digest = graphs.builtin_snapshot(ref.name)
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
            ), (runner_mode(ref.name) if ref.name in COMPUTER_TOOLS else None)
        return GraphCapabilityState(
            graph_id=definition.id,
            revision=revision,
            node_id=node.id,
            kind="builtin",
            operation=ref.name,
            required=ref.required,
            admissible=True,
            digest=digest,
        ), (runner_mode(ref.name) if ref.name in COMPUTER_TOOLS else None)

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
    graphs: AgentGraphs,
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
    context = context or await graphs.database.execution_context(db, session, turn_id=turn.id)
    if grants is None:
        grants = await graphs.database.resolve_grants(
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
            states.append(tool_capability(graphs, manifest, None, entry, ref, grants))
    for definition, revision in definitions:
        reachable = definition.reachable_nodes(entry_node_id if revision is None and entry_node_id else definition.entry_node_id)
        for node in definition.nodes:
            if node.id not in reachable or not isinstance(node, AgentNode):
                continue
            for ref in node.tools:
                states.append(tool_capability(graphs, definition, revision, node, ref, grants))
            if node.connector_tools_default:
                states.extend(
                    (state, None)
                    for state in default_connector_states(definition, revision, node, grants)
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
            graphs.remote_runner_probe.capability if graphs.remote_runner_probe is not None
            else partial(RunnerCapacity(graphs.database).capability, db)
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
    implicit = graphs._manifest_footprint(manifest)[1] | {
        *graphs._manifest_footprint(definition)[1] for definition, _revision in definitions[1:]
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
        content=graphs.database.security.seal(report.model_dump_json()),
    ))
    return report


async def capability_report(
    graphs: AgentGraphs, db: AsyncSession, turn_id: str,
) -> GraphCapabilityAdmission | None:
    event = await db.scalar(
        select(Event).where(Event.identity == f"graph-capability:{turn_id}"),
    )
    if event is None:
        return None
    try:
        content = graphs.database.security.unseal(event.content)
    except InvalidToken:
        raise PermissionError("The admitted capability report is invalid.") from None
    text = content.decode() if isinstance(content, bytes) else content
    try:
        return GraphCapabilityAdmission.model_validate_json(text)
    except ValueError:
        raise PermissionError("The admitted capability report is invalid.") from None
