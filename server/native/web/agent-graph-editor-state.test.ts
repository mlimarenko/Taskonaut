import assert from "node:assert/strict"
import test from "node:test"
import {
  copyGraphDraft, describeNodeRemoval, nodeRemovalBlock, rebaseGraph, removeGraphNode, replayGraphEdit,
  resolveValidationDisplay, templateDraft, parsePortableDocument, portableImportBody,
  uneditableNumberPaths, externalEventWaitDraft, externalEventWaitIssues, incomingTransitions, outcomeHintKey,
  blankWaitReasonNodeId, exclusiveBindingFieldId, invalidExclusiveBinding, waitReasonFieldId, withEmbeddedDeliveryTarget,
  type GraphEdit, type ValidationRecord,
} from "./agent-graph-editor-state.ts"
import { createGraphNode } from "./agent-graph-fields-model.ts"
import { duplicateGraphNode } from "./agent-graph-templates.ts"
import { setOutcomeTargets } from "./agent-graph-node-wiring-model.ts"
import { ApiError, send, validationIssues } from "./api.ts"
import type { AgentGraphDefinitionOutput } from "./generated/api"

function graph(): AgentGraphDefinitionOutput {
  return { id: "example", name: "Example", internal: false, retired: false, entry_node_id: "agent", nodes: [createGraphNode("agent", "agent", "test")],
    entries: [], artifact_outputs: [], needs: [], parameters: [], starters: [],
    limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
    edges: [{ id: "end", source_node_id: "agent", on_outcome: "done", target_node_id: null }], system_policy: "native-v1", allow_entry_override: false, require_youtrack_issue: false, result_contract: null }
}

test("parsed unsafe integers are located before any draft can be saved or templated", () => {
  assert.deepEqual(uneditableNumberPaths(JSON.parse('{"nodes":[{"inputs":{"value":9007199254740993}}]}')), ["graph.nodes.0.inputs.value"])
  assert.deepEqual(uneditableNumberPaths({ values: [1.5, null, 9007199254740991, false] }), [])
  assert.deepEqual(uneditableNumberPaths({ value: Infinity }), ["graph.value"])
})

test("rebase keeps authored fields and independent server edits without mutating either draft", () => {
  const base = graph(), local = structuredClone(base), remote = structuredClone(base)
  local.name = "My unsaved draft"
  local.nodes[0].inputs = { input: { kind: "literal", value: { nested: [0, false, null] } } }
  remote.nodes[0].label = "Remote name"
  const result = rebaseGraph(base, local, remote)
  assert.deepEqual(result.conflicts, [])
  assert.equal(result.definition.name, local.name)
  assert.equal(result.definition.nodes[0].label, remote.nodes[0].label)
  assert.deepEqual(result.definition.nodes[0].inputs, local.nodes[0].inputs)
  assert.equal(local.nodes[0].label, "agent")
  assert.deepEqual(remote.nodes[0].inputs, {})
})

test("rebase combines independent limits of the graph and the same step", () => {
  const base = graph(), local = structuredClone(base), remote = structuredClone(base)
  local.limits.tool_calls = 128
  remote.limits.output_bytes = 32 * 1024 * 1024
  local.nodes[0].limits.deadline_seconds = 50
  remote.nodes[0].limits.visits = 2
  const result = rebaseGraph(base, local, remote)
  assert.deepEqual(result.conflicts, [])
  assert.deepEqual(result.definition.limits, { ...remote.limits, tool_calls: 128 })
  assert.deepEqual(result.definition.nodes[0].limits, { ...remote.nodes[0].limits, deadline_seconds: 50 })
})

test("rebase reports only the conflicting limit and preserves independently edited siblings", () => {
  const base = graph(), local = structuredClone(base), remote = structuredClone(base)
  local.limits.model_steps = remote.limits.model_steps = 24
  local.nodes[0].limits.visits = 3
  remote.nodes[0].limits.visits = 2
  local.nodes[0].limits.deadline_seconds = 50
  remote.nodes[0].limits.inference_requests = 8
  const result = rebaseGraph(base, local, remote)
  assert.deepEqual(result.conflicts, [{ path: "nodes.agent.limits.visits", saved: 2, local: 3 }])
  assert.equal(result.definition.limits.model_steps, 24)
  assert.deepEqual(result.definition.nodes[0].limits, { ...remote.nodes[0].limits, visits: 3, deadline_seconds: 50 })
})

test("overlapping and remote-deleted nodes require an explicit conflict choice", () => {
  const base = graph(), local = structuredClone(base), remote = structuredClone(base)
  local.name = "Local"; remote.name = "Remote"
  local.nodes[0].label = "Edited"; remote.nodes = []
  const result = rebaseGraph(base, local, remote)
  assert.deepEqual(result.conflicts, [
    { path: "graph.name", saved: "Remote", local: "Local" },
    { path: "nodes.agent", saved: undefined, local: local.nodes[0] },
  ])
  assert.equal(result.definition.nodes[0].label, "Edited")
  assert.equal(local.name, "Local")
})

