import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { ApiError } from "./api"
import { ConversationReadState, definitiveReadDenial } from "./conversation-read-state"
import { setLocale, t } from "./i18n"

test("a forbidden conversation keeps the access error and offers a fresh read in either panel", () => {
  setLocale("ru")
  const error = new ApiError("private-server-detail", 403, "http")
  error.traceId = "d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2"
  for (const sideMode of [false, true]) {
    const markup = renderToStaticMarkup(<ConversationReadState error={error} sideMode={sideMode} onRetry={() => {}} />)
    assert.ok(markup.includes(t("common.errorForbidden")))
    assert.ok(markup.includes(t("chat.retry")))
    assert.ok(markup.includes(error.traceId))
    assert.ok(!markup.includes("private-server-detail"))
    assert.equal(markup.includes(t("chat.returnToHome")), !sideMode)
  }
})

test("sign-in and missing-session failures do not invite repeated reads", () => {
  setLocale("en")
  for (const status of [401, 404]) {
    const error = new ApiError("", status, "http")
    error.traceId = "not-a-trace"
    const markup = renderToStaticMarkup(<ConversationReadState error={error} onRetry={() => {}} />)
    assert.ok(markup.includes(t("chat.returnToHome")))
    assert.ok(!markup.includes(t("chat.retry")))
    assert.ok(!markup.includes(error.traceId))
  }
})

test("a missing conversation explains unavailability instead of a generic HTTP failure", () => {
  setLocale("en")
  const error = new ApiError("private-server-detail", 404, "http")
  error.traceId = "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1"
  for (const sideMode of [false, true]) {
    const markup = renderToStaticMarkup(<ConversationReadState error={error} sideMode={sideMode} onRetry={() => {}} />)
    assert.ok(markup.includes(t("chat.conversationMissing")))
    assert.ok(!markup.includes(t("common.errorRequest", { status: 404 })))
    assert.ok(!markup.includes("private-server-detail"))
    assert.ok(markup.includes(error.traceId))
    assert.ok(!markup.includes(t("chat.retry")))
    assert.equal(markup.includes(t("chat.returnToHome")), !sideMode)
  }
})

test("only a definitive reason closes the shared conversation read gate", () => {
  for (const status of [401, 403, 404]) assert.equal(definitiveReadDenial(new ApiError("", status)), true)
  for (const status of [408, 429, 500, 503]) assert.equal(definitiveReadDenial(new ApiError("", status)), false)
  assert.equal(definitiveReadDenial(new ApiError("", 0, "network")), false)
  assert.equal(definitiveReadDenial(new Error("offline")), false)
  // The cleared reason used by explicit retry and authority recovery reopens it.
  assert.equal(definitiveReadDenial(""), false)
  assert.equal(definitiveReadDenial(null), false)
})
