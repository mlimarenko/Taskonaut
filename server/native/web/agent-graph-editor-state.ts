import type { AgentGraphDefinitionOutput, GraphPortable } from "./generated/api"
import { InterfaceError } from "./i18n.ts"

type GraphNode = AgentGraphDefinitionOutput["nodes"][number]
type GraphEdge = AgentGraphDefinitionOutput["edges"][number]

const equal = (left: unknown, right: unknown) => JSON.stringify(left) === JSON.stringify(right)

/** A parsed unsafe integer must never be written back over the server's precise authored value. */
export function uneditableNumberPaths(value: unknown, path = "graph"): string[] {
  if (typeof value === "number") return !Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value)) ? [path] : []
  if (!value || typeof value !== "object") return []
  return Object.entries(value).flatMap(([key, item]) => uneditableNumberPaths(item, `${path}.${key}`))
}

/** Three-way merge of authored fields. Overlapping edits require an explicit choice. */
function mergeFields<T extends object>(base: T, local: T, remote: T, path: string, conflicts: string[]): T {
  const result = { ...remote }
  for (const key in local) {
    if (equal(base[key], local[key])) continue
    if (!equal(base[key], remote[key]) && !equal(local[key], remote[key])) conflicts.push(`${path}.${key}`)
    result[key] = local[key]
  }
  for (const key in base) {
    if (key in local) continue
    if (!equal(base[key], remote[key])) conflicts.push(`${path}.${key}`)
    delete result[key]
  }
  return result
}

export function rebaseGraph(base: AgentGraphDefinitionOutput, local: AgentGraphDefinitionOutput, remote: AgentGraphDefinitionOutput) {
  const conflicts: string[] = []
  const definition = mergeFields<AgentGraphDefinitionOutput>({ ...base, nodes: [] }, { ...local, nodes: [] }, { ...remote, nodes: [] }, "graph", conflicts)
  definition.nodes = remote.nodes.flatMap(current => {
    const original = base.nodes.find(node => node.id === current.id)
    const edited = local.nodes.find(node => node.id === current.id)
    if (!original) {
      if (edited && !equal(edited, current)) conflicts.push(`nodes.${current.id}`)
      return [edited ?? current]
    }
    if (!edited) {
      if (!equal(original, current)) conflicts.push(`nodes.${current.id}`)
      return []
    }
    if (original.kind !== current.kind || original.kind !== edited.kind) {
      if (!equal(original, current) && !equal(edited, current)) conflicts.push(`nodes.${current.id}.kind`)
      return [equal(original, edited) ? current : edited]
    }
    return [mergeFields(original, edited, current, `nodes.${current.id}`, conflicts)]
  })
  for (const edited of local.nodes) {
    if (remote.nodes.some(node => node.id === edited.id)) continue
    const original = base.nodes.find(node => node.id === edited.id)
    if (original && equal(original, edited)) continue
    if (original) conflicts.push(`nodes.${edited.id}`)
    definition.nodes.push(edited)
  }
  return { definition, conflicts }
}

export function templateDraft(definition: AgentGraphDefinitionOutput): AgentGraphDefinitionOutput {
  return { ...structuredClone(definition), id: "", name: "" }
}

export function copyGraphDraft(definition: AgentGraphDefinitionOutput, copyLabel: string): AgentGraphDefinitionOutput {
  // Hidden drafts retain their IDs, and another tab may be copying the same process.
  const idSuffix = `-copy-${crypto.randomUUID()}`
  const nameSuffix = ` (${copyLabel})`
  return {
    ...structuredClone(definition),
    id: `${definition.id.slice(0, 64 - idSuffix.length)}${idSuffix}`,
    name: `${[...definition.name].slice(0, 200 - [...nameSuffix].length).join("")}${nameSuffix}`,
  }
}

