import type { AgentGraphDefinitionOutput, GraphArtifactOutput, GraphNeedOutput } from "./generated/api"

type GraphNode = AgentGraphDefinitionOutput["nodes"][number]
type GraphEdge = AgentGraphDefinitionOutput["edges"][number]
type EvidenceGate = Extract<GraphNode, { kind: "evidence_gate" }>

/** Generated contract types; the panels never declare a second payload shape. */
export type { GraphArtifactOutput }
export type GraphNeed = GraphNeedOutput
export type ArtifactType = GraphArtifactOutput["type"]
export type GraphHandoff = Pick<AgentGraphDefinitionOutput, "artifact_outputs" | "needs">

export function acceptsExclusiveInput(node: GraphNode): boolean {
  if (node.kind === "wait") return node.wait.kind === "read_predicate"
  if (node.kind === "subworkflow") return node.fan_out === null
  return node.kind !== "decision" && node.kind !== "evidence_gate"
}

const graphIdPattern = /^[a-z][a-z0-9_-]{0,63}$/

export function isGraphId(value: string): boolean {
  return graphIdPattern.test(value)
}

/** Historical revisions may omit both declarations; the editor reads them as absent. */
export function readGraphHandoff(definition: GraphHandoff): GraphHandoff {
  return {
    artifact_outputs: [...(definition.artifact_outputs ?? [])],
    needs: [...(definition.needs ?? [])],
  }
}

/** The draft keeps its identity and every field the server sent. */
export function withGraphHandoff(definition: AgentGraphDefinitionOutput, patch: Partial<GraphHandoff>): AgentGraphDefinitionOutput {
  return { ...definition, ...patch }
}

export function newGraphEdgeId(): string {
  return `edge-${crypto.randomUUID().replaceAll("-", "").slice(0, 12)}`
}

export function artifactsOf(handoff: GraphHandoff, nodeId: string): GraphArtifactOutput[] {
  return handoff.artifact_outputs.filter(artifact => artifact.node_id === nodeId)
}

export function artifactById(handoff: GraphHandoff, artifactId: string): GraphArtifactOutput | undefined {
  return handoff.artifact_outputs.find(artifact => artifact.id === artifactId)
}

export function needsOf(handoff: GraphHandoff, nodeId: string): GraphNeed[] {
  return handoff.needs.filter(need => need.node_id === nodeId)
}

/** Consumers receive the declaration; the producer itself never consumes it. */
export function artifactConsumers(handoff: GraphHandoff, artifactId: string): string[] {
  return [...new Set(handoff.needs.filter(need => need.artifact_ids.includes(artifactId)).map(need => need.node_id))]
}

export function artifactIsUsed(handoff: GraphHandoff, artifactId: string): boolean {
  return handoff.needs.some(need => need.artifact_ids.includes(artifactId))
}

export function artifactNameTaken(handoff: GraphHandoff, nodeId: string, name: string, exceptId?: string): boolean {
  return handoff.artifact_outputs.some(artifact => artifact.node_id === nodeId && artifact.id !== exceptId && artifact.name === name.trim())
}

/** The handoff key, derived from the visible name, never the reverse. */
export function artifactIdFor(handoff: GraphHandoff, name: string): string {
  const cleaned = name.trim().toLocaleLowerCase("en").replace(/[^a-z0-9_-]+/g, "-").replace(/^[-_]+|[-_]+$/g, "")
  const stem = (cleaned && /^[a-z]/.test(cleaned) ? cleaned : `artifact-${cleaned || "output"}`).slice(0, 52)
  let candidate = stem
  let index = 2
  while (handoff.artifact_outputs.some(artifact => artifact.id === candidate)) candidate = `${stem}-${index++}`
  return candidate
}

/**
 * Write one declaration and its recipients. Selecting a recipient guarantees
 * a dependency row from the producer; clearing the last artifact from a row
 * keeps the row as a completion-only wait.
 */
