import assert from "node:assert/strict"
import test from "node:test"
import { exportAgentGraph, importAgentGraph, validateAgentGraph } from "./generated/api"
import { ApiError, validationIssues } from "./api"
import { parseImportDocument, parsePortableDocument, portableImportBody, bundleImportBody } from "./agent-graph-editor-state"
import { bundleExportFilename, exportGraphBundleBlob, exportGraphDocument, readGraphPublication } from "./agent-graph-portable-data"
import { client } from "./generated/api/client.gen"

test("portable download preserves integers outside JavaScript precision byte for byte", async () => {
  const previous = globalThis.fetch, previousBase = client.getConfig().baseUrl
  const raw = '{"definition":{"id":"precise","nodes":[{"inputs":{"value":{"kind":"literal","value":9007199254740993}}}]},"digest":"' + "a".repeat(64) + '"}'
  client.setConfig({ baseUrl: "http://preview.test" })
  globalThis.fetch = async () => new Response(raw, { headers: { "Content-Type": "application/json" } })
  try {
    const file = await exportGraphDocument({ id: "precise", revision: 1 })
    assert.equal(await file.text(), raw)
    assert.notEqual(JSON.stringify(JSON.parse(raw)), raw)
  } finally { globalThis.fetch = previous; client.setConfig({ baseUrl: previousBase }) }
})

test("internal publication view and export use direct revision endpoints", async () => {
  const previous = globalThis.fetch, previousBase = client.getConfig().baseUrl, requests: string[] = []
  client.setConfig({ baseUrl: "http://preview.test" })
  globalThis.fetch = async (input, init) => {
    const request = new Request(input, init)
    requests.push(new URL(request.url).pathname)
    return new Response(JSON.stringify(requests.length === 1
      ? { graph: { id: "internal", revision: 3 }, definition: { id: "internal", internal: true }, digest: "a".repeat(64), author_id: "actor", created_at: "2026-01-01" }
      : { definition: { id: "internal", internal: true }, digest: "a".repeat(64) }),
    { headers: { "Content-Type": "application/json" } })
  }
  try {
    const graph = { id: "internal", revision: 3 }
    const publication = await readGraphPublication(graph)
    assert.equal(publication.definition.internal, true)
    await exportGraphDocument(graph)
    assert.deepEqual(requests, ["/api/settings/agent-graphs/internal/revisions/3", "/api/settings/agent-graphs/internal/revisions/3/export"])
  } finally { globalThis.fetch = previous; client.setConfig({ baseUrl: previousBase }) }
})

test("generated import submits original authored bytes once and preserves server error locations", async () => {
  const previous = globalThis.fetch, requests: Request[] = []
  const raw = '{"digest":"' + "a".repeat(64) + '","definition":{"id":"first","id":"second"}}'
  globalThis.fetch = async (input, init) => {
    requests.push(new Request(input, init))
    return new Response(JSON.stringify({ detail: [{ loc: ["body", "document", "definition"], msg: "Ambiguous document", type: "value_error" }] }), { status: 422, headers: { "Content-Type": "application/json" } })
  }
  try {
    const options = { expected_version: 7 }
    await assert.rejects(importAgentGraph({ baseUrl: "http://preview.test", body: { ...options, document: parsePortableDocument(raw) },
      bodySerializer: () => portableImportBody(raw, options) }), (error: unknown) => {
      assert.ok(error instanceof ApiError)
      assert.deepEqual(validationIssues(error)[0].loc, ["body", "document", "definition"])
      return true
    })
    assert.equal(requests.length, 1)
    assert.equal(await requests[0].text(), portableImportBody(raw, options))
    assert.equal(requests[0].method, "POST")
    assert.equal(new URL(requests[0].url).pathname, "/api/settings/agent-graphs/import")
  } finally { globalThis.fetch = previous }
})

test("importing as a copy sends the creation option and original file with precise integers", async () => {
  const previous = globalThis.fetch, requests: Request[] = []
  const raw = '{"definition":{"id":"precise","nodes":[{"inputs":{"value":{"kind":"literal","value":9007199254740993}}}]},"digest":"' + "a".repeat(64) + '"}'
  const options = { expected_version: 0, as_copy: true }
  globalThis.fetch = async (input, init) => {
    requests.push(new Request(input, init))
    return Response.json({ version: 1, published_revision: null, definition: { id: "graph-copy" } })
  }
  try {
    const { data } = await importAgentGraph({ baseUrl: "http://preview.test", body: { ...options, document: parsePortableDocument(raw) },
      bodySerializer: () => portableImportBody(raw, options) })
    assert.equal(data.definition.id, "graph-copy")
    assert.equal(requests.length, 1)
    assert.equal(requests[0].method, "POST")
    assert.equal(await requests[0].text(), `{"expected_version":0,"as_copy":true,"document":${raw}}`)
  } finally { globalThis.fetch = previous }
})

