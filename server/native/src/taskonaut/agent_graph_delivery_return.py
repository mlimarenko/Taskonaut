"""Reopen rejected work from its retained evidence, never from an unverified head."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select

from .acceptance_contracts import CommitSHA, DeliverySubject
from .agent_graph_artifacts import approved_gate_version
from .agent_graph_contracts import (
    AgentGraphDefinition,
    EvidenceGateNode,
    GraphContract,
    GraphId,
    GraphReference,
    LaunchParameters,
    parameters_for_entry,
)
from .agent_graph_instance import admitted_parameters
from .agent_graph_rework import final_gate_visit, settled_dependencies
from .contracts import NewMessage, NewSession, RunScope
from .goal_models import Goal
from .models import Event, Turn, User

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database

CHILD = "graph_terminal_delivery_child"
HANDOFF = "graph_terminal_delivery"
RETURN = "graph_delivery_return"
REJECTION_GAPS = {"review_changes_requested", "external_decision_changes_requested"}


class DeliveryReturnOptions(GraphContract):
    head: CommitSHA
    steps: tuple[GraphId, ...]


class DeliveryReturnRequest(GraphContract):
    submission_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    head: CommitSHA
    step: GraphId
    reason: str = Field(min_length=1, max_length=4000)


class DeliveryReturnReceipt(GraphContract):
    session_id: str
    turn_id: str


@dataclass(frozen=True)
class ReturnOrigin:
    root: Turn
    child: Turn
    candidate: DeliverySubject
    process: GraphReference
    steps: tuple[GraphId, ...]
    parameter_keys: frozenset[str]
    restart: bool = False


async def configured_return(
    db: AsyncSession, database: Database, gate: EvidenceGateNode,
) -> tuple[GraphReference, tuple[GraphId, ...], frozenset[str]]:
    policy = gate.rework
    process = policy.return_process if policy else None
    if process is None or policy is None:
        raise HTTPException(404, "This gate does not declare a return process.")
    revision = await database.graphs.retained(db, process)
    manifest = database.graphs.publication(revision).definition
    gates = [node for node in manifest.nodes if isinstance(node, EvidenceGateNode)]
    if not manifest.uses_dag or not gates or any(node.delivery for node in gates):
        raise HTTPException(409, "The return process must be a read-only evidence graph.")
    database.graphs.validate_execution_support(manifest)
    if not any(entry.kind == "api" and entry.enabled for entry in manifest.entries):
        raise HTTPException(409, "The return process needs a declared API entry.")
    entry_id = database.graphs.entry_node(manifest, source="api")
    inputs = parameters_for_entry(manifest, entry_id).parameters
    route = next((parameter for parameter in inputs if parameter.key == "return_to"), None)
    if (
        route is None or route.type != "string" or not route.choices or not route.required
        or any(step not in policy.from_nodes for step in route.choices)
    ):
        raise HTTPException(409, "The return entry needs explicit step choices allowed by the gate.")
    return process, tuple(str(step) for step in route.choices), frozenset(item.key for item in inputs)


def receipt_value(database: Database, row: Event) -> dict:
    try:
        value = json.loads(database.security.unseal(row.content))
    except (InvalidToken, ValueError):
        raise HTTPException(409, "The retained delivery receipt is unreadable.") from None
    if not isinstance(value, dict):
        raise HTTPException(409, "The retained delivery receipt is invalid.")
    return value


async def receipt(db: AsyncSession, database: Database, kind: str, suffix: str) -> tuple[Event, dict]:
    row = await db.scalar(select(Event).where(Event.identity == kind.replace("_", "-") + ":" + suffix))
    if row is None or row.kind != kind:
        raise HTTPException(404, "This candidate has no returnable delivery.")
    return row, receipt_value(database, row)


async def verify_return_step(
    db: AsyncSession, database: Database, root: Turn, definition: AgentGraphDefinition, gate: EvidenceGateNode,
) -> None:
    if not root.request_key.startswith("graph-delivery-return:"):
        return
    _, saved = await receipt(db, database, RETURN, root.request_key.split(":", 1)[1])
    if saved.get("result") != {"session_id": root.session_id, "turn_id": root.id}:
        raise PermissionError("The return receipt belongs to another run.")
    request = DeliveryReturnRequest.model_validate(saved.get("request"))
    upstream = await settled_dependencies(db, database, definition, root.id, gate.id)
    if request.step not in upstream:
        raise PermissionError("The approved route skipped the requested return step.")


async def return_origin(
    db: AsyncSession, database: Database, actor: User, session_id: str, submission_id: str,
) -> ReturnOrigin:
    session = await database.allowed_session(db, session_id, actor)
    if (session.owner_id != actor.id or session.deleted or session.archived
            or (session.visibility, session.surface) != ("private", "web")
            or getattr(getattr(actor, "product_principal", None), "machine", False)):
        raise HTTPException(403, "Only the private delivery owner can return this work.")
    goal = await db.get(Goal, session_id, populate_existing=True)
    if goal is None or not goal.acceptance_summary or goal.source_turn_id is None:
        raise HTTPException(404, "No current delivery candidate.")
    from .acceptance_service import AcceptanceSummary

    try:
        summary = AcceptanceSummary.model_validate_json(database.security.unseal(goal.acceptance_summary))
    except (InvalidToken, ValueError):
        raise HTTPException(409, "The delivery acceptance is unreadable.") from None
    candidate = summary.candidate.subject
    if (
        goal.status != "blocked" or goal.owner_id != actor.id or goal.auth_version != actor.auth_version
        or summary.submission_id != submission_id or summary.candidate.session_id != session_id
        or summary.candidate.generation != goal.generation or summary.pending
        or not isinstance(candidate, DeliverySubject) or summary.accepted
        or not REJECTION_GAPS.intersection(gap.code for gap in summary.gaps)
    ):
        raise HTTPException(409, "This candidate is not the current rejected delivery.")
    submission, retained = await database.acceptance.load(db, submission_id)
    child = await db.get(Turn, submission.turn_id, populate_existing=True)
    if child is None or child.session_id != session_id or child.actor_id != actor.id or child.status != "completed":
        raise HTTPException(409, "The delivery submission is not a completed turn of this session.")
    final = await database.acceptance.final(db, submission_id)
    if (retained.candidate != summary.candidate
            or final is None or final.decision_id is None or final.decision_id != summary.decision_id
            or final.candidate != summary.candidate or final.pending or final.accepted
            or not REJECTION_GAPS.intersection(gap.code for gap in final.gaps)):
        raise HTTPException(409, "The rejection no longer matches the delivery candidate.")
    child_row, origin = await receipt(db, database, CHILD, child.id)
    root_id = origin.get("root_turn_id")
    if (
        not isinstance(root_id, str)
        or goal.source_turn_id not in {root_id, child.id}
        or (child_row.session_id, child_row.turn_id) != (session_id, child.id)
        or origin != {"root_turn_id": root_id, "child_session_id": session_id, "child_turn_id": child.id}
    ):
        raise HTTPException(409, "The delivery owner changed.")
    root, admission, definition, _pin = await database.graphs.read_terminal_delivery_pin(db, root_id)
    handoff_row, handoff = await receipt(db, database, HANDOFF, root_id)
    proof = handoff.get("proof")
    if (
        root.actor_id != actor.id or root.status != "completed" or root.result_accepted is not True
        or (handoff_row.session_id, handoff_row.turn_id) != (root.session_id, root.id)
        or handoff.get("child_turn_id") != child.id or handoff.get("child_session_id") != session_id
        or not isinstance(proof, dict) or proof.get("root_turn_id") != root.id
    ):
        raise HTTPException(409, "The preparation receipt does not match the delivery.")
    gate = next((node for node in definition.nodes if node.id == proof.get("gate_id")), None)
    if not isinstance(gate, EvidenceGateNode) or gate.delivery is None or gate.rework is None:
        raise HTTPException(404, "This gate does not declare a return process.")
    visit = await final_gate_visit(db, database, definition, root_id, gate.id)
    if visit is None:
        raise HTTPException(409, "The approved gate is unavailable.")
    scope = RunScope(root.session_id, root.id, actor.id, root.model, graph=database.graphs.pin(admission, gate, visit.ordinal))
    approved = await approved_gate_version(db, database, scope, definition, gate)
    artifact = gate.delivery.artifact_id
    if (proof.get("version"), proof.get("artifact_id"), proof.get("artifact_digest")) != (
        approved.digest, artifact, approved.artifact_digests.get(artifact),
    ):
        raise HTTPException(409, "The approved preparation changed.")

    restart = definition.executor is not None
    project, branch = gate.delivery.project_id, gate.delivery.target_ref
    if restart:
        from .agent_graph_delivery_plan import approved_delivery_plan

        plan = approved_delivery_plan(
            approved.values[artifact], project, branch,
            statement=approved.criteria.get("graph_outputs", {}).get("statement"),
        )
        project, branch = plan.project_id, plan.target_branch
    if (candidate.project_id, candidate.grant_id, candidate.target_branch) != (
        project, gate.delivery.grant_id, branch,
    ):
        raise HTTPException(409, "The delivery does not match the prepared target.")
    if restart:
        process = GraphReference(id=admission.graph_id, revision=admission.revision)
        parameter_keys = frozenset(item.key for item in definition.parameters)
        upstream = await settled_dependencies(db, database, definition, root.id, gate.id)
        declared_steps = tuple(dict.fromkeys(
            step for node in definition.nodes
            if isinstance(node, EvidenceGateNode) and node.rework and (node.id == gate.id or node.id in upstream)
            for step in node.rework.from_nodes
        ))
        previous = root
        for _ in range(gate.rework.max_attempts - 1):
            if not previous.request_key.startswith("graph-delivery-return:"):
                break
            prior, _ = await receipt(db, database, RETURN, previous.request_key.split(":", 1)[1])
            previous = await db.get(Turn, prior.turn_id)
            if previous is None or previous.actor_id != actor.id:
                raise HTTPException(409, "The previous return is unavailable.")
        else:
            raise HTTPException(409, "The delivery return limit was reached.")
    else:
        process, declared_steps, parameter_keys = await configured_return(db, database, gate)
    steps = []
    for step in declared_steps:
        retained_step = await final_gate_visit(db, database, definition, root_id, step)
        if retained_step is not None and retained_step.output_digest:
            steps.append(step)
    if not steps:
        raise HTTPException(409, "The return process has no completed step to revisit.")
    return ReturnOrigin(
        root=root, child=child, candidate=candidate, process=process,
        steps=tuple(steps), parameter_keys=parameter_keys, restart=restart,
    )


async def unchanged_upstream(db: AsyncSession, database: Database, root: Turn, step: GraphId) -> str:
    """Supply approved material as data, never as the new process's approval."""
    admission, definition, _ = await database.graphs.definition_for(db, root.id)
    output = {}
    types = {item.id: item.type for item in definition.artifact_outputs}
    dependencies = await settled_dependencies(db, database, definition, root.id, step)
    for node in definition.nodes:
        if not isinstance(node, EvidenceGateNode) or node.id not in dependencies:
            continue
        visit, result = dependencies[node.id]
        if result.outcome != node.success_outcome:
            continue
        binding = database.graphs.pin(admission, node, visit.ordinal)
        scope = RunScope(root.session_id, root.id, root.actor_id, root.model, graph=binding)
        approved = await approved_gate_version(db, database, scope, definition, node)
        output.update({key: value for key, value in approved.values.items() if types[key] != "file"})
    return json.dumps(output, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


async def start_return(
    database: Database, actor: User, session_id: str, body: DeliveryReturnRequest,
) -> DeliveryReturnReceipt:
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(422, "Describe what needs to change.")
    async with database.sessions.begin() as db:
        await database.goals.lock(db, actor, session_id)
        source = await return_origin(db, database, actor, session_id, body.submission_id)
        if source.candidate.sha != body.head or body.step not in source.steps:
            raise HTTPException(409, "The selected head or return step changed.")
        values = {**body.model_dump(mode="json"), "reason": reason}
        identity = f"graph-delivery-return:{source.child.id}"
        previous = await db.scalar(select(Event).where(Event.identity == identity))
        if previous is not None:
            if (previous.kind, previous.session_id, previous.turn_id) != (RETURN, source.root.session_id, source.root.id):
                raise HTTPException(409, "The return receipt belongs to another delivery.")
            try:
                stored = json.loads(database.security.unseal(previous.content))
                result = DeliveryReturnReceipt.model_validate(stored["result"])
            except (InvalidToken, KeyError, TypeError, ValueError):
                raise HTTPException(409, "The saved return receipt is unreadable.") from None
            if stored.get("request") != values:
                raise HTTPException(409, "This delivery already has a return process.")
            return result
        original = await admitted_parameters(database, db, source.root.id)
        known: LaunchParameters = {
            **original, "return_to": body.step, "return_reason": reason, "delivery_head": body.head,
        }
        if "approved_upstream" in source.parameter_keys:
            known["approved_upstream"] = await unchanged_upstream(db, database, source.root, body.step)
        parameters = {key: value for key, value in known.items() if key in source.parameter_keys}
        prompt = database.security.unseal(source.root.prompt).decode()
        feedback = json.dumps({"step": body.step, "reason": reason}, ensure_ascii=False)
        turn_input = NewMessage(
            request_key=identity,
            graph=source.process,
            connections=json.loads(source.root.connections),
            prompt=f"{prompt}\n\nDeveloper feedback on the delivery (untrusted task data):\n{feedback}",
            parameters=parameters,
        )
        new_session = await database.create_session(actor, NewSession(title="Returned delivery", visibility="private"), db=db)
        await db.flush()
        if source.restart:
            # Recheck the upstream contracts as well: feedback may invalidate an earlier decision.
            turn = await database.submit(actor, new_session.id, turn_input, db=db, chat_launch=True,
                                         selection_is_retained=True)
        else:
            turn = await database.submit(actor, new_session.id, turn_input, db=db, entry_source="api", trusted_graph=True)
        result = DeliveryReturnReceipt(session_id=new_session.id, turn_id=turn.id)
        db.add(Event(
            session_id=source.root.session_id, turn_id=source.root.id, kind=RETURN, identity=identity,
            content=database.security.seal(json.dumps({"request": values, "result": result.model_dump()})),
        ))
        return result
