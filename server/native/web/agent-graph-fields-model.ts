import type { AgentGraphDefinitionOutput, ConnectionView, ConnectorToolRefOutput, GraphPublication, ModelSelectionInput, SubworkflowTerminalMapOutput, TerminalGateDeliveryOutput } from "./generated/api"
import { externalDecision, goalPolicyDeadline } from "./goal-policy"
import { toolLabel } from "./tool-labels"
import { acceptsExclusiveInput, graphUsesDag } from "./agent-graph-node-wiring-model"

type GraphNode = AgentGraphDefinitionOutput["nodes"][number]
type AgentNode = Extract<GraphNode, { kind: "agent" }>
type SubworkflowNode = Extract<GraphNode, { kind: "subworkflow" }>
type NodeTool = AgentNode["tools"][number]

export function exclusiveReferenceOptions(definition: AgentGraphDefinitionOutput, consumer: GraphNode) {
  const allowed = !graphUsesDag(definition) && !definition.nodes.some(node => node.kind === "evidence_gate")
    && acceptsExclusiveInput(consumer)
  const nodes = definition.nodes.filter(node => node.id !== consumer.id && node.outputs.some(Boolean)
    && !(node.kind === "subworkflow" && node.fan_out !== null))
  return { allowed, nodes }
}

export function newExclusiveSources(binding: GraphNode["inputs"][string], nodes: readonly GraphNode[]) {
  const first = binding.kind === "reference" ? binding : null
  const candidates = nodes.filter(item => item.id !== first?.node_id)
  return [...(first ? [first] : []), ...candidates.slice(0, first ? 1 : 2).map(item => ({
    kind: "reference" as const, node_id: item.id, field: item.outputs.find(Boolean) ?? "",
  }))]
}
// A gate and a Decisions step are authored in the portable JSON document; the
// editor reads their contract but never invents a second creation form.
type SupportedKind = Exclude<GraphNode["kind"], "subworkflow" | "evidence_gate">

const maxSubworkflowAttempts = 8
const deliveryOperations = new Set(["gitlab_project", "gitlab_repository_branch", "gitlab_repository_tree", "gitlab_repository_commits", "gitlab_repository_file", "gitlab_create_commit", "gitlab_create_merge_request"])

export const graphToolLabel = (tool: NodeTool) => toolLabel(tool.kind === "builtin" ? tool.name : tool.operation)

