import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { ExternalDecisionFields } from "./goal-policy-fields"
import { setLocale } from "./i18n"

setLocale("en")

test("the shared human decision inputs show the retained marker and approvers", () => {
  const markup = renderToStaticMarkup(<ExternalDecisionFields marker="taskonaut-decision" approvers={"7 reviewer\n9 lead"}
    onMarkerChange={() => {}} onApproversChange={() => {}} />)
  assert.match(markup, /taskonaut-decision/)
  assert.match(markup, /7 reviewer/)
  assert.match(markup, /9 lead/)
  assert.match(markup, /Authorized GitLab approvers/)
})
