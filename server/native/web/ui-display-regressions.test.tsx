import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { dollars } from "./analytics-format"
import { analyticsChart } from "./analytics-render.js"
import { connectionCaption, toolAccountCaption } from "./connection-instances"
import { localizedCredentialNote } from "./credential-note"
import { catalogs, currentLocale, setLocale } from "./i18n"
import { sessionTitleText } from "./session-title-text"
import { UsdAmount } from "./usd-amount"
import type { PerformanceProcess } from "./generated/api"

// Loading the panel evaluates component stylesheets that Node cannot run.
registerHooks({ load(url, context, nextLoad) {
  if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
  return nextLoad(url, context)
} })
const { RunDetail } = await import("./process-explorer")

test("dropdown menu declares a semantic surface with opaque colors in both themes", () => {
  const css = readFileSync(new URL("../../frontend/theme.css", import.meta.url), "utf8")
  assert.match(css, /\[data-slot="dropdown-menu-content"\]\s*\{\s*background:\s*var\(--ui-glass-elevated\)/)
  assert.match(css, /--ui-glass-elevated:\s*var\(--ui-background\)/)
  assert.match(css, /:root\s*\{[^}]*--ui-background:\s*#[0-9a-f]{6};/i)
  assert.match(css, /html\[data-theme="light"\]\s*\{[^}]*--ui-background:\s*#[0-9a-f]{6};/i)
})

test("USD display shows cents and keeps the full decimal string in its title", () => {
  const previous = currentLocale()
  try {
    const value = "104.731923000000001"
    setLocale("en")
    assert.equal(dollars(104.731923), "$104.73")
    assert.equal(dollars(0), "$0.00")
    assert.equal(dollars(0.0000001), "Less than $0.01")
    assert.equal(dollars(0.01), "$0.01")
    const subCent = renderToStaticMarkup(<UsdAmount value="0.0000001" />)
    assert.match(subCent, /title="[^"]*0\.0000001/)
    assert.match(subCent, />Less than \$0\.01<\/span>/)
    const markup = renderToStaticMarkup(<UsdAmount value={value} />)
    assert.match(markup, /title="[^"]*104\.731923000000001/)
    assert.match(markup, />\$104\.73<\/span>/)
    assert.doesNotMatch(renderToStaticMarkup(<UsdAmount value={null} />), /title=/)
    setLocale("ru")
    assert.match(dollars(0.779061), /^0,78\s+\$$/)
    assert.match(dollars(0.0000001), /^Менее 0,01\s+\$$/)
  } finally { setLocale(previous) }
})

test("chart tooltips format JavaScript aggregates without claiming exact reported totals", () => {
  const previous = currentLocale()
  try {
    setLocale("en")
    const rows = [{ date: "2026-01-01", cost: "0.0000001" }, { date: "2026-01-02", cost: "1.779061" }]
    const markup = analyticsChart(rows, [{ key: "cost", label: "Cost" }], { title: "Spend", money: true })
    assert.match(markup, /Cost: Less than \$0\.01/)
    assert.match(markup, /Cost: \$1\.78/)
    assert.doesNotMatch(markup, /Exact reported USD/)
    setLocale("ru")
    assert.match(analyticsChart([{ date: "2026-01-02", cost: 1.779061 }], [{ key: "cost", label: "Cost" }], { title: "Spend", money: true }), /Cost: 1,78\s+\$/)
  } finally { setLocale(previous) }
})

test("only server decimal strings claim an exact reported USD title", async () => {
  const previous = currentLocale()
  try {
    setLocale("en")
    assert.match(renderToStaticMarkup(<UsdAmount value="1.779061" />), /title="Exact reported USD: 1\.779061">\$1\.78</)
    assert.match(renderToStaticMarkup(<UsdAmount value={1.779061} exact="1.779061" />), /title="Exact reported USD: 1\.779061">\$1\.78</)
    assert.doesNotMatch(renderToStaticMarkup(<UsdAmount value={1.779061} />), /title=/)
    const { AnalyticsChart } = await import("./analytics-shared")
    const rows = [{ date: "2026-01-01", model_0: 0.1 + 0.2, cumulative_cost_usd: 0.1 + 0.2 }]
    const table = renderToStaticMarkup(<AnalyticsChart rows={rows} series={[{ key: "model_0", label: "Model A" }]} title="Spend" money cumulative cumulativeKey="cumulative_cost_usd" />)
    assert.match(table, />\$0\.30</)
    assert.doesNotMatch(table, /Exact reported USD/)
    setLocale("ru")
    assert.match(renderToStaticMarkup(<UsdAmount value="1.779061" />), /title="Точная сумма по данным учета, USD: 1\.779061">1,78\s+\$/)
    assert.doesNotMatch(renderToStaticMarkup(<UsdAmount value={1.779061} />), /title=/)
  } finally { setLocale(previous) }
})

test("automation titles and the canonical credential note switch locale without changing other text", () => {
  const previous = currentLocale()
  try {
    const title = "Automation · Report"
    const note = catalogs.en["settings.credentialsSavedAccessNote"]
    setLocale("ru")
    assert.equal(sessionTitleText(title, "Новый чат", true), "Автоматизация · Report")
    assert.equal(sessionTitleText(title, "Новый чат"), title)
    assert.match(localizedCredentialNote(note), /^Сохранённый доступ/)
    assert.equal(localizedCredentialNote("Other diagnostic"), "Other diagnostic")
    setLocale("en")
    assert.equal(sessionTitleText(title, "New chat", true), title)
    assert.equal(localizedCredentialNote(note), note)
  } finally { setLocale(previous) }
})

test("provider captions suppress exact repeats but keep distinct accounts", () => {
  assert.equal(connectionCaption("GitLab", "gitlab"), "GitLab")
  assert.equal(connectionCaption("GitLab", "sonarqube"), "GitLab · SonarQube")
  assert.equal(connectionCaption("Prod GitLab", "gitlab"), "Prod GitLab · GitLab")
  assert.equal(toolAccountCaption("GitLab · Projects", "gitlab"), undefined)
  assert.equal(toolAccountCaption("SonarQube · Projects", "SonarQube"), undefined)
  assert.equal(toolAccountCaption("GitLab · Projects", "Prod GitLab"), "Prod GitLab")
})

test("process cost keeps the exact reported decimal in its title", () => {
  const previous = currentLocale()
  try {
    const cost = (known: string | null) => ({
      known_usd: known, not_dispatched_attempts: 0, pending_attempts: 0,
      priced_attempts: 1, state: "complete" as const, unpriced_attempts: 0,
    })
    const process: PerformanceProcess = {
      actor_id: "actor-1", cost: cost("1.779061"), created_at: "2026-01-01T00:00:00Z",
      duration_ms: 1200, finished_at: "2026-01-01T00:00:01.200Z",
      graph: { id: "graph-1", name: "Delivery", revision: 3 },
      input_tokens: 10, model: "test-model", output_tokens: 5, reasoning_tokens: null,
      session_id: "session-1", session_title: null, status: "completed",
      steps: [{
        attempts: [{
          cost_source: null, cost_status: "final", cost_usd: "0.779061", duration_ms: 800,
          effort: null, finished_at: null, id: "attempt-1", input_tokens: 10, model: "test-model",
          output_tokens: 5, phase: "inference", reserved_usd: null, response_model: null,
          started_at: "2026-01-01T00:00:00Z", status: "completed",
        }],
        attempts_limited: false, cost: cost("0.779061"), duration_ms: 1200, effort: null,
        inference_requests: 1, input_tokens: 10, model: "test-model", model_ms: 800,
        node_id: "agent", node_kind: "agent", operation: null, ordinal: 1, other_ms: 400,
        output_tokens: 5, reasoning_tokens: null, started_at: "2026-01-01T00:00:00Z",
      }],
      turn_id: "turn-1",
    }
    setLocale("en")
    const markup = renderToStaticMarkup(<RunDetail process={process} />)
    assert.match(markup, /title="Exact reported USD: 1\.779061">\$1\.78</)
    assert.match(markup, /title="Exact reported USD: 0\.779061">\$0\.78</)
    assert.equal(markup.match(/title="Exact reported USD: 0\.779061"/g)?.length, 2)
    for (const known of [null, "n/a"]) {
      const unavailable = renderToStaticMarkup(<RunDetail process={{
        ...process, cost: { ...cost(known), state: "unknown" }, steps: [],
      }} />)
      assert.match(unavailable, />Unavailable</, String(known))
      assert.doesNotMatch(unavailable, /Exact reported USD/, String(known))
    }
    setLocale("ru")
    const localized = renderToStaticMarkup(<RunDetail process={process} />)
    assert.match(localized, /title="Точная сумма по данным учета, USD: 1\.779061">1,78\s+\$</)
    assert.match(localized, /title="Точная сумма по данным учета, USD: 0\.779061">0,78\s+\$</)
  } finally { setLocale(previous) }
})