export function connectArtifactOutput(definition: AgentGraphDefinitionOutput, artifact: GraphArtifactOutput, recipients: readonly string[], required?: boolean): AgentGraphDefinitionOutput {
  const handoff = readGraphHandoff(definition)
  const exists = handoff.artifact_outputs.some(item => item.id === artifact.id)
  const artifact_outputs = exists
    ? handoff.artifact_outputs.map(item => item.id === artifact.id ? artifact : item)
    : [...handoff.artifact_outputs, artifact]
  const selected = new Set(recipients.filter(nodeId => nodeId !== artifact.node_id))
  const needs = handoff.needs.map(need => {
    if (need.source_node_id !== artifact.node_id || need.node_id === artifact.node_id) return need
    const artifact_ids = need.artifact_ids.filter(id => id !== artifact.id)
    if (selected.has(need.node_id)) artifact_ids.push(artifact.id)
    if (artifact_ids.length === need.artifact_ids.length && artifact_ids.every((id, index) => id === need.artifact_ids[index])) return need
    return { ...need, artifact_ids }
  })
  for (const nodeId of selected) {
    if (needs.some(need => need.node_id === nodeId && need.source_node_id === artifact.node_id)) continue
    needs.push({ node_id: nodeId, source_node_id: artifact.node_id, artifact_ids: [artifact.id] })
  }
  const next = withGraphHandoff(definition, { artifact_outputs, needs })
  if (required === undefined) return next
  return { ...next, nodes: next.nodes.map(node => {
    if (node.id !== artifact.node_id || node.kind !== "agent" || node.outputs.includes(artifact.id) === required) return node
    return { ...node, outputs: required ? [...node.outputs, artifact.id] : node.outputs.filter(key => key !== artifact.id) }
  }) }
}

/** A declaration that a dependency still names is never dropped silently. */
export function removeArtifactOutput(definition: AgentGraphDefinitionOutput, artifactId: string): AgentGraphDefinitionOutput {
  const handoff = readGraphHandoff(definition)
  if (artifactIsUsed(handoff, artifactId)) return definition
  const owner = artifactById(handoff, artifactId)?.node_id
  return {
    ...definition,
    artifact_outputs: handoff.artifact_outputs.filter(artifact => artifact.id !== artifactId),
    nodes: definition.nodes.map(node => node.kind === "agent" && node.id === owner
      ? { ...node, outputs: node.outputs.filter(key => key !== artifactId) } : node),
  }
}

export function upsertNeed(definition: AgentGraphDefinitionOutput, need: GraphNeed): AgentGraphDefinitionOutput {
  const handoff = readGraphHandoff(definition)
  const exists = handoff.needs.some(item => item.node_id === need.node_id && item.source_node_id === need.source_node_id)
  const needs = exists
    ? handoff.needs.map(item => item.node_id === need.node_id && item.source_node_id === need.source_node_id ? need : item)
    : [...handoff.needs, need]
  return withGraphHandoff(definition, { needs })
}

export function removeNeed(definition: AgentGraphDefinitionOutput, nodeId: string, sourceNodeId: string): AgentGraphDefinitionOutput {
  const handoff = readGraphHandoff(definition)
  return withGraphHandoff(definition, {
    needs: handoff.needs.filter(need => !(need.node_id === nodeId && need.source_node_id === sourceNodeId)),
  })
}

/**
 * Selecting a decider also writes the gate's wait row. The contract requires
 * one empty dependency per decider, so evaluation starts after every decision
 * settled; rows for other sources and their artifact lists stay untouched.
 * Required decisions never exceed the selected deciders, so removing one
 * clamps the count instead of leaving an unsatisfiable pair.
 */
export function setGateDeciders(definition: AgentGraphDefinitionOutput, gateId: string, deciders: readonly string[]): AgentGraphDefinitionOutput {
  const gate = definition.nodes.find((node): node is EvidenceGate => node.id === gateId && node.kind === "evidence_gate")
  if (!gate) return definition
  const unique = [...new Set(deciders)]
  const required_decisions = Math.min(gate.required_decisions, Math.max(1, unique.length))
  const needs = definition.needs.filter(need => !(
    need.node_id === gateId && gate.deciders.includes(need.source_node_id) && !unique.includes(need.source_node_id)
  ))
  for (const source_node_id of unique) {
    if (!needs.some(need => need.node_id === gateId && need.source_node_id === source_node_id)) {
      needs.push({ node_id: gateId, source_node_id, artifact_ids: [] })
    }
  }
  return {
    ...definition,
    nodes: definition.nodes.map(node => node.id === gateId && node.kind === "evidence_gate"
      ? { ...node, deciders: unique, required_decisions }
      : node),
    needs,
  }
}

