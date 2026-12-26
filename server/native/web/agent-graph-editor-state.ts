import type { AgentGraphDefinitionOutput, GraphBundleInput, GraphBundleImportRequest, GraphImport, GraphPortable } from "./generated/api"
import { InterfaceError } from "./i18n.ts"
import { equal, mergeFields, type RebaseConflict } from "./draft-rebase.ts"
import { acceptsExclusiveInput, pruneDisconnectedHandoffs } from "./agent-graph-node-wiring-model.ts"

type GraphNode = AgentGraphDefinitionOutput["nodes"][number]
type GraphEdge = AgentGraphDefinitionOutput["edges"][number]

export function exclusiveBindingFieldId(nodeId: string, inputName: string): string {
  return `exclusive-binding-${encodeURIComponent(JSON.stringify([nodeId, inputName]))}`
}

export function invalidExclusiveBinding(nodes: readonly GraphNode[]): { nodeId: string; inputName: string } | null {
  const byId = new Map(nodes.map(node => [node.id, node]))
  for (const node of nodes) for (const [inputName, binding] of Object.entries(node.inputs)) {
    if (binding.kind !== "exclusive_reference") continue
    if (!acceptsExclusiveInput(node) || binding.sources.length < 2 || binding.sources.length > 8 ||
      new Set(binding.sources.map(ref => ref.node_id)).size !== binding.sources.length ||
      binding.sources.some(ref => {
        const source = byId.get(ref.node_id)
        return !source || source.id === node.id || !source.outputs.includes(ref.field) ||
          (source.kind === "subworkflow" && source.fan_out !== null)
      })) return { nodeId: node.id, inputName }
  }
  return null
}

/** A parsed unsafe integer must never be written back over the server's precise authored value. */
export function uneditableNumberPaths(value: unknown, path = "graph"): string[] {
  if (typeof value === "number") return !Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value)) ? [path] : []
  if (!value || typeof value !== "object") return []
  return Object.entries(value).flatMap(([key, item]) => uneditableNumberPaths(item, `${path}.${key}`))
}

const limitFieldMergers = { limits: mergeFields }

export function rebaseGraph(base: AgentGraphDefinitionOutput, local: AgentGraphDefinitionOutput, remote: AgentGraphDefinitionOutput) {
  const conflicts: RebaseConflict[] = []
  const definition = mergeFields<AgentGraphDefinitionOutput>(
    { ...base, nodes: [] }, { ...local, nodes: [] }, { ...remote, nodes: [] }, "graph", conflicts, limitFieldMergers,
  )
  definition.nodes = remote.nodes.flatMap(current => {
    const path = `nodes.${current.id}`
    const original = base.nodes.find(node => node.id === current.id)
    const edited = local.nodes.find(node => node.id === current.id)
    if (!original) {
      if (edited && !equal(edited, current)) conflicts.push({ path, saved: current, local: edited })
      return [edited ?? current]
    }
    if (!edited) {
      if (!equal(original, current)) conflicts.push({ path, saved: current, local: undefined })
      return []
    }
    if (original.kind !== current.kind || original.kind !== edited.kind) {
      if (!equal(original, current) && !equal(edited, current)) conflicts.push({ path, saved: current, local: edited })
      return [equal(original, edited) ? current : edited]
    }
    return [mergeFields(original, edited, current, path, conflicts, limitFieldMergers)]
  })
  for (const edited of local.nodes) {
    if (remote.nodes.some(node => node.id === edited.id)) continue
    const original = base.nodes.find(node => node.id === edited.id)
    if (original && equal(original, edited)) continue
    if (original) conflicts.push({ path: `nodes.${edited.id}`, saved: undefined, local: edited })
    definition.nodes.push(edited)
  }
  return { definition, conflicts }
}

export function templateDraft(definition: AgentGraphDefinitionOutput): AgentGraphDefinitionOutput {
  return withEmbeddedDeliveryTarget({ ...structuredClone(definition), id: "", name: "" }, "")
}

/** An embedded executor always delivers this process's current revision. */
export function withEmbeddedDeliveryTarget(definition: AgentGraphDefinitionOutput, id: string): AgentGraphDefinitionOutput {
  if (!definition.executor) return definition
  return {
    ...definition,
    nodes: definition.nodes.map(node => node.kind === "evidence_gate" && node.delivery
      ? { ...node, delivery: { ...node.delivery, process_id: id, process_revision: 1, follow_latest: true } }
      : node),
  }
}

