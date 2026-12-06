import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { createGraphNode } from "./agent-graph-fields-model"
import { GraphParametersPanel } from "./agent-graph-parameters"
import { setLocale } from "./i18n"

setLocale("en")

function definition(parameters: AgentGraphDefinitionOutput["parameters"]): AgentGraphDefinitionOutput {
  const first = createGraphNode("agent", "entry", "model")
  return {
    id: "process", name: "Process", internal: false, retired: false, entry_node_id: first.id, nodes: [first],
    edges: first.outcomes.map(on_outcome => ({ id: `end-${on_outcome}`, source_node_id: first.id, on_outcome, target_node_id: null })),
    limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
    allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
    artifact_outputs: [], needs: [], entries: [], parameters, starters: [],
  }
}

test("an empty declaration set states that no launch inputs are accepted", () => {
  const markup = renderToStaticMarkup(<GraphParametersPanel definition={definition([])} onChange={() => {}} disabled={false} />)
  assert.match(markup, /No launch parameters/)
  assert.match(markup, /Add parameter/)
})

test("declarations render their key, label, required state and default control", () => {
  const markup = renderToStaticMarkup(<GraphParametersPanel definition={definition([{
    key: "ticket", label: "Ticket", type: "integer", required: true, default: null, choices: [1, 2],
  }])} onChange={() => {}} disabled={false} />)
  assert.match(markup, /value="ticket"/)
  assert.match(markup, /value="Ticket"/)
  assert.match(markup, /Required at launch/)
  assert.match(markup, /Use a default/)
  assert.match(markup, /Add allowed value/)
})
