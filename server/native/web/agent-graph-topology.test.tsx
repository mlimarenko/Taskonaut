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

const { AgentGraphTopology, classifyNodeRole, captureOverviewScroll, applyOverviewScroll } = await import("./agent-graph-topology")

setLocale("en")

test("step cards show meaningful subtitles and omit tautological action filler", () => {
  for (const view of ["diagram", "list"] as const) {
    const markup = renderToStaticMarkup(<Tooltip.Provider><AgentGraphTopology
      nodes={[
        { id: "agent", kind: "agent", label: "Analyze issue", modelLabel: "GPT-5" },
        { id: "route", kind: "condition", label: "Is delivery needed?", modelLabel: "Condition" },
        { id: "nested", kind: "subworkflow", label: "Review API changes", modelLabel: "Subworkflow", childSteps: 5 },
      ]}
      edges={[
        { id: "a", source: "agent", target: "route", label: "done" },
        { id: "go", source: "route", target: "nested", label: "review" },
      ]}
      entry="agent" view={view} onSelect={() => {}}
    /></Tooltip.Provider>)
    assert.match(markup, /agent-graph-node-name">Analyze issue<\/span><span class="agent-graph-node-action">GPT-5/)
    assert.match(markup, /agent-graph-node-name">Is delivery needed\?<\/span>/)
    assert.doesNotMatch(markup, /Choose a route|Run a subprocess|Run model instructions/)
    assert.match(markup, /agent-graph-kind">Subprocess<\/span><span class="agent-graph-node-count">Steps: 5/)
  }
})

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

test("topology starts with a compact legend, roving node focus and horizontal captions", () => {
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

  assert.match(markup, /orient="auto" markerUnits="userSpaceOnUse"/)
  assert.match(markup, /aria-label="Show legend"[^>]*aria-expanded="false"/)
  assert.match(markup, /<th scope="row">Links<\/th>/)
  assert.match(markup, /<th scope="row">Steps<\/th>/)
  assert.match(markup, /Into the selected step/)
  assert.match(markup, /From the selected step/)
  assert.doesNotMatch(markup, /agent-graph-node-model/)

  // No 90-degree rotated captions.
  assert.doesNotMatch(markup, /rotate\(-90deg\)/)

  // Nodes appear before edge buttons in DOM order.
  const firstNodeIndex = markup.indexOf('data-topology-node="start"')
  const firstEdgeIndex = markup.indexOf('data-topology-edge=')
  assert.ok(firstNodeIndex > 0 && firstEdgeIndex > firstNodeIndex, "nodes render before edge buttons in DOM order")
  const edgeButtons = markup.match(/<button[^>]*data-topology-edge=[^>]*>/g) ?? []
  assert.equal(edgeButtons.length, 4)
  assert.equal(edgeButtons.filter(button => button.includes('data-route-tone="incoming"')).length, 1)
  assert.equal(edgeButtons.filter(button => button.includes('data-route-tone="outgoing"')).length, 2)
  assert.match(edgeButtons[0], /aria-description="Into the selected step"/)
  assert.match(edgeButtons[2], /aria-description="From the selected step"/)
  assert.doesNotMatch(edgeButtons[3], /aria-description=/)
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
  assert.match(markup, /agent-graph-node-flag-warning[^>]*aria-label="Transition missing"/)
  assert.match(markup, /Transition missing/)
  // A gate that starts delivery says so on its icon row; the preparation graph stays read-only.
  assert.match(markup, /agent-graph-node-flag-delivery[^>]*aria-label="MR delivery"[^>]*title="Approval starts the delivery process/)
  assert.match(markup, /data-topology-node="finish"[^>]*aria-label="Finish[^"]*MR delivery/)
  assert.doesNotMatch(markup, /data-graph-connect|agent-graph-node-actions|data-editable/)
})

test("only editable transition diagrams expose step actions, with a single keyboard anchor", () => {
  const example = {
    nodes: [{ id: "a", label: "Intake", modelLabel: "Agent" }, { id: "b", label: "Review", modelLabel: "Agent", delivery: "example-delivery" }],
    edges: [{ id: "e", source: "a", target: "b", label: "done" }],
    entry: "a", selected: "b", onSelect() {},
    actions: {
      touch: false, connect() {}, remove() {}, add: () => null,
      removalError: () => null, connectionError: () => null,
    },
  }
  const render = (mode: "transitions" | "data", view: "diagram" | "list") => renderToStaticMarkup(
    <Tooltip.Provider><AgentGraphTopology {...example} mode={mode} view={view} /></Tooltip.Provider>,
  )
  const diagram = render("transitions", "diagram")
  assert.match(diagram, /tabindex="-1"[^>]*data-graph-connect="a"[^>]*aria-label="Connect from “Intake”"/)
  assert.match(diagram, /tabindex="0"[^>]*data-graph-connect="b"[^>]*aria-label="Connect from “Review”"/)
  assert.match(diagram, /aria-label="Remove step “Review”"/)
  assert.match(diagram, /data-editable="true"/)
  assert.doesNotMatch(diagram, /data-actions=/)
  assert.match(diagram, /height:96px/)
  assert.doesNotMatch(diagram, /height:124px/)
  assert.doesNotMatch(render("data", "diagram"), /data-graph-connect|agent-graph-node-actions/)
  const list = render("transitions", "list")
  assert.doesNotMatch(list, /data-graph-connect|agent-graph-node-actions|data-editable/)
  assert.match(list, />MR delivery</)
  assert.match(diagram, /agent-graph-node-flag-delivery[^>]*aria-label="MR delivery"/)
  assert.doesNotMatch(diagram, />MR delivery</)
})

test("diagram view offers a keyboard-reachable whole-graph overview toggle", () => {
  const graph = (
    <Tooltip.Provider><AgentGraphTopology
      nodes={[
        { id: "start", kind: "agent", label: "Intake", modelLabel: "GPT-5" },
        { id: "finish", kind: "deterministic", label: "Finish", modelLabel: "Deterministic" },
      ]}
      edges={[{ id: "e1", source: "start", target: "finish", label: "done" }]}
      entry="start" view="diagram" onSelect={() => {}}
    /></Tooltip.Provider>
  )
  const markup = renderToStaticMarkup(graph)
  const toggle = markup.match(/<button[^>]*>(?:(?!<\/button>).)*?Show whole graph[\s\S]*?<\/button>/s)?.[0]
  assert.ok(toggle, "the diagram toolbar has a whole-graph overview toggle")
  assert.match(toggle!, /aria-pressed="false"/)
  assert.match(markup, /aria-label="Zoom out"/)
  assert.match(markup, /aria-label="Reset zoom to 100%"/)
  assert.match(markup, /aria-label="Zoom in"/)
  // Nothing is scaled before the command: the default diagram keeps its normal rendering.
  assert.doesNotMatch(markup, /data-overview|scale\(/)

  // The readable list view has no diagram overview command or state.
  const list = renderToStaticMarkup(<Tooltip.Provider><AgentGraphTopology
    nodes={[{ id: "start", kind: "agent", label: "Intake", modelLabel: "GPT-5" }]}
    edges={[{ id: "e1", source: "start", target: null, label: "done" }]}
    entry="start" view="list" onSelect={() => {}}
  /></Tooltip.Provider>)
  assert.doesNotMatch(list, /Show whole graph|data-overview|agent-graph-zoom/)

  // The Russian catalog labels the same control.
  setLocale("ru")
  try {
    assert.match(renderToStaticMarkup(graph), /Показать весь граф/)
  } finally {
    setLocale("en")
  }
})

test("overview scroll protocol captures before entry and restores once on exit", () => {
  const saved: { current: ScrollToOptions | null } = { current: null }
  const calls: ScrollToOptions[] = []
  const viewport = { scrollLeft: 320, scrollTop: 480, scrollTo: (options: ScrollToOptions) => { calls.push(options) } }
  captureOverviewScroll(viewport, saved)
  // A repeated capture keeps the original pre-overview position.
  captureOverviewScroll(viewport, saved)
  assert.deepEqual(saved.current, { left: 320, top: 480 })
  // Entering jumps to the top-left corner...
  applyOverviewScroll(viewport, true, saved)
  assert.deepEqual(calls.at(-1), { left: 0, top: 0 })
  // ...and leaving restores the captured position exactly once.
  applyOverviewScroll(viewport, false, saved)
  assert.deepEqual(calls.at(-1), { left: 320, top: 480 })
  assert.equal(saved.current, null)
  applyOverviewScroll(viewport, false, saved)
  assert.equal(calls.length, 2, "a second exit without a saved position does not scroll")
  // A missing viewport is a no-op.
  applyOverviewScroll(null, true, saved)
  captureOverviewScroll(null, saved)
  assert.equal(calls.length, 2)
  assert.equal(saved.current, null)
})

test("a fixed list surface without toolbar actions omits the empty controls bar", () => {
  const markup = renderToStaticMarkup(<Tooltip.Provider><AgentGraphTopology
    nodes={[{ id: "only", kind: "agent", label: "Only step", modelLabel: "GPT-5" }]}
    edges={[{ id: "end", source: "only", target: null, label: "done" }]}
    entry="only" view="list" showViewToggle={false} onSelect={() => {}}
  /></Tooltip.Provider>)
  assert.doesNotMatch(markup, /agent-graph-topology-controls/)
  assert.match(markup, /class="agent-graph-topology/)
})
