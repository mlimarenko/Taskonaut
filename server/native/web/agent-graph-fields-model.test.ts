import assert from "node:assert/strict"
import test from "node:test"
import type { AgentGraphDefinitionOutput, ConnectionView, ConnectorToolRefOutput } from "./generated/api"
import { connectorInstances, declaredTerminalMap, exclusiveReferenceOptions, graphIdentifierPattern, graphToolRows, newExclusiveSources, parseGraphInteger, setConnectorSelection, setSubworkflowMaxAttempts, setSubworkflowTerminalRework, toggleConnectorRow, toggleNodeTool, toolRefKey } from "./agent-graph-fields-model.ts"
import { PROCESS_STARTER_TEMPLATES } from "./agent-graph-templates.ts"

type Node = Extract<AgentGraphDefinitionOutput["nodes"][number], { kind: "agent" }>
type Subflow = Extract<AgentGraphDefinitionOutput["nodes"][number], { kind: "subworkflow" }>
type Tool = Node["tools"][number]

const builtin: Tool = { kind: "builtin", name: "read_file", required: false }
const connectorA: Tool = { kind: "connector", operation: "gitlab.read_file", grant_id: null, required: false }
const connectorB: Tool = { kind: "connector", operation: "gitlab.list_issues", grant_id: null, required: false }

function node(overrides: Partial<Node> = {}): Node {
  return {
    id: "entry", kind: "agent", label: "Entry", inputs: {}, outputs: [], outcomes: ["done"],
    limits: { visits: 1, inference_requests: 1, deadline_seconds: 60 },
    selection: { model: "deepseek", effort: null }, instructions: "", tools: [builtin],
    context: null, connector_tools_default: false, connector_reads_only: false, ...overrides,
  }
}

function subflow(overrides: Partial<Subflow> = {}): Subflow {
  return {
    id: "fan", kind: "subworkflow", label: "Fan", inputs: {}, outputs: ["results"],
    outcomes: ["done", "failed"], limits: { visits: 8, inference_requests: 8, deadline_seconds: 600 },
    graph_id: "child", revision: 1, fan_out: null, on_error: "collect", workspace: "none",
    success_outcome: "done", failure_outcome: "failed", max_attempts: 2,
    terminal_maps: {
      finish: { outcome: "success", outputs: ["draft"], rework: false },
      stop: { outcome: "failure", outputs: ["draft"], rework: false },
    },
    ...overrides,
  }
}

test("exclusive choices follow serial executor and exclude invalid providers and consumers", () => {
  const graph = PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", () => "edge")
  const consumer = node({ id: "consumer" })
  const valid = node({ id: "valid", outputs: ["result"] })
  const empty = node({ id: "empty" })
  const fan = subflow({ fan_out: { item_key: "item", index_key: null, max_concurrency: 1 } as NonNullable<Subflow["fan_out"]> })
  const serial = { ...graph, nodes: [consumer, valid, empty, fan], edges: [], needs: [], artifact_outputs: [] }
  assert.deepEqual(exclusiveReferenceOptions(serial, consumer), { allowed: true, nodes: [valid] })
  assert.equal(exclusiveReferenceOptions(serial, fan).allowed, false)
  assert.equal(exclusiveReferenceOptions({ ...serial, artifact_outputs: [{ id: "out", node_id: valid.id, name: "out", type: "text" }] }, consumer).allowed, false)
  assert.equal(exclusiveReferenceOptions({ ...serial, needs: [{ node_id: consumer.id, source_node_id: valid.id, artifact_ids: [] }] }, consumer).allowed, false)
  const edge = { id: "a", source_node_id: valid.id, target_node_id: consumer.id, on_outcome: "done" }
  assert.equal(exclusiveReferenceOptions({ ...serial, edges: [edge, { ...edge, id: "b" }] }, consumer).allowed, false)
})

test("conversion retains the existing reference and field, including a missing provider", () => {
  const original = { kind: "reference" as const, node_id: "missing", field: "selected" }
  const other = node({ id: "other", outputs: ["output"] })
  assert.deepEqual(newExclusiveSources(original, [other]), [original, { kind: "reference", node_id: "other", field: "output" }])
})