export function parsePortableDocument(raw: string): GraphPortable {
  let value: unknown
  try { value = JSON.parse(raw) } catch { throw new InterfaceError("editor.invalidFile") }
  if (!value || typeof value !== "object" || Array.isArray(value) || !("definition" in value) || !("digest" in value)
    || !value.definition || typeof value.definition !== "object" || Array.isArray(value.definition)
    || typeof value.digest !== "string") throw new InterfaceError("editor.invalidFile")
  return { definition: Object.fromEntries(Object.entries(value.definition)), digest: value.digest }
}

/** Send the original file bytes inside the typed envelope so the server sees duplicates too. */
export function portableImportBody(raw: string, expectedVersion: number): string {
  if (!Number.isSafeInteger(expectedVersion) || expectedVersion < 0) throw new InterfaceError("editor.invalidVersion")
  return `{"expected_version":${expectedVersion},"document":${raw}}`
}

/** A new external-event wait is unpinned: the author names the event, its item and the cycle bound. */
export function externalEventWaitDraft() {
  return {
    kind: "external_event" as const, trigger: { provider: "", event: "" }, resource: "",
    version: "", include_body: false, max_cycles: 1,
  } as unknown as Extract<AgentGraphDefinitionOutput["nodes"][number], { kind: "wait" }>["wait"]
}

/** One stable control id per wait node so validation can move focus to its reason. */
export function waitReasonFieldId(nodeId: string): string {
  return `wait-reason-${nodeId}`
}

/**
 * Every wait kind inherits the node-level `reason`; the server rejects an empty value.
 * A blank node may be outside the inspector, so the editor checks the whole definition
 * before a save or validate request. Whitespace stays valid because the server accepts it.
 */
export function blankWaitReasonNodeId(nodes: readonly GraphNode[]): string | null {
  return nodes.find(node => node.kind === "wait" && !node.reason)?.id ?? null
}

export type ExternalEventWaitField = "provider" | "event" | "resource"

/** Completeness only; the server decides which providers and events are admissible. */
export function externalEventWaitIssues(wait: { trigger: { provider: string; event: string }; resource: string }): ExternalEventWaitField[] {
  const issues: ExternalEventWaitField[] = []
  if (!wait.trigger.provider.trim()) issues.push("provider")
  if (!wait.trigger.event.trim()) issues.push("event")
  if (!wait.resource.trim()) issues.push("resource")
  return issues
}

export type OutcomeHintKey = "editor.afterTimeout" | "editor.afterWait" | "editor.waitUnavailable"

/**
 * The plain-language meaning of one authored outcome, when the block kind
 * defines it. Labels stay authored identifiers; this is what a first-time
 * operator reads instead of guessing what `timeout` means.
 */
export function outcomeHintKey(node: GraphNode, outcome: string): OutcomeHintKey | null {
  if ("timeout_outcome" in node && node.timeout_outcome === outcome) return "editor.afterTimeout"
  if (node.kind === "wait" && node.satisfied_outcome === outcome) return "editor.afterWait"
  if (node.kind === "wait" && node.unavailable_outcome === outcome) return "editor.waitUnavailable"
  return null
}

export type IncomingTransition = { id: string; sourceId: string; sourceLabel: string; outcome: string }

/** Routes that land on this block, named by their source, so the operator can open them. */
export function incomingTransitions(nodes: readonly GraphNode[], edges: readonly GraphEdge[], nodeId: string): IncomingTransition[] {
  return edges
    .filter(edge => edge.target_node_id === nodeId)
    .map(edge => ({
      id: edge.id, sourceId: edge.source_node_id, outcome: edge.on_outcome,
      sourceLabel: nodes.find(node => node.id === edge.source_node_id)?.label ?? edge.source_node_id,
    }))
}

const outcomeKey = (edge: GraphEdge) => `${edge.source_node_id}\u0000${edge.on_outcome}`

/** A reference input whose producer was deleted can no longer resolve a visit. */
function withoutNodeReferences(node: GraphNode, nodeId: string): GraphNode {
  const inputs = Object.entries(node.inputs).filter(([, binding]) => binding.kind !== "reference" || binding.node_id !== nodeId)
  if (node.kind === "evidence_gate" && node.rework?.from_nodes.includes(nodeId)) {
    const from_nodes = node.rework.from_nodes.filter(id => id !== nodeId)
    return { ...node, inputs: Object.fromEntries(inputs), rework: from_nodes.length ? { ...node.rework, from_nodes } : null }
  }
  if (inputs.length === Object.keys(node.inputs).length) return node
  return { ...node, inputs: Object.fromEntries(inputs) }
}

