import type { AgentGraphDefinitionOutput } from "./generated/api"

type GraphNode = AgentGraphDefinitionOutput["nodes"][number]
type AgentNode = Extract<GraphNode, { kind: "agent" }>
type NodeTool = AgentNode["tools"][number]
type SupportedKind = Exclude<GraphNode["kind"], "subworkflow">

/** One label source for node kinds in the editor and the run inspector. */
export const nodeKindLabelKeys = {
  agent: "graphs.kindAgent", deterministic: "graphs.deterministic", condition: "graphs.kindCondition",
  workspace: "graphs.kindWorkspace", wait: "graphs.wait", subworkflow: "graphs.kindSubworkflow",
} as const

export function updatePendingFields(current: ReadonlyMap<string, string>, key: string, fieldId: string, pending: boolean): Map<string, string> {
  const next = new Map(current)
  if (pending) next.set(key, fieldId)
  else next.delete(key)
  return next
}

export function renameGraphInput(inputs: GraphNode["inputs"], from: string, to: string): GraphNode["inputs"] {
  if (!Object.hasOwn(inputs, from) || !to || (to !== from && Object.hasOwn(inputs, to))) return inputs
  if (to === from) return inputs
  const next = { ...inputs, [to]: inputs[from] }
  delete next[from]
  return next
}

export function isSafeGraphNumber(value: number): boolean {
  return Number.isFinite(value) && (!Number.isInteger(value) || Number.isSafeInteger(value))
}

export function parseGraphNumber(text: string): { value: number; error: null } | { value: null; error: "invalid" | "precision" } {
  if (!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(text)) return { value: null, error: "invalid" }
  const value = Number(text)
  return isSafeGraphNumber(value) ? { value, error: null } : { value: null, error: "precision" }
}

export function compoundLiteralError(value: unknown): "invalid" | "precision" | null {
  if (value === null || typeof value !== "object") return "invalid"
  const pending: Array<{ value: unknown; depth: number }> = [{ value, depth: 0 }]
  let count = 0
  while (pending.length) {
    const item = pending.pop()
    if (!item || ++count > 10000 || item.depth > 32) return "invalid"
    if (typeof item.value === "number" && !isSafeGraphNumber(item.value)) return "precision"
    if (typeof item.value === "string" && item.value.length > 65536) return "invalid"
    if (item.value && typeof item.value === "object") {
      for (const [key, value] of Object.entries(item.value)) {
        if (key.length > 65536) return "invalid"
        pending.push({ value, depth: item.depth + 1 })
      }
    }
  }
  return null
}

export const supportedGraphNodeKinds: readonly SupportedKind[] = ["agent", "deterministic", "workspace", "condition", "wait"]

/**
 * The graph id and outcome name contract from the API schema, written for an
 * HTML `pattern` attribute. Browsers compile that attribute with the `v` flag,
 * which requires the hyphen inside a character class to be escaped.
 */
export const graphIdentifierPattern = "[a-z][a-z0-9_\\-]{0,63}"

export function createGraphNode(kind: SupportedKind, id: string, model: string): GraphNode {
  const base = {
    id, label: id, inputs: {}, outputs: [],
    limits: { visits: 16, inference_requests: 32, deadline_seconds: 900 },
  }
  switch (kind) {
    case "agent":
      return { ...base, kind, outcomes: ["done"], selection: { model, effort: null }, instructions: "", tools: [], context: null, connector_tools_default: false, connector_reads_only: false }
    case "deterministic":
      return { ...base, kind, outcomes: ["success"], operation: "", grant_id: "", success_outcome: "success", error_outcome: null }
    case "workspace":
      return { ...base, kind, outcomes: ["success", "failure", "timeout", "output_limit"],
        operation: "workspace_command", remote_inference: false,
        workspace: { runner_id: "", storage_id: "", image: "", source_sha: "", helpers_sha256: "", scope: { actor_id: "", workspace_key: "" } },
        command: { argv: [""], cwd: ".", timeout_seconds: 60, max_output_bytes: 65536 },
        success_outcome: "success", failure_outcome: "failure", timeout_outcome: "timeout", output_limit_outcome: "output_limit" }
    case "condition":
      return { ...base, kind, outcomes: ["true", "false", "missing", "error"], predicate: "",
        true_outcome: "true", false_outcome: "false", missing_outcome: "missing", error_outcome: "error" }
    case "wait":
      return { ...base, kind, outcomes: ["satisfied", "timeout", "unavailable"], wait: { kind: "timer", duration_seconds: 1 },
        timeout_seconds: 60, reason: "", satisfied_outcome: "satisfied", timeout_outcome: "timeout", unavailable_outcome: "unavailable" }
  }
}

