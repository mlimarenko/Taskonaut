import assert from "node:assert/strict"
import test from "node:test"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { declaredTerminalMap, graphIdentifierPattern, graphToolRows, materializeConnectorTools, parseGraphInteger, setConnectorGrantTools, setConnectorToolsDefault, setSubworkflowMaxAttempts, setSubworkflowTerminalRework, toggleNodeTool, toolRefKey } from "./agent-graph-fields-model.ts"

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

test("selecting an instance pins every one of its tools and keeps builtins", () => {
  const next = setConnectorGrantTools(node({ tools: [builtin, connectorA] }), "grant-alpha", [connectorA, connectorB], true)
  assert.equal(next.connector_tools_default, false)
  assert.deepEqual(next.tools.map(toolRefKey), [
    "builtin:read_file",
    "connector:gitlab.read_file:grant-alpha",
    "connector:gitlab.list_issues:grant-alpha",
  ])
})

test("selecting an instance replaces an unpinned sibling of the same operation", () => {
  const next = setConnectorGrantTools(node({ tools: [builtin, connectorA] }), "grant-alpha", [connectorA], true)
  assert.deepEqual(next.tools.map(toolRefKey), ["builtin:read_file", "connector:gitlab.read_file:grant-alpha"])
})

test("clearing one instance leaves another pinned grant and builtins", () => {
  const next = setConnectorGrantTools(node({ tools: [builtin, pinnedAlpha, pinnedBeta] }), "grant-alpha", [pinnedAlpha], false)
  assert.deepEqual(next.tools.map(toolRefKey), ["builtin:read_file", "connector:gitlab.read_file:grant-beta"])
})

test("materializing default-all keeps builtins and deduplicates connected refs", () => {
  const next = materializeConnectorTools(node({ connector_tools_default: true, tools: [builtin] }), [pinnedAlpha, pinnedAlpha, pinnedBeta])
  assert.equal(next.connector_tools_default, false)
  assert.deepEqual(next.tools.map(toolRefKey), ["builtin:read_file", "connector:gitlab.read_file:grant-alpha", "connector:gitlab.read_file:grant-beta"])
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
