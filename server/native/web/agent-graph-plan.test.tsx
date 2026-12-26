import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { ApiError } from "./api"
import { setLocale, t } from "./i18n"

registerHooks({ load(url, context, nextLoad) {
  if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
  return nextLoad(url, context)
} })
const { PlanFailure } = await import("./agent-graph-plan")

test("a failed plan check explains the failure in the active language", () => {
  const failure = new ApiError("Synthetic service failure", 503, "http", { detail: "Synthetic service failure" })
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    const markup = renderToStaticMarkup(<PlanFailure reason={failure} />)
    assert.ok(markup.includes(t("common.errorUnavailable", { status: 503 })), locale)
    assert.ok(!markup.includes("Synthetic service failure"), locale)
  }
})

test("a plan check without a failure reason keeps the generic notice", () => {
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    const markup = renderToStaticMarkup(<PlanFailure reason={null} />)
    assert.ok(markup.includes(t("editor.planError")), locale)
  }
})

test("a non-API failure reason keeps the generic notice without raw text", () => {
  const failure = new Error("Synthetic internal detail")
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    const markup = renderToStaticMarkup(<PlanFailure reason={failure} />)
    assert.ok(markup.includes(t("editor.planError")), locale)
    assert.ok(!markup.includes("Synthetic internal detail"), locale)
    assert.ok(!markup.includes(t("common.errorUnknown")), locale)
  }
})