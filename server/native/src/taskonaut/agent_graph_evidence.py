"""Independent decisions bound to one exact version of an intermediate handoff.

An authored ``EvidenceGateNode`` names a subject (declared artifact IDs), optional
criteria (its own authored inputs) and the agent visits allowed to decide. The
server, never the prompt, computes the version digest from the retained
producer results and the resolved criteria, records decisions under that digest,
and refuses a decision from the producing visit, the authoring entry or a model
the author required to be distinct.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from pydantic import Field
from sqlalchemy import select

from .agent_graph_contracts import (
    AgentNode,
    DecisionNode,
    EvidenceGateNode,
    EvidenceOutcome,
    EvidenceVerdict,
    GraphContract,
    GraphId,
    NodeResult,
    persisted_content_digest,
)
from .agent_graph_models import AgentGraphVisit
from .models import Event, Turn, now

EVIDENCE_EVENT_KIND = "evidence_decision"
EVIDENCE_TOOL = "submit_evidence_decision"


class DecisionRecord(GraphContract):
    """One retained independent decision on one exact subject version."""

    gate_id: GraphId
    version_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    decider: GraphId
    visit: int = Field(strict=True, ge=1)
    model: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=64)
    turn_id: str = Field(min_length=1, max_length=64)
    invocation_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    actor_id: str = Field(min_length=1, max_length=512)
    outcome: EvidenceOutcome
    reason: str = Field(min_length=1, max_length=4000)
    submitted_at: str = Field(min_length=1, max_length=40)
    step: GraphId | None = Field(default=None, exclude_if=lambda value: value is None)


@dataclass(frozen=True)
class SubjectVersion:
    """The exact retained bytes and criteria one gate request reviews."""

    digest: str
    artifact_digests: dict[str, str]
    producers: dict[str, str]
    values: dict[str, Any]
    criteria: dict[str, Any]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def decision_identity(run_id: str, gate_id: str, version_digest: str, decider: str) -> str:
    return f"graph-evidence:{run_id}:{gate_id}:{version_digest}:{decider}"


def decider_gate(definition: Any, node_id: str) -> EvidenceGateNode:
    """The one gate an active visit may decide, never a caller-supplied identity."""
    matches = [
        node for node in definition.nodes
        if isinstance(node, EvidenceGateNode) and node_id in node.deciders
    ]
    if not matches:
        raise PermissionError("The active graph node is not a declared decision decider.")
    if len(matches) != 1:
        raise PermissionError("The active graph node decides more than one gate.")
    return matches[0]


def is_evidence_decider(definition: Any, node_id: str) -> bool:
    return any(isinstance(node, EvidenceGateNode) and node_id in node.deciders for node in definition.nodes)


async def subject_version(
    db: Any, database: Any, scope: Any, definition: Any, gate: EvidenceGateNode,
) -> SubjectVersion:
    """Recompute the reviewed version from retained producer receipts and criteria."""
    binding = scope.graph
    if binding is None:
        raise PermissionError("The decision subject has no graph binding.")
    from .agent_graph_rework import current_visit, history

    declarations = {item.id: item for item in definition.artifact_outputs}
    artifact_digests: dict[str, str] = {}
    producers: dict[str, str] = {}
    values: dict[str, Any] = {}
    for artifact_id in gate.subject:
        declaration = declarations.get(artifact_id)
        if declaration is None:
            raise PermissionError("The reviewed artifact declaration is unavailable.")
        visit = await current_visit(db, database, definition, binding, declaration.node_id)
        if visit is None:
            raise PermissionError("The reviewed producer has no unique confirmed visit.")
        if not visit.output or not visit.output_digest:
            raise PermissionError("The reviewed producer has not completed.")
        try:
            raw = database.security.unseal(visit.output)
            if persisted_content_digest(raw) != visit.output_digest:
                raise ValueError("digest")
            result = NodeResult.model_validate_json(raw)
        except Exception as error:
            raise PermissionError("The reviewed producer receipt is invalid.") from error
        if result.outcome not in definition.node(declaration.node_id).outcomes:
            raise PermissionError("The reviewed producer outcome is not declared.")
        if artifact_id not in result.data:
            raise PermissionError("The reviewed artifact is missing from its producer result.")
        value = result.data[artifact_id]
        if declaration.type == "file":
            from .agent_graph_artifacts import require_file_provenance

            artifact = await require_file_provenance(
                db, database, run_id=binding.run_id, visit=visit,
                result=result, artifact_id=value,
            )
            content = artifact.content_hash or artifact.digest
        elif declaration.type == "text":
            if not isinstance(value, str):
                raise PermissionError("The reviewed text artifact has the wrong type.")
            content = hashlib.sha256(value.encode()).hexdigest()
        else:
            content = hashlib.sha256(_canonical(value).encode()).hexdigest()
        artifact_digests[artifact_id] = content
        producers[artifact_id] = declaration.node_id
        values[artifact_id] = value
    # The authored criteria use the same prompt and binding resolver as every
    # other node, so the reviewed version and the reviewer see one resolution.
    prompt = ""
    if any(binding.kind == "input" for binding in gate.inputs.values()):
        prompt = await database.graphs.node_prompt(db, scope, definition, gate)
        if not prompt:
            raise PermissionError("The evidence criteria prompt is unavailable.")
    criteria = database.graphs.resolve_inputs(gate, {}, prompt, definition)
    from .agent_graph_artifacts import resolve_needs

    # Ordering-only needs include the reviewers that are still about to vote.
    # Their writes never enter the evidence snapshot they are asked to decide.
    context = await resolve_needs(db, database, scope, gate, definition, outputs_only=True)
    if context:
        if "graph_outputs" in criteria:
            raise PermissionError("The gate used the reserved evidence context key.")
        criteria["graph_outputs"] = context
    material: dict[str, Any] = {
        "artifacts": artifact_digests,
        "criteria": criteria,
    }
    attempt = (await history(db, database, binding.run_id, definition, before=binding.visit)).markers(
        definition,
    ).get(gate.id)
    if attempt is not None:
        material["rework_visit"] = attempt.gate_visit
    digest = hashlib.sha256(_canonical(material).encode()).hexdigest()
    return SubjectVersion(
        digest=digest, artifact_digests=artifact_digests, producers=producers,
        values=values, criteria=criteria,
    )


def decision_state(version: SubjectVersion) -> str:
    """The exact reviewed material one typed decider classifies.

    Identical subject bytes and criteria yield identical state; any changed
    artifact, criterion or rework attempt yields another version digest.
    """
    return _canonical({"artifacts": version.values, "criteria": version.criteria})


def verdict_for_choice(gate: EvidenceGateNode, decider: str, choice: str) -> EvidenceVerdict:
    """Resolve one model-selected choice to its authored verdict or refuse it."""
    verdict = gate.verdicts_for(decider).get(choice)
    if verdict is None:
        raise PermissionError("The selected choices value is not an authored evidence verdict.")
    return verdict


def require_independence(definition: Any, gate: EvidenceGateNode, scope: Any, version: SubjectVersion) -> None:
    """Refuse a decider that produced the reviewed bytes or shares its model."""
    node_id = scope.graph.node_id if scope.graph is not None else None
    node = definition.node(node_id)
    if not isinstance(node, AgentNode | DecisionNode) or node_id not in gate.deciders:
        raise PermissionError("The active visit is not a declared decider.")
    if gate.distinct_model:
        producer_models = {
            definition.node(producer).selection.model
            for producer in set(version.producers.values())
            if isinstance(definition.node(producer), AgentNode)
        }
        if scope.model in producer_models:
            raise PermissionError("The decider model must differ from the implementer model.")


async def load_decisions(
    db: Any, database: Any, run_id: str, definition: Any, gate: EvidenceGateNode, version_digest: str,
) -> tuple[DecisionRecord, ...]:
    """Decisions retained for this gate and this exact version only."""
    from .agent_graph_evidence_session import evidence_session

    prefix = f"graph-evidence:{run_id}:{gate.id}:"
    rows = list((await db.scalars(select(Event).where(
        Event.kind == EVIDENCE_EVENT_KIND,
        Event.turn_id == run_id,
        Event.identity.startswith(prefix),
    ))).all())
    records = []
    for row in rows:
        try:
            raw = database.security.unseal(row.content)
            record = DecisionRecord.model_validate_json(raw)
        except Exception as error:
            raise PermissionError("A retained graph decision is invalid.") from error
        if record.gate_id != gate.id or record.decider not in gate.deciders:
            raise PermissionError("A retained graph decision names another gate or decider.")
        if row.identity != decision_identity(run_id, record.gate_id, record.version_digest, record.decider):
            raise PermissionError("A retained graph decision does not match its identity.")
        if record.version_digest == version_digest:
            try:
                node = definition.node(record.decider)
            except StopIteration:
                raise PermissionError("A retained graph decision names an unknown decider.") from None
            visit = await db.get(AgentGraphVisit, (run_id, record.visit))
            if isinstance(node, DecisionNode):
                root = await db.get(Turn, run_id)
                if (
                    visit is None or visit.node_id != record.decider or visit.output_digest is None
                    or visit.ordinal != record.visit or record.turn_id != run_id
                    or record.model != node.selection.model
                    or root is None or record.session_id != root.session_id
                    or row.session_id != record.session_id
                ):
                    raise PermissionError("A retained decisions verdict has no matching completed visit.")
            elif isinstance(node, AgentNode):
                receipt = await evidence_session(db, database, visit) if visit is not None else None
                if (
                    visit is None or visit.node_id != record.decider or receipt is None
                    or (record.session_id, record.turn_id) != (receipt.child_session_id, receipt.child_turn_id)
                    or row.session_id != receipt.child_session_id
                    or receipt.gate_versions.get(gate.id) != version_digest
                ):
                    raise PermissionError("A retained decision has no matching independent session receipt.")
            else:
                raise PermissionError("A retained graph decision names an undecidable node.")
            records.append(record)
    return tuple(sorted(records, key=lambda item: item.decider))


async def record_decision(
    db: Any, database: Any, scope: Any, definition: Any, gate: EvidenceGateNode,
    version: SubjectVersion, outcome: EvidenceOutcome, reason: str,
    *, step: GraphId | None = None,
) -> tuple[str, DecisionRecord]:
    """Retain one decision exactly once for its gate version and decider."""
    binding = scope.graph
    if binding is None:
        raise PermissionError("The decision has no graph binding.")
    await database.graphs.lock_run(db, binding.run_id)
    visit = await db.get(AgentGraphVisit, (binding.run_id, binding.visit))
    if (visit is None or visit.node_id != binding.node_id or visit.output_digest is not None
            or visit.invocation_id != binding.invocation_id):
        raise PermissionError("The deciding visit is not the active graph visit.")
    node = definition.node(binding.node_id)
    if isinstance(node, DecisionNode) and (
        binding.invocation_id is not None or scope.turn_id != binding.run_id
    ):
        raise PermissionError("A decisions decider records only in the root graph visit.")
    if isinstance(node, DecisionNode) and not any(
        verdict.outcome == outcome and verdict.explanation == reason and verdict.step == step
        for verdict in gate.verdicts if verdict.decider == binding.node_id
    ):
        raise PermissionError("A decisions verdict must match one authored evidence verdict.")
    require_independence(definition, gate, scope, version)
    if step is not None and (outcome != "changes_requested" or gate.rework is None
                             or step not in gate.rework.from_nodes):
        raise ValueError("The requested return step is not allowed by this gate.")
    record = DecisionRecord(
        gate_id=gate.id, version_digest=version.digest, decider=binding.node_id,
        visit=binding.visit, model=scope.model, session_id=scope.session_id,
        turn_id=scope.turn_id, invocation_id=binding.invocation_id, actor_id=scope.actor_id,
        outcome=outcome, reason=reason, submitted_at=now(), step=step,
    )
    identity = decision_identity(binding.run_id, gate.id, version.digest, binding.node_id)
    existing = await db.scalar(select(Event).where(Event.identity == identity))
    if existing is not None:
        try:
            previous = DecisionRecord.model_validate_json(database.security.unseal(existing.content))
        except Exception as error:
            raise PermissionError("The retained graph decision is unreadable.") from error
        if (previous.outcome, previous.reason, previous.decider, previous.step) != (
            outcome, reason, binding.node_id, step,
        ):
            raise PermissionError("A different decision is already retained for this version.")
        return identity, previous
    db.add(Event(
        session_id=scope.session_id, turn_id=binding.run_id, kind=EVIDENCE_EVENT_KIND,
        identity=identity, content=database.security.seal(record.model_dump_json()),
    ))
    await db.flush()
    return identity, record


async def record_verdict(
    db: Any, database: Any, scope: Any, definition: Any, gate: EvidenceGateNode,
    version: SubjectVersion, choice: str,
) -> tuple[str, DecisionRecord]:
    """Retain the authored verdict a typed decider selected, never model prose."""
    if scope.graph is None:
        raise PermissionError("The verdict has no graph binding.")
    verdict = verdict_for_choice(gate, scope.graph.node_id, choice)
    return await record_decision(
        db, database, scope, definition, gate, version, verdict.outcome,
        verdict.explanation, step=verdict.step,
    )


def gate_result(gate: EvidenceGateNode, version: SubjectVersion, decisions: tuple[DecisionRecord, ...]) -> NodeResult:
    """Approve on enough accepted decisions; one rejection still blocks the gate."""
    by_decider = {record.decider: record for record in decisions}
    approved_artifacts = {
        artifact_id: version.values[artifact_id] for artifact_id in gate.subject
    }
    reasons: list[dict[str, Any]] = []
    accepted = 0
    for decider in gate.deciders:
        record = by_decider.get(decider)
        if record is None:
            continue
        if record.outcome == "changes_requested":
            reasons.append({"code": "changes_requested", "decider": decider, "reason": record.reason})
        else:
            accepted += 1
    if accepted < gate.required_decisions:
        for decider in gate.deciders:
            if decider not in by_decider:
                reasons.append({"code": "decision_missing", "decider": decider})
        reasons.append({
            "code": "decisions_insufficient",
            "accepted": accepted,
            "required": gate.required_decisions,
        })
    blocked = bool(reasons)
    data: dict[str, Any] = {
        "decisions": [record.model_dump(mode="json") for record in decisions],
        "version": version.digest,
        "approved": {} if blocked else approved_artifacts,
        "reasons": reasons,
    }
    outcome = gate.blocked_outcome if blocked else gate.success_outcome
    return NodeResult(
        outcome=outcome,
        summary=(
            f"Decision gate blocked: {reasons[0]['code']}." if blocked
            else f"Decision gate approved by {accepted} independent decision(s)."
        ),
        data=data,
    )
