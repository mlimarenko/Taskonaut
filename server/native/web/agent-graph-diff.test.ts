import assert from "node:assert/strict"
import test from "node:test"
import { diffAgentGraphs } from "./agent-graph-diff.ts"
import { PROCESS_STARTER_TEMPLATES } from "./agent-graph-templates.ts"
import type { AgentGraphDefinitionOutput } from "./generated/api"

function sampleGraph(): AgentGraphDefinitionOutput {
  let seq = 0
  return PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", () => `e-${++seq}`)
}

test("diffAgentGraphs reports no changes for identical graphs", () => {
  const a = sampleGraph()
  const b = structuredClone(a)
  const diff = diffAgentGraphs(a, b)
  assert.equal(diff.hasChanges, false)
  assert.equal(diff.metadata.length, 0)
  assert.equal(diff.nodes.length, 0)
  assert.equal(diff.edges.length, 0)
  assert.equal(diff.needs.length, 0)
  assert.equal(diff.artifact_outputs.length, 0)
})

test("diffAgentGraphs detects metadata, node field, edge, need, and artifact changes", () => {
  const before = sampleGraph()
  const after = structuredClone(before)
  after.name = "Renamed process"
  after.limits = { ...after.limits, deadline_seconds: 1800 }

  // Modify node model, effort, instructions, tools, outcomes
  const intake = after.nodes[0]
  if (intake.kind === "agent") {
    intake.label = "Intake v2"
    intake.selection = { model: "model-b", effort: "high" }
    intake.instructions = "Updated instructions"
    intake.tools = [{ kind: "builtin", name: "search_tools", required: false }]
    intake.outputs = ["plan"]
  }

  // Remove last node and add a new one
  const removed = after.nodes.pop()!
  after.nodes.push({
    ...structuredClone(after.nodes[0]),
    id: "verify-extra",
    label: "Extra verification",
  })

  // Rewire first edge and remove removed node's edge
  after.edges = after.edges.filter(edge => edge.source_node_id !== removed.id)
  after.edges[0] = { ...after.edges[0], target_node_id: "verify-extra" }
  after.edges.push({
    id: "e-new",
    source_node_id: "verify-extra",
    on_outcome: "done",
    target_node_id: null,
  })

  // Needs and artifact_outputs
  after.needs = [{ id: "repo-access", kind: "connection", provider: "generic" } as never]
  after.artifact_outputs = [{ name: "summary.md", description: "Final report" } as never]

  const diff = diffAgentGraphs(before, after)
  assert.equal(diff.hasChanges, true)
  assert.deepEqual(diff.metadata.map(item => item.field), ["name", "limits"])
  assert.equal(diff.summary.nodesAdded, 1)
  assert.equal(diff.summary.nodesRemoved, 1)
  assert.equal(diff.summary.nodesModified, 1)

  const modifiedNode = diff.nodes.find(n => n.id === "intake")
  assert.ok(modifiedNode)
  const changedFields = modifiedNode.changes.map(c => c.field)
  assert.ok(changedFields.includes("label"))
  assert.ok(changedFields.includes("selection"))
  assert.ok(changedFields.includes("instructions"))
  assert.ok(changedFields.includes("tools"))
  assert.ok(changedFields.includes("outputs"))

  assert.equal(diff.summary.edgesAdded, 1)
  assert.equal(diff.summary.edgesRemoved, 1)
  assert.equal(diff.summary.edgesModified, 1)
  assert.equal(diff.summary.needsChanged, 1)
  assert.equal(diff.summary.artifactsChanged, 1)
})
