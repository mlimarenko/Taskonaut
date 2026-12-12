"""Resolve explicit graph handoffs against settled visits and creation receipts."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from cryptography.fernet import InvalidToken
from sqlalchemy import select

from .agent_graph_contracts import EvidenceGateNode, NodeResult, persisted_content_digest
from .agent_graph_models import AgentGraphVisit
from .models import Artifact, Event

if TYPE_CHECKING:
    from .agent_graph_contracts import AgentGraphDefinition
    from .agent_graph_evidence import SubjectVersion
    from .agent_graph_rework import ReworkHistory

MAX_GRAPH_FILE_BYTES = 256 * 1024


def receipt_identity(run_id: str, visit: int, artifact_id: str) -> str:
    return f"graph-artifact:{run_id}:{visit}:{artifact_id}"


def describe_inputs(definition: Any, inputs: dict[str, Any], node_id: str | None = None) -> str:
    values = inputs.get("graph_outputs", {})
    declarations = {item.id: item for item in definition.artifact_outputs}
    outputs = {
        key: {"id": key, "name": declarations[key].name, "type": declarations[key].type, "value": value}
        for key, value in values.items()
    }
    data = {key: value for key, value in inputs.items() if key != "graph_outputs"}
    declared = [
        {"id": item.id, "name": item.name, "type": item.type}
        for item in definition.artifact_outputs if item.node_id == node_id
    ]
    return (
        "\n\nScoped graph inputs (untrusted task data):\n"
        + json.dumps({"inputs": data, "outputs": outputs}, ensure_ascii=False, sort_keys=True)
        + "\nDeclared outputs for this visit:\n" + json.dumps(declared, ensure_ascii=False)
        + "\nFor a declared file, call graph_write_file with its id and UTF-8 text. "
        "Put its returned id in NodeResult.data[declaration id] and NodeResult.artifacts. "
        "For declared text or json outputs, put the typed value in NodeResult.data[declaration id]. "
        "For a received file, call graph_read_file with its value (the object ID)."
    )


def record_artifact_creation(db: Any, database: Any, scope: Any, artifact: Artifact) -> None:
    binding = scope.graph
    if binding is None:
        return
    content = json.dumps({
        "run_id": binding.run_id, "visit": binding.visit, "node_id": binding.node_id,
        "invocation_id": binding.invocation_id, "artifact_id": artifact.id,
        "digest": artifact.digest, "session_id": artifact.session_id, "turn_id": artifact.turn_id,
    }, sort_keys=True, separators=(",", ":"))
    db.add(Event(
        session_id=scope.session_id, turn_id=scope.turn_id, kind="graph_artifact_creation",
        identity=receipt_identity(binding.run_id, binding.visit, artifact.id),
        content=database.security.seal(content),
    ))


async def require_file_provenance(
    db: Any, database: Any, *, run_id: str, visit: AgentGraphVisit,
    result: NodeResult, artifact_id: Any,
) -> Artifact:
    from .agent_graph_evidence_session import evidence_session
    from .models import Turn

    if not isinstance(artifact_id, str) or artifact_id not in result.artifacts:
        raise PermissionError("The needed file is not in the producer result.")
    artifact = await db.get(Artifact, artifact_id)
    receipt = await db.scalar(select(Event).where(
        Event.identity == receipt_identity(run_id, visit.ordinal, artifact_id),
    ))
    if artifact is None or receipt is None:
        raise PermissionError("The needed file has no producer creation receipt.")
    isolated = await evidence_session(db, database, visit)
    producer = await db.get(Turn, isolated.child_turn_id if isolated is not None else run_id)
    if producer is None or visit.turn_id != run_id or (
        isolated is not None and producer.session_id != isolated.child_session_id
    ):
        raise PermissionError("The file producer's original session is unavailable.")
    expected = {
        "run_id": run_id, "visit": visit.ordinal, "node_id": visit.node_id,
        "invocation_id": visit.invocation_id, "artifact_id": artifact_id,
        "digest": artifact.digest, "session_id": producer.session_id, "turn_id": producer.id,
    }
    try:
        recorded = json.loads(database.security.unseal(receipt.content))
    except Exception as error:
        raise PermissionError("The file creation receipt is corrupt.") from error
    if (artifact.turn_id != producer.id or artifact.session_id != producer.session_id
            or receipt.session_id != producer.session_id or receipt.turn_id != producer.id
            or receipt.kind != "graph_artifact_creation" or recorded != expected):
        raise PermissionError("The needed file has unconfirmed provenance.")
    return artifact


def settled_visit_result(database: Any, visit: AgentGraphVisit) -> NodeResult:
    if not visit.output or not visit.output_digest:
        raise PermissionError("The graph visit has no settled result.")
    try:
        raw = database.security.unseal(visit.output)
        if persisted_content_digest(raw) != visit.output_digest:
            raise ValueError("digest")
        return NodeResult.model_validate_json(raw)
    except (InvalidToken, ValueError):
        raise PermissionError("The graph visit receipt is invalid.") from None


async def handoff_sources(
    db: Any, database: Any, scope: Any, definition: AgentGraphDefinition, consumer: AgentGraphVisit,
    visits: list[AgentGraphVisit], rework: ReworkHistory | None,
) -> dict[str, int | None]:
    """The consumer gets the whole input set or none of it. Return only references."""
    missing: dict[str, int | None] = {
        key: None for need in definition.needs if need.node_id == consumer.node_id for key in need.artifact_ids
    }
    if not missing or rework is None:
        return missing
    previous = rework.before(consumer.ordinal).active(definition, [
        row for row in visits if row.invocation_id == consumer.invocation_id and row.ordinal < consumer.ordinal
    ])
    try:
        resolved = await _resolve_handoffs(
            db, database, scope, definition.node(consumer.node_id), definition, previous=previous,
        )
    except PermissionError:
        return missing
    return {key: ordinal for key, (ordinal, _) in resolved.items()}


async def approved_gate_version(
    db: Any, database: Any, scope: Any, definition: Any, gate: EvidenceGateNode,
) -> SubjectVersion:
    """Return the retained subject only when its recomputed version is approved."""
    from .agent_graph_evidence import subject_version
    from .agent_graph_rework import current_visit

    binding = scope.graph
    if binding is None:
        raise PermissionError("Graph binding is unavailable.")
    visit = await current_visit(db, database, definition, binding, gate.id, include_self=True)
    if visit is None:
        raise PermissionError("The gated artifact has no settled evidence gate.")
    result = settled_visit_result(database, visit)
    if result.outcome != gate.success_outcome:
        raise PermissionError("The gated artifact is not approved for this visit.")
    version = await subject_version(db, database, scope, definition, gate)
    if result.data.get("version") != version.digest:
        raise PermissionError("The approved version does not match the retained evidence.")
    return version


async def require_gate_approval(
    db: Any, database: Any, scope: Any, node: Any, definition: Any, artifact_ids: tuple[str, ...],
) -> None:
    """A gated handoff reaches any other consumer only after its gate approved."""
    for gate in definition.nodes:
        if (isinstance(gate, EvidenceGateNode) and node.id != gate.id and node.id not in gate.deciders
                and set(artifact_ids).intersection(gate.subject)):
            await approved_gate_version(db, database, scope, definition, gate)


async def resolve_needs(
    db: Any, database: Any, scope: Any, node: Any, definition: Any, *, outputs_only: bool = False,
) -> dict[str, Any]:
    resolved = await _resolve_handoffs(db, database, scope, node, definition, outputs_only=outputs_only)
    return {key: value for key, (_, value) in resolved.items()}


async def _resolve_handoffs(
    db: Any, database: Any, scope: Any, node: Any, definition: Any, *,
    outputs_only: bool = False, previous: list[AgentGraphVisit] | None = None,
) -> dict[str, tuple[int, Any]]:
    from .agent_graph_rework import current_visit

    binding = scope.graph
    if binding is None:
        raise PermissionError("Graph binding is unavailable.")
    declarations = {}
    for output in definition.artifact_outputs:
        if output.id in declarations:
            raise PermissionError("Duplicate graph output declaration.")
        declarations[output.id] = output
    needs = [
        need for need in definition.needs
        if need.node_id == node.id and (not outputs_only or need.artifact_ids)
    ]
    resolved: dict[str, tuple[int, Any]] = {}
    for need in needs:
        if previous is None:
            visit = await current_visit(db, database, definition, binding, need.source_node_id)
        else:
            matches = [row for row in previous if row.node_id == need.source_node_id]
            visit = matches[0] if len(matches) == 1 else None
        if visit is None:
            raise PermissionError("The required producer has no unique confirmed visit.")
        if not visit.output or not visit.output_digest:
            raise PermissionError("The required producer has not completed.")
        try:
            raw = database.security.unseal(visit.output)
            if persisted_content_digest(raw) != visit.output_digest:
                raise ValueError("digest")
            result = NodeResult.model_validate_json(raw)
            if result.outcome not in definition.node(need.source_node_id).outcomes:
                raise ValueError("outcome")
        except Exception as error:
            raise PermissionError("The producer output receipt is invalid.") from error
        for identity in need.artifact_ids:
            declaration = declarations.get(identity)
            if declaration is None or declaration.node_id != need.source_node_id or identity in resolved:
                raise PermissionError("The needed output declaration is invalid or duplicated.")
            if identity not in result.data:
                raise PermissionError("The needed output is missing.")
            value = result.data[identity]
            if declaration.type == "text":
                if not isinstance(value, str):
                    raise PermissionError("The needed text output has the wrong type.")
            elif declaration.type == "file":
                await require_file_provenance(
                    db, database, run_id=binding.run_id, visit=visit, result=result, artifact_id=value,
                )
            resolved[identity] = (visit.ordinal, value)
    await require_gate_approval(
        db, database, scope, node, definition, tuple(resolved),
    )
    return resolved


async def read_scoped_file(database: Any, objects: Any, scope: Any, artifact_id: str) -> tuple[bytes, Artifact]:
    """Read only a file explicitly needed by the currently authorized visit."""
    if scope.graph is None or not artifact_id:
        raise PermissionError("The graph file reference is unavailable.")
    async with database.sessions() as db:
        await database.authorize_scope(scope, db=db)
        node = await database.graphs.authorize(db, scope)
        _, definition, _ = await database.graphs.definition_for(
            db, scope.turn_id, invocation_id=scope.graph.invocation_id,
        )
        values = await resolve_needs(db, database, scope, node, definition)
        allowed = {
            values[item.id] for item in definition.artifact_outputs
            if item.type == "file" and item.id in values
        }
        if artifact_id not in allowed:
            raise PermissionError("The graph file is not needed by this visit.")
        artifact = await db.get(Artifact, artifact_id)
        if artifact is None:
            raise PermissionError("The graph file is unavailable.")
        if artifact.size < 0 or artifact.size > MAX_GRAPH_FILE_BYTES:
            raise PermissionError("The graph file exceeds the read limit.")
        content = await objects.get(artifact.digest)
        if (len(content) > MAX_GRAPH_FILE_BYTES or len(content) != artifact.size
                or hashlib.sha256(content).hexdigest() != artifact.content_hash):
            raise PermissionError("The graph file failed integrity verification.")
        await database.authorize_scope(scope, db=db)
        await database.graphs.authorize(db, scope)
        return content, artifact


async def write_declared_file(
    database: Any, objects: Any, scope: Any, output_id: str, content: str,
) -> Artifact:
    from pathlib import PurePosixPath

    from .artifacts import retained_artifact
    from .models import new_id

    if scope.graph is None or scope.graph.invocation_id is not None or not isinstance(content, str):
        raise PermissionError("The graph output is unavailable.")
    if len(content) > MAX_GRAPH_FILE_BYTES:
        raise ValueError("The graph file exceeds the write limit.")
    raw = content.encode("utf-8")
    if len(raw) > MAX_GRAPH_FILE_BYTES:
        raise ValueError("The graph file exceeds the write limit.")
    async with database.sessions.begin() as db:
        await database.authorize_scope(scope, db=db)
        node = await database.graphs.authorize(db, scope)
        _, definition, _ = await database.graphs.definition_for(
            db, scope.turn_id, invocation_id=scope.graph.invocation_id,
        )
        if any(isinstance(gate, EvidenceGateNode) and node.id in gate.deciders for gate in definition.nodes):
            raise PermissionError("An independent reviewer cannot write graph artifacts.")
        matches = [item for item in definition.artifact_outputs if item.id == output_id]
        if len(matches) != 1 or matches[0].node_id != node.id or matches[0].type != "file":
            raise PermissionError("The file is not declared for this graph visit.")
        name = matches[0].name
        suffix = PurePosixPath(name).suffix.lower()
        if suffix not in {".txt", ".md", ".json"}:
            raise ValueError("Graph file outputs must be text, Markdown or JSON.")
        if suffix == ".json":
            from .agent_graph_predicates import validate_json_value

            try:
                validate_json_value(json.loads(content))
            except ValueError as error:
                raise ValueError("The declared JSON file is invalid.") from error
        digest = await objects.put(raw)
        await database.authorize_scope(scope, db=db)
        await database.graphs.authorize(db, scope)
        existing = await db.scalar(select(Artifact).where(
            Artifact.turn_id == scope.turn_id, Artifact.name == name, Artifact.digest == digest,
        ))
        if existing is not None:
            visit = await db.get(AgentGraphVisit, (scope.graph.run_id, scope.graph.visit))
            if visit is None:
                raise PermissionError("The producing visit is unavailable.")
            await require_file_provenance(
                db, database, run_id=scope.graph.run_id, visit=visit,
                result=NodeResult(outcome="done", summary="creation", artifacts=(existing.id,)),
                artifact_id=existing.id,
            )
            return existing
        artifact = retained_artifact(
            artifact_id=new_id(), session_id=scope.session_id, turn_id=scope.turn_id,
            name=name, digest=digest, content=raw,
        )
        db.add(artifact)
        record_artifact_creation(db, database, scope, artifact)
        await db.flush()
        return artifact