test("rebase distinguishes deleted fields from populated saved values", () => {
  const base = graph()
  base.limits.output_bytes = 100
  const local = structuredClone(base), remote = structuredClone(base)
  delete local.limits.output_bytes
  remote.limits.output_bytes = 200
  const result = rebaseGraph(base, local, remote)
  assert.deepEqual(result.conflicts, [{ path: "graph.limits.output_bytes", saved: 200, local: undefined }])
  assert.equal(Object.hasOwn(result.definition.limits, "output_bytes"), false)
})

test("a conflicting step replacement exposes the two steps, not only their kinds", () => {
  const base = graph(), local = structuredClone(base), remote = structuredClone(base)
  local.nodes[0] = { ...createGraphNode("condition", "agent", ""), label: "Local check" }
  remote.nodes[0] = { ...createGraphNode("condition", "agent", ""), label: "Saved check" }
  const result = rebaseGraph(base, local, remote)
  assert.deepEqual(result.conflicts, [{ path: "nodes.agent", saved: remote.nodes[0], local: local.nodes[0] }])
  assert.deepEqual(result.definition.nodes, local.nodes)
})

test("a template is an independent editable definition with no publication identity", () => {
  const original = graph(), draft = templateDraft(original)
  assert.equal(draft.id, ""); assert.equal(draft.name, "")
  draft.nodes[0].label = "Edited template"
  assert.equal(original.nodes[0].label, "agent")
})

test("copying does not depend on the visible library or mutate the source definition", () => {
  const original = { ...graph(), id: "printum-default" }
  const retiredCopyId = `${original.id}-copy`
  const first = copyGraphDraft(original, "copy"), second = copyGraphDraft(original, "copy")
  assert.equal(new Set([original.id, retiredCopyId, first.id, second.id]).size, 4)
  assert.deepEqual({ ...first, id: original.id, name: original.name }, original)
  assert.equal(first.name, "Example (copy)")
  first.nodes[0].label = "Edited copy"
  assert.equal(original.nodes[0].label, "agent")
  assert.equal(second.nodes[0].label, "agent")
})

test("a handoff survives copying a graph but not disconnecting its source or duplicating the recipient", () => {
  const original = graph()
  const recipient = createGraphNode("agent", "report", "test")
  assert.equal(recipient.kind, "agent")
  recipient.handoff_sources = ["agent"]
  original.nodes.push(createGraphNode("deterministic", "record", "test"), recipient)
  original.edges = [
    { id: "stop", source_node_id: "agent", on_outcome: "done", target_node_id: "record" },
    { id: "report", source_node_id: "record", on_outcome: "success", target_node_id: "report" },
    { id: "end", source_node_id: "report", on_outcome: "done", target_node_id: null },
  ]
  const copy = copyGraphDraft(original, "copy")
  assert.deepEqual(copy.nodes, original.nodes)
  const duplicate = duplicateGraphNode(copy, "report", () => "end-copy")
  assert.ok(duplicate)
  assert.ok(!("handoff_sources" in duplicate.next.nodes[3]))
  for (const edited of [removeGraphNode(copy, "record"), removeGraphNode(copy, "agent"), setOutcomeTargets(copy, "record", "success", [])]) {
    assert.ok(!("handoff_sources" in edited.nodes.find(node => node.id === "report")!))
  }
  assert.deepEqual(copy.nodes, original.nodes)
})

test("copy identifiers and Unicode names stay inside the draft contract", () => {
  const original = { ...graph(), id: "p".repeat(64), name: "🧪".repeat(200) }
  const copy = copyGraphDraft(original, "копия")
  assert.match(copy.id, /^[a-z][a-z0-9_-]{0,63}$/)
  assert.notEqual(copy.id, original.id)
  assert.equal(copy.name, `${"🧪".repeat(192)} (копия)`)
  assert.equal([...copy.name].length, 200)
})

test("portable submission preserves original duplicate keys and compound fields for the strict server boundary", () => {
  const raw = '{"digest":"abc","definition":{"id":"one","id":"two","future":{"x":[0,false,null]}}}'
  const document = parsePortableDocument(raw)
  assert.deepEqual(document.definition.future, { x: [0, false, null] })
  assert.equal(portableImportBody(raw, { expected_version: 3 }), `{"expected_version":3,"document":${raw}}`)
  assert.equal(portableImportBody(raw, { expected_version: 0, as_copy: true }),
    `{"expected_version":0,"as_copy":true,"document":${raw}}`)
  assert.throws(() => parsePortableDocument("[]"))
  assert.throws(() => portableImportBody(raw, { expected_version: -1 }))
})

