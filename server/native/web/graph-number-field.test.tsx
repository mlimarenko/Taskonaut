import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { AgentGraphDefinitionOutput, GraphLimitsOutput } from "./generated/api"
import { createGraphNode } from "./agent-graph-fields-model"
import { GraphNodeFields } from "./agent-graph-fields"
import { GraphNumberField } from "./graph-number-field"
import { setLocale } from "./i18n"

const limits: GraphLimitsOutput = { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 }
const report = () => {}

test("the shared graph number field keeps the required integer bounds", () => {
  const markup = renderToStaticMarkup(<GraphNumberField label="Duration" value={130} min={1} max={86400} hint="seconds"
    onChange={() => {}} report={report} />)
  assert.match(markup, /<input[^>]*type="number"/)
  assert.match(markup, /<input[^>]*required/)
  assert.match(markup, /min="1"/)
  assert.match(markup, /max="86400"/)
  assert.match(markup, /step="1"/)
  assert.match(markup, /value="130"/)
  assert.match(markup, /class="ns-required" aria-hidden="true"> \*<\/span>/)
})

test("the wait timer consumes the shared field so its duration keeps the authored value", () => {
  setLocale("en")
  const node = createGraphNode("wait", "timer", "")
  if (node.kind !== "wait") throw new Error("expected wait")
  node.wait = { kind: "timer", duration_seconds: 130 }
  const definition: AgentGraphDefinitionOutput = {
    id: "process", name: "Process", internal: false, retired: false, entry_node_id: node.id, nodes: [node],
    edges: node.outcomes.map(on_outcome => ({ id: `end-${on_outcome}`, source_node_id: node.id, on_outcome, target_node_id: null })),
    limits: { ...limits }, allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
    artifact_outputs: [], needs: [], entries: [], parameters: [], starters: [],
  }
  const markup = renderToStaticMarkup(<GraphNodeFields node={node} nodes={[node]} definition={definition}
    graphLimits={limits} models={[]} tools={[]} grants={[]} onChange={() => {}} onDefinitionChange={() => {}} />)
  assert.match(markup, /Duration/)
  assert.match(markup, /<input[^>]*type="number"[^>]*required[^>]*min="1"[^>]*max="86400"[^>]*step="1"[^>]*value="130"/)
})