export function copyGraphDraft(definition: AgentGraphDefinitionOutput, copyLabel: string): AgentGraphDefinitionOutput {
  // Hidden drafts retain their IDs, and another tab may be copying the same process.
  const idSuffix = `-copy-${crypto.randomUUID()}`
  const nameSuffix = ` (${copyLabel})`
  const id = `${definition.id.slice(0, 64 - idSuffix.length)}${idSuffix}`
  return withEmbeddedDeliveryTarget({
    ...structuredClone(definition),
    id,
    name: `${[...definition.name].slice(0, 200 - [...nameSuffix].length).join("")}${nameSuffix}`,
  }, id)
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
export function portableImportBody(raw: string, { expected_version, as_copy }: Omit<GraphImport, "document">): string {
  if (!Number.isSafeInteger(expected_version) || expected_version < 0) throw new InterfaceError("editor.invalidVersion")
  const options = JSON.stringify({ expected_version, as_copy })
  return `${options.slice(0, -1)},"document":${raw}}`
}

export function parseImportDocument(raw: string): GraphBundleInput | GraphPortable {
  let value: unknown
  try { value = JSON.parse(raw) } catch { throw new InterfaceError("editor.invalidFile") }
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new InterfaceError("editor.invalidFile")
  if ("format" in value && (value as { format?: unknown }).format === "taskonaut-process-bundle") {
    const bundle = value as Partial<GraphBundleInput>
    if (bundle.version !== 1 || typeof bundle.exported_at !== "string" || !Array.isArray(bundle.processes)) {
      throw new InterfaceError("editor.invalidFile")
    }
    return bundle as GraphBundleInput
  }
  return parsePortableDocument(raw)
}

export function bundleImportBody(raw: string, options: Omit<GraphBundleImportRequest, "document">): string {
  const envelope = JSON.stringify(options)
  return `${envelope.slice(0, -1)},"document":${raw}}`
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
    .map(([name, binding]) => [name, binding.kind === "exclusive_reference"
      ? { ...binding, sources: binding.sources.filter(ref => ref.node_id !== nodeId) } : binding] as const)
  if (node.kind === "evidence_gate" && node.rework?.from_nodes.includes(nodeId)) {
    const from_nodes = node.rework.from_nodes.filter(id => id !== nodeId)
    return { ...node, inputs: Object.fromEntries(inputs), rework: from_nodes.length ? { ...node.rework, from_nodes } : null }
  }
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
  return pruneDisconnectedHandoffs({
    ...definition,
    entry_node_id: definition.entry_node_id === nodeId ? nodes[0].id : definition.entry_node_id,
    nodes: nodes.map(node => withoutNodeReferences(node, nodeId)),
    edges,
    entries: definition.entries.filter(entry => entry.target_node_id !== nodeId),
    artifact_outputs: definition.artifact_outputs.filter(output => output.node_id !== nodeId),
    needs: definition.needs.filter(need => need.node_id !== nodeId && need.source_node_id !== nodeId),
    result_contract,
  })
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
      if ((binding.kind === "reference" && binding.node_id === nodeId) || (binding.kind === "exclusive_reference" && binding.sources.some(ref => ref.node_id === nodeId))) {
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

export type GraphEdit = {
  kind: "remove" | "add" | "connect" | "duplicate" | "transition"
  label: string
  before: AgentGraphDefinitionOutput
  after: AgentGraphDefinitionOutput
  beforeSelection: string
  afterSelection: string
}

/** Collections the three-way merge replaces as a whole; a later change to one cannot be combined with the step. */
const wholeCollectionFields = ["edges", "entries", "artifact_outputs", "needs", "parameters", "starters", "result_contract"] as const

/** Keep later edits through a three-way merge. Never replace a changed block or a reused ID. */
export function replayGraphEdit(
  current: AgentGraphDefinitionOutput,
  edit: GraphEdit,
  direction: "undo" | "redo",
): AgentGraphDefinitionOutput | null {
  const [from, to] = direction === "undo" ? [edit.after, edit.before] : [edit.before, edit.after]
  if (current === from || equal(current, from)) return to
  if (!editSourceIntact(current, from, to)) return null
  const { definition, conflicts } = rebaseGraph(from, current, to)
  if (conflicts.length) return null
  const replayed = { ...definition, nodes: mergeNodeOrder(definition.nodes, current.nodes, to.nodes) }
  return graphReferencesIntact(replayed) ? replayed : null
}

function editSourceIntact(
  current: AgentGraphDefinitionOutput,
  from: AgentGraphDefinitionOutput,
  to: AgentGraphDefinitionOutput,
): boolean {
  for (const field of wholeCollectionFields) {
    if (!equal(from[field], to[field]) && !equal(current[field], from[field])) return false
  }
  const currentNodeIds = new Set(current.nodes.map(node => node.id))
  const fromNodeIds = new Set(from.nodes.map(node => node.id))
  const toNodeIds = new Set(to.nodes.map(node => node.id))
  for (const node of to.nodes) {
    if (!fromNodeIds.has(node.id) && currentNodeIds.has(node.id)) return false
  }
  for (const node of from.nodes) {
    if (toNodeIds.has(node.id)) continue
    const existing = current.nodes.find(item => item.id === node.id)
    if (!existing || !equal(existing, node)) return false
  }
  return true
}

/**
 * The node merge rebuilds the list in the target order, which would move blocks
 * created after the step. Keep the current order of surviving blocks and put a
 * restored block back at its authored index.
 */
function mergeNodeOrder(
  merged: readonly GraphNode[],
  current: readonly GraphNode[],
  target: readonly GraphNode[],
): GraphNode[] {
  const byId = new Map(merged.map(node => [node.id, node]))
  const ordered: GraphNode[] = []
  const placed = new Set<string>()
  for (const node of current) {
    const item = byId.get(node.id)
    if (!item || placed.has(item.id)) continue
    ordered.push(item)
    placed.add(item.id)
  }
  target.forEach((node, index) => {
    const item = byId.get(node.id)
    if (!item || placed.has(item.id)) return
    ordered.splice(Math.min(index, ordered.length), 0, item)
    placed.add(item.id)
  })
  for (const node of merged) if (!placed.has(node.id)) ordered.push(node)
  return ordered
}

/** Unconfigured outcomes are allowed in drafts. Dangling references are not. */
function graphReferencesIntact(definition: AgentGraphDefinitionOutput): boolean {
  if (definition.nodes.length === 0) return false
  const nodeIds = new Set(definition.nodes.map(node => node.id))
  if (nodeIds.size !== definition.nodes.length || !nodeIds.has(definition.entry_node_id)) return false
  const edgeIds = new Set<string>()
  const routes = new Map<string, { ends: number; targets: string[] }>()
  for (const edge of definition.edges) {
    if (edgeIds.has(edge.id)) return false
    edgeIds.add(edge.id)
    if (!nodeIds.has(edge.source_node_id)) return false
    if (edge.target_node_id !== null && !nodeIds.has(edge.target_node_id)) return false
    const key = outcomeKey(edge)
    const route = routes.get(key) ?? { ends: 0, targets: [] }
    if (edge.target_node_id === null) route.ends += 1
    else if (route.targets.includes(edge.target_node_id)) return false
    else route.targets.push(edge.target_node_id)
    routes.set(key, route)
  }
  for (const route of routes.values()) {
    if (route.ends > 1 || (route.ends > 0 && route.targets.length > 0)) return false
  }
  for (const entry of definition.entries) if (!nodeIds.has(entry.target_node_id)) return false
  for (const output of definition.artifact_outputs) if (!nodeIds.has(output.node_id)) return false
  for (const need of definition.needs) {
    if (!nodeIds.has(need.node_id) || !nodeIds.has(need.source_node_id) || need.node_id === need.source_node_id) return false
  }
  for (const node of definition.nodes) {
    for (const binding of Object.values(node.inputs)) {
      if (binding.kind === "reference" && (!nodeIds.has(binding.node_id) || binding.node_id === node.id)) return false
      if (binding.kind === "exclusive_reference" && binding.sources.some(ref => !nodeIds.has(ref.node_id) || ref.node_id === node.id)) return false
    }
    if (node.kind === "evidence_gate" && node.rework?.from_nodes.some(id => !nodeIds.has(id))) return false
  }
  for (const id of definition.result_contract?.terminal_edges ?? []) {
    const edge = definition.edges.find(item => item.id === id)
    if (!edge || edge.target_node_id !== null) return false
  }
  return true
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