test("an external-event wait draft keeps the event unpinned and reports the identity still missing", () => {
  const draft = externalEventWaitDraft()
  assert.deepEqual(JSON.parse(JSON.stringify(draft)), {
    kind: "external_event", trigger: { provider: "", event: "" }, resource: "", version: "", include_body: false, max_cycles: 1,
  })
  assert.deepEqual(externalEventWaitIssues(draft as { trigger: { provider: string; event: string }; resource: string }), ["provider", "event", "resource"])
  const bound = { ...draft, trigger: { provider: "github", event: "pull_request.closed" }, resource: "group/project#12", version: "0f1e2d3c", include_body: true, max_cycles: 3 }
  assert.deepEqual(externalEventWaitIssues(bound), [])
  assert.deepEqual(externalEventWaitIssues({ ...bound, trigger: { ...bound.trigger, event: "  " } }), ["event"])
  assert.deepEqual(externalEventWaitIssues({ ...bound, resource: "   " }), ["resource"])
})

test("every wait kind requires one nonempty reason before save or validate", () => {
  const kinds = ["timer", "read_predicate", "question", "approval", "external_event"] as const
  for (const kind of kinds) {
    const node = waitNode(kind, kind, "")
    assert.equal(blankWaitReasonNodeId([node]), kind, kind)
    assert.equal(waitReasonFieldId(kind), `wait-reason-${kind}`, kind)
    node.reason = "Wait for the synthetic event"
    assert.equal(blankWaitReasonNodeId([node]), null, `${kind} accepts a filled reason`)
    // The server's min_length accepts whitespace, so the editor must not reject it either.
    node.reason = "   "
    assert.equal(blankWaitReasonNodeId([node]), null, `${kind} preserves the server's whitespace contract`)
  }
  const agent = createGraphNode("agent", "agent", "test")
  const second = waitNode("approval", "approval", "")
  assert.equal(blankWaitReasonNodeId([agent, waitNode("timer", "timer", "kept"), second]), "approval")
})

function waitNode<K extends "timer" | "read_predicate" | "question" | "approval" | "external_event">(
  id: string, kind: K, reason: string,
) {
  const node = createGraphNode("wait", id, "")
  if (node.kind !== "wait") throw new Error("expected wait")
  const waits = {
    timer: { kind: "timer", duration_seconds: 1 },
    read_predicate: { kind: "read_predicate", operation: "read", grant_id: "grant", predicate: "true", interval_seconds: 1, max_attempts: 1 },
    question: { kind: "question", question: "Continue?" },
    approval: { kind: "approval", message: "Approve" },
    external_event: externalEventWaitDraft(),
  } as const
  return { ...node, reason, wait: structuredClone(waits[kind]) } as typeof node
}

test("HTTP error retains all typed locations but does not project echoed inputs into field errors", async () => {
  const original = globalThis.fetch
  const detail = [{ loc: ["body", "nodes", 2, "wait", "timeout_seconds"], msg: "Too large", type: "less_than_equal", input: "not for rendering" },
    { loc: ["body", "name"], msg: "Required", type: "missing" }]
  globalThis.fetch = async () => new Response(JSON.stringify({ detail }), { status: 422, headers: { "Content-Type": "application/json" } })
  try {
    await assert.rejects(send("http://test/validate"), (error: unknown) => {
      assert.ok(error instanceof ApiError)
      assert.deepEqual(error.rawDetail, detail)
      assert.deepEqual(validationIssues(error), detail.map(({ type, loc, msg }) => ({ type, loc, msg })))
      return true
    })
  } finally { globalThis.fetch = original }
})

