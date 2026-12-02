import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { ApiError } from "./api"
import { WorkflowErrors } from "./workflow-errors"
import { createGraphNode } from "./agent-graph-fields-model"

test("workflow validation displays field location and message without echoed input", () => {
  const error = new ApiError("Invalid value", 422, "http", [
    { loc: ["body", "engineering_contract", "deadline"], msg: "Invalid deadline", input: "private input" },
  ])
  const markup = renderToStaticMarkup(<WorkflowErrors error={error} />)
  assert.match(markup, /body\.engineering_contract\.deadline/)
  assert.match(markup, /Invalid deadline/)
  assert.doesNotMatch(markup, /private input/)
})

test("error navigation stays disabled while an authored field is pending", () => {
  const error = new ApiError("Invalid grant", 422, "http", [{ loc: ["body", "nodes", 0, "grant_id"], msg: "Invalid grant" }])
  const nodes = [createGraphNode("deterministic", "read", "")]
  const pending = renderToStaticMarkup(<WorkflowErrors error={error} nodes={nodes} onSelect={() => {}} selectionDisabled />)
  const ready = renderToStaticMarkup(<WorkflowErrors error={error} nodes={nodes} onSelect={() => {}} />)
  assert.match(pending, /<button[^>]*disabled=""/)
  assert.doesNotMatch(ready, /<button[^>]*disabled=""/)
})