test("generated validation and export do not publish, select or dispatch", async () => {
  const previous = globalThis.fetch, requests: Request[] = []
  const node = { id: "decision", label: "Decision", inputs: {}, outputs: [],
    limits: { visits: 1, inference_requests: 1, deadline_seconds: 60 }, kind: "decision" as const,
    selection: { model: "decisions-alias", effort: null }, instructions: "Choose a route",
    outcomes: ["yes", "no"], choices: { yes: "Proceed", no: "Stop" } }
  const definition = { id: "example", name: "Example", entry_node_id: node.id, nodes: [node],
    edges: node.outcomes.map((on_outcome, index) => ({ id: `edge-${index}`, source_node_id: node.id, on_outcome, target_node_id: null })) }
  const portable = { definition: { ...definition, custom_preserved: { nested: [0, false] } }, digest: "b".repeat(64) }
  globalThis.fetch = async (input, init) => {
    const request = new Request(input, init); requests.push(request)
    return new Response(JSON.stringify(request.method === "GET" ? portable : { valid: true, installation_model_steps: 100 }), { headers: { "Content-Type": "application/json" } })
  }
  try {
    const validation = await validateAgentGraph({ baseUrl: "http://preview.test", body: definition })
    assert.equal(validation.data.valid, true)
    const exported = await exportAgentGraph({ baseUrl: "http://preview.test", path: { graph_id: "example", revision: 3 } })
    assert.deepEqual(exported.data, portable)
    assert.deepEqual(JSON.parse(await requests[0].text()), definition)
    assert.deepEqual(requests.map(request => [request.method, new URL(request.url).pathname]), [
      ["POST", "/api/settings/agent-graphs/validate"], ["GET", "/api/settings/agent-graphs/example/revisions/3/export"],
    ])
  } finally { globalThis.fetch = previous }
})

test("bundle parse, import body, and export preserve raw bytes and validate format", async () => {
  const singleRaw = '{"definition":{"id":"precise"},"digest":"' + "a".repeat(64) + '"}'
  assert.deepEqual(parseImportDocument(singleRaw), parsePortableDocument(singleRaw))

  const bundleRaw = '{"format":"taskonaut-process-bundle","version":1,"exported_at":"2026-12-21T00:00:00+00:00","processes":[{"graph_id":"precise","name":"Precise","source":"published","revision":1,"dependency":false,"document":{"definition":{"id":"precise","nodes":[{"inputs":{"v":{"kind":"literal","value":9007199254740993}}}]},"digest":"' + "a".repeat(64) + '"}}],"skipped":[{"graph_id":"draft_only","name":"Draft","reason":"no_publication"}]}'
  assert.equal((parseImportDocument(bundleRaw) as { format?: string }).format, "taskonaut-process-bundle")
  assert.throws(() => parseImportDocument('{"format":"taskonaut-process-bundle","version":2,"exported_at":"2026-12-21T00:00:00+00:00","processes":[]}'))
  assert.throws(() => parseImportDocument('[]'))

  const options = { mode: "upsert" as const, publish: true, selected_graph_ids: ["precise"], expected_versions: { precise: 2 } }
  const rawWithDup = '{"format":"taskonaut-process-bundle","version":1,"exported_at":"2026-12-21T00:00:00+00:00","processes":[{"graph_id":"precise","graph_id":"other"}]}'
  assert.equal(bundleImportBody(rawWithDup, options), `${JSON.stringify(options).slice(0, -1)},"document":${rawWithDup}}`)

  const previous = globalThis.fetch, previousBase = client.getConfig().baseUrl
  client.setConfig({ baseUrl: "http://preview.test" })
  globalThis.fetch = async () => new Response(bundleRaw, { headers: { "Content-Type": "application/json" } })
  try {
    const { blob, summary } = await exportGraphBundleBlob({ graph_ids: ["precise"], source: "published", include_dependencies: true })
    assert.equal(await blob.text(), bundleRaw)
    assert.equal(summary.processes.length, 1)
    assert.equal(summary.skipped.length, 1)
    assert.equal(bundleExportFilename(summary.processes), "precise-1.json")
    assert.match(bundleExportFilename([{ graph_id: "a", revision: 1 }, { graph_id: "b", revision: null }]), /^taskonaut-processes-\d{4}-\d{2}-\d{2}\.json$/)
  } finally { globalThis.fetch = previous; client.setConfig({ baseUrl: previousBase }) }
})