/** The server contract for a saveable definition, checked without a mutation. */
function assertSaves(definition: AgentGraphDefinitionOutput) {
  const nodeIds = new Set(definition.nodes.map(node => node.id))
  assert.ok(definition.nodes.length > 0)
  assert.ok(nodeIds.has(definition.entry_node_id))
  const groups = new Map<string, { ends: number; targets: string[] }>()
  for (const edge of definition.edges) {
    assert.ok(nodeIds.has(edge.source_node_id))
    if (edge.target_node_id !== null) assert.ok(nodeIds.has(edge.target_node_id))
    const key = `${edge.source_node_id}\u0000${edge.on_outcome}`
    const group = groups.get(key) ?? { ends: 0, targets: [] }
    if (edge.target_node_id === null) group.ends += 1
    else group.targets.push(edge.target_node_id)
    groups.set(key, group)
  }
  for (const node of definition.nodes) for (const outcome of node.outcomes) assert.ok(groups.has(`${node.id}\u0000${outcome}`), `${node.id}.${outcome}`)
  for (const [key, group] of groups) {
    assert.ok(group.targets.length + group.ends > 0, key)
    assert.ok(group.ends <= 1, key)
    assert.ok(!(group.ends && group.targets.length), `mixed end and targets: ${key}`)
    assert.equal(new Set(group.targets).size, group.targets.length, key)
  }
  assert.ok([...groups.values()].some(group => group.ends > 0), "an explicit end must remain")
  for (const entry of definition.entries) assert.ok(nodeIds.has(entry.target_node_id))
  for (const output of definition.artifact_outputs) assert.ok(nodeIds.has(output.node_id))
  for (const need of definition.needs) {
    assert.ok(nodeIds.has(need.node_id)); assert.ok(nodeIds.has(need.source_node_id)); assert.notEqual(need.node_id, need.source_node_id)
  }
  for (const node of definition.nodes) for (const binding of Object.values(node.inputs)) {
    if (binding.kind !== "reference") continue
    assert.ok(nodeIds.has(binding.node_id)); assert.notEqual(binding.node_id, node.id)
  }
  for (const id of definition.result_contract?.terminal_edges ?? []) {
    const edge = definition.edges.find(item => item.id === id)
    assert.ok(edge && edge.target_node_id === null)
  }
}

function fanOut(): AgentGraphDefinitionOutput {
  return {
    ...graph(), entry_node_id: "start",
    nodes: [createGraphNode("agent", "start", "test"), createGraphNode("agent", "a", "test"), createGraphNode("agent", "b", "test")],
    edges: [
      { id: "start-a", source_node_id: "start", on_outcome: "done", target_node_id: "a" },
      { id: "start-b", source_node_id: "start", on_outcome: "done", target_node_id: "b" },
      { id: "a-end", source_node_id: "a", on_outcome: "done", target_node_id: null },
      { id: "b-end", source_node_id: "b", on_outcome: "done", target_node_id: null },
    ],
  }
}

test("deleting one target of a fan-out drops its edge and keeps the sibling branch", () => {
  const next = removeGraphNode(fanOut(), "a")
  assert.deepEqual(next.nodes.map(node => node.id), ["start", "b"])
  assert.deepEqual(next.edges.map(edge => edge.id), ["start-b", "b-end"])
  const branch = next.edges.filter(edge => edge.source_node_id === "start" && edge.on_outcome === "done")
  assert.deepEqual(branch.map(edge => edge.target_node_id), ["b"])
  assert.equal(next.entry_node_id, "start")
  assertSaves(next)
})

test("deleting the last target of an outcome keeps one explicit end", () => {
  const single = { ...graph(), entry_node_id: "start",
    nodes: [createGraphNode("agent", "start", "test"), createGraphNode("agent", "b", "test")],
    edges: [
      { id: "start-b", source_node_id: "start", on_outcome: "done", target_node_id: "b" },
      { id: "b-end", source_node_id: "b", on_outcome: "done", target_node_id: null },
    ] }
  const next = removeGraphNode(single, "b")
  assert.deepEqual(next.nodes.map(node => node.id), ["start"])
  assert.deepEqual(next.edges, [{ id: "start-b", source_node_id: "start", on_outcome: "done", target_node_id: null }])
  assertSaves(next)
})

test("deleting a step also removes every declaration that named it or its outputs", () => {
  const base = {
    ...fanOut(),
    entries: [
      { id: "to-a", kind: "api", target_node_id: "a", enabled: true, connection_id: "", schedule: null, event: null },
      { id: "to-start", kind: "api", target_node_id: "start", enabled: true, connection_id: "", schedule: null, event: null },
    ] as AgentGraphDefinitionOutput["entries"],
    artifact_outputs: [
      { id: "a-file", node_id: "a", name: "file", type: "file" },
      { id: "b-file", node_id: "b", name: "file", type: "file" },
    ] as AgentGraphDefinitionOutput["artifact_outputs"],
    needs: [
      { node_id: "b", source_node_id: "a", artifact_ids: ["a-file"] },
      { node_id: "a", source_node_id: "b", artifact_ids: ["b-file"] },
    ] as AgentGraphDefinitionOutput["needs"],
    result_contract: { version: 1, terminal_edges: ["a-end"], inputs: [], outputs: [], predicate: null, required_artifacts: [], evidence: [] } as AgentGraphDefinitionOutput["result_contract"],
  } as AgentGraphDefinitionOutput
  base.entry_node_id = "a"
  base.nodes = base.nodes.map(node => node.id === "b"
    ? { ...node, inputs: { brief: { kind: "reference", node_id: "a", field: "file" } } } as AgentGraphDefinitionOutput["nodes"][number]
    : node)
  const next = removeGraphNode(base, "a")
  assert.deepEqual(next.nodes.map(node => node.id), ["start", "b"])
  assert.equal(next.entry_node_id, "start")
  assert.deepEqual(next.entries.map(entry => entry.id), ["to-start"])
  assert.deepEqual(next.artifact_outputs.map(output => output.id), ["b-file"])
  assert.deepEqual(next.needs, [])
  assert.deepEqual(next.nodes[1].inputs, {})
  assert.equal(next.result_contract, null)
  assert.deepEqual(next.edges.map(edge => edge.id), ["start-b", "b-end"])
  assertSaves(next)
  assert.equal(removeGraphNode(base, "missing"), base)
})

