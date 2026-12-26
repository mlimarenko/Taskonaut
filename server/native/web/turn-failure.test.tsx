import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { Turn } from "./conversation-state"
import type { TurnFailureDetails as FailureDetails } from "./generated/api"
import { setLocale, t, formatNumber, gatewayBudgetExhaustedMessage, inferenceNonTextInputMessage, inferenceOverloadMessage, inferenceQuotaExceededMessage, inferenceRateLimitMessage, inferenceUnavailableMessage } from "./i18n.ts"
import { failedTurnsByRoot, newestFailedTurn, SaveWarningNotice, TurnFailure } from "./turn-failure"
import { outcomeCause } from "./turn-outcome"
import { admissionNotices, localizedTurnError } from "./i18n.ts"

const preservation = "Work stopped before its conversation state could be saved. Saved downloads remain available."
const genericTurnError = "The agent could not complete this turn. Inspect the saved activity before repeating a possibly completed action."

function failedTurn(overrides: Partial<Turn> = {}): Turn {
  return {
    accepted_at: "2026-11-22T09:00:00Z", actor_id: "user-1", connections: [], created_at: "2026-11-22T09:00:00Z",
    enqueue_id: null, error: genericTurnError, finished_at: "2026-11-22T09:01:10Z", id: "turn-1",
    mode: "asap", model: "synthetic-model", parent_turn: null, session_id: "session-1",
    status: "failed", usage: {}, elapsed_seconds: null, ...overrides,
  }
}

function failureDetails(overrides: Partial<FailureDetails> = {}): FailureDetails {
  return {
    session_id: "session-1", turn_id: "turn-1", workflow_id: "workflow-1", status: "failed",
    models: [], confirmed_actions: 0, unverified_actions: 0,
    completed_steps: 2, completed_tool_calls: 3, last_completed_step: "Collect inputs",
    reasoning_only: false, summary: "Run stopped", created_at: "2026-11-22T09:00:00Z",
    finished_at: "2026-11-22T09:01:10Z", runtime: null, notes: [], last_action: null,
    recent_failures: [], failures_limited: false, usage: {}, ...overrides,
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
  assert.equal(outcomeCause(chain("ModelRequestRejectedError", "ModelHTTPError", "UnprocessableEntityError")), "rejected")
  assert.equal(outcomeCause(chain("ModelHTTPError", "UnprocessableEntityError")), "provider")
  assert.equal(outcomeCause(chain("ModelHTTPError", "TaskonautGatewayBudgetExceeded")), "gateway_budget")
  assert.equal(outcomeCause(chain("TaskonautGatewayBudgetExceeded", "TaskonautInferencePriorDispatch")), "prior_dispatch")
  assert.equal(outcomeCause(chain("TaskonautGatewayBudgetExceeded", "UncertainToolOutcome")), "unknown_effect")
  assert.equal(outcomeCause(chain("GatewayBudgetExceeded")), "unknown")
})

test("gateway budget and rejected requests use distinct localized failure states", () => {
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    const render = (turn: Turn, details?: FailureDetails) => visibleText(renderToStaticMarkup(
      <TurnFailure sessionId="session-1" turn={turn} canInspect={Boolean(details)}
        onDenied={() => {}} failureDetails={details} />,
    ))
    const budget = render(failedTurn({ error: gatewayBudgetExhaustedMessage }))
    assert.ok(budget.includes(t("runOutcome.cause.gateway_budget")))
    assert.ok(budget.includes(t("runOutcome.gatewayBudgetHelp")))
    assert.doesNotMatch(budget, /retry/iu)
    const runtime = { exception_chain: [
      { type: "ModelRequestRejectedError" }, { type: "ModelHTTPError" }, { type: "UnprocessableEntityError" },
    ] } as NonNullable<FailureDetails["runtime"]>
    const rejected = render(failedTurn(), failureDetails({ runtime, unverified_actions: 1 }))
    assert.ok(rejected.includes(t("runOutcome.cause.rejected")))
    assert.ok(rejected.includes(t("runOutcome.unverified", { number: formatNumber(1) })))
    assert.ok(!rejected.includes(t("runOutcome.cause.gateway_budget")))
    assert.ok(!render(failedTurn({ error: `${gatewayBudgetExhaustedMessage} ` })).includes(t("runOutcome.cause.gateway_budget")))
  }
})

