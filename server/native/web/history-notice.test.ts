import assert from "node:assert/strict"
import test from "node:test"
import { historyNoticeKeys, historyNoticeView, historyPageNotice, mergeHistorySources, unavailableHistorySources } from "./history-notice.ts"
import { setLocale } from "./i18n.ts"

test("unavailable history sources keep a stable order and ignore other states", () => {
  assert.deepEqual(unavailableHistorySources({ legacy: "unavailable", native: "available" }), ["legacy"])
  assert.deepEqual(unavailableHistorySources({ legacy: "unavailable", native: "unavailable" }), ["native", "legacy"])
  assert.deepEqual(unavailableHistorySources({ legacy: "disabled", native: "available" }), [])
  assert.deepEqual(unavailableHistorySources(undefined), [])
})

test("merged source states never hide an unavailable source behind a later page", () => {
  const merged = mergeHistorySources({ legacy: "unavailable" }, { legacy: "available", native: "available" })
  assert.deepEqual(merged, { legacy: "unavailable", native: "available" })
  assert.deepEqual(mergeHistorySources({}, { native: "disabled" }), { native: "disabled" })
})

test("retry starts at the first missing page, not at the last page or an earlier limit", () => {
  setLocale("en")
  const complete = { partial: false, notice: null, sources: { native: "available", legacy: "available" } } as const
  const limit = { ...complete, notice: "History page limit reached. Narrow the search to find more sessions." }
  const gap = { partial: true, notice: null, sources: { legacy: "unavailable" } } as const
  const parents = { ...complete, notice: "Some parent conversations are temporarily unavailable. Refresh to retry." }
  const partial = historyPageNotice([limit, gap, parents, complete])
  assert.equal(partial.retryFrom, 1)
  assert.match(partial.notice!.text, /saved history/)
  assert.equal(historyPageNotice([limit, complete, parents]).retryFrom, 2)
  assert.equal(historyPageNotice([limit, complete]).retryFrom, -1)
  assert.deepEqual(historyPageNotice([complete]), { notice: null, retryFrom: -1 })
})

test("known joined notices map to localized keys in sentence order", () => {
  assert.deepEqual(historyNoticeKeys("Legacy history is temporarily unavailable. Refresh to retry."), ["nav.historyUnavailable"])
  assert.deepEqual(historyNoticeKeys(
    "History page limit reached. Narrow the search to find more sessions. Some parent conversations are temporarily unavailable. Refresh to retry.",
  ), ["nav.historyPageLimit", "nav.historyParentsUnavailable"])
  assert.deepEqual(historyNoticeKeys("provider_code: E123"), [])
  assert.deepEqual(historyNoticeKeys(""), [])
})

test("partial history names the missing part and offers a retry in both languages", () => {
  setLocale("ru")
  const russian = historyNoticeView({ partial: true, sources: { native: "available", legacy: "unavailable" } })
  assert.equal(russian?.retry, true)
  assert.match(russian!.text, /Часть истории не загрузилась/)
  assert.match(russian!.text, /сохранённая история/)
  setLocale("en")
  const english = historyNoticeView({ partial: true, sources: { legacy: "unavailable" } })
  assert.equal(english?.retry, true)
  assert.match(english!.text, /saved history/)
})

test("complete history hides the notice and limit copy does not offer a retry", () => {
  setLocale("ru")
  assert.equal(historyNoticeView({ partial: false, sources: { native: "available", legacy: "available" }, notice: null }), null)
  assert.equal(historyNoticeView({ partial: false, sources: {}, notice: "" }), null)
  const limit = historyNoticeView({ partial: false, sources: {}, notice: "History page limit reached. Narrow the search to find more sessions." })
  assert.equal(limit?.retry, false)
  assert.match(limit!.text, /предел страниц/)
  const parents = historyNoticeView({ partial: false, sources: {}, notice: "Some parent conversations are temporarily unavailable. Refresh to retry." })
  assert.equal(parents?.retry, true)
  assert.match(parents!.text, /родительских/)
})

test("partial state survives a retry and unknown diagnostics stay verbatim", () => {
  setLocale("en")
  const retrying = historyNoticeView({ partial: true, sources: { native: "unavailable" }, notice: "Some parent conversations are temporarily unavailable. Refresh to retry." })
  assert.equal(retrying?.retry, true)
  assert.match(retrying!.text, /current conversations/)
  assert.match(retrying!.text, /parent conversations/)
  const unknown = historyNoticeView({ partial: false, sources: {}, notice: "synthetic diagnostic text" })
  assert.deepEqual(unknown, { text: "synthetic diagnostic text", retry: false })
})
