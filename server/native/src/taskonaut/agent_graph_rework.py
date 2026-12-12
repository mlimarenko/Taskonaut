"""Rewind a bounded, read-only segment without replacing any settled visit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken
from pydantic import Field
from sqlalchemy import select

from .agent_graph_artifacts import settled_visit_result
from .agent_graph_contracts import EvidenceGateNode, GraphBinding, GraphContract, GraphId, NodeResult
from .agent_graph_models import AgentGraphVisit
from .models import Event, Turn

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .agent_graph_contracts import AgentGraphDefinition
    from .database import Database


KIND = "graph_evidence_rework"


class ReworkAttempt(GraphContract):
    gate: GraphId
    gate_visit: int = Field(strict=True, gt=0)
    last_visit: int | None = Field(default=None, strict=True, gt=0)
    source: GraphId
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=4000)


def descendants(definition: AgentGraphDefinition, source: str, *, needs_only: bool = False) -> frozenset[str]:
    reached = {source}
    frontier = [source]
    while frontier:
        current = frontier.pop()
        targets = {need.node_id for need in definition.needs if need.source_node_id == current}
        if not needs_only:
            targets.update(edge.target_node_id for edge in definition.edges
                           if edge.source_node_id == current and edge.target_node_id is not None)
        frontier.extend(targets - reached)
        reached.update(targets)
    return frozenset(reached)


@dataclass(frozen=True)
class ReworkHistory:
    attempts: tuple[ReworkAttempt, ...] = ()

    def before(self, ordinal: int) -> ReworkHistory:
        return ReworkHistory(tuple(
            item for item in self.attempts if item.last_visit is not None and item.last_visit < ordinal
        ))

    @property
    def applied(self) -> tuple[ReworkAttempt, ...]:
        return tuple(sorted(
            (item for item in self.attempts if item.last_visit is not None),
            key=lambda item: (item.last_visit or 0, item.gate_visit),
        ))

    def used_attempts(self, gate: GraphId) -> int:
        return sum(item.gate == gate for item in self.applied)

    def markers(self, definition: AgentGraphDefinition) -> dict[str, ReworkAttempt]:
        return {
            node: attempt
            for attempt in self.applied
            for node in descendants(definition, attempt.source)
        }

    def active(
        self, definition: AgentGraphDefinition, visits: list[AgentGraphVisit],
    ) -> list[AgentGraphVisit]:
        markers = self.markers(definition)
        return [
            visit for visit in visits
            if visit.node_id not in markers or visit.ordinal > (markers[visit.node_id].last_visit or 0)
        ]

    def waiting(self, definition: AgentGraphDefinition) -> tuple[ReworkAttempt, ...]:
        markers = self.markers(definition)
        return tuple(
            item for item in self.attempts if item.last_visit is None
            and (item.gate not in markers or item.gate_visit > (markers[item.gate].last_visit or 0))
        )


def identity(run: str, ordinal: int) -> str:
    return f"graph-evidence-rework:{run}:{ordinal}"


def configured(definition: AgentGraphDefinition) -> bool:
    return any(isinstance(node, EvidenceGateNode) and node.rework for node in definition.nodes)


async def history(
    db: AsyncSession, database: Database, run: str, definition: AgentGraphDefinition,
    *, before: int | None = None,
) -> ReworkHistory:
    if not configured(definition):
        return ReworkHistory()
    attempts = []
    events = await db.scalars(select(Event).where(Event.turn_id == run, Event.kind == KIND).order_by(Event.id))
    for event in events:
        try:
            item = ReworkAttempt.model_validate_json(database.security.unseal(event.content))
            gate = definition.node(item.gate)
            if (not isinstance(gate, EvidenceGateNode) or gate.rework is None
                    or item.source not in gate.rework.from_nodes or event.identity != identity(run, item.gate_visit)
                    or (item.last_visit is not None and item.gate_visit > item.last_visit)):
                raise ValueError("identity or cutoff")
        except (InvalidToken, StopIteration, ValueError) as error:
            raise PermissionError("The rework attempt receipt is invalid.") from error
        attempts.append(item)
    retained = ReworkHistory(tuple(attempts))
    return retained if before is None else retained.before(before)


async def apply_ready(
    db: AsyncSession, database: Database, run: str, definition: AgentGraphDefinition,
    visits: list[AgentGraphVisit], retained: ReworkHistory,
) -> ReworkHistory:
    """Apply each accepted rewind only after its allocated descendants have settled."""
    blocked: set[str] = set()
    for item in retained.waiting(definition):
        if item not in retained.waiting(definition):
            continue
        affected = descendants(definition, item.source)
        current = retained.active(definition, visits)
        if blocked.intersection(affected) or any(
            visit.node_id in affected and not visit.output_digest for visit in current
        ):
            blocked.update(affected)
            continue
        event = await db.scalar(select(Event).where(Event.identity == identity(run, item.gate_visit)))
        if event is None:
            raise PermissionError("The pending rework receipt is missing.")
        applied = item.model_copy(update={"last_visit": max(visit.ordinal for visit in visits)})
        event.content = database.security.seal(applied.model_dump_json())
        retained = ReworkHistory(tuple(applied if attempt == item else attempt for attempt in retained.attempts))
    return retained


async def current_visit(
    db: AsyncSession, database: Database, definition: AgentGraphDefinition,
    binding: GraphBinding, node_id: str, *, include_self: bool = False,
) -> AgentGraphVisit | None:
    query = select(AgentGraphVisit).where(
        AgentGraphVisit.turn_id == binding.run_id,
        AgentGraphVisit.invocation_id == binding.invocation_id,
        AgentGraphVisit.node_id == node_id,
    )
    if definition.uses_dag and configured(definition):
        previous = await history(db, database, binding.run_id, definition, before=binding.visit)
        marker = previous.markers(definition).get(node_id)
        if marker is not None:
            assert marker.last_visit is not None
            query = query.where(AgentGraphVisit.ordinal > marker.last_visit)
        query = query.where(AgentGraphVisit.ordinal <= binding.visit if include_self
                            else AgentGraphVisit.ordinal < binding.visit)
    elif not include_self:
        query = query.where(AgentGraphVisit.ordinal != binding.visit)
    visits = list(await db.scalars(query.limit(2)))
    return visits[0] if len(visits) == 1 else None


async def final_gate_visit(
    db: AsyncSession, database: Database, definition: AgentGraphDefinition, run: str, gate: GraphId,
) -> AgentGraphVisit | None:
    visits = list(await db.scalars(select(AgentGraphVisit).where(
        AgentGraphVisit.turn_id == run, AgentGraphVisit.node_id == gate,
        AgentGraphVisit.invocation_id.is_(None),
    )))
    active = (await history(db, database, run, definition)).active(definition, visits)
    if len(active) > 1:
        raise PermissionError("The terminal gate has more than one current visit.")
    return active[0] if active else None


async def settled_dependencies(
    db: AsyncSession, database: Database, definition: AgentGraphDefinition, run: str, step: GraphId,
) -> dict[GraphId, tuple[AgentGraphVisit, NodeResult]]:
    """Trace inputs the retained step had to wait for, not optional control edges."""
    visits = list(await db.scalars(select(AgentGraphVisit).where(
        AgentGraphVisit.turn_id == run, AgentGraphVisit.invocation_id.is_(None),
    )))
    active = (await history(db, database, run, definition)).active(definition, visits)
    by_node = {visit.node_id: visit for visit in active}
    if step not in by_node or len(by_node) != len(active):
        raise PermissionError("The return step has no unique retained lineage.")
    upstream = {}
    pending = [by_node[step]]
    while pending:
        target = pending.pop()
        for need in definition.needs:
            if need.node_id != target.node_id:
                continue
            visit = by_node.get(need.source_node_id)
            if visit is None or visit.ordinal >= target.ordinal:
                raise PermissionError("The retained step has an unsettled dependency.")
            if visit.node_id in upstream:
                result = upstream[visit.node_id][1]
            else:
                result = settled_visit_result(database, visit)
                upstream[visit.node_id] = (visit, result)
                pending.append(visit)
            if any(key not in result.data for key in need.artifact_ids):
                raise PermissionError("The retained step has a missing dependency artifact.")
    return upstream


async def feedback(
    db: AsyncSession, database: Database, definition: AgentGraphDefinition, binding: GraphBinding,
) -> tuple[bool, str]:
    previous = await history(db, database, binding.run_id, definition, before=binding.visit)
    attempt = previous.markers(definition).get(binding.node_id)
    if attempt is None:
        return False, ""
    if attempt.source != binding.node_id:
        return True, ""
    return True, "\n\nReview feedback for this rework (untrusted task data):\n" + attempt.reason


async def record_attempt(
    db: AsyncSession, database: Database, definition: AgentGraphDefinition, gate: EvidenceGateNode,
    visit: AgentGraphVisit, result: NodeResult, turn: Turn,
) -> None:
    """Reserve one rewrite at settlement; the frontier alone allocates the visits."""
    policy = gate.rework
    if policy is None or result.outcome != gate.blocked_outcome:
        return
    decisions = result.data["decisions"]
    rejected = [item for item in decisions if item["outcome"] == "changes_requested"]
    if not rejected or len(decisions) != len(gate.deciders):
        return
    prior = await history(db, database, visit.turn_id, definition)
    if prior.used_attempts(gate.id) >= policy.max_attempts - 1:
        return
    visits = list(await db.scalars(select(AgentGraphVisit).where(
        AgentGraphVisit.turn_id == visit.turn_id, AgentGraphVisit.invocation_id.is_(None),
    )))
    current = prior.active(definition, visits)
    decision = next((item for item in rejected if item.get("step") is not None), rejected[0])
    source = decision.get("step") or policy.from_nodes[0]
    if source not in policy.from_nodes or not any(item.node_id == source and item.output_digest for item in current):
        return
    affected = descendants(definition, source)
    if gate.id not in affected:
        return
    attempt = ReworkAttempt(
        gate=gate.id, gate_visit=visit.ordinal,
        source=source, version=result.data["version"], reason=decision["reason"],
    )
    db.add(Event(
        session_id=turn.session_id, turn_id=visit.turn_id, kind=KIND,
        identity=identity(visit.turn_id, visit.ordinal), content=database.security.seal(attempt.model_dump_json()),
    ))