test("deleting an exclusive source retains the binding without converting it", () => {
  const base = fanOut()
  base.nodes = base.nodes.map(node => node.id === "b" ? { ...node, inputs: {
    choice: { kind: "exclusive_reference", sources: [
      { kind: "reference", node_id: "a", field: "file" },
      { kind: "reference", node_id: "start", field: "result" },
    ] },
  } } : node)
  assert.deepEqual(describeNodeRemoval(base, "a")?.removedInputRefs, [{ nodeId: "b", nodeLabel: "b", inputName: "choice" }])
  const binding = removeGraphNode(base, "a").nodes.find(node => node.id === "b")?.inputs.choice
  assert.deepEqual(binding, { kind: "exclusive_reference", sources: [{ kind: "reference", node_id: "start", field: "result" }] })
  assert.deepEqual(invalidExclusiveBinding(removeGraphNode(base, "a").nodes), { nodeId: "b", inputName: "choice" })
})

test("the save guard finds invalid exclusive bindings outside the current node", () => {
  const consumer = createGraphNode("condition", "consumer", "")
  const a = { ...createGraphNode("agent", "a", ""), outputs: ["result"] }
  const b = { ...createGraphNode("agent", "b", ""), outputs: ["result"] }
  const ref = (node_id: string) => ({ kind: "reference" as const, node_id, field: "result" })
  for (const sources of [[], [ref("a")], [ref("a"), ref("a")], [ref("a"), ref("gone")]]) {
    const nodes = [a, b, { ...consumer, inputs: { result: { kind: "exclusive_reference" as const, sources } } }]
    assert.deepEqual(invalidExclusiveBinding(nodes), { nodeId: "consumer", inputName: "result" })
  }
  const valid = [a, b, { ...consumer, inputs: { result: { kind: "exclusive_reference" as const, sources: [ref("a"), ref("b")] } } }]
  assert.equal(invalidExclusiveBinding(valid), null)
  for (const kind of ["timer", "question", "approval", "external_event", "read_predicate"] as const) {
    const wait = { ...waitNode("wait", kind, "Waiting"), inputs: valid[2].inputs }
    assert.deepEqual(invalidExclusiveBinding([a, b, wait]),
      kind === "read_predicate" ? null : { nodeId: "wait", inputName: "result" })
  }
  assert.notEqual(exclusiveBindingFieldId("a-b", "c"), exclusiveBindingFieldId("a", "b-c"))
})

test("a step is not deleted while it carries the last external declaration", () => {
  const base = { ...fanOut(), entries: [
    { id: "support-event", kind: "event", target_node_id: "a", enabled: true, connection_id: "0b3f1c52-6f1d-4f0a-9d4e-2a1a7c5e8d90",
      schedule: null, event: { provider: "slack", event: "message.posted", channel_id: "C0123456789" } },
  ] as AgentGraphDefinitionOutput["entries"] }
  assert.equal(nodeRemovalBlock(base, "a"), "entries")
  assert.equal(removeGraphNode(base, "a"), base)
  assert.equal(nodeRemovalBlock(base, "b"), null)
  assert.equal(nodeRemovalBlock({ ...base, entries: [] }, "a"), null)

  // A second declaration keeps the list explicit and unblocks the removal.
  const other = { id: "api", kind: "api", target_node_id: "start", enabled: true, connection_id: "", schedule: null, event: null } as AgentGraphDefinitionOutput["entries"][number]
  const both = { ...base, entries: [...base.entries, other] }
  assert.equal(nodeRemovalBlock(both, "a"), null)
  const next = removeGraphNode(both, "a")
  assert.deepEqual(next.entries.map(entry => entry.id), ["api"])
  assert.deepEqual(next.nodes.map(node => node.id), ["start", "b"])
  assertSaves(next)
})

