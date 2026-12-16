import assert from "node:assert/strict"
import test from "node:test"
import type { GraphPublication } from "./generated/api"
import { compoundLiteralError, createGraphNode, deliveryDraftValue, eligibleDeliveryRevision, embeddedDeliveryDraftValue, parseGraphNumber, renameGraphInput, setAgentPrimarySelection, supportedGraphNodeKinds, updatePendingFields } from "./agent-graph-fields-model.ts"

test("new nodes retain their discriminant and independent state after serialization", () => {
  for (const kind of supportedGraphNodeKinds) {
    const node = createGraphNode(kind, "step", "model")
    const copy = JSON.parse(JSON.stringify(node))
    assert.equal(copy.kind, kind)
    assert.equal(copy.id, "step")
    assert.ok(copy.outcomes.length)
    node.outputs.push("result")
    assert.deepEqual(createGraphNode(kind, "other", "model").outputs, [])
    if (copy.kind === "workspace") assert.equal(copy.remote_inference, false)
  }
})

test("a primary change retains a different reserve and visibly clears a duplicate instead of substituting one", () => {
  const node = createGraphNode("agent", "agent", "primary")
  if (node.kind !== "agent") throw new Error("expected agent")
  node.fallback_model = "reserve"
  node.fallback_effort = "medium"
  const retained = setAgentPrimarySelection(node, { model: "other", effort: "high" })
  assert.equal(retained.clearedFallback, null)
  assert.equal(retained.node.selection.model, "other")
  assert.equal(retained.node.selection.effort, "high")
  assert.equal(retained.node.fallback_model, "reserve")
  assert.equal(retained.node.fallback_effort, "medium")
  assert.equal(JSON.parse(JSON.stringify(retained.node)).fallback_model, "reserve")
  const cleared = setAgentPrimarySelection(node, { model: "reserve", effort: null })
  assert.equal(cleared.clearedFallback, "reserve")
  assert.equal(cleared.node.selection.model, "reserve")
  assert.equal(cleared.node.fallback_model, null)
  assert.equal(cleared.node.fallback_effort, null)
  assert.equal(JSON.parse(JSON.stringify(cleared.node)).fallback_model, null)
  const withoutReserve = createGraphNode("agent", "plain", "primary")
  if (withoutReserve.kind !== "agent") throw new Error("expected agent")
  const unchanged = setAgentPrimarySelection(withoutReserve, { model: "other", effort: null })
  assert.equal(unchanged.clearedFallback, null)
  assert.equal(Object.hasOwn(unchanged.node, "fallback_model"), false)
})

test("compound literal validation rejects primitive, excessive and non-finite values", () => {
  assert.equal(compoundLiteralError({ x: [1, true, null] }), null)
  assert.equal(compoundLiteralError("text"), "invalid")
  assert.equal(compoundLiteralError([Infinity]), "precision")
  assert.equal(compoundLiteralError(Array(10001).fill(0)), "invalid")
  let value: unknown = 0
  for (let i = 0; i < 34; i++) value = [value]
  assert.equal(compoundLiteralError(value), "invalid")
})

test("numeric literal drafts reject unsafe integers and non-finite numbers", () => {
  assert.deepEqual(parseGraphNumber("9007199254740991"), { value: Number.MAX_SAFE_INTEGER, error: null })
  assert.deepEqual(parseGraphNumber("-9007199254740991"), { value: Number.MIN_SAFE_INTEGER, error: null })
  assert.deepEqual(parseGraphNumber("9007199254740993"), { value: null, error: "precision" })
  assert.deepEqual(parseGraphNumber("-9007199254740992"), { value: null, error: "precision" })
  assert.deepEqual(parseGraphNumber("1e400"), { value: null, error: "precision" })
  assert.deepEqual(parseGraphNumber("1e"), { value: null, error: "invalid" })
  assert.deepEqual(parseGraphNumber("1.25"), { value: 1.25, error: null })
})

test("compound literals reject nested unsafe numbers before they can be emitted", () => {
  assert.equal(compoundLiteralError(JSON.parse('{"nested":[9007199254740993]}')), "precision")
  assert.equal(compoundLiteralError(JSON.parse('{"nested":[1e400]}')), "precision")
  assert.equal(compoundLiteralError(JSON.parse('{"nested":[-9007199254740991,1.25]}')), null)
})

test("renaming an input retains bindings and refuses collisions", () => {
  const inputs = { source: { kind: "reference" as const, node_id: "gone", field: "result" }, other: { kind: "literal" as const, value: 4 } }
  const renamed = renameGraphInput(inputs, "source", "renamed")
  assert.deepEqual(renamed, { renamed: inputs.source, other: inputs.other })
  assert.deepEqual(inputs.source, { kind: "reference", node_id: "gone", field: "result" })
  assert.equal(renameGraphInput(inputs, "source", "other"), inputs)
  assert.equal(renameGraphInput(inputs, "source", ""), inputs)
  assert.equal(Object.hasOwn(renameGraphInput(inputs, "source", "__proto__"), "__proto__"), true)
})

test("pending fields remain blocked until every draft is resolved or removed, and name the last unfinished control", () => {
  let fields: ReadonlyMap<string, string> = new Map()
  fields = updatePendingFields(fields, "rename", "input-name", true)
  fields = updatePendingFields(fields, "literal", "value-1", true)
  assert.deepEqual([...fields.values()], ["input-name", "value-1"])
  fields = updatePendingFields(fields, "literal", "value-1", false)
  assert.deepEqual([...fields.values()], ["input-name"])
  fields = updatePendingFields(fields, "rename", "input-name", false)
  assert.equal(fields.size, 0)
})

