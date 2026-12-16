import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { Turn } from "./conversation-state"
import { setLocale, t, inferenceNonTextInputMessage, inferenceOverloadMessage, inferenceRateLimitMessage } from "./i18n.ts"
import { failedTurnsByRoot, newestFailedTurn, SaveWarningNotice, TurnFailure } from "./turn-failure"
import { outcomeCause } from "./turn-outcome"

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

/** Each notice renders one outer disclosure, which may contain nested details. */
const visibleText = (markup: string) => markup.replace(/<details\b[\s\S]*<\/details>/, "")

test("historical failures keep their details without announcing old errors or displaying the requested model", () => {
  const markup = renderToStaticMarkup(<TurnFailure sessionId="session-1" turn={failedTurn()}
    canInspect historical noSavedAnswer onDenied={() => {}} />)
  assert.doesNotMatch(markup, /role="(?:alert|status)"|synthetic-model|turn-failure-head/)
  assert.match(markup, /<summary>/)
})

test("the confirmed reason wins over secondary provider and cancellation errors", () => {
  const chain = (...types: string[]) => types.map(application_type => ({ type: "ApplicationError", application_type }))
  assert.equal(outcomeCause(chain("TimeoutError", "CancelledError")), "deadline")
  assert.equal(outcomeCause(chain("TaskonautInferencePriorDispatch", "InferenceAdmissionError")), "prior_dispatch")
  assert.equal(outcomeCause(chain("TaskonautInferenceBudgetHolds", "ModelHTTPError")), "holds")
  assert.equal(outcomeCause(chain("TaskonautGraphModelStepsExhausted", "InferenceAdmissionError")), "limit")
  assert.equal(outcomeCause(chain("TaskonautInferenceBudgetExhausted", "ModelHTTPError", "ConflictError")), "budget")
  assert.equal(outcomeCause(chain("UnexpectedModelBehavior"), true), "reasoning")
  assert.equal(outcomeCause(chain("UnexpectedModelBehavior")), "provider")
  assert.equal(outcomeCause(chain("NetworkTimeoutPolicyChanged")), "unknown")
  assert.equal(outcomeCause(chain("GraphBudgetExceeded")), "limit")
  assert.equal(outcomeCause(chain("UncertainToolOutcome")), "unknown_effect")
  assert.equal(outcomeCause(chain("PermissionError")), "permission")
  assert.equal(outcomeCause(chain("FileNotFoundError")), "missing")
  assert.equal(outcomeCause(chain("ValueError")), "unknown")
})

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

test("only a known absent final answer gets an absence notice; failure never recommends an automatic retry", () => {
  setLocale("en")
  const props = { sessionId: "session-1", turn: failedTurn(), canInspect: true, onDenied: () => {} }
  const unknown = visibleText(renderToStaticMarkup(<TurnFailure {...props} />))
  const absent = visibleText(renderToStaticMarkup(<TurnFailure {...props} noSavedAnswer />))
  assert.ok(!unknown.includes(t("workspace.noSavedAnswer")))
  assert.ok(absent.includes(t("workspace.noSavedAnswer")))
  assert.ok(absent.includes(t("workspace.turnFailureGuidance")))
  assert.doesNotMatch(absent, /<button|retry/iu)
})

test("known gateway notices keep their own safe next step without capacity claims", () => {
  setLocale("en")
  const notices = [
    { message: inferenceRateLimitMessage, guidance: "workspace.turnFailureRateLimitGuidance" as const },
    { message: inferenceOverloadMessage, guidance: "workspace.turnFailureOverloadGuidance" as const },
  ]
  for (const { message, guidance } of notices) {
    const markup = renderToStaticMarkup(<TurnFailure sessionId="session-1"
      turn={failedTurn({ error: message })} canInspect={false} onDenied={() => {}} />)
    const visible = visibleText(markup)
    assert.ok(visible.includes(t(guidance)))
    assert.equal(visible.includes(t("workspace.turnFailureGuidance")), false)
    assert.doesNotMatch(visible, /one slot|concurrency|at capacity/iu)
    assert.doesNotMatch(visible, /produced no model response|no automatic retry|are retained|wait before/iu)
    assert.doesNotMatch(visible, /<button/iu)
  }
})

test("non-text refusal is visible in both languages without opening details", () => {
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    const markup = renderToStaticMarkup(<TurnFailure sessionId="session-1"
      turn={failedTurn({ error: inferenceNonTextInputMessage })} canInspect={false} onDenied={() => {}} />)
    assert.ok(visibleText(markup).includes(t("workspace.turnFailureNonTextInput")))
    assert.ok(visibleText(markup).includes(t("workspace.turnFailureNonTextInputGuidance")))
    assert.equal(visibleText(markup).includes(t("workspace.turnFailureGuidance")), false)
  }
})

test("the saved-final-answer prefix stays conditional for gateway notices", () => {
  setLocale("en")
  const props = { sessionId: "session-1", canInspect: false, onDenied: () => {},
    turn: failedTurn({ error: inferenceRateLimitMessage }) }
  const without = visibleText(renderToStaticMarkup(<TurnFailure {...props} />))
  const withAbsence = visibleText(renderToStaticMarkup(<TurnFailure {...props} noSavedAnswer />))
  assert.equal(without.includes(t("workspace.noSavedAnswer")), false)
  assert.ok(withAbsence.includes(t("workspace.noSavedAnswer")))
})

test("the run context distinguishes subsecond work from zero elapsed time", () => {
  setLocale("en")
  const turn = failedTurn({ finished_at: "2026-11-22T09:00:00.400Z" })
  const markup = renderToStaticMarkup(<TurnFailure sessionId="session-1" turn={turn}
    canInspect={false} onDenied={() => {}} />)
  assert.ok(markup.includes(t("workspace.elapsedUnderSecond")))
})

test("a queued newer turn keeps the failed turn as the failure owner", () => {
  const queued = failedTurn({ id: "turn-queued", status: "queued", error: null })
  const failed = failedTurn()
  assert.equal(newestFailedTurn([queued, failed])?.id, failed.id)
  assert.equal(newestFailedTurn([queued]), undefined)
})

test("every failed root turn keeps its own failure reason across multiple turns", () => {
  const turn3Success = failedTurn({ id: "turn-3", status: "completed", error: null })
  const turn2Failed = failedTurn({ id: "turn-2", status: "failed", error: "Second failure" })
  const turn1ChildFailed = failedTurn({ id: "turn-1-child", parent_turn: "turn-1", status: "failed", error: "First continuation failure" })
  const turn1Root = failedTurn({ id: "turn-1", status: "completed", error: null })
  const byRoot = failedTurnsByRoot([turn3Success, turn2Failed, turn1ChildFailed, turn1Root])
  assert.equal(byRoot.size, 2)
  assert.equal(byRoot.get("turn-2")?.error, "Second failure")
  assert.equal(byRoot.get("turn-1")?.id, "turn-1-child")
  assert.equal(byRoot.get("turn-1")?.error, "First continuation failure")
  assert.equal(byRoot.get("turn-3"), undefined)
})