/** A draft where deleting "a" touches every declaration the removal can restore. */
function removalDraft(): AgentGraphDefinitionOutput {
  const base = {
    ...fanOut(),
    entries: [
      { id: "to-a", kind: "api", target_node_id: "a", enabled: true, connection_id: "", schedule: null, event: null },
      { id: "to-start", kind: "api", target_node_id: "start", enabled: true, connection_id: "", schedule: null, event: null },
    ] as AgentGraphDefinitionOutput["entries"],
    artifact_outputs: [
      { id: "a-file", node_id: "a", name: "Report", type: "file" },
      { id: "b-file", node_id: "b", name: "Summary", type: "file" },
      { id: "start-file", node_id: "start", name: "Brief", type: "file" },
    ] as AgentGraphDefinitionOutput["artifact_outputs"],
    needs: [
      { node_id: "b", source_node_id: "a", artifact_ids: ["a-file"] },
      { node_id: "b", source_node_id: "start", artifact_ids: ["start-file"] },
    ] as AgentGraphDefinitionOutput["needs"],
    result_contract: { version: 1, terminal_edges: ["a-end"], inputs: [], outputs: [], predicate: null, required_artifacts: [], evidence: [] } as AgentGraphDefinitionOutput["result_contract"],
  } as AgentGraphDefinitionOutput
  base.entry_node_id = "a"
  base.nodes = base.nodes.map(node => node.id === "b"
    ? { ...node, inputs: {
      brief: { kind: "reference", node_id: "a", field: "file" },
      note: { kind: "literal", value: "Before deletion" },
    } }
    : node)
  return base
}

function removalEdit(before: AgentGraphDefinitionOutput, after: AgentGraphDefinitionOutput): GraphEdit {
  return {
    kind: "remove", label: before.nodes.find(node => node.id === "a")?.label ?? "a",
    before, after, beforeSelection: "a", afterSelection: after.nodes[0].id,
  }
}

test("node removal preview lists terminal conversions, dropped fan-out branches, references and entry change", () => {
  const base = removalDraft()
  const impact = describeNodeRemoval(base, "a")
  assert.ok(impact)
  assert.equal(impact.nextEntryNode?.id, "start")
  assert.equal(impact.dropsBranch.length, 1)
  assert.equal(impact.dropsBranch[0].sourceId, "start")
  assert.equal(impact.dropsBranch[0].outcome, "done")
  assert.deepEqual(impact.removedArtifacts, [{ id: "a-file", name: "Report" }])
  assert.deepEqual(impact.removedInputRefs, [{ nodeId: "b", nodeLabel: "b", inputName: "brief" }])
  assert.equal(impact.removedResultEdgesCount, 1)
  assert.equal(impact.clearsResultContract, true)
})

test("replaying a removal restores the exact draft and repeats it exactly", () => {
  const draft = removalDraft()
  assert.ok(draft.result_contract)
  for (const terminal_edges of [["a-end"], ["a-end", "b-end"]]) {
    const before: AgentGraphDefinitionOutput = { ...draft, result_contract: { ...draft.result_contract, terminal_edges } }
    const after = removeGraphNode(before, "a")
    const edit = removalEdit(before, after)
    const beforeJson = JSON.stringify(before), afterJson = JSON.stringify(after)
    const undone = replayGraphEdit(after, edit, "undo")
    const redone = replayGraphEdit(before, edit, "redo")
    assert.ok(undone)
    assert.ok(redone)
    assertSaves(undone)
    assertSaves(redone)
    assert.equal(JSON.stringify(undone), beforeJson, "undo restores the authored draft, including its order")
    assert.equal(JSON.stringify(redone), afterJson, "redo repeats the recorded deletion, including its order")
    assert.equal(JSON.stringify(after), afterJson, "undo does not mutate the draft it reads")
    assert.equal(JSON.stringify(before), beforeJson, "redo does not mutate the draft it reads")
  }
})

test("undo keeps later edits to the process and another block and restores the block in place", () => {
  const before = removalDraft()
  const after = removeGraphNode(before, "a")
  const edit = removalEdit(before, after)
  const renamed: AgentGraphDefinitionOutput = {
    ...after,
    name: "Renamed after delete",
    nodes: after.nodes.map(node => node.id === "b" ? { ...node, label: "Renamed b" } : node),
  }
  const expected: AgentGraphDefinitionOutput = {
    ...before,
    name: renamed.name,
    nodes: before.nodes.map(node => node.id === "b" ? { ...node, label: "Renamed b" } : node),
  }
  const undone = replayGraphEdit(renamed, edit, "undo")
  assert.ok(undone)
  assert.deepEqual(undone, expected)
  assert.deepEqual(undone.nodes.map(node => node.id), ["start", "a", "b"])
  assertSaves(undone)

  const redone = replayGraphEdit(undone, edit, "redo")
  assert.ok(redone)
  assert.equal(redone.name, renamed.name)
  assert.equal(redone.nodes.find(node => node.id === "b")?.label, "Renamed b")
  assert.deepEqual(redone.nodes.map(node => node.id), ["start", "b"])
  assertSaves(redone)
})

