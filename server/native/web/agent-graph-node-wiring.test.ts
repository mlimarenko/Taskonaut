import assert from "node:assert/strict"
import test from "node:test"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { createGraphNode } from "./agent-graph-fields-model.ts"
import {
  addNodeOutcome, artifactIdFor, artifactIsUsed, artifactNameTaken, artifactConsumers, artifactOutputWouldViolateCycle,
  connectArtifactOutput, findGraphCycle, graphCycleViolation, mappedOutcomes, needWouldViolateCycle, outcomeTargets,
  outcomeTargetWouldViolateCycle, outcomeTransitionState, readGraphHandoff, removeArtifactOutput, removeNeed,
  removeNodeOutcome, renameNodeOutcome, setGateDeciders, setGateSubject, setOutcomeTargets, unconfiguredNodeOutcomes, upsertNeed,
} from "./agent-graph-node-wiring-model.ts"

type Definition = AgentGraphDefinitionOutput

const limits = { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 }

function edge(id: string, source: string, outcome: string, target: string | null) {
  return { id, source_node_id: source, on_outcome: outcome, target_node_id: target }
}

function buildGraph(nodes: Definition["nodes"], edges: Definition["edges"]): Definition {
  return {
    id: "wiring", name: "Wiring", internal: false, retired: false, entry_node_id: nodes[0].id, nodes, edges,
    entries: [], artifact_outputs: [], needs: [], parameters: [], starters: [], limits, allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
  }
}

function graph(): Definition {
  return buildGraph(
    [
      createGraphNode("agent", "start", "preview"),
      createGraphNode("agent", "left", "preview"),
      createGraphNode("agent", "right", "preview"),
      createGraphNode("agent", "join", "preview"),
    ],
    [
      edge("start-left", "start", "done", "left"),
      edge("start-right", "start", "done", "right"),
      edge("left-join", "left", "done", "join"),
      edge("right-end", "right", "done", null),
      edge("join-end", "join", "done", null),
    ],
  )
}

function serialLoop(): Definition {
  const loop = buildGraph(
    [createGraphNode("agent", "start", "preview"), createGraphNode("agent", "loop", "preview")],
    [
      edge("start-loop", "start", "done", "loop"),
      edge("loop-start", "loop", "done", "start"),
      edge("loop-end", "loop", "done", null),
    ],
  )
  return { ...loop, id: "loop", name: "Loop" }
}

test("one outcome activates several targets by reusing its existing edges", () => {
  const next = setOutcomeTargets(graph(), "start", "done", ["left", "right"])
  assert.deepEqual(outcomeTargets(next, "start", "done"), ["left", "right"])
  assert.deepEqual(next.edges.filter(item => item.source_node_id === "start").map(item => item.id), ["start-left", "start-right"])
  assert.equal(graphCycleViolation(next), null)
})

test("ending a branch keeps one terminal edge and drops every target", () => {
  const next = setOutcomeTargets(graph(), "start", "done", [])
  const group = next.edges.filter(item => item.source_node_id === "start" && item.on_outcome === "done")
  assert.equal(group.length, 1)
  assert.equal(group[0].target_node_id, null)
  assert.deepEqual(outcomeTargets(next, "start", "done"), [])
})

test("an existing terminal edge is reused when the branch ends again", () => {
  const before = graph()
  const after = setOutcomeTargets(before, "right", "done", [])
  assert.deepEqual(after.edges.filter(item => item.source_node_id === "right"), before.edges.filter(item => item.source_node_id === "right"))
})

test("a branch that would close a cycle is refused without cutting existing edges", () => {
  const before = graph()
  assert.equal(outcomeTargetWouldViolateCycle(before, "join", "done", ["start"]), true)
  assert.deepEqual(before.edges, graph().edges)
  const after = setOutcomeTargets(before, "join", "done", ["start"])
  assert.notEqual(graphCycleViolation(after), null)
})

test("a historical serial loop stays valid until branching or needs activate the cycle rule", () => {
  const historical = serialLoop()
  assert.deepEqual(findGraphCycle(historical), ["start", "loop", "start"])
  assert.equal(graphCycleViolation(historical), null)
  assert.equal(needWouldViolateCycle(historical, { node_id: "loop", source_node_id: "start", artifact_ids: [] }), true)
  assert.equal(needWouldViolateCycle(historical, { node_id: "start", source_node_id: "loop", artifact_ids: [] }), true)
})

test("one declared output places a serial loop on the DAG rule and blocks its first declaration", () => {
  const historical = serialLoop()
  const artifact = { id: "scope", node_id: "start", name: "scope.json", type: "json" as const }
  assert.equal(artifactOutputWouldViolateCycle(historical, artifact), true)
  assert.equal(graphCycleViolation(historical), null)
  const declared = connectArtifactOutput(historical, artifact, [])
  assert.deepEqual(graphCycleViolation(declared), ["start", "loop", "start"])
})

test("the first branch on a serial loop is refused even without needs or outputs", () => {
  const historical = serialLoop()
  assert.equal(outcomeTargetWouldViolateCycle(historical, "start", "done", ["loop", "start"]), true)
  assert.equal(graphCycleViolation(historical), null)
})