function grant(id: string, kind: string, agent_operations: string[], instance_id = id, read_only = false): ConnectionView {
  return { id, kind, instance_id, read_only, name: id, agent_operations, available_operations: agent_operations,
    mcp_operation: agent_operations.find(name => name.endsWith("_mcp")) ?? null,
    enabled: true, owner_id: "", shared: true, revision: 1, source: "product", supports_youtrack_issue_scope: false,
    policy: { allowed_tools: null, excluded_tools: [], allowed_effects: null, browser_only: false, require_approval: false, product: null } }
}

test("leaving the all-connector switch keeps builtins and no stale connector refs", () => {
  const next = setConnectorSelection(node({ connector_tools_default: true, tools: [builtin] }), [], false)
  assert.equal(next.connector_tools_default, false)
  assert.deepEqual(next.tools, [builtin])
})

test("selecting deferred tools preserves builtins and includes search once", () => {
  const [instance] = connectorInstances([grant("grant-alpha", "gitlab", ["gitlab.read_file", "gitlab.list_issues"])], [], [], new Map())
  const next = setConnectorSelection(node({ tools: [builtin, connectorA] }), instance.tools, true)
  assert.equal(next.connector_tools_default, false)
  assert.deepEqual(next.tools.map(toolRefKey).sort(), [
    "builtin:read_file",
    "builtin:search_tools",
    "connector:gitlab.list_issues:grant-alpha",
    "connector:gitlab.read_file:grant-alpha",
  ])
  assert.deepEqual(setConnectorSelection(next, instance.tools, true), next)
})

test("selecting an instance replaces an unpinned sibling of the same operation", () => {
  const next = setConnectorSelection(node({ tools: [builtin, connectorA] }), [pinnedAlpha], true)
  assert.deepEqual(next.tools.map(toolRefKey), ["builtin:read_file", "builtin:search_tools", "connector:gitlab.read_file:grant-alpha"])
})

test("clearing one instance leaves another pinned grant and builtins", () => {
  const next = setConnectorSelection(node({ tools: [builtin, pinnedAlpha, pinnedBeta] }), [pinnedAlpha], false)
  assert.deepEqual(next.tools.map(toolRefKey), ["builtin:read_file", "connector:gitlab.read_file:grant-beta"])
})

test("materializing default-all keeps builtins and deduplicates connected refs", () => {
  const next = setConnectorSelection(node({ connector_tools_default: true, tools: [builtin] }), [pinnedAlpha, pinnedAlpha, pinnedBeta], true)
  assert.equal(next.connector_tools_default, false)
  assert.deepEqual(next.tools.map(toolRefKey), ["builtin:read_file", "builtin:search_tools", "connector:gitlab.read_file:grant-alpha", "connector:gitlab.read_file:grant-beta"])
})

test("selecting a connector tool under default-all narrows to an explicit subset", () => {
  const next = toggleNodeTool(node({ connector_tools_default: true, tools: [builtin] }), connectorA, true)
  assert.equal(next.connector_tools_default, false, "a contradictory flag plus explicit refs must not survive")
  assert.deepEqual(next.tools, [builtin, connectorA])
})

test("a contradictory node is normalized instead of serialized", () => {
  const contradictory = node({ connector_tools_default: true, tools: [builtin, connectorA] })
  const next = toggleNodeTool(contradictory, connectorA, false)
  assert.equal(next.connector_tools_default, false)
  assert.deepEqual(next.tools, [builtin])
})

test("builtin checkboxes stay editable and never touch the connector switch", () => {
  const selected = toggleNodeTool(node(), builtin, true)
  assert.deepEqual(selected.tools.map(tool => tool.kind), ["builtin"])
  assert.equal(selected.connector_tools_default, false)
  const removed = toggleNodeTool(node({ tools: [builtin, connectorA] }), builtin, false)
  assert.deepEqual(removed.tools, [connectorA])
  assert.equal(removed.connector_tools_default, false)
})

