import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { Turn } from "./conversation-state"
import { setLocale, t } from "./i18n.ts"
import { newestFailedTurn, SaveWarningNotice, TurnFailure } from "./turn-failure"

const preservation = "Work stopped before its conversation state could be saved. Saved downloads remain available."
const genericTurnError = "The agent could not complete this turn. Inspect the saved activity before repeating a possibly completed action."

function failedTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    accepted_at: "2026-11-22T09:00:00Z", actor_id: "user-1", connections: [], created_at: "2026-11-22T09:00:00Z",
    enqueue_id: null, error: genericTurnError, finished_at: "2026-11-22T09:01:10Z", id: "turn-1",
    mode: "asap", model: "synthetic-model", parent_turn: null, session_id: "session-1",
    status: "failed", usage: {}, ...overrides,
  }
}

/** Text a user sees without opening the diagnostics disclosure. */
const visibleText = (markup: string) => markup.replace(/<details[\s\S]*?<\/details>/g, "")

test("a failed turn shows one localized state and keeps record text behind details", () => {
  setLocale("ru")
  const markup = renderToStaticMarkup(<TurnFailure sessionId="session-1" turn={failedTurn()}
    canInspect={false} onDenied={() => {}} />)
  const visible = visibleText(markup)
  assert.ok(visible.includes(t("workspace.workError")))
  assert.equal(visible.includes(t("workspace.turnFailureGeneric")), false)
  assert.ok(visible.includes(t("workspace.turnFailureGuidance")))
  assert.equal(visible.includes(preservation), false)
  assert.equal(visible.includes(genericTurnError), false)
  assert.doesNotMatch(visible, /<button/)
  assert.ok(markup.includes(t("workspace.turnFailureGeneric")))
  assert.ok(markup.includes(`<summary>${t("workspace.details")}</summary>`))
})

test("the failure state speaks the selected language without rewriting diagnostics", () => {
  setLocale("en")
  const error = "provider_code: E123 / turn 3ea61e4b-c365-4dd9-8561-7e562ae5c7d6"
  const markup = renderToStaticMarkup(<TurnFailure sessionId="session-1" turn={failedTurn({ error })}
    canInspect={false} onDenied={() => {}} />)
  const visible = visibleText(markup)
  assert.ok(visible.includes("Work stopped with an error"))
  assert.ok(visible.includes(t("workspace.turnFailureGuidance")))
  assert.equal(visible.includes(error), false)
  assert.ok(markup.includes(error))
})

test("a session preservation warning is localized and keeps its record available", () => {
  setLocale("ru")
  const markup = renderToStaticMarkup(<SaveWarningNotice warning={preservation} />)
  const visible = visibleText(markup)
  assert.ok(visible.includes(t("workspace.sessionWarning")))
  assert.equal(visible.includes(preservation), false)
  assert.ok(markup.includes(preservation))
})

test("a queued newer turn keeps the failed turn as the failure owner", () => {
  const queued = failedTurn({ id: "turn-queued", status: "queued", error: null })
  const failed = failedTurn()
  assert.equal(newestFailedTurn([queued, failed])?.id, failed.id)
  assert.equal(newestFailedTurn([queued]), undefined)
})
