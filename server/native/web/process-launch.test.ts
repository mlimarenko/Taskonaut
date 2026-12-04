import { strict as assert } from "node:assert"
import { test } from "node:test"
import { activeProcessConnections, homeSubmission, messageLaunchFields, parseLaunchParameters, processConnectionsReady } from "./process-launch-state"
import type { GraphParameterOutput } from "./generated/api"
import { visibleGraphReference } from "./agent-graph-selection-state"

const declarations: GraphParameterOutput[] = [
  { key: "count", label: "Count", type: "integer", required: true, default: null, choices: [1, 2] },
  { key: "enabled", label: "Enabled", type: "boolean", required: false, default: false, choices: [] },
]

test("launch sends only declared, valid typed values", () => {
  assert.deepEqual(parseLaunchParameters(declarations, { count: "2", enabled: "false", stale: "secret" }),
    { valid: true, values: { count: 2, enabled: false } })
  assert.equal(parseLaunchParameters(declarations, {}).valid, false)
  assert.equal(parseLaunchParameters(declarations, { count: "3" }).valid, false)
  assert.equal(parseLaunchParameters(declarations, { count: "1.5" }).valid, false)
  assert.equal(parseLaunchParameters(declarations, { count: "1", enabled: "invalid" }).valid, false)
  const text: GraphParameterOutput = { key: "text", label: "Text", type: "string", required: true, default: null, choices: [""] }
  assert.deepEqual(parseLaunchParameters([text], { text: "" }), { valid: true, values: { text: "" } })
  assert.equal(parseLaunchParameters([{ ...text, choices: [] }], { text: " " }).valid, false)
  assert.equal(parseLaunchParameters([{ ...text, choices: [" "] }], { text: " " }).valid, true)
  assert.equal(parseLaunchParameters([{ ...text, required: false, choices: [] }], { text: "" }).valid, true)
  assert.equal(parseLaunchParameters([{ ...text, key: "constructor", choices: [] }], {}).valid, false)
  for (const fallback of [false, 0, ""] as const) {
    assert.equal(parseLaunchParameters([{ ...text, default: fallback }], {}).valid, true)
  }
})

test("optional issue leaves declared connections active; an issue restricts to its grant", () => {
  const rows = [{ id: "yt", kind: "youtrack" }, { id: "git", kind: "gitlab" }, { id: "sonar", kind: "sonar" }]
  const issue = { grant_id: "yt", issue_id: "APP-1" }
  assert.deepEqual(activeProcessConnections(rows, undefined, true), [rows[1], rows[2]])
  assert.deepEqual(activeProcessConnections(rows, undefined, false), rows)
  assert.deepEqual(activeProcessConnections(rows, issue, true), [rows[0]])
  assert.equal(processConnectionsReady(true, 0, false, true, undefined), true)
  assert.equal(processConnectionsReady(true, 0, true, true, undefined), false)
  assert.equal(processConnectionsReady(true, 0, true, true, issue), true)
  assert.equal(processConnectionsReady(true, 1, false, true, undefined), false)
  assert.equal(processConnectionsReady(true, 0, false, false, undefined), false)
  assert.equal(processConnectionsReady(false, 0, false, true, undefined), false)
})

test("the session pin takes precedence over stale local and initial selections", () => {
  const actual = { id: "pinned", revision: 3 }, stale = { id: "draft", revision: 8 }, initial = { id: "initial", revision: 1 }
  assert.deepEqual(visibleGraphReference(true, actual, stale, initial), actual)
  assert.deepEqual(visibleGraphReference(false, actual, stale, initial), stale)
  assert.deepEqual(visibleGraphReference(false, actual, null, initial), initial)
})

test("first admission carries launch fields; pinned messages and replies never relaunch", () => {
  const graph = { graph: { id: "process", revision: 3 }, selection: null }
  const issue = { grant_id: "authorized", issue_id: "APP-1" }
  assert.deepEqual(messageLaunchFields(graph, { count: 0 }, issue, false, false),
    { ...graph, parameters: { count: 0 }, youtrack_issue: issue })
  const home = homeSubmission("work", { ...graph, parameters: { count: 0 }, youtrack_issue: issue }, true, ["file"])
  assert.deepEqual(home.body, { prompt: "work", ...graph, parameters: { count: 0 }, youtrack_issue: issue, attachments: ["file"] })
  assert.equal(home.visibility, "private")
  assert.deepEqual(messageLaunchFields(graph, { count: 0 }, issue, true, false), {})
  assert.deepEqual(messageLaunchFields(graph, { count: 0 }, issue, false, true), {})
})