/** One key for a builtin or connector reference, shared by the editor and the helpers. */
export function toolRefKey(tool: NodeTool): string {
  if (tool.kind === "builtin") return `builtin:${tool.name}`
  return tool.grant_id ? `connector:${tool.operation}:${tool.grant_id}` : `connector:${tool.operation}`
}

/**
 * Catalog rows plus the refs this node already holds. A used connector
 * operation hides its catalog row, so the operator never sees an unpinned
 * sibling beside a bound ref of the same operation.
 */
export function graphToolRows<T extends NodeTool>(tools: readonly T[], used: readonly T[]): T[] {
  const usedConnectorOperations = new Set(used.flatMap(tool => tool.kind === "connector" ? [tool.operation] : []))
  return [
    ...tools.filter(tool => !used.some(item => toolRefKey(item) === toolRefKey(tool))
      && !(tool.kind === "connector" && usedConnectorOperations.has(tool.operation))),
    ...used,
  ]
}

/** Rebinding a selected connector ref moves its exact grant without renaming the operation. */
export function setNodeToolGrant<T extends GraphNode>(node: T, tool: NodeTool, grantId: string | null): T {
  if (node.kind !== "agent" || tool.kind !== "connector") return node
  const previous = toolRefKey(tool)
  if (!node.tools.some(item => toolRefKey(item) === previous)) return node
  const bound: Record<string, unknown> = { ...tool, grant_id: grantId }
  const next = bound as NodeTool
  const nextKey = toolRefKey(next)
  if (nextKey === previous) return node
  const seen = new Set<string>()
  return { ...node, tools: node.tools.map(item => toolRefKey(item) === previous ? next : item)
    .filter(item => { const key = toolRefKey(item); if (seen.has(key)) return false; seen.add(key); return true }) } as T
}

/** The all-connector switch and explicit connector refs are one contract: never both. */
export function setConnectorToolsDefault<T extends GraphNode>(node: T, value: boolean): T {
  if (node.kind !== "agent") return node
  return { ...node, connector_tools_default: value, connector_reads_only: value && node.connector_reads_only === true, tools: node.tools.filter(tool => tool.kind !== "connector") } as T
}

/** Selecting a connector tool under the all switch narrows atomically to an explicit subset. */
export function toggleNodeTool<T extends GraphNode>(node: T, tool: NodeTool, selected: boolean): T {
  if (node.kind !== "agent") return node
  const key = toolRefKey(tool)
  if (tool.kind === "builtin") {
    return { ...node, tools: selected ? [...node.tools.filter(item => toolRefKey(item) !== key), tool] : node.tools.filter(item => toolRefKey(item) !== key) } as T
  }
  if (node.connector_tools_default === true) {
    return { ...node, connector_tools_default: false, connector_reads_only: false, tools: selected
      ? [...node.tools.filter(item => item.kind !== "connector"), tool]
      : node.tools.filter(item => item.kind !== "connector") } as T
  }
  return { ...node, tools: selected ? [...node.tools.filter(item => toolRefKey(item) !== key), tool] : node.tools.filter(item => toolRefKey(item) !== key) } as T
}
