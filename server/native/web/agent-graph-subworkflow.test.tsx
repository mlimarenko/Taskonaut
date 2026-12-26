import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { AgentGraphDefinitionOutput, SubworkflowNodeOutput } from "./generated/api"
import { BackgroundReadProvider } from "./background-read-state"
import { setLocale } from "./i18n"

registerHooks({ load(url, context, nextLoad) {
  if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
  return nextLoad(url, context)
} })
const { SubworkflowSummary, SubworkflowViewer, parentRoutesForExit } = await import("./agent-graph-subworkflow")

setLocale("en")
const child = {
  id: "call", kind: "subworkflow", label: "Review", graph_id: "review", revision: 3,
  inputs: { document: { kind: "input", key: "document" } }, fan_out: null,
  outcomes: ["accepted", "rejected"], success_outcome: "accepted", failure_outcome: "rejected",
  terminal_maps: {}, outputs: [], max_attempts: 1, on_error: "collect", workspace: "none",
} as unknown as SubworkflowNodeOutput
const parent = {
  parameters: [], nodes: [child, { id: "next", label: "Ship" }],
  edges: [{ id: "e", source_node_id: "call", target_node_id: "next", on_outcome: "accepted" }],
} as unknown as AgentGraphDefinitionOutput

test("subprocess summary exposes pinned call, inputs and parent routes", () => {
  const html = renderToStaticMarkup(<SubworkflowSummary node={child} definition={parent} onOpen={() => {}} onSelect={() => {}} />)
  assert.match(html, /review/)
  assert.match(html, /r3/)
  assert.match(html, /document/)
  assert.match(html, /Single call/)
  assert.match(html, /Ship/)
  assert.match(html, /Unmapped exit/)
  assert.match(html, /Open subprocess/)
})

test("unpinned subprocess cannot open and explains why", () => {
  const html = renderToStaticMarkup(<SubworkflowSummary node={{ ...child, revision: null }} definition={parent} onOpen={() => {}} onSelect={() => {}} />)
  assert.match(html, /Not pinned/)
  assert.match(html, /disabled/)
  assert.match(html, /exact subprocess revision is unavailable/)
})

test("viewer starts in a read-only loading state for the requested revision", () => {
  const html = renderToStaticMarkup(<BackgroundReadProvider>
    <SubworkflowViewer node={child} parent={parent} models={[]} grants={[]} onBack={() => {}} onParentSelect={() => {}} />
  </BackgroundReadProvider>)
  assert.match(html, /review · r3/)
  assert.match(html, /Read-only subprocess/)
  assert.match(html, /Loading subprocess/)
})

test("child terminal edge resolves only its declared parent outcome", () => {
  const mapped = { ...child, terminal_maps: { ok: { outcome: "success", outputs: [], rework: false }, bad: { outcome: "failure", outputs: [], rework: false } } }
  assert.deepEqual(parentRoutesForExit(mapped, parent, "ok").map(edge => edge.target_node_id), ["next"])
  assert.deepEqual(parentRoutesForExit(mapped, parent, "bad"), [])
  assert.deepEqual(parentRoutesForExit(mapped, parent, "unknown"), [])
})
