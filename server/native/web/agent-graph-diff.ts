import type { AgentGraphDefinitionOutput } from "./generated/api"

type GraphNode = AgentGraphDefinitionOutput["nodes"][number]
type GraphEdge = AgentGraphDefinitionOutput["edges"][number]
type GraphNeed = AgentGraphDefinitionOutput["needs"][number]
type GraphArtifact = AgentGraphDefinitionOutput["artifact_outputs"][number]

export type FieldChange = {
  field: string
  before: unknown
  after: unknown
}

export type NodeDiff = {
  id: string
  label: string
  kind: GraphNode["kind"]
  status: "added" | "removed" | "modified"
  changes: FieldChange[]
}

export type EdgeDiff = {
  key: string
  source_node_id: string
  on_outcome: string
  status: "added" | "removed" | "modified"
  beforeTarget: string | null
  afterTarget: string | null
}

export type NamedItemDiff<T> = {
  key: string
  status: "added" | "removed" | "modified"
  before?: T
  after?: T
}

export type GraphDiff = {
  hasChanges: boolean
  metadata: FieldChange[]
  nodes: NodeDiff[]
  edges: EdgeDiff[]
  needs: NamedItemDiff<GraphNeed>[]
  artifact_outputs: NamedItemDiff<GraphArtifact>[]
  summary: {
    metadataChanged: number
    nodesAdded: number
    nodesRemoved: number
    nodesModified: number
    edgesAdded: number
    edgesRemoved: number
    edgesModified: number
    needsChanged: number
    artifactsChanged: number
  }
}

function stableJson(value: unknown): string {
  if (value === undefined) return "undefined"
  if (value === null || typeof value !== "object") return JSON.stringify(value)
  if (Array.isArray(value)) return `[${value.map(stableJson).join(",")}]`
  const entries = Object.entries(value as Record<string, unknown>)
    .filter(([, v]) => v !== undefined)
    .sort(([a], [b]) => a.localeCompare(b))
  return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${stableJson(v)}`).join(",")}}`
}

function equalValue(a: unknown, b: unknown): boolean {
  return stableJson(a) === stableJson(b)
}

function fieldOf(node: GraphNode, key: string): unknown {
  return (node as Record<string, unknown>)[key]
}

const NODE_FIELDS: readonly string[] = [
  "kind",
  "label",
  "selection",
  "fallback_model",
  "escalation",
  "instructions",
  "tools",
  "outcomes",
  "choices",
  "predicate",
  "inputs",
  "outputs",
  "connector_tools_default",
  "connector_reads_only",
  "limits",
]

const METADATA_FIELDS: readonly (keyof AgentGraphDefinitionOutput)[] = [
  "name",
  "entry_node_id",
  "system_policy",
  "allow_entry_override",
  "require_youtrack_issue",
  "internal",
  "retired",
  "limits",
  "result_contract",
  "connector_retry",
]

function diffMetadata(before: AgentGraphDefinitionOutput, after: AgentGraphDefinitionOutput): FieldChange[] {
  const changes: FieldChange[] = []
  for (const field of METADATA_FIELDS) {
    const left = before[field]
    const right = after[field]
    if (!equalValue(left, right)) {
      changes.push({ field, before: left, after: right })
    }
  }
  return changes
}

function diffNodes(before: readonly GraphNode[], after: readonly GraphNode[]): NodeDiff[] {
  const leftMap = new Map(before.map(node => [node.id, node]))
  const rightMap = new Map(after.map(node => [node.id, node]))
  const ids = new Set([...leftMap.keys(), ...rightMap.keys()])
  const result: NodeDiff[] = []

  for (const id of [...ids].sort((a, b) => a.localeCompare(b))) {
    const left = leftMap.get(id)
    const right = rightMap.get(id)
    if (!left && right) {
      result.push({ id, label: right.label, kind: right.kind, status: "added", changes: [] })
      continue
    }
    if (left && !right) {
      result.push({ id, label: left.label, kind: left.kind, status: "removed", changes: [] })
      continue
    }
    if (!left || !right) continue
    const changes: FieldChange[] = []
    for (const field of NODE_FIELDS) {
      const lv = fieldOf(left, field)
      const rv = fieldOf(right, field)
      if (!equalValue(lv, rv)) {
        changes.push({ field, before: lv, after: rv })
      }
    }
    if (changes.length > 0) {
      result.push({ id, label: right.label, kind: right.kind, status: "modified", changes })
    }
  }
  return result
}