test("replay returns null instead of overwriting a reused ID or an overlapping later edit", () => {
  const before = removalDraft()
  const after = removeGraphNode(before, "a")
  const edit = removalEdit(before, after)
  const removedNode = before.nodes.find(node => node.id === "a")

  // The deleted ID came back as a new block.
  const reused = { ...after, nodes: [...after.nodes, { ...createGraphNode("agent", "a", "test"), label: "New a" }] }
  assert.equal(replayGraphEdit(reused, edit, "undo"), null)

  // The removed block is already back, so the undo is not pending.
  assert.ok(removedNode)
  const restored = { ...after, nodes: [...after.nodes, structuredClone(removedNode)] }
  assert.equal(replayGraphEdit(restored, edit, "undo"), null)

  // The deletion is already applied, so the redo is not pending either.
  assert.equal(replayGraphEdit(after, edit, "redo"), null)

  // A later transition edit intersects the edges the undo would restore.
  const rewired = { ...after, edges: [...after.edges, { id: "extra", source_node_id: "start", on_outcome: "done", target_node_id: "b" }] }
  assert.equal(replayGraphEdit(rewired, edit, "undo"), null)

  // A later entry-node change conflicts with the entry the undo would restore.
  assert.equal(replayGraphEdit({ ...after, entry_node_id: "b" }, edit, "undo"), null)

  // A later edit to the same references overlaps the bindings the undo would restore.
  const editedInputs: AgentGraphDefinitionOutput = {
    ...after,
    nodes: after.nodes.map(node => node.id === "b"
      ? { ...node, inputs: { note: { kind: "literal", value: "Later edit" } } } as AgentGraphDefinitionOutput["nodes"][number]
      : node),
  }
  assert.equal(replayGraphEdit(editedInputs, edit, "undo"), null)
})

test("consecutive removals undo and redo one step at a time", () => {
  const first = fanOut()
  const afterFirst = removeGraphNode(first, "a")
  const second = removeGraphNode(afterFirst, "b")
  const edits: GraphEdit[] = [
    { kind: "remove", label: "a", before: first, after: afterFirst, beforeSelection: "a", afterSelection: "start" },
    { kind: "remove", label: "b", before: afterFirst, after: second, beforeSelection: "b", afterSelection: "start" },
  ]
  assert.deepEqual(replayGraphEdit(second, edits[1], "undo"), afterFirst)
  assert.deepEqual(replayGraphEdit(afterFirst, edits[0], "undo"), first)
  assert.deepEqual(replayGraphEdit(first, edits[0], "redo"), afterFirst)
  assert.deepEqual(replayGraphEdit(afterFirst, edits[1], "redo"), second)
})

test("replay refuses a merge that would leave a dangling reference", () => {
  const before = removalDraft()
  const after = removeGraphNode(before, "a")
  const edit = removalEdit(before, after)
  const dangling: AgentGraphDefinitionOutput = {
    ...after,
    nodes: after.nodes.map(node => node.id === "start"
      ? { ...node, inputs: { ghost: { kind: "reference", node_id: "ghost", field: "file" } } } as AgentGraphDefinitionOutput["nodes"][number]
      : node),
  }
  assert.equal(replayGraphEdit(dangling, edit, "undo"), null)
})

test("replaying a duplicate removes the inserted block and repeats it in authored order", () => {
  const before = fanOut()
  const duplicated = duplicateGraphNode(before, "a", () => "start-copy", "copy")
  assert.ok(duplicated)
  const after = duplicated.next
  assertSaves(after)
  const edit: GraphEdit = {
    kind: "duplicate",
    label: after.nodes.find(node => node.id === duplicated.duplicatedId)?.label ?? duplicated.duplicatedId,
    before, after, beforeSelection: "a", afterSelection: duplicated.duplicatedId,
  }
  assert.deepEqual(replayGraphEdit(after, edit, "undo"), before)
  assert.deepEqual(replayGraphEdit(before, edit, "redo"), after)

  const renamed: AgentGraphDefinitionOutput = {
    ...after,
    nodes: after.nodes.map(node => node.id === "b" ? { ...node, label: "Renamed b" } : node),
  }
  const undone = replayGraphEdit(renamed, edit, "undo")
  assert.ok(undone)
  assert.deepEqual(undone.nodes.map(node => node.id), ["start", "a", "b"])
  assert.equal(undone.nodes.find(node => node.id === "b")?.label, "Renamed b")
  assertSaves(undone)
})

test("undoing the first link can restore an unconfigured outcome without dropping a later rename", () => {
  const before = { ...graph(), edges: [] }
  const after = graph()
  const edit: GraphEdit = { kind: "connect", label: "done", before, after, beforeSelection: "agent", afterSelection: "agent" }
  assert.deepEqual(replayGraphEdit({ ...after, name: "Renamed" }, edit, "undo"), { ...before, name: "Renamed" })
})

