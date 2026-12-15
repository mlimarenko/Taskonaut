import assert from "node:assert/strict"
import test from "node:test"
import type { GraphStep } from "./generated/api"
import { ApiError } from "./api"
import {
  isRetryableVisitError, isRunningVisit, isUnsettledVisit, mergeVisits, needsFinalRefresh, parseStepSelection, readVisitCursor, resolveVisitSelection, visitRecoveryDelay,
  visitState, withStepSelection, writeVisitCursor,
} from "./agent-graph-step-state.ts"

test("a transport failure can recover without retrying permission failures", () => {
  assert.equal(isRetryableVisitError(new ApiError("", 0, "network")), true)
  for (const status of [401, 403, 404]) assert.equal(isRetryableVisitError(new ApiError("", status)), false)
  for (const status of [408, 429, 500]) assert.equal(isRetryableVisitError(new ApiError("", status)), true)
})

function step(ordinal: number, nodeId = "agent"): GraphStep {
  return {
    ordinal, node_id: nodeId, registered_at: null, started_at: `2026-01-01T00:0${ordinal}:00+00:00`, finished_at: null,
    output_digest: null, conversation_ref: null, next_visit: null,
    model_reservations: 0, tool_reservations: 0, inference_requests: 0,
    input_tokens: null, output_tokens: null, cost_usd: null,
    outcome: null, summary: null, output_data: null, handoffs: {}, artifacts: [], error: null,
    wait: null, missing: [],
    node_kind: "agent", operation: null, selection: null, recorded_models: [], response_models: [],
    reasoning_tokens: null, plan: null, context: null,
    attempts: [], attempts_limited: false,
    cost: { state: "unknown", known_usd: null, priced_attempts: 0, unpriced_attempts: 0, pending_attempts: 0, not_dispatched_attempts: 0, reservation_usd: null },
    retried_attempts: 0, delegated: false, branch: null, updated_at: null,
  }
}

test("a stopped run keeps its retained question but no longer shows a waiting visit", () => {
  const pending = { ...step(2, "question"), wait: { mode: "question", state: "deferred" } as GraphStep["wait"] }
  assert.equal(visitState(pending, "active"), "waiting")
  assert.equal(visitState(pending, "stopped"), "stopped")
  assert.equal(visitState(pending, "blocked"), "unfinished")
  assert.equal(visitState({ ...pending, outcome: "satisfied" }, "stopped"), "finished")
  assert.equal(visitState({ ...pending, error: "failed" }, "stopped"), "error")
  assert.equal(isUnsettledVisit(pending), true)
  assert.equal(pending.wait?.state, "deferred")
})

test("an interrupted branch cannot resume its clock or overwrite a recorded outcome", () => {
  const branch = { parent_visit: 1, item_ordinal: 0, attempt: 0, interruption: null }
  const queued = { ...step(2), delegated: true, branch, registered_at: step(1).started_at, started_at: null }
  assert.equal(visitState(queued, "active"), "registered")
  assert.equal(visitState({ ...queued, branch: null }, "active"), "unfinished")
  assert.equal(visitState(queued, "stopped"), "unfinished")
  const started = { ...queued, started_at: step(2).started_at }
  const unbound = { ...started, branch: null }
  assert.equal(visitState(unbound, "stopped"), "unfinished")
  const active = new Set([2])
  assert.equal(isRunningVisit(queued, active), false)
  assert.equal(isRunningVisit(unbound, active), false)
  assert.equal(isRunningVisit(started, active), true)
  assert.equal(isRunningVisit(started, new Set()), false)
  const cancelled = { ...queued, branch: { ...branch, interruption: "cancelled" as const } }
  assert.equal(visitState(cancelled, "active"), "cancelled")
  assert.equal(visitState({ ...cancelled, outcome: "done" }, "completed"), "finished")
  assert.equal(isUnsettledVisit(cancelled), false)
  assert.equal(isRunningVisit({ ...started, branch: cancelled.branch }, active), false)
  const failed = { ...queued, branch: { ...branch, interruption: "failed" as const } }
  assert.equal(visitState(failed, "stopped"), "error")
  assert.equal(isUnsettledVisit(failed), false)
})