/** The subject is the exact artifact declarations this gate reviews. */
export function setGateSubject(definition: AgentGraphDefinitionOutput, gateId: string, subject: readonly string[]): AgentGraphDefinitionOutput {
  const unique = [...new Set(subject)]
  return {
    ...definition,
    nodes: definition.nodes.map(node => node.id === gateId && node.kind === "evidence_gate" ? { ...node, subject: unique } : node),
  }
}

export function outcomeEdges(definition: AgentGraphDefinitionOutput, nodeId: string, outcome: string): GraphEdge[] {
  return definition.edges.filter(edge => edge.source_node_id === nodeId && edge.on_outcome === outcome)
}

export type OutcomeTransitionState = "unconfigured" | "end" | "targets"

/**
 * Contract distinction:
 * - Missing edge record for a declared outcome => "unconfigured" (invalid draft warning)
 * - Explicit edge with target_node_id === null => "end" (valid explicit terminal)
 * - One or more target_node_id !== null edges => "targets"
 */
export function outcomeTransitionState(definition: AgentGraphDefinitionOutput, nodeId: string, outcome: string): OutcomeTransitionState {
  const edges = outcomeEdges(definition, nodeId, outcome)
  if (edges.length === 0) return "unconfigured"
  if (edges.some(edge => edge.target_node_id !== null)) return "targets"
  return "end"
}

/** Declared outcomes of one node that currently lack any transition edge. */
export function unconfiguredNodeOutcomes(definition: AgentGraphDefinitionOutput, nodeId: string): string[] {
  const node = definition.nodes.find(item => item.id === nodeId)
  if (!node) return []
  return node.outcomes.filter(outcome => outcomeTransitionState(definition, nodeId, outcome) === "unconfigured")
}

/** Every activated target, in edge order; an empty list is the explicit end (or unconfigured). */
export function outcomeTargets(definition: AgentGraphDefinitionOutput, nodeId: string, outcome: string): string[] {
  return outcomeEdges(definition, nodeId, outcome).flatMap(edge => edge.target_node_id === null ? [] : [edge.target_node_id])
}

export function pruneDisconnectedHandoffs(definition: AgentGraphDefinitionOutput): AgentGraphDefinitionOutput {
  if (!definition.nodes.some(node => node.kind === "agent" && node.handoff_sources?.length)) return definition
  const steps = new Set(definition.nodes.filter(node => node.kind === "deterministic").map(node => node.id))
  const nodes = definition.nodes.map(node => {
    if (node.kind !== "agent" || !node.handoff_sources?.length) return node
    const incoming = new Set(definition.edges
      .filter(edge => edge.target_node_id === node.id && steps.has(edge.source_node_id))
      .map(edge => edge.source_node_id))
    const sources = node.handoff_sources.filter(id => definition.edges.some(edge =>
      edge.source_node_id === id && edge.target_node_id !== null && incoming.has(edge.target_node_id)))
    if (sources.length === node.handoff_sources.length) return node
    const next = { ...node }
    if (sources.length) next.handoff_sources = sources
    else delete next.handoff_sources
    return next
  })
  return { ...definition, nodes }
}

/**
 * Replace one outcome's destinations. An empty list keeps the single explicit
 * terminal edge, so an ended branch never adds a second terminal edge.
 */
export function setOutcomeTargets(definition: AgentGraphDefinitionOutput, nodeId: string, outcome: string, targets: readonly string[], nextEdgeId: () => string = newGraphEdgeId): AgentGraphDefinitionOutput {
  const unique = [...new Set(targets)]
  const group = outcomeEdges(definition, nodeId, outcome)
  const edges: GraphEdge[] = unique.map(target => group.find(edge => edge.target_node_id === target)
    ?? { id: nextEdgeId(), source_node_id: nodeId, on_outcome: outcome, target_node_id: target })
  if (unique.length === 0) {
    edges.push(group.find(edge => edge.target_node_id === null)
      ?? { id: nextEdgeId(), source_node_id: nodeId, on_outcome: outcome, target_node_id: null })
  }
  const first = definition.edges.findIndex(edge => edge.source_node_id === nodeId && edge.on_outcome === outcome)
  const kept = definition.edges.filter(edge => !(edge.source_node_id === nodeId && edge.on_outcome === outcome))
  return pruneDisconnectedHandoffs({ ...definition, edges: first < 0 ? [...kept, ...edges] : [...kept.slice(0, first), ...edges, ...kept.slice(first)] })
}