/**
 * Deleting this step would erase the last external declaration. An empty list
 * is the historical "any external source starts at the dialog step" protocol,
 * so removal must stay fail-closed rather than widen admission.
 */
export function nodeRemovalBlock(definition: AgentGraphDefinitionOutput, nodeId: string): "entries" | null {
  if (definition.entries.length === 0) return null
  return definition.entries.every(entry => entry.target_node_id === nodeId) ? "entries" : null
}

/**
 * Delete one step from the authored draft. A transition that pointed at it goes
 * away; an outcome keeps one explicit end only when no other target and no end
 * remain for that outcome, so a fan-out is never left mixing an end with a
 * target. Declarations naming the step or its outputs go with it.
 */
export function removeGraphNode(definition: AgentGraphDefinitionOutput, nodeId: string): AgentGraphDefinitionOutput {
  if (nodeRemovalBlock(definition, nodeId)) return definition
  const nodes = definition.nodes.filter(node => node.id !== nodeId)
  if (nodes.length === definition.nodes.length || nodes.length === 0) return definition
  // What stays for each outcome decides whether a removed target becomes an end.
  const liveTargets = new Map<string, number>()
  const ends = new Set<string>()
  for (const edge of definition.edges) {
    if (edge.source_node_id === nodeId || edge.target_node_id === nodeId) continue
    if (edge.target_node_id === null) ends.add(outcomeKey(edge))
    else liveTargets.set(outcomeKey(edge), (liveTargets.get(outcomeKey(edge)) ?? 0) + 1)
  }
  const removedEdges = new Set<string>()
  const edges: GraphEdge[] = []
  for (const edge of definition.edges) {
    if (edge.source_node_id === nodeId) {
      removedEdges.add(edge.id)
      continue
    }
    if (edge.target_node_id !== nodeId) {
      edges.push(edge)
      continue
    }
    const outcome = outcomeKey(edge)
    if ((liveTargets.get(outcome) ?? 0) > 0 || ends.has(outcome)) {
      removedEdges.add(edge.id)
      continue
    }
    edges.push({ ...edge, target_node_id: null })
    ends.add(outcome)
  }
  let result_contract = definition.result_contract
  if (result_contract && result_contract.terminal_edges.some(id => removedEdges.has(id))) {
    const terminal_edges = result_contract.terminal_edges.filter(id => !removedEdges.has(id))
    result_contract = terminal_edges.length ? { ...result_contract, terminal_edges } : null
  }
  return {
    ...definition,
    entry_node_id: definition.entry_node_id === nodeId ? nodes[0].id : definition.entry_node_id,
    nodes: nodes.map(node => withoutNodeReferences(node, nodeId)),
    edges,
    entries: definition.entries.filter(entry => entry.target_node_id !== nodeId),
    artifact_outputs: definition.artifact_outputs.filter(output => output.node_id !== nodeId),
    needs: definition.needs.filter(need => need.node_id !== nodeId && need.source_node_id !== nodeId),
    result_contract,
  }
}

export type NodeRemovalImpact = {
  nodeId: string
  nodeLabel: string
  /** Incoming outcomes that will become explicit End because this node was their sole target. */
  becomesTerminal: { sourceId: string; sourceLabel: string; outcome: string }[]
  /** Fan-out incoming outcomes that keep other targets and only drop this branch. */
  dropsBranch: { sourceId: string; sourceLabel: string; outcome: string; remainingTargetIds: string[] }[]
  removedOutgoingCount: number
  removedArtifacts: { id: string; name: string }[]
  removedNeedsCount: number
  removedInputRefs: { nodeId: string; nodeLabel: string; inputName: string }[]
  removedResultEdgesCount: number
  clearsResultContract: boolean
  nextEntryNode: { id: string; label: string } | null
}

