import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { AgentGraphDefinitionOutput, AgentNodeOutput } from "./generated/api"
import { TaskTemplate } from "./agent-graph-task-preview.tsx"

const node: AgentNodeOutput = {
  id: "step-1",
  kind: "agent",
  label: "Analyze",
  instructions: "Review the attached files and list the changed ones.",
  inputs: {
    prompt: { kind: "literal", value: "Summarize the diff." },
    topic: { kind: "input", key: "topic" },
    previous: { kind: "reference", node_id: "step-0", field: "result" },
  },
  outputs: ["summary"],
  outcomes: ["done", "blocked"],
  tools: [
    { kind: "builtin", name: "read_file", required: true },
    { kind: "connector", operation: "gitlab_repository_tree", required: false },
  ],
  selection: { model: "model-a", effort: "medium" },
  limits: { visits: 1, inference_requests: 1, deadline_seconds: 60 },
  connector_reads_only: false,
  connector_tools_default: false,
  context: null,
}

const definition: AgentGraphDefinitionOutput = {
  id: "graph-1",
  name: "Graph",
  entry_node_id: "step-1",
  nodes: [node],
  limits: { ...node.limits, model_steps: 1, tool_calls: 2, transitions: 2 },
  edges: [],
  allow_entry_override: false,
  require_youtrack_issue: false,
  result_contract: {
    version: 1,
    terminal_edges: ["done"],
    inputs: [{ name: "topic", type: "string" }],
    outputs: [{ name: "summary", type: "string" }],
    required_artifacts: [{ name: "diff.txt", media_type: "text/plain", min_bytes: 1 }],
    evidence: [{ kind: "revision" }],
    predicate: null,
  },
  entries: [],
  artifact_outputs: [{ id: "a1", name: "diff.txt", node_id: "step-0", type: "text" }],
  needs: [],
  parameters: [],
  starters: [],
  internal: false,
  retired: false,
  system_policy: "native-v1",
  executor: null,
}

test("preview includes only the selected handoffs and hides literal values", () => {
  const render = (graph: AgentGraphDefinitionOutput) => renderToStaticMarkup(<TaskTemplate definition={graph} node={node} />)
  const markup = render(definition)
  assert.match(markup, /Review the attached files/)
  assert.match(markup, /step-0 · result/)
  assert.doesNotMatch(markup, /Summarize the diff|diff.txt/)
  const linked = render({ ...definition, needs: [{ node_id: node.id, source_node_id: "step-0", artifact_ids: ["a1"] }] })
  assert.match(linked, /diff.txt/)
  assert.doesNotMatch(linked, /Summarize the diff/)
})