export function hasBranchingOutcome(definition: Pick<AgentGraphDefinitionOutput, "edges">): boolean {
  const counts = new Map<string, number>()
  for (const edge of definition.edges) {
    if (edge.target_node_id === null) continue
    const key = `${edge.source_node_id}\u0000${edge.on_outcome}`
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }
  return [...counts.values()].some(count => count > 1)
}

/** Match the server's executor selection, including incomplete draft routes. */
export function graphUsesDag(definition: Pick<AgentGraphDefinitionOutput, "edges" | "needs" | "artifact_outputs">): boolean {
  const handoff = readGraphHandoff(definition)
  const routes = new Set(definition.edges.map(edge => JSON.stringify([edge.source_node_id, edge.on_outcome])))
  return hasBranchingOutcome(definition) || routes.size !== definition.edges.length || handoff.needs.length > 0 || handoff.artifact_outputs.length > 0
}

function graphLinks(definition: AgentGraphDefinitionOutput): [string, string][] {
  const links: [string, string][] = []
  for (const edge of definition.edges) if (edge.target_node_id !== null) links.push([edge.source_node_id, edge.target_node_id])
  for (const need of readGraphHandoff(definition).needs) links.push([need.source_node_id, need.node_id])
  return links
}

function findCycle(nodes: readonly string[], links: readonly [string, string][]): string[] | null {
  const adjacency = new Map(nodes.map(node => [node, [] as string[]]))
  for (const [source, target] of links) {
    const targets = adjacency.get(source)
    if (targets && adjacency.has(target) && !targets.includes(target)) targets.push(target)
  }
  const color = new Map(nodes.map(node => [node, 0]))
  const stack: string[] = []
  const visit = (node: string): string[] | null => {
    color.set(node, 1)
    stack.push(node)
    for (const target of adjacency.get(node) ?? []) {
      const state = color.get(target)
      if (state === 0) {
        const found = visit(target)
        if (found) return found
      } else if (state === 1) {
        return [...stack.slice(stack.indexOf(target)), target]
      }
    }
    stack.pop()
    color.set(node, 2)
    return null
  }
  for (const node of nodes) {
    if (color.get(node) !== 0) continue
    const found = visit(node)
    if (found) return found
  }
  return null
}

export function findGraphCycle(definition: AgentGraphDefinitionOutput): string[] | null {
  return findCycle(definition.nodes.map(node => node.id), graphLinks(definition))
}

/**
 * The server proves acyclicity once a graph branches, declares needs or
 * declares any artifact output: one explicit handoff already places the graph
 * on the DAG executor. Historical serial loops without declarations keep their
 * recorded edges and stay loadable.
 */
export function graphCycleViolation(definition: AgentGraphDefinitionOutput): string[] | null {
  const handoff = readGraphHandoff(definition)
  if (!hasBranchingOutcome(definition) && handoff.needs.length === 0 && handoff.artifact_outputs.length === 0) return null
  return findGraphCycle(definition)
}

/** True only when the change makes an otherwise valid graph violate the cycle rule. */
export function introducesCycleViolation(definition: AgentGraphDefinitionOutput, candidate: AgentGraphDefinitionOutput): boolean {
  return graphCycleViolation(definition) === null && graphCycleViolation(candidate) !== null
}

export function outcomeTargetWouldViolateCycle(definition: AgentGraphDefinitionOutput, nodeId: string, outcome: string, targets: readonly string[], nextEdgeId: () => string = newGraphEdgeId): boolean {
  return introducesCycleViolation(definition, setOutcomeTargets(definition, nodeId, outcome, targets, nextEdgeId))
}

