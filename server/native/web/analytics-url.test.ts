import assert from "node:assert/strict"
import test from "node:test"
import {
  ALL_ANALYTICS_FILTERS,
  analyticsExportLabelKey,
  analyticsHashFor,
  analyticsStatesEqual,
  parseAnalyticsUrlState,
} from "./analytics-url"
import { customAnalyticsRange, presetAnalyticsRange } from "./analytics-dates"
import { parseRouteHash } from "./route-hash"
import { en, ru } from "./locales/usage"

test("parseAnalyticsUrlState round-trips view, preset/custom range, and filters", () => {
  const now = new Date("2026-06-15T12:00:00Z")
  const state = {
    view: "users" as const,
    range: presetAnalyticsRange("30d", now),
    filters: { model: "claude-sonnet-4", user_id: "user-42", status: "completed" },
  }
  const hash = analyticsHashFor("usage", state)
  assert.equal(hash, "settings/usage?view=users&preset=30d&model=claude-sonnet-4&user_id=user-42&status=completed")

  const parsed = parseRouteHash(`#${hash}`)
  assert.equal(parsed.route, "settings/usage")
  const restored = parseAnalyticsUrlState(parsed.params, "usage", now)
  assert.equal(analyticsStatesEqual(state, restored), true)
})

test("parseAnalyticsUrlState supports custom date ranges, billing aliases, and rejects invalid inputs safely", () => {
  const now = new Date("2026-06-15T12:00:00Z")
  const custom = customAnalyticsRange("2026-06-01", "2026-06-05")
  const hash = analyticsHashFor("usage", { view: "history", range: custom, filters: ALL_ANALYTICS_FILTERS })
  const restored = parseAnalyticsUrlState(parseRouteHash(`#${hash}`).params, "usage", now)
  assert.equal(restored.view, "history")
  assert.equal(restored.range.preset, "custom")
  assert.equal(restored.range.start, custom.start)
  assert.equal(restored.range.end, custom.end)

  // Accepts root_model / turn_status / overview aliases
  const aliased = parseAnalyticsUrlState(
    new URLSearchParams("view=overview&root_model=gpt-5&turn_status=failed&preset=24h"),
    "usage",
    now,
  )
  assert.equal(aliased.view, "overall")
  assert.equal(aliased.filters.model, "gpt-5")
  assert.equal(aliased.filters.status, "failed")
  assert.equal(aliased.range.preset, "24h")

  // Invalid status or invalid custom range falls back safely without throwing
  const invalid = parseAnalyticsUrlState(
    new URLSearchParams("view=unknown&preset=custom&start=bad&end=worse&status=not-a-status"),
    "usage",
    now,
  )
  assert.equal(invalid.view, "overall")
  assert.equal(invalid.range.preset, "7d")
  assert.equal(invalid.filters.status, "all")
})

test("the charge registry keeps its view in the URL", () => {
  const now = new Date("2026-06-15T12:00:00Z")
  const state = { view: "charges" as const, range: presetAnalyticsRange("7d", now), filters: ALL_ANALYTICS_FILTERS }
  const restored = parseAnalyticsUrlState(parseRouteHash(`#${analyticsHashFor("usage", state)}`).params, "usage", now)
  assert.equal(restored.view, "charges")
  assert.equal(analyticsStatesEqual(state, restored), true)
})

test("analyticsExportLabelKey maps every dataset to explicit CSV labels in EN and RU", () => {
  const kinds = ["daily", "users", "models", "sessions", "requests", "turns"] as const
  const seenEn = new Set<string>()
  const seenRu = new Set<string>()
  for (const kind of kinds) {
    const key = analyticsExportLabelKey(kind)
    const labelEn = en[key]
    const labelRu = ru[key]
    assert.match(labelEn, /CSV/i)
    assert.match(labelRu, /CSV/i)
    assert.notEqual(labelEn, en["usage.exportCsv"])
    assert.notEqual(labelRu, ru["usage.exportCsv"])
    seenEn.add(labelEn)
    seenRu.add(labelRu)
  }
  assert.equal(seenEn.size, kinds.length)
  assert.equal(seenRu.size, kinds.length)
})