test("a declared output stays allowed on an already acyclic graph", () => {
  const artifact = { id: "scope", node_id: "left", name: "scope.json", type: "json" as const }
  assert.equal(artifactOutputWouldViolateCycle(graph(), artifact), false)
})

test("renaming a mapped outcome moves the result mapping and its edges", () => {
  const read = createGraphNode("deterministic", "read", "preview")
  const definition = {
    ...buildGraph([read], [edge("read-end", "read", "success", null)]),
    id: "mapped", name: "Mapped",
  }
  const renamed = renameNodeOutcome(definition, "read", "success", "ok")
  const node = renamed.nodes[0]
  assert.equal(node.kind, "deterministic")
  if (node.kind !== "deterministic") return
  assert.equal(node.success_outcome, "ok")
  assert.deepEqual(node.outcomes, ["ok"])
  assert.equal(renamed.edges[0].on_outcome, "ok")
  assert.deepEqual(mappedOutcomes(node), ["ok"])
})

test("mapped and final outcomes cannot be removed", () => {
  const definition = graph()
  assert.equal(removeNodeOutcome(definition, "start", "done"), definition)
  const read = createGraphNode("deterministic", "read", "preview")
  const mapped = {
    ...buildGraph([read], [edge("read-end", "read", "success", null)]),
    id: "mapped", name: "Mapped",
  }
  assert.equal(removeNodeOutcome(mapped, "read", "success"), mapped)
})

test("a new outcome starts as an explicit end and can be renamed", () => {
  const next = addNodeOutcome(graph(), "start", () => "edge-new")
  const node = next.nodes.find(item => item.id === "start")
  assert.ok(node?.outcomes.includes("outcome"))
  const added = next.edges.find(item => item.id === "edge-new")
  assert.deepEqual(added, { id: "edge-new", source_node_id: "start", on_outcome: "outcome", target_node_id: null })
})

test("declaring an artifact hands it to several blocks and keeps a wait-only row", () => {
  const top = readGraphHandoff(graph())
  const artifact = { id: "scope", node_id: "left", name: "scope.json", type: "json" as const }
  const shared = connectArtifactOutput(graph(), artifact, ["join"])
  assert.deepEqual(artifactConsumers(readGraphHandoff(shared), "scope"), ["join"])
  assert.deepEqual(readGraphHandoff(shared).needs, [{ node_id: "join", source_node_id: "left", artifact_ids: ["scope"] }])
  const cleared = connectArtifactOutput(shared, artifact, [])
  assert.deepEqual(readGraphHandoff(cleared).needs, [{ node_id: "join", source_node_id: "left", artifact_ids: [] }])
  assert.deepEqual(top.needs, [])
})

test("a used artifact cannot be deleted", () => {
  const artifact = { id: "scope", node_id: "left", name: "scope.json", type: "json" as const }
  const shared = connectArtifactOutput(graph(), artifact, ["join"])
  const handoff = readGraphHandoff(shared)
  assert.equal(artifactIsUsed(handoff, "scope"), true)
  assert.equal(removeArtifactOutput(shared, "scope"), shared)
  assert.equal(readGraphHandoff(removeArtifactOutput(shared, "scope")).artifact_outputs.length, 1)
  const unused = removeArtifactOutput(shared, "missing")
  assert.equal(readGraphHandoff(unused).artifact_outputs.length, 1)
})

test("artifact IDs derive from the name, stay unique and match the graph identifier contract", () => {
  const handoff = readGraphHandoff(connectArtifactOutput(graph(), { id: "scope", node_id: "left", name: "Scope", type: "json" }, []))
  assert.equal(artifactIdFor(handoff, "Scope"), "scope-2")
  assert.equal(artifactIdFor(handoff, "report.md"), "report-md")
  assert.equal(artifactIdFor(handoff, "2fa"), "artifact-2fa")
  assert.equal(artifactNameTaken(handoff, "left", "Scope"), true)
})

test("a dependency waits for completion and replaces one pair per source", () => {
  const need = { node_id: "join", source_node_id: "left", artifact_ids: ["scope"] }
  const next = upsertNeed(graph(), need)
  assert.deepEqual(readGraphHandoff(next).needs, [need])
  const replaced = upsertNeed(next, { ...need, artifact_ids: [] })
  assert.deepEqual(readGraphHandoff(replaced).needs, [{ ...need, artifact_ids: [] }])
  assert.deepEqual(readGraphHandoff(removeNeed(replaced, "join", "left")).needs, [])
})

