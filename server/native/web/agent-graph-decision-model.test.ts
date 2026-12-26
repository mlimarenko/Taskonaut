import assert from "node:assert/strict"
import test from "node:test"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { createGraphNode } from "./agent-graph-fields-model"
import { removeDecisionChoice, saveDecisionChoice, type DecisionChoiceDraft } from "./agent-graph-decision-model"

type Definition = AgentGraphDefinitionOutput
const limits = { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 }
function graph(gated = false): Definition {
  const decision: Definition["nodes"][number] = {
    id: "review", kind: "decision", label: "Review", inputs: {}, outputs: [], limits,
    selection: { model: "reviewer", effort: null }, instructions: "", outcomes: ["yes", "no"],
    choices: { yes: "Proceed", no: "Reject" },
  }
  const target = createGraphNode("agent", "target", "preview")
  const gate: Definition["nodes"][number] = {
    id: "gate", kind: "evidence_gate", label: "Gate", inputs: {}, outputs: ["decisions", "version"], limits,
    outcomes: ["approved", "blocked"], subject: [], deciders: ["review"], required_decisions: 1,
    distinct_model: false, success_outcome: "approved", blocked_outcome: "blocked",
    rework: { from_nodes: ["target"], max_attempts: 2 },
    verdicts: [
      { decider: "review", choice: "yes", outcome: "accepted", explanation: "Accepted" },
      { decider: "review", choice: "no", outcome: "changes_requested", explanation: "Rejected", step: "target" },
    ],
  }
  return {
    id: "graph", name: "Graph", internal: false, retired: false, entry_node_id: "target",
    nodes: gated ? [decision, target, gate] : [decision, target],
    edges: [
      { id: "yes-edge", source_node_id: "review", on_outcome: "yes", target_node_id: gated ? "gate" : "target" },
      { id: "no-edge", source_node_id: "review", on_outcome: "no", target_node_id: gated ? "gate" : null },
      { id: "end", source_node_id: "target", on_outcome: "done", target_node_id: null },
    ],
    entries: [], artifact_outputs: [], needs: [], parameters: [], starters: [], limits, allow_entry_override: false,
    require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
  }
}
const draft = (overrides: Partial<DecisionChoiceDraft> = {}): DecisionChoiceDraft => ({
  key: "yes", description: "Proceed", targets: ["target"], verdict: null, ...overrides,
})

test("rename preserves edge identity and adds choices atomically", () => {
  const original = graph()
  const renamed = saveDecisionChoice(original, "review", "yes", draft({ key: "proceed", description: "Continue" }))
  assert.equal(renamed.error, null)
  if (!renamed.next) return
  const node = renamed.next.nodes[0]
  assert.equal(node.kind, "decision")
  if (node.kind !== "decision") return
  assert.deepEqual(node.choices, { proceed: "Continue", no: "Reject" })
  assert.deepEqual(renamed.next.edges[0], { ...original.edges[0], on_outcome: "proceed" })
  const added = saveDecisionChoice(renamed.next, "review", null, draft({ key: "maybe" }), () => "new-edge")
  assert.equal(added.error, null)
  assert.equal(added.next?.edges.find(edge => edge.on_outcome === "maybe")?.id, "new-edge")
  assert.equal(original.edges[0].on_outcome, "yes")
})

test("typed gate choice updates its verdict and requires the gate as sole target", () => {
  const original = graph(true)
  const choice = draft({ key: "revise", targets: ["gate"], verdict: { outcome: "changes_requested", explanation: "Fix the scope", step: "target" } })
  const result = saveDecisionChoice(original, "review", "no", choice)
  assert.equal(result.error, null)
  if (!result.next) return
  const gate = result.next.nodes.find(node => node.kind === "evidence_gate")
  assert.equal(gate?.kind, "evidence_gate")
  if (gate?.kind !== "evidence_gate") return
  assert.deepEqual(gate.verdicts?.find(item => item.choice === "revise"), { decider: "review", choice: "revise", outcome: "changes_requested", explanation: "Fix the scope", step: "target" })
  assert.equal(result.next.edges.find(edge => edge.on_outcome === "revise")?.id, "no-edge")
  assert.equal(saveDecisionChoice(original, "review", "no", { ...choice, targets: ["target"] }).error, "gateTargets")
  assert.equal(saveDecisionChoice(original, "review", "no", { ...choice, verdict: null }).error, "invalidVerdict")
  assert.equal(saveDecisionChoice(original, "review", "no", { ...choice, verdict: { outcome: "accepted", explanation: "Accepted", step: null } }).error, "verdictConflict")
  assert.equal(saveDecisionChoice(original, "review", "no", { ...choice, verdict: { outcome: "accepted", explanation: "OK", step: "target" } }).error, "invalidVerdict")
})

test("rejects conflicts, wire limits and protected terminal changes", () => {
  const original = graph()
  assert.equal(saveDecisionChoice(original, "review", "yes", draft({ key: "no" })).error, "conflict")
  assert.equal(saveDecisionChoice(original, "review", "yes", draft({ description: "я".repeat(251) })).error, "invalidDescription")
  assert.equal(saveDecisionChoice(original, "review", "yes", draft({ targets: ["missing"] })).error, "invalidTargets")
  assert.equal(removeDecisionChoice(original, "review", "yes").error, "minimum")
  const added = saveDecisionChoice(original, "review", null, draft({ key: "third" }), () => "new-edge").next!
  const protectedGraph: Definition = { ...added, result_contract: { version: 1, terminal_edges: ["no-edge"], inputs: [], outputs: [], predicate: null, required_artifacts: [], evidence: [] } }
  assert.equal(removeDecisionChoice(protectedGraph, "review", "no").error, "protected")
  assert.equal(saveDecisionChoice(protectedGraph, "review", "no", draft({ key: "no", targets: ["target"] })).error, "protected")
  const removed = removeDecisionChoice(added, "review", "third")
  assert.equal(removed.error, null)
  assert.equal(removed.next?.edges.some(edge => edge.id === "new-edge"), false)
})
