import assert from "node:assert/strict"
import test from "node:test"
import {
  expectedBillingScope, personalCsvAccountId, personalCsvMatches, personalExportAvailable, personalExportUrl,
  reportStateDecision,
} from "./analytics-access.ts"

test("only product usage expects billing, scoped to the signed-in role", () => {
  assert.equal(expectedBillingScope("admin", "existing", "usage"), "organization")
  assert.equal(expectedBillingScope("member", "existing", "usage"), "personal")
  assert.equal(expectedBillingScope("admin", "standalone", "usage"), undefined)
  assert.equal(expectedBillingScope("admin", "existing", "performance"), undefined)
})

const account = "legacy:oidc:mine"
const period = { start_at: "2026-12-08T12:00:00Z", end_before: "2026-12-09T12:00:00Z", preset: "24h" as const }
const personal = { scope: "personal" as const, users: [{ id: account }], ...period }

test("only a single confirmed personal account can supply the export id", () => {
  assert.equal(personalCsvAccountId(personal), account)
  assert.equal(personalCsvAccountId(undefined), undefined)
  assert.equal(personalCsvAccountId({ ...personal, scope: "organization" }), undefined)
  for (const users of [[], [{ id: null }], [{ id: "" }], [{ id: account }, { id: "other" }]]) {
    assert.equal(personalCsvAccountId({ ...personal, users }), undefined)
  }
})

test("a fresh report with changed scope, account or intraday boundaries cannot release a file", () => {
  assert.equal(personalCsvMatches(personal, account, period), true)
  assert.equal(personalCsvMatches({ ...personal, scope: "organization" }, account, period), false)
  assert.equal(personalCsvMatches(personal, "other", period), false)
  assert.equal(personalCsvMatches({ ...personal, start_at: "2026-12-08T13:00:00Z" }, account, period), false)
  assert.equal(personalCsvMatches({ ...personal, end_before: "2026-12-09T13:00:00Z" }, account, period), false)
  assert.equal(personalCsvMatches({ ...personal, preset: "custom" }, account, period), false)
})

test("hidden details do not prevent summary exports, empty calendar buckets do not enable them", () => {
  const report = { ...personal, request_total: 0, daily: [{ observations: 1 }], models: [{ observations: 1 }], sessions: [] }
  assert.equal(personalExportAvailable("daily", report), true)
  assert.equal(personalExportAvailable("models", report), true)
  assert.equal(personalExportAvailable("requests", report), false)
  assert.equal(personalExportAvailable("requests", { ...report, request_total: 2 }), true)
  assert.equal(personalExportAvailable("sessions", report), false)
  assert.equal(personalExportAvailable("users", report), true)
  assert.equal(personalExportAvailable("turns", report), false)
  assert.equal(personalExportAvailable("daily", { ...report, daily: [{ observations: 0 }] }), false)
})

test("personal CSV uses only the requested dates, model and confirmed account", () => {
  const range = { preset: period.preset, start: period.start_at, end: period.end_before, include_activity: "true", user_id: "other" }
  for (const kind of ["daily", "models", "users", "sessions", "requests"] as const) {
    const url = new URL(personalExportUrl(range, "qa-alpha", kind, account), "http://localhost")
    assert.equal(url.pathname, "/api/spend")
    assert.deepEqual(Object.fromEntries(url.searchParams), {
      preset: "24h", start: range.start, end: range.end, model: "qa-alpha", user_id: account, format: "csv", export: kind,
    })
  }
})

test("retain a page only for the same scope and revision, including errors without options", () => {
  const state = { path: "p", revision: 2, options: { scope: "personal" as const } }
  assert.deepEqual(reportStateDecision(state, "p", 2, "personal"), { keep: true, sameScope: true })
  assert.deepEqual(reportStateDecision(state, "p", 2, "organization"), { keep: false, sameScope: false })
  assert.deepEqual(reportStateDecision(state, "p", 2, undefined), { keep: false, sameScope: false })
  assert.deepEqual(reportStateDecision(state, "p", 1, "personal"), { keep: false, sameScope: true })
  const error = { path: "p", revision: 2, error: new Error("503") }
  assert.deepEqual(reportStateDecision(error, "p", 2, "personal"), { keep: true, sameScope: false })
  assert.equal(reportStateDecision(error, "p", 3, "personal").keep, false)
})