/** The `AgentGraphDefinition.edges` ceiling from the server contract. */
export const maxGraphEdges = 2048

export const linkErrorKeys = {
  verdict: "task.gateConflict",
  missing: "editor.linkMissing", self: "editor.linkSelf", duplicate: "editor.linkDuplicate",
  cycle: "editor.linkCycle", result: "editor.linkResult", limit: "editor.linkLimit",
  delivery: "editor.linkDelivery", lastEnd: "editor.linkLastEnd",
} as const

export function protectedEndReason(definition: AgentGraphDefinitionOutput, node: GraphNode, outcome: string) {
  if (node.kind === "evidence_gate" && node.delivery && node.success_outcome === outcome) return "delivery"
  const end = outcomeEdges(definition, node.id, outcome).find(edge => edge.target_node_id === null)
  if (!end) return null
  if (definition.result_contract?.terminal_edges.includes(end.id)) return "result"
  if (!definition.edges.some(edge => edge !== end && edge.target_node_id === null)) return "lastEnd"
  return null
}

export type GraphOutcomeConnection =
  | { next: AgentGraphDefinitionOutput; error: null }
  | { next: null; error: keyof typeof linkErrorKeys }

/** A new branch keeps existing destinations and can only replace an unprotected end. */
export function connectGraphOutcome(
  definition: AgentGraphDefinitionOutput,
  source: string,
  outcome: string,
  target: string,
  nextEdgeId: () => string = newGraphEdgeId,
): GraphOutcomeConnection {
  const nodes = new Map(definition.nodes.map(node => [node.id, node]))
  const sourceNode = nodes.get(source)
  if (!sourceNode || !nodes.has(target) || !sourceNode.outcomes.includes(outcome)) return { next: null, error: "missing" }
  if (source === target) return { next: null, error: "self" }
  if (sourceNode.kind === "decision" && definition.nodes.some(node =>
    node.kind === "evidence_gate" && node.deciders.includes(source) && node.id !== target)) return { next: null, error: "verdict" }
  const group = outcomeEdges(definition, source, outcome)
  if (group.some(edge => edge.target_node_id === target)) return { next: null, error: "duplicate" }
  const protectedEnd = protectedEndReason(definition, sourceNode, outcome)
  if (protectedEnd) return { next: null, error: protectedEnd }
  const targets = outcomeTargets(definition, source, outcome)
  if (definition.edges.length - group.length + targets.length + 1 > maxGraphEdges) return { next: null, error: "limit" }
  if (outcomeTargetWouldViolateCycle(definition, source, outcome, [...targets, target], () => "")) return { next: null, error: "cycle" }
  return { next: setOutcomeTargets(definition, source, outcome, [...targets, target], nextEdgeId), error: null }
}

export function needWouldViolateCycle(definition: AgentGraphDefinitionOutput, need: GraphNeed): boolean {
  return introducesCycleViolation(definition, upsertNeed(definition, need))
}

/** One declared output is enough to require acyclicity, even with no recipients. */
export function artifactOutputWouldViolateCycle(definition: AgentGraphDefinitionOutput, artifact: GraphArtifactOutput, recipients: readonly string[] = []): boolean {
  return introducesCycleViolation(definition, connectArtifactOutput(definition, artifact, recipients))
}

/** Result mappings each non-agent kind must keep declared and distinct. */
export function mappedOutcomes(node: GraphNode): string[] {
  switch (node.kind) {
    case "agent": return []
    case "decision": return Object.keys(node.choices)
    case "deterministic": return [node.success_outcome, ...(node.error_outcome === null ? [] : [node.error_outcome])]
    case "workspace": return [node.success_outcome, node.failure_outcome, node.timeout_outcome, node.output_limit_outcome]
    case "condition": return [node.true_outcome, node.false_outcome, node.missing_outcome, node.error_outcome]
    case "wait": return [node.satisfied_outcome, node.timeout_outcome, node.unavailable_outcome]
    case "subworkflow": return [node.success_outcome, node.failure_outcome]
    case "evidence_gate": return [node.success_outcome, node.blocked_outcome]
  }
}

export function outcomeIsMapped(node: GraphNode, outcome: string): boolean {
  return mappedOutcomes(node).includes(outcome)
}

