"""Pure topology and readiness projection for authored agent graphs.

Nothing here opens a database, selects a model or dispatches a node. The plan
reads one definition plus an explicit entry node and outcome choices, so the
editor can check a saved or still-edited graph before publication.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .agent_graph_contracts import (
        AgentGraphDefinition,
        GraphArtifactOutput,
        GraphNeed,
        GraphPlanToolGap,
    )


PlanState = Literal["planned", "blocked", "skipped"]


def find_cycle(nodes: Sequence[str], links: Iterable[tuple[str, str]]) -> tuple[str, ...] | None:
    """Return one directed cycle as its node path with the start repeated."""
    adjacency: dict[str, list[str]] = {node: [] for node in nodes}
    for source, target in links:
        if source in adjacency and target in adjacency and target not in adjacency[source]:
            adjacency[source].append(target)
    color = {node: 0 for node in nodes}
    stack: list[str] = []

    def visit(node: str) -> tuple[str, ...] | None:
        color[node] = 1
        stack.append(node)
        for target in adjacency[node]:
            if color[target] == 0:
                found = visit(target)
                if found is not None:
                    return found
            elif color[target] == 1:
                return tuple(stack[stack.index(target):] + [target])
        stack.pop()
        color[node] = 2
        return None

    for node in nodes:
        if color[node] == 0:
            found = visit(node)
            if found is not None:
                return found
    return None


@dataclass(frozen=True, slots=True)
class NeedWait:
    """One unmet explicit dependency; empty artifact IDs wait for completion."""

    source_node_id: str
    artifact_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Readiness:
    state: Literal["ready", "wait"]
    waits: tuple[NeedWait, ...]


def readiness(
    needs: Iterable[GraphNeed],
    *,
    completed: Iterable[str],
    artifacts: Collection[str],
) -> Readiness:
    """Wait for completed producers and their confirmed declaration IDs, never filenames."""
    finished = set(completed)
    waits = []
    for need in needs:
        missing = tuple(identity for identity in need.artifact_ids if identity not in artifacts)
        if need.source_node_id not in finished or missing:
            waits.append(NeedWait(need.source_node_id, missing))
    return Readiness("wait" if waits else "ready", tuple(waits))


def visit_readiness(
    definition: AgentGraphDefinition, node_id: str, *, outcomes: Mapping[str, str], artifacts: Collection[str],
) -> Readiness:
    """A reviewer waits for the same context the evidence snapshot will read."""
    from .agent_graph_contracts import EvidenceGateNode

    needs = [need for need in definition.needs if need.node_id == node_id]
    contexts = [
        need for gate in definition.nodes
        if isinstance(gate, EvidenceGateNode) and (gate.id == node_id or node_id in gate.deciders)
        for need in definition.needs if need.node_id == gate.id and need.artifact_ids
    ]
    waits = list(readiness((*needs, *contexts), completed=outcomes, artifacts=artifacts).waits)
    context_ids = {identity for need in contexts for identity in need.artifact_ids}
    for gate in definition.nodes:
        if (isinstance(gate, EvidenceGateNode) and context_ids.intersection(gate.subject)
                and outcomes.get(gate.id) != gate.success_outcome):
            waits.append(NeedWait(gate.id, ()))
    return Readiness("wait" if waits else "ready", tuple(dict.fromkeys(waits)))


@dataclass(frozen=True, slots=True)
class PlannedNode:
    node_id: str
    state: PlanState
    wave: int | None
    reason: str
    received: tuple[GraphArtifactOutput, ...]
    waits: tuple[NeedWait, ...]
    tool_gaps: tuple[GraphPlanToolGap, ...] = ()


@dataclass(frozen=True, slots=True)
class Plan:
    entry_node_id: str
    nodes: tuple[PlannedNode, ...]


def _topological(nodes: Sequence[str], links: Iterable[tuple[str, str]]) -> list[str]:
    adjacency: dict[str, list[str]] = {node: [] for node in nodes}
    indegree = {node: 0 for node in nodes}
    for source, target in links:
        if target not in adjacency[source]:
            adjacency[source].append(target)
            indegree[target] += 1
    queue = deque(node for node in nodes if indegree[node] == 0)
    order: list[str] = []
    while queue:
        node = queue.popleft()
        order.append(node)
        for target in adjacency[node]:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    if len(order) != len(nodes):
        raise ValueError("Graph contains a cycle.")
    return order


def _cycle_reason(cycle: tuple[str, ...]) -> str:
    return "Graph contains a cycle: " + " -> ".join(f"'{node}'" for node in cycle) + "."


def _need_text(
    waits: Sequence[NeedWait],
    node_labels: Mapping[str, str],
    artifact_names: Mapping[str, str],
) -> str:
    parts = []
    for wait in waits:
        producer = f"node '{node_labels.get(wait.source_node_id, wait.source_node_id)}'"
        if wait.artifact_ids:
            artifacts = ", ".join(artifact_names.get(item, item) for item in wait.artifact_ids)
            parts.append(f"needs artifacts from {producer}: {artifacts}")
        else:
            parts.append(f"waits for {producer} to complete")
    text = "; ".join(parts) + "."
    return text[:1].upper() + text[1:]


def _tool_gaps(node: object) -> tuple[GraphPlanToolGap, ...]:
    """Report explicit deferred operations when the node lacks ``search_tools``."""
    if getattr(node, "kind", None) != "agent":
        return ()
    refs = getattr(node, "tools", ())
    if any(
        getattr(ref, "kind", None) == "builtin" and getattr(ref, "name", None) == "search_tools"
        for ref in refs
    ):
        return ()
    from app.capabilities import descriptor_for

    from .agent_graph_contracts import GraphPlanToolGap
    from .connections import connection_is_deferred

    gaps = []
    for ref in refs:
        operation = getattr(ref, "operation", None)
        if getattr(ref, "kind", None) != "connector" or not isinstance(operation, str):
            continue
        descriptor = descriptor_for(operation)
        if descriptor is not None and connection_is_deferred(descriptor.provider):
            gaps.append(GraphPlanToolGap(operation=operation, requires="search_tools"))
    return tuple(gaps)


def build_plan(
    definition: AgentGraphDefinition,
    entry_node_id: str,
    outcomes: Mapping[str, str] | None = None,
) -> Plan:
    """Project planned, blocked and skipped nodes without running the graph."""
    choices = dict(outcomes or {})
    nodes = {node.id: node for node in definition.nodes}
    unknown = sorted(set(choices) - set(nodes))
    if unknown:
        raise ValueError("Outcome overrides name unknown nodes: " + ", ".join(unknown) + ".")
    if entry_node_id not in nodes:
        raise ValueError(f"The plan entry names unknown node '{entry_node_id}'.")
    selected: dict[str, str] = {}
    for node in definition.nodes:
        chosen = choices.get(node.id, node.outcomes[0])
        if chosen not in node.outcomes:
            raise ValueError(f"Node '{node.id}' has no outcome '{chosen}'.")
        selected[node.id] = chosen

    artifacts = {(item.node_id, item.id): item for item in definition.artifact_outputs}
    links = [
        (edge.source_node_id, edge.target_node_id)
        for edge in definition.edges
        if edge.target_node_id is not None
    ]
    links.extend((need.source_node_id, need.node_id) for need in definition.needs)
    cycle = find_cycle(list(nodes), links)
    if cycle is not None:
        raise ValueError(_cycle_reason(cycle))

    states: dict[str, PlanState] = {}
    waves: dict[str, int | None] = {}
    reasons: dict[str, str] = {}
    received: dict[str, tuple[GraphArtifactOutput, ...]] = {}
    waits: dict[str, tuple[NeedWait, ...]] = {}
    planned: set[str] = set()
    node_labels = {node.id: node.label for node in definition.nodes}
    artifact_names = {item.id: item.name for item in definition.artifact_outputs}
    tool_gaps = {node.id: _tool_gaps(node) for node in definition.nodes}

    for node_id in _topological(list(nodes), links):
        base_wave: int | None = None
        reason = ""
        if node_id == entry_node_id:
            base_wave, reason = 1, f"Plan entry '{node_id}'."
        for edge in definition.edges:
            if edge.target_node_id != node_id:
                continue
            source = edge.source_node_id
            if source in planned and selected[source] == edge.on_outcome:
                candidate = (waves[source] or 0) + 1
                if base_wave is None or candidate < base_wave:
                    base_wave, reason = candidate, f"Outcome '{edge.on_outcome}' of node '{source}'."
        if base_wave is None:
            states[node_id], waves[node_id] = "skipped", None
            reasons[node_id] = "Not activated by any selected outcome."
            received[node_id] = ()
            waits[node_id] = ()
            continue

        needs = [need for need in definition.needs if need.node_id == node_id]
        got = tuple(
            artifacts[(need.source_node_id, artifact_id)]
            for need in needs
            if need.source_node_id in planned
            for artifact_id in need.artifact_ids
        )
        received[node_id] = got
        # Plans project declarations; the executor checks the producing visit's actual result.
        declared = {
            item.id
            for item in definition.artifact_outputs
            if item.node_id in planned
        }
        state = visit_readiness(definition, node_id, outcomes={key: selected[key] for key in planned}, artifacts=declared)
        if state.state == "wait":
            states[node_id], waves[node_id] = "blocked", None
            waits[node_id] = state.waits
            reasons[node_id] = _need_text(state.waits, node_labels, artifact_names)
            continue
        waits[node_id] = ()

        wave = base_wave
        if needs:
            wave = max((waves[need.source_node_id] or 0) + 1 for need in needs)
            wave = max(wave, base_wave)
            dependencies = _need_text(
                [NeedWait(need.source_node_id, tuple(need.artifact_ids)) for need in needs],
                node_labels,
                artifact_names,
            )
            reason = f"{reason} {dependencies}"
        states[node_id], waves[node_id] = "planned", wave
        reasons[node_id] = reason
        planned.add(node_id)

    return Plan(
        entry_node_id=entry_node_id,
        nodes=tuple(
            PlannedNode(
                node.id,
                states[node.id],
                waves[node.id],
                reasons[node.id],
                received[node.id],
                waits[node.id],
                tool_gaps[node.id],
            )
            for node in definition.nodes
        ),
    )
