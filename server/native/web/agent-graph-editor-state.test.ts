import assert from "node:assert/strict"
import test from "node:test"
import { rebaseGraph, templateDraft, parsePortableDocument, portableImportBody, uneditableNumberPaths, externalEventWaitDraft, externalEventWaitIssues, incomingTransitions, outcomeHintKey } from "./agent-graph-editor-state.ts"
import { createGraphNode } from "./agent-graph-fields-model.ts"
import { ApiError, send, validationIssues } from "./api.ts"
import type { AgentGraphDefinitionOutput } from "./generated/api"

function graph(): AgentGraphDefinitionOutput {
  return { id: "example", name: "Example", entry_node_id: "agent", nodes: [createGraphNode("agent", "agent", "test")],
    limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
    edges: [{ id: "end", source_node_id: "agent", on_outcome: "done", target_node_id: null }], system_policy: "native-v1", allow_entry_override: false, result_contract: null }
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

test("HTTP error retains all typed locations but does not project echoed inputs into field errors", async () => {
  const original = globalThis.fetch
  const detail = [{ loc: ["body", "nodes", 2, "wait", "timeout_seconds"], msg: "Too large", type: "less_than_equal", input: "not for rendering" },
    { loc: ["body", "name"], msg: "Required", type: "missing" }]
  globalThis.fetch = async () => new Response(JSON.stringify({ detail }), { status: 422, headers: { "Content-Type": "application/json" } })
  try {
    await assert.rejects(send("http://test/validate"), (error: unknown) => {
      assert.ok(error instanceof ApiError)
      assert.deepEqual(error.rawDetail, detail)
      assert.deepEqual(validationIssues(error), detail.map(({ loc, msg }) => ({ loc, msg })))
      return true
    })
  } finally { globalThis.fetch = original }
})
