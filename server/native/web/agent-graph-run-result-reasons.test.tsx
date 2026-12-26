import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { catalogs, setLocale } from "./i18n.ts"
import type { ResultReason } from "./generated/api"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    if (url.endsWith(".svg")) return { format: "module", source: 'export default ""', shortCircuit: true }
    return nextLoad(url, context)
  },
})

const { ResultReasons } = await import("./agent-graph-run")

const knownReasons: Array<[string, ResultReason["requirement"]]> = [
  ["input_missing", "input"], ["input_type", "input"],
  ["output_missing", "output"], ["output_type", "output"],
  ["artifact_unavailable", "artifact"], ["artifact_foreign", "artifact"], ["artifact_stale", "artifact"],
  ["artifact_missing", "artifact"], ["artifact_mismatch", "artifact"],
  ["acceptance_corrupt", "evidence"], ["source_missing", "evidence"], ["source_foreign", "evidence"],
  ["source_stale", "evidence"], ["target_missing", "evidence"], ["target_foreign", "evidence"],
  ["target_stale", "evidence"], ["target_unaccepted", "evidence"], ["acceptance_missing", "evidence"],
  ["acceptance_foreign", "evidence"], ["acceptance_stale", "evidence"], ["acceptance_not_accepted", "evidence"],
  ["assertion_not_executed", "evidence"], ["assertion_corrupt", "evidence"], ["assertion_stale", "evidence"],
  ["assertion_mismatch", "evidence"], ["browser_refusal", "evidence"], ["assertion_origin", "evidence"],
  ["assertion_target", "evidence"], ["assertion_viewport", "evidence"], ["browser_artifact_missing", "evidence"],
  ["browser_artifact_mismatch", "evidence"], ["assertion_failed", "evidence"],
  ["predicate_missing", "predicate"], ["predicate_error", "predicate"], ["predicate_false", "predicate"],
]

function catalog(locale: "en" | "ru") {
  return locale === "en" ? catalogs.en : catalogs.ru
}

function render(locale: "en" | "ru", reason: ResultReason) {
  setLocale(locale)
  return renderToStaticMarkup(<ResultReasons result={{ state: "unsatisfied", reasons: [reason] }} />)
}

test("known result reason codes render localized copy instead of backend diagnostics", () => {
  for (const [code, requirement] of knownReasons) {
    for (const locale of ["en", "ru"] as const) {
      const raw = `RAW_BACKEND_REASON_${code}`
      const html = render(locale, { requirement, code, message: raw })
      const expected = catalog(locale)[`graphRun.resultReason.${code}` as keyof typeof catalogs.en]
      assert.ok(expected, `${locale} ${code} has a catalog entry`)
      assert.ok(html.includes(expected), `${locale} ${code} renders its localized message`)
      assert.ok(!html.includes(raw), `${locale} ${code} does not render the backend message`)
    }
  }
})

test("unknown result reason codes fall back to the localized requirement explanation", () => {
  const unknown: Array<[string, ResultReason["requirement"]]> = [
    ["future_reason_code", "evidence"], ["constructor", "artifact"], ["__proto__", "predicate"],
  ]
  for (const [code, requirement] of unknown) {
    for (const locale of ["en", "ru"] as const) {
      const raw = `RAW_BACKEND_REASON_${code}`
      const html = render(locale, { requirement, code, message: raw })
      const copy = catalog(locale)
      const fallback = copy[`graphRun.resultReasonFallback.${requirement}` as keyof typeof catalogs.en]
      assert.ok(fallback, `${locale} ${requirement} has a fallback entry`)
      assert.ok(html.includes(fallback), `${locale} ${code} renders the requirement fallback`)
      assert.ok(html.includes(copy[`graphs.resultRequirement.${requirement}` as keyof typeof catalogs.en]))
      assert.ok(!html.includes(raw), `${locale} ${code} does not render the backend message`)
      assert.ok(!html.includes(code), `${locale} ${code} does not render the unknown code`)
    }
  }
})