test("pre-dispatch inference failures use their own safe localized guidance", () => {
  const cases = [
    ["TaskonautInferenceCatalogUnavailable", "catalog_unavailable", "catalogUnavailableHelp"],
    ["TaskonautInferenceAccessDenied", "inference_access_denied", "inferenceAccessDeniedHelp"],
    ["TaskonautInferenceAdmissionTimeout", "admission_timeout", "admissionTimeoutHelp"],
  ] as const
  for (const [type, cause, help] of cases) {
    const wrapped = [{ type: "ActivityError" }, { type: "ApplicationError", application_type: type }]
    assert.equal(outcomeCause(wrapped), cause)
    assert.equal(outcomeCause([...wrapped, { type: "TaskonautInferencePriorDispatch" }]), "prior_dispatch")
    assert.equal(outcomeCause([...wrapped, { type: "UncertainToolOutcome" }]), "unknown_effect")
    assert.equal(outcomeCause([...wrapped, { type: "TaskonautGatewayBudgetExceeded" }]), "gateway_budget")
    assert.equal(outcomeCause([...wrapped, { type: "ModelTimeoutError" }]), "model_timeout")
    for (const locale of ["en", "ru"] as const) {
      setLocale(locale)
      const render = (exception_chain: typeof wrapped, error = genericTurnError) => visibleText(renderToStaticMarkup(
        <TurnFailure sessionId="session-1" turn={failedTurn({ error })} canInspect onDenied={() => {}}
          failureDetails={failureDetails({ runtime: { exception_chain }, unverified_actions: 1 })} />,
      ))
      const visible = render(wrapped, gatewayBudgetExhaustedMessage)
      const noDetails = renderToStaticMarkup(
        <TurnFailure sessionId="session-1" turn={failedTurn({ error: admissionNotices[cause] })}
          canInspect={false} onDenied={() => {}} />,
      )
      assert.ok(noDetails.includes(t(`runOutcome.cause.${cause}`)))
      assert.ok(noDetails.includes(t(`runOutcome.${help}`)))
      assert.equal(localizedTurnError(admissionNotices[cause]), t(`runOutcome.${help}`))
      assert.ok(!noDetails.includes(admissionNotices[cause]))
      assert.ok(visible.includes(t(`runOutcome.cause.${cause}`)))
      assert.ok(visible.includes(t(`runOutcome.${help}`)))
      assert.ok(visible.includes(t("runOutcome.unverified", { number: formatNumber(1) })))
      assert.ok(!visible.includes(t("runOutcome.cause.gateway_budget")))
      assert.doesNotMatch(visible, /<button|retry/iu)
      for (const precedence of ["TaskonautInferencePriorDispatch", "UncertainToolOutcome", "PendingEffectError"]) {
        const higher = render([...wrapped, { type: precedence }])
        assert.ok(!higher.includes(t(`runOutcome.${help}`)))
        assert.ok(higher.includes(t("runOutcome.unverified", { number: formatNumber(1) })))
      }
    }
  }
  assert.equal(outcomeCause([{ type: "PermissionError" }]), "permission")
  assert.equal(outcomeCause([{ type: "ModelTimeoutError" }]), "model_timeout")
  assert.equal(outcomeCause([{ type: "TaskonautInferenceCatalogUnavailableExtra" }]), "unknown")
})

