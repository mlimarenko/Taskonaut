import type { AgentGraphDefinitionOutput, GraphPublication, ModelSelectionInput, SubworkflowTerminalMapOutput, TerminalGateDeliveryOutput } from "./generated/api"
import { externalDecision, goalPolicyDeadline } from "./goal-policy"
import { toolLabel } from "./tool-labels"

type GraphNode = AgentGraphDefinitionOutput["nodes"][number]
type AgentNode = Extract<GraphNode, { kind: "agent" }>
type SubworkflowNode = Extract<GraphNode, { kind: "subworkflow" }>
type NodeTool = AgentNode["tools"][number]
// A gate and a Decisions step are authored in the portable JSON document; the
// editor reads their contract but never invents a second creation form.
type SupportedKind = Exclude<GraphNode["kind"], "subworkflow" | "decision" | "evidence_gate">

const maxSubworkflowAttempts = 8
const deliveryOperations = new Set(["gitlab_project", "gitlab_repository_branch", "gitlab_repository_tree", "gitlab_repository_commits", "gitlab_repository_file", "gitlab_create_commit", "gitlab_create_merge_request"])

export const graphToolLabel = (tool: NodeTool) => toolLabel(tool.kind === "builtin" ? tool.name : tool.operation)

export function eligibleDeliveryRevision(item: GraphPublication, grant: string): boolean {
  const graph = item.definition, node = graph.nodes[0]
  if (!grant || graph.nodes.length !== 1 || node?.kind !== "agent" || node.connector_tools_default || node.context || graph.entries.length || graph.parameters.length
    || graph.result_contract || graph.artifact_outputs.length || graph.needs.length
    || graph.edges.some(edge => edge.target_node_id !== null)
    || new Set(graph.edges.map(edge => `${edge.source_node_id}:${edge.on_outcome}`)).size !== graph.edges.length) return false
  return node.tools.every(tool => tool.kind === "builtin" ? tool.name === "submit_acceptance_candidate" : deliveryOperations.has(tool.operation) && tool.grant_id === grant)
    && node.tools.some(tool => tool.kind === "builtin" && tool.name === "submit_acceptance_candidate" && tool.required)
    && ["gitlab_create_commit", "gitlab_create_merge_request"].every(operation => node.tools.some(tool => tool.kind === "connector" && tool.operation === operation && tool.required))
}

export type DeliveryDraft = {
  enabled: boolean; artifact: string; process: string; grant: string; project: string; ref: string; deadline: string
  externalMarker: string; externalApprovers: string; followLatest: boolean
}

export function deliveryDraftValue(
  draft: DeliveryDraft, terminal: boolean, artifacts: readonly string[], grants: readonly string[],
  publications: readonly GraphPublication[], now: number,
): TerminalGateDeliveryOutput | null {
  if (!draft.enabled) return null
  const publication = publications.find(item => `${item.graph.id}:${item.graph.revision}` === draft.process
    && eligibleDeliveryRevision(item, draft.grant))
  if (!terminal || !artifacts.includes(draft.artifact) || !publication || !grants.includes(draft.grant)
    || !/^[1-9][0-9]{0,19}$/.test(draft.project) || !/^\S{1,255}$/.test(draft.ref)) return null
  try {
    const deadline = goalPolicyDeadline(draft.deadline, now)
    if (!deadline) return null
    return {
      artifact_id: draft.artifact, process_id: publication.graph.id, process_revision: draft.followLatest ? 1 : publication.graph.revision, follow_latest: draft.followLatest,
      grant_id: draft.grant, project_id: draft.project, target_ref: draft.ref, deadline,
      external_decision: externalDecision(draft),
    }
  } catch { return null }
}