function edgeKey(edge: GraphEdge): string {
  return `${edge.source_node_id}::${edge.on_outcome}`
}

function diffEdges(before: readonly GraphEdge[], after: readonly GraphEdge[]): EdgeDiff[] {
  const leftMap = new Map(before.map(edge => [edgeKey(edge), edge]))
  const rightMap = new Map(after.map(edge => [edgeKey(edge), edge]))
  const keys = new Set([...leftMap.keys(), ...rightMap.keys()])
  const result: EdgeDiff[] = []

  for (const key of [...keys].sort((a, b) => a.localeCompare(b))) {
    const left = leftMap.get(key)
    const right = rightMap.get(key)
    if (!left && right) {
      result.push({
        key,
        source_node_id: right.source_node_id,
        on_outcome: right.on_outcome,
        status: "added",
        beforeTarget: null,
        afterTarget: right.target_node_id ?? null,
      })
      continue
    }
    if (left && !right) {
      result.push({
        key,
        source_node_id: left.source_node_id,
        on_outcome: left.on_outcome,
        status: "removed",
        beforeTarget: left.target_node_id ?? null,
        afterTarget: null,
      })
      continue
    }
    if (!left || !right) continue
    const bt = left.target_node_id ?? null
    const at = right.target_node_id ?? null
    if (bt !== at) {
      result.push({
        key,
        source_node_id: right.source_node_id,
        on_outcome: right.on_outcome,
        status: "modified",
        beforeTarget: bt,
        afterTarget: at,
      })
    }
  }
  return result
}

function needKey(need: GraphNeed): string {
  const record = need as Record<string, unknown>
  return String(record.id ?? record.name ?? record.kind ?? stableJson(need))
}

function artifactKey(item: GraphArtifact): string {
  const record = item as Record<string, unknown>
  return String(record.id ?? record.name ?? stableJson(item))
}

function diffNamedList<T>(
  before: readonly T[],
  after: readonly T[],
  keyFn: (item: T) => string,
): NamedItemDiff<T>[] {
  const leftMap = new Map(before.map(item => [keyFn(item), item]))
  const rightMap = new Map(after.map(item => [keyFn(item), item]))
  const keys = new Set([...leftMap.keys(), ...rightMap.keys()])
  const result: NamedItemDiff<T>[] = []
  for (const key of [...keys].sort((a, b) => a.localeCompare(b))) {
    const left = leftMap.get(key)
    const right = rightMap.get(key)
    if (!left && right) result.push({ key, status: "added", after: right })
    else if (left && !right) result.push({ key, status: "removed", before: left })
    else if (left && right && !equalValue(left, right)) {
      result.push({ key, status: "modified", before: left, after: right })
    }
  }
  return result
}

/** Pure structural diff between two graph definitions (e.g. historical revision vs current draft). */
export function diffAgentGraphs(
  before: AgentGraphDefinitionOutput,
  after: AgentGraphDefinitionOutput,
): GraphDiff {
  const metadata = diffMetadata(before, after)
  const nodes = diffNodes(before.nodes, after.nodes)
  const edges = diffEdges(before.edges, after.edges)
  const needs = diffNamedList(before.needs ?? [], after.needs ?? [], needKey)
  const artifact_outputs = diffNamedList(
    before.artifact_outputs ?? [],
    after.artifact_outputs ?? [],
    artifactKey,
  )
  const summary = {
    metadataChanged: metadata.length,
    nodesAdded: nodes.filter(n => n.status === "added").length,
    nodesRemoved: nodes.filter(n => n.status === "removed").length,
    nodesModified: nodes.filter(n => n.status === "modified").length,
    edgesAdded: edges.filter(e => e.status === "added").length,
    edgesRemoved: edges.filter(e => e.status === "removed").length,
    edgesModified: edges.filter(e => e.status === "modified").length,
    needsChanged: needs.length,
    artifactsChanged: artifact_outputs.length,
  }
  const hasChanges = (
    metadata.length > 0
    || nodes.length > 0
    || edges.length > 0
    || needs.length > 0
    || artifact_outputs.length > 0
  )
  return { hasChanges, metadata, nodes, edges, needs, artifact_outputs, summary }
}