test("replaying a transition change rewires one edge without touching the rest of the draft", () => {
  const before: AgentGraphDefinitionOutput = {
    ...graph(), entry_node_id: "start",
    nodes: [createGraphNode("agent", "start", "test"), createGraphNode("agent", "b", "test")],
    edges: [
      { id: "start-b", source_node_id: "start", on_outcome: "done", target_node_id: "b" },
      { id: "b-end", source_node_id: "b", on_outcome: "done", target_node_id: null },
    ],
  }
  assertSaves(before)
  const after = { ...before, edges: [{ ...before.edges[0], target_node_id: null }, before.edges[1]] }
  assertSaves(after)
  const edit: GraphEdit = { kind: "connect", label: "start", before, after, beforeSelection: "start", afterSelection: "b" }
  assert.deepEqual(replayGraphEdit(after, edit, "undo"), before)
  assert.deepEqual(replayGraphEdit(before, edit, "redo"), after)

  const rewired = { ...after, edges: [{ ...after.edges[0], on_outcome: "other" }, after.edges[1]] }
  assert.equal(replayGraphEdit(rewired, edit, "undo"), null)
})

test("validation status clears active passed state on 200 -> 503 failure or edit-after-200 and recovers on 200 -> 503 -> 200", () => {
  const s1 = JSON.stringify({ v: 1 })
  const s2 = JSON.stringify({ v: 2 })

  const idle: ValidationRecord = { status: "idle" }
  assert.equal(resolveValidationDisplay(idle, s1).kind, "idle")

  // 200 pass
  const passed: ValidationRecord = { status: "passed", source: s1, limit: 100 }
  assert.deepEqual(resolveValidationDisplay(passed, s1), { kind: "passed", limit: 100, hadPreviousPass: false })

  // Edit after 200 -> stale (not passed!)
  assert.deepEqual(resolveValidationDisplay(passed, s2), { kind: "stale", hadPreviousPass: true })

  // 200 -> 503 -> failed (never active passed!)
  const failedAfterPass: ValidationRecord = { status: "failed", source: s1, previousPassedSource: s1 }
  assert.deepEqual(resolveValidationDisplay(failedAfterPass, s1), { kind: "failed", hadPreviousPass: true })

  // 200 -> 503 -> 200 -> passed again
  const recovered: ValidationRecord = { status: "passed", source: s1, limit: 100 }
  assert.deepEqual(resolveValidationDisplay(recovered, s1), { kind: "passed", limit: 100, hadPreviousPass: false })
})

test("copy and template keep the embedded executor", () => {
  const base = graph()
  const executor = createGraphNode("agent", "executor", "test")
  if (executor.kind !== "agent") throw new Error("expected agent")
  base.executor = executor
  const copy = copyGraphDraft(base, "copy")
  assert.deepEqual(copy.executor, base.executor)
  assert.notEqual(copy.id, base.id)
  const template = templateDraft(base)
  assert.deepEqual(template.executor, base.executor)
  assert.equal(template.id, "")
})

test("an embedded executor retargets its delivery gate to the current process", () => {
  const base = graph()
  const executor = createGraphNode("agent", "executor", "test")
  if (executor.kind !== "agent") throw new Error("expected agent")
  base.executor = executor
  base.nodes.push({
    kind: "evidence_gate", id: "gate", label: "Gate", subject: [], deciders: ["agent"],
    required_decisions: 1, distinct_model: false, success_outcome: "approved", blocked_outcome: "blocked",
    outputs: ["decisions"], verdicts: [],
    delivery: {
      artifact_id: "plan", process_id: "old", process_revision: 1, follow_latest: false, grant_id: "grant",
      project_id: null, target_ref: null, deadline: "2099-01-01T00:00:00Z",
      external_decision: { kind: "gitlab_review", marker: "taskonaut-decision", approvers: [{ user_id: 7, username: "reviewer" }] },
    },
  } as unknown as AgentGraphDefinitionOutput["nodes"][number])
  const retargeted = withEmbeddedDeliveryTarget(base, "renamed")
  const gate = retargeted.nodes.find(node => node.id === "gate")
  assert.equal(gate?.kind, "evidence_gate")
  assert.equal(gate?.kind === "evidence_gate" ? gate.delivery?.process_id : null, "renamed")
  assert.equal(gate?.kind === "evidence_gate" ? gate.delivery?.follow_latest : null, true)
  assert.equal(gate?.kind === "evidence_gate" ? gate.delivery?.process_revision : null, 1)
})

test("rebase keeps an executor added by the saved draft", () => {
  const base = graph(), local = graph(), remote = graph()
  const executor = createGraphNode("agent", "executor", "test")
  if (executor.kind !== "agent") throw new Error("expected agent")
  remote.executor = executor
  const rebased = rebaseGraph(base, local, remote)
  assert.deepEqual(rebased.definition.executor, executor)
  assert.deepEqual(rebased.conflicts, [])
})
