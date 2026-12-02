import assert from "node:assert/strict"
import test from "node:test"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { graphIdentifierPattern, graphToolRows, setConnectorToolsDefault, toggleNodeTool, toolRefKey } from "./agent-graph-fields-model.ts"

type Node = Extract<AgentGraphDefinitionOutput["nodes"][number], { kind: "agent" }>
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

test("the all-connector switch drops explicit connector refs", () => {
  const next = setConnectorToolsDefault(node({ tools: [builtin, connectorA] }), true)
  assert.equal(next.connector_tools_default, true)
  assert.deepEqual(next.tools, [builtin])
})

test("leaving the all-connector switch keeps builtins and no stale connector refs", () => {
  const next = setConnectorToolsDefault(node({ connector_tools_default: true, tools: [builtin] }), false)
  assert.equal(next.connector_tools_default, false)
  assert.deepEqual(next.tools, [builtin])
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

const pinnedAlpha: Tool = { kind: "connector", operation: "gitlab.read_file", grant_id: "grant-alpha", required: false }
const pinnedBeta: Tool = { kind: "connector", operation: "gitlab.read_file", grant_id: "grant-beta", required: false }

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