function renameMappedOutcome(node: GraphNode, from: string, to: string, outcomes: string[]): GraphNode {
  const next = (value: string) => value === from ? to : value
  switch (node.kind) {
    case "agent": return { ...node, outcomes }
    case "decision": return { ...node, outcomes, choices: Object.fromEntries(Object.entries(node.choices).map(([key, value]) => [next(key), value])) }
    case "deterministic": return {
      ...node, outcomes,
      success_outcome: next(node.success_outcome),
      error_outcome: node.error_outcome === null ? null : next(node.error_outcome),
    }
    case "workspace": return {
      ...node, outcomes,
      success_outcome: next(node.success_outcome), failure_outcome: next(node.failure_outcome),
      timeout_outcome: next(node.timeout_outcome), output_limit_outcome: next(node.output_limit_outcome),
    }
    case "condition": return {
      ...node, outcomes,
      true_outcome: next(node.true_outcome), false_outcome: next(node.false_outcome),
      missing_outcome: next(node.missing_outcome), error_outcome: next(node.error_outcome),
    }
    case "wait": return {
      ...node, outcomes,
      satisfied_outcome: next(node.satisfied_outcome), timeout_outcome: next(node.timeout_outcome),
      unavailable_outcome: next(node.unavailable_outcome),
    }
    case "subworkflow": return {
      ...node, outcomes,
      success_outcome: next(node.success_outcome), failure_outcome: next(node.failure_outcome),
    }
    case "evidence_gate": return {
      ...node, outcomes,
      success_outcome: next(node.success_outcome), blocked_outcome: next(node.blocked_outcome),
    }
  }
}

/** Renaming one outcome moves its edges and every result mapping that named it. */
export function renameNodeOutcome(definition: AgentGraphDefinitionOutput, nodeId: string, from: string, to: string): AgentGraphDefinitionOutput {
  const node = definition.nodes.find(item => item.id === nodeId)
  if (!node || from === to || !node.outcomes.includes(from) || node.outcomes.includes(to)) return definition
  return {
    ...definition,
    nodes: definition.nodes.map(item => item.id === nodeId ? renameMappedOutcome(item, from, to, item.outcomes.map(outcome => outcome === from ? to : outcome)) : item),
    edges: definition.edges.map(edge => edge.source_node_id === nodeId && edge.on_outcome === from ? { ...edge, on_outcome: to } : edge),
  }
}

export function nextOutcomeName(node: GraphNode): string {
  let name = "outcome"
  for (let index = 2; node.outcomes.includes(name); index++) name = `outcome-${index}`
  return name
}

export function addNodeOutcome(definition: AgentGraphDefinitionOutput, nodeId: string, nextEdgeId: () => string = newGraphEdgeId): AgentGraphDefinitionOutput {
  const node = definition.nodes.find(item => item.id === nodeId)
  if (!node || node.kind === "decision" || node.outcomes.length >= 32 || definition.edges.length >= maxGraphEdges) return definition
  const name = nextOutcomeName(node)
  return {
    ...definition,
    nodes: definition.nodes.map(item => item.id === nodeId ? { ...item, outcomes: [...item.outcomes, name] } : item),
    edges: [...definition.edges, { id: nextEdgeId(), source_node_id: nodeId, on_outcome: name, target_node_id: null }],
  }
}

/** Mapped outcomes and the last declared outcome stay, so the graph keeps a valid result shape. */
export function removeNodeOutcome(definition: AgentGraphDefinitionOutput, nodeId: string, outcome: string): AgentGraphDefinitionOutput {
  const node = definition.nodes.find(item => item.id === nodeId)
  if (!node || !node.outcomes.includes(outcome) || node.outcomes.length <= 1 || outcomeIsMapped(node, outcome) || protectedEndReason(definition, node, outcome)) return definition
  return pruneDisconnectedHandoffs({
    ...definition,
    nodes: definition.nodes.map(item => item.id === nodeId ? { ...item, outcomes: item.outcomes.filter(value => value !== outcome) } : item),
    edges: definition.edges.filter(edge => !(edge.source_node_id === nodeId && edge.on_outcome === outcome)),
  })
}
