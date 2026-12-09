import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { Tooltip } from "radix-ui"
import { setLocale } from "./i18n"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    return nextLoad(url, context)
  },
})

const { AgentGraphTopology, classifyNodeRole } = await import("./agent-graph-topology")

setLocale("en")

test("classifyNodeRole distinguishes start, intermediate, terminal end, mixed, start+end and unconfigured draft warnings", () => {
  const edges = [
    { source: "start", target: "mid" },
    { source: "mid", target: "mixed" },
    { source: "mixed", target: "end" },
    { source: "mixed", target: null },
    { source: "end", target: null },
  ]
  assert.deepEqual(classifyNodeRole({ id: "start" }, edges, "start"), { role: "start", mixed: false, unconfiguredCount: 0 })
  assert.deepEqual(classifyNodeRole({ id: "mid" }, edges, "start"), { role: "intermediate", mixed: false, unconfiguredCount: 0 })
  assert.deepEqual(classifyNodeRole({ id: "mixed" }, edges, "start"), { role: "mixed", mixed: true, unconfiguredCount: 0 })
  assert.deepEqual(classifyNodeRole({ id: "end" }, edges, "start"), { role: "end", mixed: false, unconfiguredCount: 0 })

  // Single-node graph: Start + End combined.
  assert.deepEqual(
    classifyNodeRole({ id: "only" }, [{ source: "only", target: null }], "only"),
    { role: "start-end", mixed: false, unconfiguredCount: 0 },
  )

  // Node with an explicit end AND an unconfigured outcome is NOT a complete terminal End.
  assert.deepEqual(
    classifyNodeRole({ id: "draft", unconfiguredOutcomes: ["retry"] }, [{ source: "draft", target: null }], "start"),
    { role: "intermediate", mixed: false, unconfiguredCount: 1 },
  )
})

test("topology renders an open legend, places nodes before edge buttons in DOM order with roving tabindex, and never rotates captions 90 degrees", () => {
  const markup = renderToStaticMarkup(
    <Tooltip.Provider><AgentGraphTopology
      nodes={[
        { id: "start", kind: "agent", label: "Intake", modelLabel: "GPT-5" },
        { id: "review", kind: "condition", label: "Review", modelLabel: "Condition", unconfiguredOutcomes: ["escalate"] },
        { id: "finish", kind: "deterministic", label: "Finish", modelLabel: "Deterministic", delivery: "example-delivery" },
      ]}
      edges={[
        { id: "e1", source: "start", target: "review", label: "submitted" },
        { id: "e2", source: "review", target: "finish", label: "approved" },
        { id: "e3", source: "review", target: "start", label: "rework" },
        { id: "e4", source: "finish", target: null, label: "done" },
      ]}
      entry="start"
      selected="review"
      workbench
      onSelect={() => {}}
      onTraverse={() => {}}
    /></Tooltip.Provider>,
  )

  // Legend is open by default; model labels stay out of the card face.
  assert.match(markup, /aria-label="Hide legend"[^>]*aria-expanded="true"/)
  assert.match(markup, /<table[^>]*><tbody><tr><th scope="row">Icons<\/th>/)
  assert.doesNotMatch(markup, /agent-graph-node-model/)

  // No 90-degree rotated captions.
  assert.doesNotMatch(markup, /rotate\(-90deg\)/)

  // Nodes appear before edge buttons in DOM order.
  const firstNodeIndex = markup.indexOf('data-topology-node="start"')
  const firstEdgeIndex = markup.indexOf('data-topology-edge=')
  assert.ok(firstNodeIndex > 0 && firstEdgeIndex > firstNodeIndex, "nodes render before edge buttons in DOM order")
  const edgeButtons = markup.match(/<button[^>]*data-topology-edge=[^>]*>/g) ?? []
  assert.equal(edgeButtons.length, 4)
  assert.ok(edgeButtons.every(button => /aria-label=/.test(button) && !/\btitle=/.test(button)),
    "edges keep an accessible name without a native tooltip")

  // Roving tabindex: only the selected node ("review") has tabindex="0"; other nodes and all edges have tabindex="-1".
  assert.match(markup, /data-topology-node="review"[^>]*tabIndex="0"|data-topology-node="review"[^>]*tabindex="0"/)
  assert.match(markup, /data-topology-node="start"[^>]*tabindex="-1"/)
  assert.match(markup, /data-topology-node="finish"[^>]*tabindex="-1"/)
  assert.doesNotMatch(markup, /data-topology-edge=[^>]*tabindex="0"/)

  // Route role classes and unconfigured warning badge appear.
  assert.match(markup, /agent-graph-role-start/)
  assert.match(markup, /agent-graph-role-end/)
  assert.match(markup, /agent-graph-node-unconfigured/)
  assert.match(markup, /Transition missing/)
  // A gate that starts delivery says so on its face; the preparation graph stays read-only.
  assert.match(markup, /agent-graph-node-delivery[^>]*title="Approval starts the delivery process/)
  assert.match(markup, />MR delivery</)
})