/** Preview the exact draft consequences of deleting one node before confirming. */
export function describeNodeRemoval(definition: AgentGraphDefinitionOutput, nodeId: string): NodeRemovalImpact | null {
  if (nodeRemovalBlock(definition, nodeId)) return null
  const targetNode = definition.nodes.find(node => node.id === nodeId)
  const remainingNodes = definition.nodes.filter(node => node.id !== nodeId)
  if (!targetNode || remainingNodes.length === 0) return null

  const labelOf = (id: string) => definition.nodes.find(node => node.id === id)?.label ?? id
  const liveTargets = new Map<string, string[]>()
  const ends = new Set<string>()
  for (const edge of definition.edges) {
    if (edge.source_node_id === nodeId || edge.target_node_id === nodeId) continue
    const key = outcomeKey(edge)
    if (edge.target_node_id === null) ends.add(key)
    else {
      const list = liveTargets.get(key) ?? []
      list.push(edge.target_node_id)
      liveTargets.set(key, list)
    }
  }

  const becomesTerminal: NodeRemovalImpact["becomesTerminal"] = []
  const dropsBranch: NodeRemovalImpact["dropsBranch"] = []
  const seenIncoming = new Set<string>()
  const removedEdges = new Set<string>()
  let removedOutgoingCount = 0

  for (const edge of definition.edges) {
    if (edge.source_node_id === nodeId) {
      removedEdges.add(edge.id)
      removedOutgoingCount++
      continue
    }
    if (edge.target_node_id !== nodeId) continue
    const key = outcomeKey(edge)
    const others = liveTargets.get(key) ?? []
    if (others.length > 0 || ends.has(key)) {
      removedEdges.add(edge.id)
      if (!seenIncoming.has(key)) {
        seenIncoming.add(key)
        dropsBranch.push({
          sourceId: edge.source_node_id,
          sourceLabel: labelOf(edge.source_node_id),
          outcome: edge.on_outcome,
          remainingTargetIds: others,
        })
      }
    } else if (!seenIncoming.has(key)) {
      seenIncoming.add(key)
      becomesTerminal.push({
        sourceId: edge.source_node_id,
        sourceLabel: labelOf(edge.source_node_id),
        outcome: edge.on_outcome,
      })
    }
  }

  const removedArtifacts = definition.artifact_outputs
    .filter(output => output.node_id === nodeId)
    .map(output => ({ id: output.id, name: output.name }))
  const removedNeedsCount = definition.needs.filter(need => need.node_id === nodeId || need.source_node_id === nodeId).length
  const removedInputRefs: NodeRemovalImpact["removedInputRefs"] = []
  for (const node of remainingNodes) {
    for (const [inputName, binding] of Object.entries(node.inputs)) {
      if (binding.kind === "reference" && binding.node_id === nodeId) {
        removedInputRefs.push({ nodeId: node.id, nodeLabel: node.label, inputName })
      }
    }
  }
  const removedResultEdgesCount = definition.result_contract
    ? definition.result_contract.terminal_edges.filter(id => removedEdges.has(id)).length
    : 0
  const clearsResultContract = Boolean(
    definition.result_contract
    && removedResultEdgesCount > 0
    && removedResultEdgesCount === definition.result_contract.terminal_edges.length,
  )
  const nextEntryNode = definition.entry_node_id === nodeId
    ? { id: remainingNodes[0].id, label: remainingNodes[0].label }
    : null

  return {
    nodeId,
    nodeLabel: targetNode.label,
    becomesTerminal,
    dropsBranch,
    removedOutgoingCount,
    removedArtifacts,
    removedNeedsCount,
    removedInputRefs,
    removedResultEdgesCount,
    clearsResultContract,
    nextEntryNode,
  }
}

