import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { PlanToolGapLine } from "./agent-graph-plan-gap.tsx"
import { setLocale } from "./i18n.ts"

const gap = { operation: "youtrack_issue_read", requires: "search_tools" }

test("a deferred operation names its discovery builtin in both languages", () => {
  setLocale("en")
  const english = renderToStaticMarkup(<PlanToolGapLine gap={gap} />)
  assert.match(english, /class="agent-graph-plan-wait"/)
  assert.match(english, /youtrack_issue_read/)
  assert.match(english, /search_tools/)

  setLocale("ru")
  const russian = renderToStaticMarkup(<PlanToolGapLine gap={gap} />)
  assert.match(russian, /youtrack_issue_read/)
  assert.match(russian, /search_tools/)
  assert.notEqual(english, russian)
})