test("an unavailable historical connector ref can still be removed", () => {
  const historical: Tool = { kind: "connector", operation: "gitlab.retired_op", grant_id: null, required: false }
  const next = toggleNodeTool(node({ tools: [builtin, historical] }), historical, false)
  assert.deepEqual(next.tools, [builtin])
})

const pinnedAlpha: ConnectorToolRefOutput = { kind: "connector", operation: "gitlab.read_file", grant_id: "grant-alpha", required: false }
const pinnedBeta: ConnectorToolRefOutput = { kind: "connector", operation: "gitlab.read_file", grant_id: "grant-beta", required: false }

test("the picker keeps distinct grants, merges the GitLab projection and preserves saved pins", () => {
  const catalog = [
    grant("write", "gitlab", ["gitlab_projects", "gitlab_create_commit"], "gitlab"),
    grant("projection", "gitlab", ["gitlab_projects"], "gitlab", true),
    grant("sonar", "sonarqube", ["sonarqube_project_status"], "sonar", true),
    grant("docs", "ironrag", ["ironrag_search_documents", "ironrag_read_document", "ironrag_read_text_revision"]),
    ...Array.from({ length: 10 }, (_, i) => grant(`p${i}`, "piping", ["piping_mcp"])),
  ]
  const saved: Tool = { kind: "connector", operation: "gitlab_projects", grant_id: "projection", required: true }
  const instances = connectorInstances(catalog, [], [saved], new Map([["p0", null]]))
  assert.equal(instances.length, 13)
  assert.deepEqual(instances[0].rows.find(item => item.checked)?.ref, saved)
  assert.equal(instances[0].tools.find(item => item.operation === "gitlab_create_commit")?.grant_id, "write")
  assert.equal(instances[2].rows.length, 3)
  assert.equal(instances[3].failed, true)
  assert.equal(instances[3].tools.length, 0)
  const gate = { kind: "evidence_gate", delivery: { grant_id: "write" } } as AgentGraphDefinitionOutput["nodes"][number]
  assert.deepEqual(connectorInstances(catalog, [gate], [saved], new Map())[0].tools, [saved])
})

test("MCP selection round trips per grant, excludes later names and removes the last unchecked binding", () => {
  const grants = ["one", "two"].map(id => grant(id, "piping", ["piping_mcp"]))
  const catalogs = new Map(grants.map(({ id }) => [id, ["inventory.list", "jobs.run"]]))
  const [first, second] = connectorInstances(grants, [], [], catalogs)
  const all = setConnectorSelection(node(), [...first.tools, ...second.tools], true)
  const partial = toggleConnectorRow(all, first.tools[0], "jobs.run", false)
  const restored = JSON.parse(JSON.stringify(partial)) as Node
  catalogs.set("one", ["inventory.list", "jobs.run", "later"])
  const reopened = connectorInstances(grants, [], restored.tools, catalogs)
  assert.deepEqual(reopened.map(item => item.rows.map(row => row.checked)), [[true, false, false], [true, true]])
  const cleared = toggleConnectorRow(restored, reopened[0].tools[0], "inventory.list", false)
  assert.deepEqual(cleared.tools, [builtin, ...second.tools])
})

test("Toolbox tools are pinned to their named connection", () => {
  const source = grant("source", "toolbox", ["toolbox_mcp"])
  const [instance] = connectorInstances([source], [], [], new Map([[source.id, ["find_orders", "customers"]]]))
  const selected = toggleConnectorRow(node(), instance.tools[0], "find_orders", true)
  assert.deepEqual(selected.tools.at(-1), { kind: "connector", operation: "toolbox_mcp", grant_id: "source", required: false, mcp_tools: ["find_orders"] })
  const [reopened] = connectorInstances([source], [], selected.tools, new Map([[source.id, ["find_orders", "customers"]]]))
  assert.deepEqual(reopened.rows.map(row => row.checked), [true, false])
})

