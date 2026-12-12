import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { SubagentDetail, SubagentStep } from "./generated/api"
import { setLocale } from "./i18n.ts"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    if (url.endsWith(".svg")) return { format: "module", source: 'export default ""', shortCircuit: true }
    return nextLoad(url, context)
  },
})

const { SubagentBody, stepPage } = await import("./workspace")

const runId = "run-subagent"
const sessionId = "a".repeat(32)

function step(ordinal: number, kind: SubagentStep["kind"] = "model_request_completed", tool: string | null = null): SubagentStep {
  return { ordinal, kind, tool, timestamp: "2026-12-12T09:00:00+00:00" }
}

function detail(output: string, paging: boolean, first = 50): SubagentDetail {
  return {
    session_id: sessionId, id: runId, name: "Cicero", status: "completed", output,
    output_paging: paging ? { revision: "a".repeat(64), part: 1, parts: 2 } : null,
    steps: Array.from({ length: first }, (_, index) => step(index + 1)),
    steps_paging: { total: 64, offset: 0, limit: 50 },
    source_turn_id: null, source_step_ordinal: null, source_node_id: null, source_node_name: null,
  }
}

function body(value: SubagentDetail) {
  return renderToStaticMarkup(<SubagentBody detail={value} loading={false} onChange={() => {}} />)
}

test("a long response starts at part one as plain text and exposes both pagers", () => {
  setLocale("en")
  const html = body(detail("**Note** [link](https://example.test/)" + "a".repeat(30_000), true))
  assert.match(html, /Part 1 of 2/)
  assert.match(html, /Recorded steps · 64/)
  assert.match(html, /Steps 1–50 of 64/)
  assert.match(html, /<details open=""/)
  assert.match(html, /<ol class="subagent-steps" start="1">/)
  assert.match(html, /Model request completed/)
  assert.ok(html.includes("**Note**"))
  assert.doesNotMatch(html, /<a href=/)
  assert.doesNotMatch(html, /<strong>/)
})

test("a short response keeps Markdown and links without a pager", () => {
  setLocale("en")
  const html = body(detail("**Note** [link](https://example.test/) ![diagram](https://example.test/image.png)", false))
  assert.match(html, /<strong>Note<\/strong>/)
  assert.match(html, /<a href="https:\/\/example.test\/"[^>]*>link<\/a>/)
  assert.doesNotMatch(html, /<img|image\.png/)
  assert.doesNotMatch(html, /<nav/)
})

test("the last page keeps the global numbers and localizes the recorded actions", () => {
  setLocale("en")
  const value = detail("done", false)
  value.steps_paging = { offset: 50, limit: 50, total: 53 }
  value.steps = [step(51, "tool_call_started"), step(52, "tool_call_failed", "write_file"), step(53, "run_completed")]
  const html = body(value)
  assert.match(html, /Steps 51–53 of 53/)
  assert.match(html, /start="51"/)
  assert.match(html, /Tool call started/)
  assert.match(html, /Tool call failed · Write file/)
  assert.match(html, /Run completed/)
})

test("empty response and log have no inactive page controls", () => {
  setLocale("en")
  const value = detail("", false, 0)
  value.steps_paging.total = 0
  const html = body(value)
  assert.match(html, /No response has been saved yet/)
  assert.match(html, /No steps were recorded/)
  assert.doesNotMatch(html, /page-controls/)
})

test("Russian keeps the same honest ranges and event labels", () => {
  setLocale("ru")
  const html = body(detail("a".repeat(30_000), true))
  assert.match(html, /Часть 1 из 2/)
  assert.match(html, /Записанные шаги · 64/)
  assert.match(html, /Шаги 1–50 из 64/)
  assert.match(html, /Запрос к модели завершен/)
})

test("step pages carry global ordinals across the last page", () => {
  assert.deepEqual(stepPage(64, 50, 50), { start: 51, end: 64, previous: 0, next: null })
  assert.deepEqual(stepPage(64, 0, 50), { start: 1, end: 50, previous: null, next: 50 })
  assert.deepEqual(stepPage(0, 0, 50), { start: 0, end: 0, previous: null, next: null })
})
