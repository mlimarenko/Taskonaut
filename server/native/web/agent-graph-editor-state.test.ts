import assert from "node:assert/strict"
import test from "node:test"
import {
  copyGraphDraft, describeNodeRemoval, nodeRemovalBlock, rebaseGraph, removeGraphNode, removeGraphNodeWithSnapshot,
  resolveValidationDisplay, templateDraft, undoNodeRemoval, parsePortableDocument, portableImportBody,
  uneditableNumberPaths, externalEventWaitDraft, externalEventWaitIssues, incomingTransitions, outcomeHintKey,
  blankWaitReasonNodeId, waitReasonFieldId,
  type ValidationRecord,
} from "./agent-graph-editor-state.ts"
import { createGraphNode } from "./agent-graph-fields-model.ts"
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

test("overlapping and remote-deleted nodes require an explicit conflict choice", () => {
  const base = graph(), local = structuredClone(base), remote = structuredClone(base)
  local.name = "Local"; remote.name = "Remote"
  local.nodes[0].label = "Edited"; remote.nodes = []
  const result = rebaseGraph(base, local, remote)
  assert.deepEqual(result.conflicts, ["graph.name", "nodes.agent"])
  assert.equal(result.definition.nodes[0].label, "Edited")
  assert.equal(local.name, "Local")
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
  assert.equal(portableImportBody(raw, 3), `{"expected_version":3,"document":${raw}}`)
  assert.throws(() => parsePortableDocument("[]"))
  assert.throws(() => portableImportBody(raw, -1))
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

test("node removal preview lists terminal conversions, dropped fan-out branches, references and entry change, and undo preserves other edits", () => {
  const base = {
    ...fanOut(),
    entries: [
      { id: "to-a", kind: "api", target_node_id: "a", enabled: true, connection_id: "", schedule: null, event: null },
      { id: "to-start", kind: "api", target_node_id: "start", enabled: true, connection_id: "", schedule: null, event: null },
    ] as AgentGraphDefinitionOutput["entries"],
    artifact_outputs: [
      { id: "a-file", node_id: "a", name: "Report", type: "file" },
      { id: "b-file", node_id: "b", name: "Summary", type: "file" },
    ] as AgentGraphDefinitionOutput["artifact_outputs"],
    needs: [
      { node_id: "b", source_node_id: "a", artifact_ids: ["a-file"] },
    ] as AgentGraphDefinitionOutput["needs"],
    result_contract: { version: 1, terminal_edges: ["a-end"], inputs: [], outputs: [], predicate: null, required_artifacts: [], evidence: [] } as AgentGraphDefinitionOutput["result_contract"],
  } as AgentGraphDefinitionOutput
  base.entry_node_id = "a"
  base.nodes = base.nodes.map(node => node.id === "b"
    ? { ...node, inputs: { brief: { kind: "reference", node_id: "a", field: "file" } } } as AgentGraphDefinitionOutput["nodes"][number]
    : node)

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

  // Delete node "a", then make an unrelated draft edit (rename the graph), then Undo.
  const removed = removeGraphNodeWithSnapshot(base, "a")
  assert.ok(removed)
  const editedAfterDelete: AgentGraphDefinitionOutput = { ...removed.next, name: "Edited after delete" }
  const undone = undoNodeRemoval(editedAfterDelete, removed.snapshot)

  assert.equal(undone.name, "Edited after delete", "undo preserves unrelated unsaved draft edits")
  assert.equal(undone.entry_node_id, "a", "entry node is restored")
  assert.deepEqual(undone.nodes.map(node => node.id), ["start", "a", "b"])
  assert.ok(undone.edges.some(edge => edge.id === "start-a" && edge.target_node_id === "a"))
  assert.ok(undone.edges.some(edge => edge.id === "a-end" && edge.target_node_id === null))
  assert.ok(undone.artifact_outputs.some(output => output.id === "a-file"))
  assert.ok(undone.needs.some(need => need.source_node_id === "a" && need.node_id === "b"))
  assert.deepEqual(undone.nodes.find(node => node.id === "b")?.inputs, { brief: { kind: "reference", node_id: "a", field: "file" } })
  assert.deepEqual(undone.result_contract?.terminal_edges, ["a-end"])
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