test("delivery revision chooser requires a terminal agent with both writes and candidate submission on one grant", () => {
  const node = createGraphNode("agent", "delivery", "model")
  if (node.kind !== "agent") throw new Error("expected agent")
  node.tools = [
    { kind: "connector", operation: "gitlab_create_commit", grant_id: "grant", required: true },
    { kind: "connector", operation: "gitlab_create_merge_request", grant_id: "grant", required: true },
    { kind: "builtin", name: "submit_acceptance_candidate", required: true },
  ]
  const publication: GraphPublication = {
    author_id: "owner", created_at: "2030-01-01T00:00:00Z", digest: "a".repeat(64),
    graph: { id: "delivery", revision: 1 },
    definition: {
      id: "delivery", name: "Delivery", internal: false, retired: false, entry_node_id: node.id, nodes: [node],
      edges: node.outcomes.map((on_outcome, index) => ({ id: `end-${index}`, source_node_id: node.id, on_outcome, target_node_id: null })),
      limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
      allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
      artifact_outputs: [], needs: [], entries: [], parameters: [], starters: [],
    },
  }
  assert.equal(eligibleDeliveryRevision(publication, "grant"), true)
  assert.equal(eligibleDeliveryRevision(publication, "foreign"), false)
  const draft = {
    enabled: true, artifact: "plan", process: "delivery:1", grant: "grant", project: "123", ref: "main",
    deadline: "2099-01-01T00:00:00Z", externalMarker: "taskonaut-decision", externalApprovers: "7 reviewer", followLatest: false,
  }
  const build = (next = draft, terminal = true) => deliveryDraftValue(next, terminal, ["plan"], ["grant"], [publication], 0)
  assert.deepEqual(build(), {
    artifact_id: "plan", process_id: "delivery", process_revision: 1, follow_latest: false, grant_id: "grant",
    project_id: "123", target_ref: "main", deadline: draft.deadline,
    external_decision: { kind: "gitlab_review", marker: "taskonaut-decision", approvers: [{ user_id: 7, username: "reviewer" }] },
  })
  assert.equal(build(draft, false), null)
  const latestPublication = { ...publication, graph: { id: "delivery", revision: 2 } }
  const latest = deliveryDraftValue({ ...draft, process: "delivery:2", followLatest: true }, true, ["plan"], ["grant"], [latestPublication], 0)
  assert.equal(latest?.process_revision, 1)
  assert.equal(latest?.follow_latest, true)
  assert.equal(build({ ...draft, externalApprovers: "7 reviewer\n7 other" }), null)
  assert.equal(build({ ...draft, project: "group/project" }), null)
  assert.equal(build({ ...draft, process: "delivery:2" }), null)
  assert.equal(deliveryDraftValue({ ...draft, deadline: "2000-01-01T00:00:00Z" }, true, ["plan"], ["grant"], [publication], Date.parse("2026-01-01T00:00:00Z")), null)
  const altered = structuredClone(publication)
  const agent = altered.definition.nodes[0]
  if (agent.kind !== "agent") throw new Error("expected agent")
  agent.tools.push({ kind: "connector", operation: "gitlab_api_write", grant_id: "grant", required: true })
  assert.equal(eligibleDeliveryRevision(altered, "grant"), false)
  agent.tools.pop()
  agent.tools = agent.tools.filter(tool => tool.kind !== "builtin")
  assert.equal(eligibleDeliveryRevision(altered, "grant"), false)
})

test("an embedded executor keeps the gate on this process and revision", () => {
  const node = createGraphNode("agent", "executor", "model")
  if (node.kind !== "agent") throw new Error("expected agent")
  node.tools = [
    { kind: "connector", operation: "gitlab_create_commit", grant_id: "grant", required: true },
    { kind: "connector", operation: "gitlab_create_merge_request", grant_id: "grant", required: true },
    { kind: "builtin", name: "submit_acceptance_candidate", required: true },
  ]
  const definition = {
    id: "delivery", name: "Delivery", internal: false, retired: false, entry_node_id: "gate", nodes: [],
    executor: node,
    edges: [], limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
    allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1" as const,
    artifact_outputs: [], needs: [], entries: [], parameters: [], starters: [],
  }
  const draft = {
    enabled: true, artifact: "plan", process: "", grant: "grant", project: "", ref: "",
    deadline: "2099-01-01T00:00:00Z", externalMarker: "taskonaut-decision", externalApprovers: "7 reviewer", followLatest: false,
  }
  assert.deepEqual(embeddedDeliveryDraftValue(draft, true, ["plan"], ["grant"], definition, 0), {
    artifact_id: "plan", process_id: "delivery", process_revision: 1, follow_latest: true, grant_id: "grant",
    project_id: null, target_ref: null, deadline: draft.deadline,
    external_decision: { kind: "gitlab_review", marker: "taskonaut-decision", approvers: [{ user_id: 7, username: "reviewer" }] },
  })
  assert.equal(embeddedDeliveryDraftValue(draft, false, ["plan"], ["grant"], definition, 0), null)
  assert.equal(embeddedDeliveryDraftValue({ ...draft, artifact: "other" }, true, ["plan"], ["grant"], definition, 0), null)
})
