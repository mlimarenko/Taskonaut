import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { createGraphNode } from "./agent-graph-fields-model"
import { GraphExecutionStages } from "./agent-graph-execution"
import { setLocale } from "./i18n"

setLocale("en")

function definition(executor = false): AgentGraphDefinitionOutput {
  const entry = createGraphNode("agent", "entry", "model")
  const value: AgentGraphDefinitionOutput = {
    id: "process", name: "Process", internal: false, retired: false, entry_node_id: entry.id, nodes: [entry],
    edges: entry.outcomes.map((on_outcome, index) => ({ id: `end-${index}`, source_node_id: entry.id, on_outcome, target_node_id: null })),
    limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
    allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
    entries: [], artifact_outputs: [], needs: [], parameters: [], starters: [],
  }
  if (executor) {
    const node = createGraphNode("agent", "executor", "model")
    if (node.kind !== "agent") throw new Error("expected agent")
    node.label = "Delivery executor"
    value.executor = node
  }
  return value
}

test("an embedded executor shows the execution and acceptance sequence", () => {
  const markup = renderToStaticMarkup(<GraphExecutionStages definition={definition(true)} />)
  assert.match(markup, /Delivery executor/)
  assert.match(markup, /Execution and acceptance/)
  assert.match(markup, /Technical assessment/)
  assert.match(markup, /Product assessment/)
  assert.match(markup, /Human decision/)
})

test("a graph without an executor has no delivery stage", () => {
  assert.equal(renderToStaticMarkup(<GraphExecutionStages definition={definition(false)} />), "")
})