test("bulk selection changes only listed names and leaves earlier whole-token grants alone", () => {
  const grants = ["one", "two"].map(id => grant(id, "piping", ["piping_mcp"]))
  const catalogs = new Map(grants.map(({ id }) => [id, ["new"]]))
  const previous = node({ tools: [
    { kind: "connector", operation: "piping_mcp", grant_id: "one", required: true, mcp_tools: ["missing"] },
    { kind: "connector", operation: "piping_mcp", grant_id: "two", required: false },
  ] })
  const [first, second] = connectorInstances(grants, [], previous.tools, catalogs)
  const all = setConnectorSelection(previous, [...first.tools, ...second.tools], true)
  assert.deepEqual(all.tools, [{ ...previous.tools[0], mcp_tools: ["missing", "new"] }, previous.tools[1]])
  assert.deepEqual(setConnectorSelection(all, first.tools, false).tools, previous.tools)
  assert.equal(first.wholeToken, undefined)
  assert.deepEqual(toggleNodeTool(all, second.wholeToken!, true).tools[1], { ...previous.tools[1], mcp_tools: ["new"] })
  assert.deepEqual(toggleConnectorRow(previous, first.tools[0], "missing", false).tools, [previous.tools[1]])
})

test("a token's discovered tools and scoped actions share one instance but never a grant", () => {
  const token = grant("token", "ironrag", ["ironrag_mcp"], "docs")
  const library = grant("docs", "ironrag", ["ironrag_read_document"])
  library.policy.product = { library_ref: "team/docs" }
  const current: Tool = { kind: "connector", operation: "ironrag_read_document", grant_id: library.id, required: true }
  const catalogs = new Map([[token.id, ["read_document", "server_specific"]]])
  const instances = connectorInstances([library, token], [], [current], catalogs)
  assert.equal(instances.length, 1)
  const [read, specific, scoped] = instances[0].rows
  assert.deepEqual(scoped.ref, current)
  assert.equal(scoped.library, "team/docs")
  assert.deepEqual([read.checked, specific.checked, scoped.checked], [false, false, true])
  const selected = toggleConnectorRow(node({ tools: [current] }), specific.ref, specific.name, true)
  assert.deepEqual(selected.tools, [current, { ...specific.ref, grant_id: token.id, mcp_tools: ["server_specific"] }])
  const [unavailable] = connectorInstances([library, token], [], selected.tools, new Map([[token.id, null]]))
  assert.equal(unavailable.failed, true)
  assert.deepEqual(unavailable.tools, [current])
})

test("two pinned refs of one operation are distinct keys", () => {
  assert.notEqual(toolRefKey(pinnedAlpha), toolRefKey(pinnedBeta))
})

test("an unbound ref keeps its existing key", () => {
  assert.equal(toolRefKey(connectorA), "connector:gitlab.read_file")
})

test("toggling one pinned ref leaves the sibling", () => {
  const next = toggleNodeTool(node({ tools: [builtin, pinnedAlpha, pinnedBeta] }), pinnedAlpha, false)
  assert.deepEqual(next.tools, [builtin, pinnedBeta])
})

test("a bound ref can be removed", () => {
  const next = toggleNodeTool(node({ tools: [builtin, pinnedAlpha] }), pinnedAlpha, false)
  assert.deepEqual(next.tools, [builtin])
})

test("a bound connector ref hides its catalog row", () => {
  const rows = graphToolRows([builtin, connectorA], [pinnedAlpha])
  assert.deepEqual(rows.map(toolRefKey), [toolRefKey(builtin), toolRefKey(pinnedAlpha)])
})

test("an unbound catalog row appears once when no ref uses it", () => {
  const rows = graphToolRows([builtin, connectorA], [builtin])
  assert.deepEqual(rows.map(toolRefKey), [toolRefKey(connectorA), toolRefKey(builtin)])
})

test("two pinned refs of one operation keep both rows and no catalog row", () => {
  const rows = graphToolRows([connectorA], [pinnedAlpha, pinnedBeta])
  assert.deepEqual(rows.map(toolRefKey), [toolRefKey(pinnedAlpha), toolRefKey(pinnedBeta)])
})

