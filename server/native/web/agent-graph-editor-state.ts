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