/** One label source for node kinds in the editor and the run inspector. */
export const nodeKindLabelKeys = {
  agent: "graphs.kindAgent", deterministic: "graphs.deterministic", condition: "graphs.kindCondition",
  workspace: "graphs.kindWorkspace", wait: "graphs.wait", subworkflow: "graphs.kindSubworkflow", decision: "graphs.kindDecision",
  evidence_gate: "graphs.kindEvidenceGate",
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

export type GraphIntegerIssue = "invalid" | "precision" | "bounds" | null

/**
 * A required integer draft commits only inside its declared bounds. An empty
 * draft is not malformed; the editor keeps it pending until the operator types
 * the replacement. Malformed, fractional, unsafe and out-of-range drafts also
 * stay uncommitted instead of restoring the previous value.
 */
export function parseGraphInteger(text: string, min: number, max: number): { value: number | null; issue: GraphIntegerIssue } {
  if (text.trim() === "") return { value: null, issue: null }
  const parsed = parseGraphNumber(text)
  if (parsed.value === null) return { value: null, issue: parsed.error }
  if (!Number.isInteger(parsed.value)) return { value: null, issue: "invalid" }
  if (parsed.value < min || parsed.value > max) return { value: null, issue: "bounds" }
  return { value: parsed.value, issue: null }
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

/** One declared child terminal mapping, distinct from the opaque map value type. */
export function declaredTerminalMap(value: unknown): SubworkflowTerminalMapOutput | null {
  if (!value || typeof value !== "object") return null
  const map = value as Partial<SubworkflowTerminalMapOutput>
  if (map.outcome !== "success" && map.outcome !== "failure") return null
  return {
    outcome: map.outcome,
    outputs: Array.isArray(map.outputs) ? map.outputs : [],
    rework: map.rework === true,
  }
}

/** Repeating is only meaningful with a second attempt, so a single attempt clears it. */
export function setSubworkflowMaxAttempts(node: SubworkflowNode, value: number): SubworkflowNode {
  const max_attempts = Math.min(maxSubworkflowAttempts, Math.max(1, Math.trunc(value)))
  if (max_attempts > 1) return { ...node, max_attempts }
  const terminal_maps: SubworkflowNode["terminal_maps"] = { ...node.terminal_maps }
  for (const [edgeId, value] of Object.entries(terminal_maps)) {
    const map = declaredTerminalMap(value)
    if (map) terminal_maps[edgeId] = { ...map, rework: false }
  }
  return { ...node, max_attempts, terminal_maps }
}

/** Only an authored failure terminal may carry the rework switch. */
export function setSubworkflowTerminalRework(node: SubworkflowNode, edgeId: string, rework: boolean): SubworkflowNode {
  const map = declaredTerminalMap(node.terminal_maps[edgeId])
  if (!map || map.outcome !== "failure" || (rework && node.max_attempts < 2)) return node
  return { ...node, terminal_maps: { ...node.terminal_maps, [edgeId]: { ...map, rework } } }
}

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

/**
 * Moving the primary to the current reserve clears the reserve instead of
 * duplicating an alias the server refuses. Any other reserve choice is retained.
 */
export function setAgentPrimarySelection(node: AgentNode, selection: ModelSelectionInput): { node: AgentNode; clearedFallback: string | null } {
  const fallback = node.fallback_model ?? null
  const clearedFallback = fallback !== null && fallback === selection.model ? fallback : null
  return {
    clearedFallback,
    node: {
      ...node,
      selection: { ...node.selection, ...selection, effort: selection.effort ?? null },
      ...(clearedFallback === null ? {} : { fallback_model: null }),
    },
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

/** Select or clear every tool of one connected instance as one pinned group. */
export function setConnectorGrantTools<T extends GraphNode>(node: T, grantId: string, tools: readonly NodeTool[], selected: boolean): T {
  if (node.kind !== "agent") return node
  const refs = tools.flatMap(tool => tool.kind === "connector" ? [{ ...tool, grant_id: grantId }] : [])
  if (!refs.length) return node
  const refKeys = new Set(refs.map(toolRefKey))
  const operations = new Set(refs.map(ref => ref.operation))
  const retained = node.tools.filter(item => {
    if (refKeys.has(toolRefKey(item))) return false
    if (item.kind !== "connector" || !operations.has(item.operation)) return true
    return item.grant_id != null && item.grant_id !== grantId
  })
  const merged = selected ? [...retained, ...refs] : retained
  const seen = new Set<string>()
  return { ...node, connector_tools_default: false, connector_reads_only: false,
    tools: merged.filter(item => { const key = toolRefKey(item); if (seen.has(key)) return false; seen.add(key); return true }) } as T
}

/** Replace default-all with an explicit snapshot of the connected connector tools. */
export function materializeConnectorTools<T extends GraphNode>(node: T, tools: readonly NodeTool[]): T {
  if (node.kind !== "agent") return node
  const seen = new Set<string>()
  const connectors = tools.filter(tool => tool.kind === "connector").filter(tool => {
    const key = toolRefKey(tool)
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
  return { ...node, connector_tools_default: false, connector_reads_only: false,
    tools: [...node.tools.filter(tool => tool.kind === "builtin"), ...connectors] } as T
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