test("the graph identifier pattern compiles under the browser v flag", () => {
  const pattern = new RegExp(`^(?:${graphIdentifierPattern})$`, "v")
  for (const value of ["foo", "foo-bar", "foo_bar1"]) assert.equal(pattern.test(value), true, value)
  for (const value of ["Foo", "1foo", "foo bar", "a".repeat(65)]) assert.equal(pattern.test(value), false, value)
})

test("subworkflow attempts stay inside the declared bound", () => {
  assert.equal(setSubworkflowMaxAttempts(subflow(), 3).max_attempts, 3)
  assert.equal(setSubworkflowMaxAttempts(subflow(), 0).max_attempts, 1)
  assert.equal(setSubworkflowMaxAttempts(subflow(), 99).max_attempts, 8)
  assert.equal(setSubworkflowMaxAttempts(subflow(), 2.9).max_attempts, 2)
})

test("a single attempt clears authored rework only on failure terminals", () => {
  const next = setSubworkflowMaxAttempts(subflow({
    terminal_maps: {
      finish: { outcome: "success", outputs: [], rework: false },
      stop: { outcome: "failure", outputs: [], rework: true },
    },
  }), 1)
  assert.equal(next.max_attempts, 1)
  assert.equal(declaredTerminalMap(next.terminal_maps.stop)?.rework, false)
  assert.equal(declaredTerminalMap(next.terminal_maps.finish)?.outcome, "success")
})

test("a cleared integer draft stays empty and the retyped number replaces the old value", () => {
  let text = "130"
  let committed = 130
  let pending = false
  const type = (next: string) => {
    text = next
    const parsed = parseGraphInteger(next, 1, 86400)
    pending = parsed.value === null
    if (parsed.value !== null) committed = parsed.value
    return parsed
  }
  // Ctrl+A, Backspace must not restore 130 and must not be saved as a number.
  assert.deepEqual(type(""), { value: null, issue: null })
  assert.equal(text, "")
  assert.equal(committed, 130)
  assert.equal(pending, true)
  // Typing 3 then 0 replaces the cleared draft instead of appending to 130.
  assert.deepEqual(type("3"), { value: 3, issue: null })
  assert.equal(pending, false)
  assert.deepEqual(type("30"), { value: 30, issue: null })
  assert.equal(text, "30")
  assert.equal(committed, 30)
  assert.equal(pending, false)
})

test("an integer draft commits only inside its bounds and never guesses a fallback", () => {
  assert.deepEqual(parseGraphInteger("1", 1, 86400), { value: 1, issue: null })
  assert.deepEqual(parseGraphInteger("86400", 1, 86400), { value: 86400, issue: null })
  assert.deepEqual(parseGraphInteger("0", 1, 86400), { value: null, issue: "bounds" })
  assert.deepEqual(parseGraphInteger("86401", 1, 86400), { value: null, issue: "bounds" })
  assert.deepEqual(parseGraphInteger("1.5", 1, 10), { value: null, issue: "invalid" })
  assert.deepEqual(parseGraphInteger("9007199254740993", 1, Number.MAX_SAFE_INTEGER), { value: null, issue: "precision" })
})

test("rework is only selectable on a failure terminal with a second attempt", () => {
  const enabled = setSubworkflowTerminalRework(subflow(), "stop", true)
  assert.equal(declaredTerminalMap(enabled.terminal_maps.stop)?.rework, true)
  assert.equal(declaredTerminalMap(setSubworkflowTerminalRework(subflow(), "finish", true).terminal_maps.finish)?.rework, false, "a success terminal never gains rework")
  assert.equal(setSubworkflowTerminalRework(subflow({ max_attempts: 1 }), "stop", true).max_attempts, 1)
  assert.equal(declaredTerminalMap(setSubworkflowTerminalRework(subflow({ max_attempts: 1 }), "stop", true).terminal_maps.stop)?.rework, false)
  assert.equal(declaredTerminalMap({ outcome: "opaque" }), null)
})
