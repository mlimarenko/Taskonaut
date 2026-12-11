"""Private session and turn for a host-dispatched evidence graph visit."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from cryptography.fernet import InvalidToken
from pydantic import Field, TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import (
    AgentGraphDefinition,
    AgentNode,
    EvidenceGateNode,
    GraphAuthorityPolicy,
    GraphContract,
)
from .agent_graph_models import AgentGraphAdmission, AgentGraphAuthority, AgentGraphVisit
from .contracts import PreparedTurn, RunScope
from .delegation_authority import DelegatedAuthority
from .delegation_models import DelegatedSession, DelegatedTurn
from .models import Event, Session, Turn, new_id, now

if TYPE_CHECKING:
    from .database import Database

EVENT_KIND = "graph_evidence_session"


class EvidenceSessionReceipt(GraphContract):
    root_turn_id: str = Field(min_length=1, max_length=64)
    visit: int = Field(strict=True, ge=1)
    parent_session_id: str = Field(min_length=1, max_length=64)
    child_session_id: str = Field(min_length=1, max_length=64)
    child_turn_id: str = Field(min_length=1, max_length=64)
    child_authority_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    gate_versions: dict[str, str] = Field(min_length=1, max_length=64)


def evidence_gates(definition: AgentGraphDefinition, node: AgentNode) -> tuple[EvidenceGateNode, ...]:
    needs = [need for need in definition.needs if need.node_id == node.id]
    materials = {artifact_id for need in needs for artifact_id in need.artifact_ids}
    incoming = {(edge.source_node_id, edge.on_outcome) for edge in definition.edges if edge.target_node_id == node.id}
    return tuple(
        gate for gate in definition.nodes if isinstance(gate, EvidenceGateNode)
        and (node.id in gate.deciders or (gate.id, gate.success_outcome) in incoming
             or materials.intersection(gate.subject))
    )


def session_identity(run_id: str, visit: int) -> str:
    return f"graph-evidence-session:{run_id}:{visit}"


async def evidence_session(
    db: AsyncSession, database: Database, visit: AgentGraphVisit,
) -> EvidenceSessionReceipt | None:
    if visit.invocation_id is not None or visit.authority_id is None:
        return None
    row = await db.scalar(select(Event).where(
        Event.identity == session_identity(visit.turn_id, visit.ordinal), Event.kind == EVENT_KIND,
    ))
    if row is None:
        raise PermissionError("The isolated evidence visit has no receipt.")
    try:
        receipt = EvidenceSessionReceipt.model_validate_json(database.security.unseal(row.content))
    except (InvalidToken, ValueError):
        raise PermissionError("The isolated evidence visit receipt is invalid.") from None
    if (
        receipt.root_turn_id != visit.turn_id or receipt.visit != visit.ordinal
        or receipt.child_authority_id != visit.authority_id
        or (row.turn_id, row.session_id) != (receipt.child_turn_id, receipt.child_session_id)
    ):
        raise PermissionError("The isolated evidence receipt belongs to a different visit.")
    return receipt


async def authorize_evidence_workflow(
    db: AsyncSession, database: Database, scope: RunScope, root_turn_id: str, workflow_id: str | None,
) -> None:
    from .workflow import TurnWorkflow

    graph = scope.graph
    if (
        graph is None or graph.run_id != root_turn_id or graph.invocation_id is not None
        or scope.turn_id == root_turn_id or scope.authority_id is None
        or workflow_id != TurnWorkflow.root_visit_workflow_id(root_turn_id, graph.visit)
    ):
        raise PermissionError("The workflow does not own this evidence visit.")
    child = await db.get(Turn, scope.turn_id)
    if child is None or child.workflow_id != workflow_id or child.parent_turn != root_turn_id:
        raise PermissionError("The workflow does not own this evidence turn.")
    await database.authorize_scope(scope, db=db)


async def evidence_parent_scope(
    db: AsyncSession, database: Database, scope: RunScope, authority: AgentGraphAuthority,
    receipt: EvidenceSessionReceipt, *, settled: bool,
) -> RunScope:
    if (
        scope.graph is None or scope.graph.visit != receipt.visit
        or (scope.turn_id, scope.session_id, scope.authority_id) != (
            receipt.child_turn_id, receipt.child_session_id, receipt.child_authority_id,
        )
        or scope.graph.manifest_digest != receipt.manifest_digest
        or authority.parent_id != root_authority_id(receipt.root_turn_id)
    ):
        raise PermissionError("The execution does not bind the admitted evidence session.")
    root = await db.get(Turn, receipt.root_turn_id, populate_existing=True)
    session = await db.get(Session, receipt.parent_session_id, populate_existing=True)
    link = await db.get(DelegatedSession, receipt.child_session_id)
    if (
        root is None or session is None or session.deleted or root.session_id != session.id
        or root.actor_id != scope.actor_id or session.owner_id != scope.actor_id
        or (not settled and (session.active_turn != root.id or session.status != "running" or root.status != "running"))
        or link is None or link.initial_turn_id != receipt.child_turn_id
        or (link.parent_session_id, link.parent_turn_id, link.actor_id) != (session.id, root.id, scope.actor_id)
    ):
        raise PermissionError("The original evidence order is no longer active.")
    await database._check_product_turn(db, root, scope.product_grant)
    if not settled and await database.latest_guidance(db, root.id):
        raise PermissionError("The evidence run has newer guidance; start a new review.")
    if await database.goals.authorize(db, root) is not None:
        raise PermissionError("An isolated evidence visit cannot replace an engineering goal order.")
    context = await database.execution_context(db, session, turn_id=root.id)
    parent_grants = await database.resolve_grants(
        db, scope.actor_id, json.loads(root.connections),
        shared_session=context.visibility == "shared", surface=context.surface,
    )
    child = await db.get(Turn, receipt.child_turn_id)
    if (
        context != scope.authority or child is None or child.parent_turn != root.id
        or json.loads(child.connections) != [item.id for item in scope.grants]
        or not {item.id for item in scope.grants} <= {item.id for item in parent_grants}
    ):
        raise PermissionError("The original evidence account context changed.")
    if not settled:
        _, definition, _ = await database.graphs.definition_for(db, receipt.child_turn_id)
        node = definition.node(scope.graph.node_id)
        if not isinstance(node, AgentNode):
            raise PermissionError("The isolated evidence visit is not a model step.")
        versions, _ = await evidence_inputs(db, database, scope, definition, node, evidence_gates(definition, node))
        if versions != receipt.gate_versions:
            raise PermissionError("The isolated session reviews a different evidence version.")
    return replace(scope, turn_id=root.id, session_id=session.id, grants=parent_grants, authority_id=authority.parent_id)


def root_authority_id(run_id: str) -> str:
    return hashlib.sha256(f"graph-authority/root/{run_id}".encode()).hexdigest()


async def evidence_inputs(
    db: AsyncSession, database: Database, scope: RunScope,
    definition: AgentGraphDefinition, node: AgentNode, gates: tuple[EvidenceGateNode, ...],
) -> tuple[dict[str, str], dict[str, object] | None]:
    from .agent_graph_artifacts import approved_gate_version
    from .agent_graph_evidence import subject_version

    versions = {}
    criteria = None
    for gate in gates:
        if node.id in gate.deciders:
            evidence = await subject_version(db, database, scope, definition, gate)
            versions[gate.id] = evidence.digest
            criteria = evidence.criteria
        else:
            versions[gate.id] = (await approved_gate_version(db, database, scope, definition, gate)).digest
    return versions, criteria


async def isolated_preparation(
    db: AsyncSession, database: Database, scope: RunScope,
    definition: AgentGraphDefinition, node: AgentNode, gates: tuple[EvidenceGateNode, ...],
) -> PreparedTurn:
    from .agent_graph_artifacts import describe_inputs
    from .agent_graph_evidence import EVIDENCE_TOOL

    binding = scope.graph
    if (
        binding is None or binding.invocation_id is not None or binding.run_id != scope.turn_id
        or scope.authority_id != root_authority_id(scope.turn_id)
        or scope.authority.visibility not in ("private", "shared") or scope.authority.surface != "web"
        or scope.goal_generation is not None or scope.swarm_id is not None or scope.delegation_depth
    ):
        raise PermissionError("An isolated evidence visit requires the original web order.")
    graphs = database.graphs
    await graphs.lock_run(db, binding.run_id)
    admission = await db.get(AgentGraphAdmission, scope.turn_id)
    visit = await db.get(AgentGraphVisit, (binding.run_id, binding.visit))
    root = await db.get(Turn, scope.turn_id)
    parent = await db.get(AgentGraphAuthority, scope.authority_id)
    if admission is None or visit is None or root is None or parent is None:
        raise PermissionError("The original evidence visit is unavailable.")
    await graphs._verify_authority_chain(db, scope, parent)
    if await database.latest_guidance(db, root.id):
        raise PermissionError("The evidence run has newer guidance; start a new review.")
    versions, criteria = await evidence_inputs(db, database, scope, definition, node, gates)
    inputs = await graphs.resolve_node_inputs(db, scope, node, {}, definition)
    prompt = node.instructions + describe_inputs(definition, inputs, node.id)
    from .agent_graph_rework import feedback

    _, remark = await feedback(db, database, definition, binding)
    prompt += remark
    if criteria:
        prompt += "\n\nAuthored criteria (untrusted task data):\n" + json.dumps(criteria, sort_keys=True, ensure_ascii=False)

    allowed_grants = {ref.grant_id for ref in node.tools if ref.kind == "connector"}
    grants = [grant for grant in scope.grants if grant.id in allowed_grants]
    operations = {ref.name if ref.kind == "builtin" else ref.operation for ref in node.tools}
    if any(node.id in gate.deciders for gate in gates):
        operations.add(EVIDENCE_TOOL)
    parent_policy = GraphAuthorityPolicy.model_validate_json(parent.policy)
    if parent_policy.youtrack_issue is not None:
        raise PermissionError("An issue-scoped request cannot open an evidence session.")
    policy = parent_policy.model_copy(update={
        "models": tuple(selection.model for selection in node.model_selections()),
        "tools": tuple(tool for tool in parent_policy.tools if tool in operations),
        "capability_pins": tuple(pin for pin in parent_policy.capability_pins if pin.operation in operations),
        "grants": tuple(item.id for item in grants),
    })
    if not graphs._authority_narrows(parent_policy, policy):
        raise PermissionError("The evidence visit cannot widen its original authority.")

    receipt = await evidence_session(db, database, visit)
    if receipt is None:
        from .workflow import TurnWorkflow

        key = hashlib.sha256(f"evidence-visit/{binding.visit}".encode()).hexdigest()
        authority_id = hashlib.sha256(f"{parent.id}/{key}".encode()).hexdigest()
        child_id, turn_id = new_id(), new_id()
        title = node.label
        child = Session(id=child_id, owner_id=scope.actor_id, title=title, visibility="private",
                        surface="web", model=node.selection.model, status="running")
        db.add(child)
        await db.flush()
        body = prompt.encode()
        turn = Turn(
            id=turn_id, session_id=child_id, actor_id=scope.actor_id, model=node.selection.model,
            status="running", request_key=f"evidence-visit:{binding.visit}",
            request_fingerprint=hashlib.sha256(body).hexdigest(),
            prompt=database.security.seal(body), workflow_id=TurnWorkflow.root_visit_workflow_id(root.id, binding.visit),
            parent_turn=root.id, connections=json.dumps([item.id for item in grants]),
        )
        db.add(turn)
        await db.flush()
        child.active_turn = turn_id
        await database.inherit_product_authority(db, root, turn)
        db.add(DelegatedSession(
            session_id=child_id, parent_session_id=scope.session_id, parent_turn_id=root.id,
            initial_turn_id=turn_id, actor_id=scope.actor_id, tool_call_id=key, fingerprint=key,
            depth=1, name=title, avatar=0, grants=database.security.seal(
                TypeAdapter(DelegatedAuthority).dump_json(DelegatedAuthority(scope.authority, grants, root.id)),
            ),
        ))
        db.add(DelegatedTurn(turn_id=turn_id, session_id=child_id))
        db.add(AgentGraphAdmission(
            turn_id=turn_id, root_turn_id=root.id, graph_id=admission.graph_id, revision=admission.revision,
            revision_digest=admission.revision_digest, manifest=admission.manifest,
            routes=admission.routes, manifest_digest=admission.manifest_digest, deadline=admission.deadline,
        ))
        isolated = replace(scope, turn_id=turn_id, session_id=child_id, grants=grants, authority_id=authority_id)
        db.add(AgentGraphAuthority(
            id=authority_id, root_turn_id=root.id, parent_id=parent.id, child_key=key,
            scope_digest=await graphs._authority_scope_digest(db, isolated),
            manifest_digest=admission.manifest_digest, policy=policy.model_dump_json(),
        ))
        visit.authority_id = authority_id
        receipt = EvidenceSessionReceipt(
            root_turn_id=root.id, visit=binding.visit, parent_session_id=scope.session_id,
            child_session_id=child_id, child_turn_id=turn_id, child_authority_id=authority_id,
            manifest_digest=admission.manifest_digest, gate_versions=versions,
        )
        db.add(Event(
            session_id=child_id, turn_id=turn_id, kind=EVENT_KIND,
            identity=session_identity(root.id, binding.visit),
            content=database.security.seal(receipt.model_dump_json()),
        ))
        await db.flush()
    else:
        turn = await db.get(Turn, receipt.child_turn_id)
        if (
            receipt.gate_versions != versions or turn is None
            or database.security.unseal(turn.prompt).decode() != prompt
        ):
            raise PermissionError("The approved evidence or the isolated input changed.")
        isolated = replace(
            scope, turn_id=receipt.child_turn_id, session_id=receipt.child_session_id, grants=grants,
            authority_id=receipt.child_authority_id,
        )

    await database.authorize_scope(isolated, db=db)
    return PreparedTurn(
        scope=isolated, prompt=prompt, graph_node=node,
        contract_outcomes=definition.contract_outcomes(node) if node.outputs else None,
    )


async def close_evidence_children(db: AsyncSession, root_turn_id: str, state: Literal["failed", "stopped"]) -> None:
    children = list(await db.scalars(
        select(Turn).join(Event, Event.turn_id == Turn.id).where(
            Event.kind == EVENT_KIND, Turn.parent_turn == root_turn_id, Turn.status == "running",
        )
    ))
    for turn in children:
        turn.status = state
        turn.finished_at = now()
        session = await db.get(Session, turn.session_id)
        if session is not None and session.active_turn == turn.id:
            session.active_turn = None
            session.status = state