export type DeletedNodeSnapshot = {
  node: GraphNode
  nodeIndex: number
  wasEntry: boolean
  removedEdges: GraphEdge[]
  convertedToTerminalEdgeIds: string[]
  removedEntries: AgentGraphDefinitionOutput["entries"]
  removedArtifactOutputs: AgentGraphDefinitionOutput["artifact_outputs"]
  removedNeeds: AgentGraphDefinitionOutput["needs"]
  removedInputBindings: { nodeId: string; key: string; binding: GraphNode["inputs"][string] }[]
  removedReworkFrom: { nodeId: string; rework: Extract<GraphNode, { kind: "evidence_gate" }>["rework"] }[]
  previousResultContract: AgentGraphDefinitionOutput["result_contract"] | undefined
}

/** Delete a node and return both the next draft and a surgical undo snapshot. */
export function removeGraphNodeWithSnapshot(
  definition: AgentGraphDefinitionOutput,
  nodeId: string,
): { next: AgentGraphDefinitionOutput; snapshot: DeletedNodeSnapshot } | null {
  const nodeIndex = definition.nodes.findIndex(node => node.id === nodeId)
  if (nodeIndex < 0) return null
  const next = removeGraphNode(definition, nodeId)
  if (next === definition) return null
  const nextEdgeById = new Map(next.edges.map(edge => [edge.id, edge]))
  const removedEdges: GraphEdge[] = []
  const convertedToTerminalEdgeIds: string[] = []
  for (const edge of definition.edges) {
    const after = nextEdgeById.get(edge.id)
    if (!after) removedEdges.push(structuredClone(edge))
    else if (edge.target_node_id === nodeId && after.target_node_id === null) convertedToTerminalEdgeIds.push(edge.id)
  }
  const removedInputBindings: DeletedNodeSnapshot["removedInputBindings"] = []
  const removedReworkFrom: DeletedNodeSnapshot["removedReworkFrom"] = []
  for (const node of definition.nodes) {
    if (node.id === nodeId) continue
    for (const [key, binding] of Object.entries(node.inputs)) {
      if (binding.kind === "reference" && binding.node_id === nodeId) {
        removedInputBindings.push({ nodeId: node.id, key, binding: structuredClone(binding) })
      }
    }
    if (node.kind === "evidence_gate" && node.rework?.from_nodes.includes(nodeId)) {
      removedReworkFrom.push({ nodeId: node.id, rework: structuredClone(node.rework) })
    }
  }
  const previousResultContract = equal(definition.result_contract, next.result_contract)
    ? undefined
    : structuredClone(definition.result_contract)

  return {
    next,
    snapshot: {
      node: structuredClone(definition.nodes[nodeIndex]),
      nodeIndex,
      wasEntry: definition.entry_node_id === nodeId,
      removedEdges,
      convertedToTerminalEdgeIds,
      removedEntries: structuredClone(definition.entries.filter(entry => entry.target_node_id === nodeId)),
      removedArtifactOutputs: structuredClone(definition.artifact_outputs.filter(output => output.node_id === nodeId)),
      removedNeeds: structuredClone(definition.needs.filter(need => need.node_id === nodeId || need.source_node_id === nodeId)),
      removedInputBindings,
      removedReworkFrom,
      previousResultContract,
    },
  }
}

/**
 * Surgically restore a deleted node, its transitions, artifact references, and
 * entry status WITHOUT reverting other unsaved draft edits.
 */