test("connection loss uses safe localized guidance and preserves more specific outcomes", () => {
  const chain = (...types: string[]) => types.map(type => ({ type }))
  const savedChain = (...types: string[]) => types.map(application_type => ({ type: "ApplicationError", application_type }))
  for (const makeChain of [chain, savedChain]) {
    assert.equal(outcomeCause(makeChain("ModelConnectionError")), "connection")
    assert.equal(outcomeCause(makeChain("ModelAPIError", "ModelConnectionError")), "connection")
    assert.equal(outcomeCause(makeChain("ModelHTTPError", "ModelConnectionError")), "connection")
    for (const [specific, expected] of [
      ["TaskonautInferencePriorDispatch", "prior_dispatch"],
      ["UncertainToolOutcome", "unknown_effect"],
      ["TaskonautGatewayBudgetExceeded", "gateway_budget"],
      ["ModelTimeoutError", "model_timeout"],
      ["TimeoutError", "deadline"],
    ] as const) {
      assert.equal(outcomeCause(makeChain("ModelConnectionError", specific)), expected)
    }
    assert.equal(outcomeCause(makeChain("ModelAPIError")), "unknown")
    assert.equal(outcomeCause(makeChain("503")), "unknown")
  }
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    for (const exception_chain of [chain("ModelAPIError", "ModelConnectionError"), savedChain("ModelAPIError", "ModelConnectionError")]) {
      const runtime = { exception_chain } as NonNullable<FailureDetails["runtime"]>
      const visible = visibleText(renderToStaticMarkup(
        <TurnFailure sessionId="session-1" turn={failedTurn()} canInspect onDenied={() => {}}
          failureDetails={failureDetails({ runtime, unverified_actions: 1 })} />,
      ))
      assert.ok(visible.includes(t("runOutcome.cause.connection")))
      assert.ok(visible.includes(t("runOutcome.connectionHelp")))
      assert.ok(visible.includes(t("runOutcome.unverified", { number: formatNumber(1) })))
      assert.ok(!visible.includes(t("runOutcome.cause.rejected")))
    }
  }
})

test("the session card distinguishes model timeouts from operation and graph limits", () => {
  const timeout = { type: "ApplicationError", application_type: "TimeoutError" }
  const model = { type: "ActivityError", activity_type: "agent__taskonaut__model_request_stream" }
  const tool = { type: "ActivityError", activity_type: "agent__taskonaut__toolset__example__call_tool" }
  assert.equal(outcomeCause([model, timeout, { type: "CancelledError" }]), "model_timeout")
  assert.equal(outcomeCause([{ ...model, activity_type: "agent__taskonaut__model_request" }, timeout]), "model_timeout")
  assert.equal(outcomeCause([tool, timeout]), "deadline")
  assert.equal(outcomeCause([model, tool, timeout]), "deadline")
  assert.equal(outcomeCause([model, { type: "GraphBudgetExceeded" }]), "limit")
  assert.equal(outcomeCause([model, { type: "ValidationError" }]), "unknown")
  assert.equal(outcomeCause([model, timeout, { type: "UncertainToolOutcome" }]), "unknown_effect")
  assert.equal(outcomeCause([model, timeout, { type: "TaskonautInferencePriorDispatch" }]), "prior_dispatch")
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    const markup = visibleText(renderToStaticMarkup(
      <TurnFailure sessionId="session-1" turn={failedTurn()} canInspect onDenied={() => {}}
        failureDetails={failureDetails({ runtime: { exception_chain: [model, timeout] }, unverified_actions: 1 })} />,
    ))
    assert.ok(markup.includes(t("runOutcome.cause.model_timeout")))
    assert.ok(markup.includes(t("runOutcome.unverified", { number: formatNumber(1) })))
    assert.ok(!markup.includes(t("runOutcome.cause.deadline")))
    assert.doesNotMatch(markup, /agent__taskonaut__|TimeoutError/)
  }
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
    { message: inferenceUnavailableMessage, guidance: "workspace.turnFailureUnavailableGuidance" as const },
    { message: inferenceQuotaExceededMessage, guidance: "workspace.turnFailureQuotaExceededGuidance" as const },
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

test("a failed turn shows completed work before the failure reason in both languages", () => {
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    const markup = renderToStaticMarkup(<TurnFailure sessionId="session-1"
      turn={failedTurn({ error: "provider_code: E123" })} canInspect onDenied={() => {}}
      failureDetails={failureDetails()} />)
    const breakdown = t("workspace.turnFailureCompletedWork", {
      steps: formatNumber(2), tools: formatNumber(3),
    })
    const lastStep = t("workspace.turnFailureLastCompletedStep", { step: "Collect inputs" })
    const visible = visibleText(markup)
    assert.ok(visible.includes(breakdown))
    assert.ok(visible.includes(lastStep))
    assert.ok(markup.indexOf(breakdown) < markup.indexOf(t("workspace.turnFailureReason")))
    assert.equal(visible.includes("provider_code: E123"), false)
  }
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