test("the active-to-inactive transition refreshes even during the first fetch", () => {
  const active = { turnId: "turn", sessionId: "session", scope: "actor", active: true }
  const stopped = { ...active, active: false }
  assert.equal(needsFinalRefresh(active, stopped, undefined), true)
  assert.equal(needsFinalRefresh(active, stopped, "active"), true)
  assert.equal(needsFinalRefresh(active, stopped, "completed"), false)
  assert.equal(needsFinalRefresh(active, { ...stopped, sessionId: "other" }, undefined), false)
  assert.equal(needsFinalRefresh(active, { ...stopped, turnId: "other" }, undefined), false)
})

test("replayed durable pages never duplicate a visit", () => {
  const first = mergeVisits([], [step(1), step(2)])
  const replayed = mergeVisits(first, [step(1), step(2)])
  assert.deepEqual(replayed.map(item => item.ordinal), [1, 2])

  const extended = mergeVisits(replayed, [step(3)])
  assert.deepEqual(extended.map(item => item.ordinal), [1, 2, 3])
})

test("a newer read of the same ordinal replaces its stale snapshot", () => {
  const running = { ...step(1), missing: ["node_output"] }
  const settled = { ...step(1), summary: "Done.", missing: [] }
  const merge = mergeVisits([running], [settled])
  assert.equal(merge.length, 1)
  assert.equal(merge[0].summary, "Done.")
  assert.deepEqual(merge[0].missing, [])
})

test("step deep links round-trip through the query string and keep unrelated parameters", () => {
  const search = withStepSelection("?tab=activity", { turnId: "turn-a", ordinal: 7 })
  assert.deepEqual(parseStepSelection(search), { turnId: "turn-a", ordinal: 7 })
  assert.equal(search.includes("tab=activity"), true)
  assert.equal(parseStepSelection(withStepSelection(search, null)), null)
  assert.equal(withStepSelection(search, null), "?tab=activity")
})

test("malformed or unrelated selection parameters are ignored", () => {
  for (const value of ["", "step=", "step=turn", "step=turn.0", "step=turn.-2", "step=turn.abc", "step=.3"]) {
    assert.equal(parseStepSelection(`?${value}`), null, value)
  }
})

test("a selection resolves only inside its own turn and falls back to the current visit", () => {
  const steps = [step(1), step(2), step(3)]
  assert.equal(resolveVisitSelection(steps, { turnId: "turn", ordinal: 2 }, "turn", 3), 2)
  assert.equal(resolveVisitSelection(steps, { turnId: "other", ordinal: 2 }, "turn", 3), 3)
  assert.equal(resolveVisitSelection(steps, { turnId: "turn", ordinal: 9 }, "turn", 3), 3)
  assert.equal(resolveVisitSelection(steps, null, "turn", 2), 2)
  assert.equal(resolveVisitSelection(steps, null, "turn", 9), 3)
  assert.equal(resolveVisitSelection([], { turnId: "turn", ordinal: 1 }, "turn", 1), null)
})

test("stored paging cursors survive a reload and denied storage is harmless", () => {
  const values = new Map<string, string>()
  const store = { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => { values.set(key, value) } }
  writeVisitCursor(store, "turn", 4)
  assert.equal(readVisitCursor(store, "turn"), 4)
  writeVisitCursor(store, "turn", 0)
  assert.equal(readVisitCursor(store, "turn"), 4)

  const denied = { getItem: () => { throw new Error("denied") }, setItem: () => { throw new Error("denied") } }
  assert.equal(readVisitCursor(denied, "turn"), 0)
  assert.doesNotThrow(() => writeVisitCursor(denied, "turn", 2))
  assert.equal(readVisitCursor(null, "turn"), 0)
})

test("a failed active visit read retries on a bounded schedule", () => {
  assert.equal(visitRecoveryDelay(0, true, false, true, true), 2000)
  assert.equal(visitRecoveryDelay(1, true, false, true, true), 4000)
  assert.equal(visitRecoveryDelay(2, true, false, true, true), 8000)
  assert.equal(visitRecoveryDelay(3, true, false, true, true), null)
  assert.equal(visitRecoveryDelay(0, false, false, true, true), null)
  assert.equal(visitRecoveryDelay(0, true, true, true, true), null)
  assert.equal(visitRecoveryDelay(0, true, false, false, true), null)
  // Authorization and missing-admission errors stay manual.
  assert.equal(visitRecoveryDelay(0, true, false, true, false), null)
})