export function undoNodeRemoval(
  current: AgentGraphDefinitionOutput,
  snapshot: DeletedNodeSnapshot,
): AgentGraphDefinitionOutput {
  if (current.nodes.some(node => node.id === snapshot.node.id)) return current
  const insertAt = Math.min(snapshot.nodeIndex, current.nodes.length)
  const nodes = [
    ...current.nodes.slice(0, insertAt),
    structuredClone(snapshot.node),
    ...current.nodes.slice(insertAt),
  ].map(node => {
    const bindings = snapshot.removedInputBindings.filter(item => item.nodeId === node.id)
    const reworkEntry = snapshot.removedReworkFrom.find(item => item.nodeId === node.id)
    if (!bindings.length && !reworkEntry) return node
    const nextInputs = { ...node.inputs }
    for (const item of bindings) {
      if (!(item.key in nextInputs)) nextInputs[item.key] = structuredClone(item.binding)
    }
    if (reworkEntry && node.kind === "evidence_gate") {
      return { ...node, inputs: nextInputs, rework: structuredClone(reworkEntry.rework) }
    }
    return { ...node, inputs: nextInputs }
  })
  const nodeIds = new Set(nodes.map(node => node.id))
  const converted = new Set(snapshot.convertedToTerminalEdgeIds)
  const edges = current.edges.map(edge =>
    converted.has(edge.id) && edge.target_node_id === null
      ? { ...edge, target_node_id: snapshot.node.id }
      : edge,
  )
  const existingEdgeIds = new Set(edges.map(edge => edge.id))
  for (const edge of snapshot.removedEdges) {
    if (existingEdgeIds.has(edge.id)) continue
    if (!nodeIds.has(edge.source_node_id)) continue
    if (edge.target_node_id !== null && !nodeIds.has(edge.target_node_id)) continue
    edges.push(structuredClone(edge))
    existingEdgeIds.add(edge.id)
  }
  const existingEntryIds = new Set(current.entries.map(entry => entry.id))
  const entries = [
    ...current.entries,
    ...snapshot.removedEntries.filter(entry => !existingEntryIds.has(entry.id) && nodeIds.has(entry.target_node_id)).map(entry => structuredClone(entry)),
  ]
  const existingArtifactIds = new Set(current.artifact_outputs.map(output => output.id))
  const artifact_outputs = [
    ...current.artifact_outputs,
    ...snapshot.removedArtifactOutputs.filter(output => !existingArtifactIds.has(output.id)).map(output => structuredClone(output)),
  ]
  const needKey = (need: { node_id: string; source_node_id: string }) => `${need.node_id}\u0000${need.source_node_id}`
  const existingNeedKeys = new Set(current.needs.map(needKey))
  const needs = [
    ...current.needs,
    ...snapshot.removedNeeds
      .filter(need => !existingNeedKeys.has(needKey(need)) && nodeIds.has(need.node_id) && nodeIds.has(need.source_node_id))
      .map(need => structuredClone(need)),
  ]
  const result_contract = snapshot.previousResultContract !== undefined && current.result_contract === null
    ? structuredClone(snapshot.previousResultContract)
    : snapshot.previousResultContract != null && current.result_contract !== null
      ? {
        ...current.result_contract,
        terminal_edges: [...new Set([
          ...current.result_contract.terminal_edges,
          ...snapshot.previousResultContract.terminal_edges.filter(id => existingEdgeIds.has(id)),
        ])],
      }
      : current.result_contract

  return {
    ...current,
    entry_node_id: snapshot.wasEntry ? snapshot.node.id : current.entry_node_id,
    nodes,
    edges,
    entries,
    artifact_outputs,
    needs,
    result_contract,
  }
}

export type ValidationRecord =
  | { status: "idle" }
  | { status: "running"; source: string; previousPassedSource?: string }
  | { status: "passed"; source: string; limit: number }
  | { status: "failed"; source: string; previousPassedSource?: string }

export type ValidationDisplayKind = "idle" | "running" | "passed" | "stale" | "failed"

/**
 * Resolve the active validation status from the latest attempt and current draft
 * serialization. A failed retry or a subsequent edit never keeps a
 * prior 200 result as the active passed status.
 */
export function resolveValidationDisplay(record: ValidationRecord, currentSource: string): {
  kind: ValidationDisplayKind
  limit?: number
  hadPreviousPass: boolean
} {
  if (record.status === "running") {
    return { kind: "running", hadPreviousPass: Boolean(record.previousPassedSource) }
  }
  if (record.status === "failed") {
    return { kind: "failed", hadPreviousPass: Boolean(record.previousPassedSource) }
  }
  if (record.status === "passed") {
    if (record.source === currentSource) return { kind: "passed", limit: record.limit, hadPreviousPass: false }
    return { kind: "stale", hadPreviousPass: true }
  }
  return { kind: "idle", hadPreviousPass: false }
}