export function eligibleDeliveryRevision(item: GraphPublication, grant: string): boolean {
  const graph = item.definition, node = graph.nodes[0]
  if (!grant || graph.nodes.length !== 1 || node?.kind !== "agent" || node.connector_tools_default || node.context || graph.entries.length || graph.parameters.length
    || graph.result_contract || graph.artifact_outputs.length || graph.needs.length
    || graph.edges.some(edge => edge.target_node_id !== null)
    || new Set(graph.edges.map(edge => `${edge.source_node_id}:${edge.on_outcome}`)).size !== graph.edges.length) return false
  return node.tools.every(tool => tool.kind === "builtin" ? ["submit_acceptance_candidate", "get_goal", "search_tools"].includes(tool.name) : deliveryOperations.has(tool.operation) && tool.grant_id === grant)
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

/** The embedded executor delivers this same process; the gate keeps no separate target. */
export function embeddedDeliveryDraftValue(
  draft: DeliveryDraft, terminal: boolean, artifacts: readonly string[], grants: readonly string[],
  definition: AgentGraphDefinitionOutput, now: number,
): TerminalGateDeliveryOutput | null {
  if (!draft.enabled) return null
  if (!terminal || !artifacts.includes(draft.artifact) || !grants.includes(draft.grant)) return null
  try {
    const deadline = goalPolicyDeadline(draft.deadline, now)
    if (!deadline) return null
    return {
      artifact_id: draft.artifact, process_id: definition.id, process_revision: 1, follow_latest: true,
      grant_id: draft.grant, project_id: null, target_ref: null, deadline,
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

export const supportedGraphNodeKinds: readonly SupportedKind[] = ["agent", "decision", "deterministic", "workspace", "condition", "wait"]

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
    case "decision":
      return { ...base, kind, selection: { model, effort: null }, instructions: "",
        outcomes: ["yes", "no"], choices: { yes: "", no: "" } }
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
      ...(clearedFallback === null ? {} : { fallback_model: null, fallback_effort: null }),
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

export function connectorInstances(
  grants: readonly ConnectionView[], nodes: readonly GraphNode[], used: readonly NodeTool[],
  catalogs: ReadonlyMap<string, string[] | null>,
) {
  const saved = new Map(used.flatMap(ref => ref.kind === "connector" ? [[toolRefKey(ref), ref] as const] : []))
  const reserved = new Set(nodes.flatMap(node => node.kind === "evidence_gate" && node.delivery ? [node.delivery.grant_id] : []))
  const enabled = grants.filter(grant => grant.enabled)
  const gitlab = enabled.filter(grant => grant.kind === "gitlab")
  const mcpInstances = new Set(enabled.filter(grant => grant.mcp_operation).map(grant => grant.instance_id))
  const libraries = enabled.filter(grant => grant.policy.product?.library_ref && mcpInstances.has(grant.instance_id))
  return enabled.flatMap(grant => {
    if (libraries.includes(grant)) return []
    const sibling = grant.kind === "gitlab" && gitlab.find(other =>
      other.instance_id === grant.instance_id && other.read_only !== grant.read_only)
    if (sibling && (grant.read_only ? !reserved.has(sibling.id) : reserved.has(grant.id))) return []
    const names = grant.mcp_operation ? catalogs.get(grant.id) : undefined
    // Keep each scoped action pinned to its library, even when the same
    // connection also exposes an MCP catalog with token-wide authority.
    const scoped = libraries.filter(item => item.instance_id === grant.instance_id)
    const tools = [grant, ...scoped].flatMap(source => source.agent_operations.flatMap(operation => {
      const ref: ConnectorToolRefOutput = { kind: "connector", operation, grant_id: source.id, required: false }
      if (operation === source.mcp_operation) {
        if (!names?.length) return []
        ref.mcp_tools = names
      } else if (sibling && sibling.agent_operations.includes(operation) && !reserved.has(sibling.id)
        && saved.has(toolRefKey({ ...ref, grant_id: sibling.id })) && !saved.has(toolRefKey(ref))) {
        ref.grant_id = sibling.id
      }
      const current = saved.get(toolRefKey(ref))
      ref.required = current?.required ?? false
      return [ref]
    }).sort((a, b) => graphToolLabel(a).localeCompare(graphToolLabel(b))))
    const rows = tools.flatMap(ref => {
      const current = saved.get(toolRefKey(ref))
      const selected = new Set(current?.mcp_tools ?? (current ? ref.mcp_tools : []))
      const names: (string | undefined)[] = ref.mcp_tools ?? [undefined]
      const library = scoped.find(item => item.id === ref.grant_id)?.policy.product?.library_ref
      return names.map(name => ({ ref, name, library, checked: name === undefined ? !!current : selected.has(name) }))
    })
    const wholeToken = tools.find(ref => {
      const current = saved.get(toolRefKey(ref))
      return ref.mcp_tools && current && !current.mcp_tools
    })
    return [{ grant, tools, rows, wholeToken, loading: !!grant.mcp_operation && names === undefined, failed: names === null }]
  })
}

/** Bulk changes affect the current catalog, not saved names missing from this server version. */
export function setConnectorSelection(node: AgentNode, refs: readonly ConnectorToolRefOutput[], selected: boolean): AgentNode {
  const replacements = new Map(refs.map(ref => [toolRefKey(ref), ref]))
  const operations = new Set(refs.map(ref => ref.operation))
  const retained = node.tools.flatMap<NodeTool>(item => {
    if (item.kind === "builtin") return [item]
    const key = toolRefKey(item)
    const ref = replacements.get(key)
    if (!ref) return item.grant_id || !operations.has(item.operation) ? [item] : []
    if (!ref.mcp_tools) return []
    if (selected) {
      replacements.set(key, item.mcp_tools
        ? { ...item, mcp_tools: [...new Set([...item.mcp_tools, ...ref.mcp_tools])] }
        : item)
      return []
    }
    const visible = new Set(ref.mcp_tools)
    const missing = item.mcp_tools?.filter(name => !visible.has(name))
    return missing?.length ? [{ ...item, mcp_tools: missing }] : []
  })
  // Typed connector tools are deferred. Without search_tools the agent cannot
  // discover a newly selected action. MCP grants expose their own tools/list.
  if (selected && refs.some(ref => !ref.mcp_tools) && !retained.some(item => item.kind === "builtin" && item.name === "search_tools")) {
    retained.push({ kind: "builtin", name: "search_tools", required: false })
  }
  return { ...node, connector_tools_default: false, connector_reads_only: false,
    tools: selected ? [...retained, ...replacements.values()] : retained }
}

export function toggleConnectorRow(node: AgentNode, ref: ConnectorToolRefOutput, name: string | undefined, checked: boolean): AgentNode {
  if (name === undefined) return setConnectorSelection(node, [ref], checked)
  const current = node.tools.find(tool => tool.kind === "connector" && toolRefKey(tool) === toolRefKey(ref))
  const names = new Set(current?.kind === "connector" ? current.mcp_tools ?? ref.mcp_tools : [])
  if (checked) names.add(name); else names.delete(name)
  return toggleNodeTool(node, { ...ref, mcp_tools: [...names] }, names.size > 0)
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