function gateGraph(required = 1): Definition {
  const gate: Definition["nodes"][number] = {
    id: "gate", kind: "evidence_gate", label: "Gate", inputs: {}, outputs: ["decisions", "version"],
    outcomes: ["approved", "blocked"], limits, subject: ["material"], deciders: ["decider-a"],
    required_decisions: required, distinct_model: true, success_outcome: "approved", blocked_outcome: "blocked",
  }
  return {
    ...buildGraph(
      [createGraphNode("agent", "producer", "preview"), createGraphNode("agent", "decider-a", "review"),
        createGraphNode("agent", "decider-b", "review"), gate],
      [
        edge("producer-a", "producer", "done", "decider-a"), edge("producer-b", "producer", "done", "decider-b"),
        edge("a-gate", "decider-a", "done", "gate"), edge("b-gate", "decider-b", "done", "gate"),
        edge("gate-approved", "gate", "approved", null), edge("gate-blocked", "gate", "blocked", null),
      ],
    ),
    id: "gate", name: "Gate",
    artifact_outputs: [{ id: "material", node_id: "producer", name: "material.json", type: "json" }],
    needs: [
      { node_id: "decider-a", source_node_id: "producer", artifact_ids: ["material"] },
      { node_id: "gate", source_node_id: "decider-a", artifact_ids: [] },
    ],
  }
}

test("selecting a gate decider writes its wait row and leaves material delivery alone", () => {
  const next = setGateDeciders(gateGraph(), "gate", ["decider-a", "decider-b"])
  const gate = next.nodes.find(item => item.id === "gate")
  assert.equal(gate?.kind, "evidence_gate")
  if (gate?.kind !== "evidence_gate") return
  assert.deepEqual(gate.deciders, ["decider-a", "decider-b"])
  assert.deepEqual(next.needs.filter(need => need.node_id === "gate"), [
    { node_id: "gate", source_node_id: "decider-a", artifact_ids: [] },
    { node_id: "gate", source_node_id: "decider-b", artifact_ids: [] },
  ])
  assert.deepEqual(next.needs.find(need => need.node_id === "decider-a" && need.source_node_id === "producer")?.artifact_ids, ["material"])
})

test("removing a gate decider drops its wait row and clamps required decisions", () => {
  const two = setGateDeciders(gateGraph(2), "gate", ["decider-a", "decider-b"])
  const removed = setGateDeciders(two, "gate", ["decider-a"])
  const gate = removed.nodes.find(item => item.id === "gate")
  assert.equal(gate?.kind, "evidence_gate")
  if (gate?.kind !== "evidence_gate") return
  assert.deepEqual(gate.deciders, ["decider-a"])
  assert.equal(gate.required_decisions, 1)
  assert.deepEqual(removed.needs.filter(need => need.node_id === "gate"), [
    { node_id: "gate", source_node_id: "decider-a", artifact_ids: [] },
  ])
})

test("gate subject keeps declaration order, drops duplicates and preserves unknown IDs", () => {
  const next = setGateSubject(gateGraph(), "gate", ["material", "material", "historical"])
  const gate = next.nodes.find(item => item.id === "gate")
  assert.equal(gate?.kind, "evidence_gate")
  if (gate?.kind !== "evidence_gate") return
  assert.deepEqual(gate.subject, ["material", "historical"])
})

test("renaming a gate outcome moves its result mapping and keeps both outcomes mapped", () => {
  const renamed = renameNodeOutcome(gateGraph(), "gate", "approved", "passed")
  const gate = renamed.nodes.find(item => item.id === "gate")
  assert.equal(gate?.kind, "evidence_gate")
  if (gate?.kind !== "evidence_gate") return
  assert.equal(gate.success_outcome, "passed")
  assert.deepEqual(mappedOutcomes(gate), ["passed", "blocked"])
  assert.equal(removeNodeOutcome(renamed, "gate", "blocked"), renamed)
})

test("unconfigured outcomes stay distinct from explicit terminal transitions (TSK-933)", () => {
  const start = { ...createGraphNode("agent", "start", "gpt-5"), outcomes: ["done", "retry", "missing_edge"] }
  const next = createGraphNode("agent", "next", "gpt-5")
  const def = buildGraph(
    [start, next],
    [
      edge("e-end", "start", "done", null),
      edge("e-next", "start", "retry", "next"),
      edge("e-next-end", "next", "done", null),
    ],
  )
  assert.equal(outcomeTransitionState(def, "start", "done"), "end")
  assert.equal(outcomeTransitionState(def, "start", "retry"), "targets")
  assert.equal(outcomeTransitionState(def, "start", "missing_edge"), "unconfigured")
  assert.deepEqual(unconfiguredNodeOutcomes(def, "start"), ["missing_edge"])

  // Explicitly configuring the missing outcome as End clears the unconfigured warning.
  const configuredAsEnd = setOutcomeTargets(def, "start", "missing_edge", [])
  assert.equal(outcomeTransitionState(configuredAsEnd, "start", "missing_edge"), "end")
  assert.deepEqual(unconfiguredNodeOutcomes(configuredAsEnd, "start"), [])

  // Explicitly configuring the missing outcome to a target node also clears it.
  const configuredAsTarget = setOutcomeTargets(def, "start", "missing_edge", ["next"])
  assert.equal(outcomeTransitionState(configuredAsTarget, "start", "missing_edge"), "targets")
  assert.deepEqual(unconfiguredNodeOutcomes(configuredAsTarget, "start"), [])
})
