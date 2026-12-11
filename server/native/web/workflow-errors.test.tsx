import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { ApiError } from "./api"
import { setLocale } from "./i18n"
import { WorkflowErrors } from "./workflow-errors"
import { createGraphNode } from "./agent-graph-fields-model"

test("workflow validation displays field location and message without echoed input", () => {
  const error = new ApiError("Invalid value", 422, "http", [
    { type: "value_error", loc: ["body", "engineering_contract", "deadline"], msg: "Invalid deadline", input: "private input", ctx: { limit: 1 } },
  ])
  const markup = renderToStaticMarkup(<WorkflowErrors error={error} />)
  assert.match(markup, /body\.engineering_contract\.deadline/)
  assert.match(markup, /Invalid deadline/)
  assert.doesNotMatch(markup, /private input/)
  assert.doesNotMatch(markup, /limit/)
})

test("wait timeout reason localizes the cause and keeps the raw detail", () => {
  const raw = "Wait timeout must be shorter than the node deadline."
  const error = new ApiError("Invalid value", 422, "http", [
    { type: "wait_timeout_exceeds_deadline", loc: ["body", "nodes", 0, "wait"], msg: raw, input: { timeout_seconds: 5000 } },
  ])
  const nodes = [{ ...createGraphNode("wait", "approval", ""), label: "Согласование релиза" }]
  const expectations = [
    ["ru", "Сделайте тайм-аут ожидания меньше срока шага или увеличьте срок шага.", "Тайм-аут", "Показать узел"],
    ["en", "Lower the wait timeout below the step deadline, or raise the step deadline.", "Timeout", "Show node"],
  ] as const
  for (const [locale, message, field, select] of expectations) {
    setLocale(locale)
    const markup = renderToStaticMarkup(<WorkflowErrors error={error} nodes={nodes} onSelect={() => {}} />)
    const [primary, details] = markup.split("<details")
    assert.ok(primary.includes("Согласование релиза"), locale)
    assert.ok(primary.includes(field), locale)
    assert.ok(primary.includes(message), locale)
    assert.ok(!primary.includes(raw), locale)
    assert.ok(primary.includes(select), locale)
    assert.ok(details?.includes("nodes.0.wait"), locale)
    assert.ok(details?.includes(raw), locale)
    assert.ok(!markup.includes("5000"), locale)
  }
  setLocale("en")
})

test("a blank wait reason localizes the server cause and names the reason field", () => {
  const raw = "String should have at least 1 character"
  const error = new ApiError("Invalid value", 422, "http", [
    { type: "string_too_short", loc: ["body", "nodes", 0, "reason"], msg: raw, input: "" },
  ])
  const nodes = [{ ...createGraphNode("wait", "timer", ""), label: "QA таймер" }]
  const expectations = [
    ["ru", "Укажите причину ожидания.", "Причина"],
    ["en", "Enter a reason for the wait.", "Reason"],
  ] as const
  for (const [locale, message, field] of expectations) {
    setLocale(locale)
    const markup = renderToStaticMarkup(<WorkflowErrors error={error} nodes={nodes} onSelect={() => {}} />)
    const [primary, details] = markup.split("<details")
    assert.ok(primary.includes("QA таймер"), locale)
    assert.ok(primary.includes(field), locale)
    assert.ok(primary.includes(message), locale)
    assert.ok(!primary.includes(raw), locale)
    assert.ok(details?.includes("nodes.0.reason"), locale)
    assert.ok(details?.includes(raw), locale)
  }
  setLocale("en")
})

test("error navigation stays disabled while an authored field is pending", () => {
  const error = new ApiError("Invalid grant", 422, "http", [{ type: "value_error", loc: ["body", "nodes", 0, "grant_id"], msg: "Invalid grant" }])
  const nodes = [createGraphNode("deterministic", "read", "")]
  const pending = renderToStaticMarkup(<WorkflowErrors error={error} nodes={nodes} onSelect={() => {}} selectionDisabled />)
  const ready = renderToStaticMarkup(<WorkflowErrors error={error} nodes={nodes} onSelect={() => {}} />)
  assert.match(pending, /<button[^>]*disabled=""/)
  assert.doesNotMatch(ready, /<button[^>]*disabled=""/)
})
