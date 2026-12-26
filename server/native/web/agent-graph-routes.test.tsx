import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createGraphNode } from "./agent-graph-fields-model"
import { setLocale } from "./i18n"
import type { AgentGraphDefinitionOutput } from "./generated/api"

import { NodeTransitionsPanel } from "./agent-graph-node-wiring"

test("route list presents an outcome and all destination names", () => {
  setLocale("en")
  const start = createGraphNode("agent", "start", "preview")
  const left = { ...createGraphNode("agent", "left-id", "preview"), label: "Review" }
  const right = { ...createGraphNode("agent", "right-id", "preview"), label: "Publish" }
  const definition = {
    nodes: [start, left, right],
    edges: [
      { id: "one", source_node_id: "start", on_outcome: "done", target_node_id: "left-id" },
      { id: "two", source_node_id: "start", on_outcome: "done", target_node_id: "right-id" },
    ],
  } as AgentGraphDefinitionOutput
  const markup = renderToStaticMarkup(<NodeTransitionsPanel definition={definition} nodeId="start" onChange={() => {}} onPending={() => {}} />)
  assert.match(markup, /data-outcome-row="done"[^>]*>.*done.*Review, Publish/)
  assert.doesNotMatch(markup, /left-id|right-id/)
})
