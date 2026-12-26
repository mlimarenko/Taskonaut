import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { catalogs, setLocale } from "./i18n.ts"
import type { ContinuationBlocker } from "./generated/api"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    if (url.endsWith(".svg")) return { format: "module", source: 'export default ""', shortCircuit: true }
    return nextLoad(url, context)
  },
})

const { ContinuationBlockers, ContinuationSummary } = await import("./product-history")

const knownBlockers = [
  "protected_child", "family_deleting", "active_work", "live_owner", "unsettled_journal",
  "unsettled_computer", "uncertain_operations", "uncertain_tools", "pending_approval",
  "active_mission", "open_goal", "unknown_machine", "provider_export", "unverified_workspace",
]

function catalog(locale: "en" | "ru") {
  return locale === "en" ? catalogs.en : catalogs.ru
}

function decode(html: string) {
  return html
    .replaceAll("&#x27;", "'").replaceAll("&quot;", '"')
    .replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&amp;", "&")
}

test("known continuation blockers render localized message and action without backend text", () => {
  for (const code of knownBlockers) {
    for (const locale of ["en", "ru"] as const) {
      setLocale(locale)
      const blocker: ContinuationBlocker = {
        code, message: `RAW_BACKEND_MESSAGE_${code}`, action: `RAW_BACKEND_ACTION_${code}`,
      }
      const html = decode(renderToStaticMarkup(<ContinuationBlockers blockers={[blocker]} />))
      const copy = catalog(locale)
      const message = copy[`workspace.historyBlocker.${code}.message` as keyof typeof catalogs.en]
      const action = copy[`workspace.historyBlocker.${code}.action` as keyof typeof catalogs.en]
      assert.ok(message && action, `${locale} ${code} has message and action catalog entries`)
      assert.ok(html.includes(message), `${locale} ${code} renders its localized message`)
      assert.ok(html.includes(action), `${locale} ${code} renders its localized action`)
      assert.ok(!html.includes(blocker.message), `${locale} ${code} does not render the backend message`)
      assert.ok(!html.includes(blocker.action), `${locale} ${code} does not render the backend action`)
    }
  }
})

test("unknown continuation blockers use the localized generic fallback", () => {
  for (const code of ["future_blocker", "constructor", "__proto__"]) {
    for (const locale of ["en", "ru"] as const) {
      setLocale(locale)
      const blocker: ContinuationBlocker = {
        code, message: `RAW_BACKEND_MESSAGE_${code}`, action: `RAW_BACKEND_ACTION_${code}`,
      }
      const html = decode(renderToStaticMarkup(<ContinuationBlockers blockers={[blocker]} />))
      const copy = catalog(locale)
      assert.ok(html.includes(copy["workspace.historyBlocker.unknown.message"]))
      assert.ok(html.includes(copy["workspace.historyBlocker.unknown.action"]))
      assert.ok(!html.includes(blocker.message))
      assert.ok(!html.includes(blocker.action))
      assert.ok(!html.includes(code))
    }
  }
})

test("continuation summary localizes the file notice and ignores the backend sentence", () => {
  const raw = "RAW_BACKEND_FILE_NOTICE: Visible saved files are restored under /workspace/previous/<original-session-id>/ in a fresh computer. no old work is replayed."
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    const html = decode(renderToStaticMarkup(<ContinuationSummary data={{
      imported_count: 3, history_count: 5, file_notice: raw,
    }} />))
    const copy = catalog(locale)
    assert.ok(html.includes(copy["workspace.historyNoReplay"]))
    assert.ok(html.includes(copy["workspace.historyFileNotice"]))
    assert.ok(html.includes("/workspace/previous/<original-session-id>/"))
    assert.ok(!html.includes(raw), `${locale} does not render the raw backend file notice`)
    assert.ok(!html.includes("no old work is replayed"), `${locale} does not render backend notice text`)
  }
})
