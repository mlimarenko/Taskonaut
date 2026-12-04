import assert from "node:assert/strict"
import test from "node:test"
import type { GraphRunStatus, GraphStep } from "./generated/api"
import { nextRunAction, runTiming, stepAction } from "./agent-graph-run-presentation.ts"

function step(ordinal: number, startedAt: string, updatedAt: string | null = null): GraphStep {
  return { ordinal, started_at: startedAt, updated_at: updatedAt } as unknown as GraphStep
}

function run(overrides: Partial<GraphRunStatus>): GraphRunStatus {
  return { state: "active", visit: 0, result: null, ...overrides } as unknown as GraphRunStatus
}

test("an active run opens its current visit, then the latest recorded visit", () => {
  const steps = [step(1, "2026-12-04T10:00:00Z"), step(2, "2026-12-04T10:01:00Z")]
  assert.deepEqual(nextRunAction(run({ visit: 2 }), steps), { kind: "current", ordinal: 2 })
  assert.deepEqual(nextRunAction(run({ visit: 0 }), steps), { kind: "latest", ordinal: 2 })
  assert.equal(nextRunAction(run({ visit: 0 }), []), null)
})

test("a result takes priority over displaying its producing step", () => {
  const steps = [step(3, "2026-12-04T10:03:00Z")]
  const result = { visit: 3, evaluated_at: "2026-12-04T10:04:00Z" } as unknown as NonNullable<GraphRunStatus["result"]>
  assert.deepEqual(nextRunAction(run({ state: "completed", result }), steps), { kind: "result" })
  assert.deepEqual(nextRunAction(run({ state: "completed", result }), []), { kind: "result" })
})

test("terminal states fall back to the recorded history, limits or diagnostics", () => {
  const steps = [step(1, "2026-12-04T10:00:00Z")]
  assert.deepEqual(nextRunAction(run({ state: "completed" }), steps), { kind: "latest", ordinal: 1 })
  assert.deepEqual(nextRunAction(run({ state: "stopped" }), steps), { kind: "latest", ordinal: 1 })
  assert.deepEqual(nextRunAction(run({ state: "stopped" }), []), { kind: "diagnostics" })
  assert.deepEqual(nextRunAction(run({ state: "exhausted" }), steps), { kind: "limits" })
  assert.deepEqual(nextRunAction(run({ state: "blocked" }), steps), { kind: "diagnostics" })
  assert.deepEqual(nextRunAction(run({ state: "completed" }), []), { kind: "diagnostics" })
})

test("only a pending question or approval points into the chat; an active step points to stop", () => {
  const waiting = (mode: string) => ({ wait: { mode } }) as unknown as GraphStep
  assert.equal(stepAction(waiting("question"), true), "answer")
  assert.equal(stepAction(waiting("approval"), true), "answer")
  assert.equal(stepAction(waiting("timer"), true), "stop")
  assert.equal(stepAction({ wait: null } as GraphStep, true), "stop")
  assert.equal(stepAction({ wait: null } as GraphStep, false), "none")
  assert.equal(stepAction(waiting("question"), false), "answer")
})

test("timing uses the first visit start and the last recorded finish", () => {
  const steps = [
    step(1, "2026-12-04T10:00:00Z", "2026-12-04T10:00:10Z"),
    step(2, "2026-12-04T10:01:00Z", "2026-12-04T10:02:00Z"),
  ]
  assert.deepEqual(runTiming(run({ state: "completed" }), steps), {
    startedAt: "2026-12-04T10:00:00Z",
    finishedAt: "2026-12-04T10:02:00Z",
    durationMs: 120000,
  })
})

test("an active run has no finish, and the result evaluation wins over later step updates", () => {
  const active = [step(1, "2026-12-04T10:00:00Z", "2026-12-04T10:00:10Z")]
  assert.deepEqual(runTiming(run({ state: "active" }), active), {
    startedAt: "2026-12-04T10:00:00Z",
    finishedAt: null,
    durationMs: null,
  })
  const result = { visit: 1, evaluated_at: "2026-12-04T10:05:00Z" } as unknown as NonNullable<GraphRunStatus["result"]>
  assert.deepEqual(runTiming(run({ state: "completed", result }), active), {
    startedAt: "2026-12-04T10:00:00Z",
    finishedAt: "2026-12-04T10:05:00Z",
    durationMs: 300000,
  })
})

test("invalid timestamps never invent a duration", () => {
  const steps = [step(1, "not-a-date", "also-not-a-date")]
  assert.deepEqual(runTiming(run({ state: "completed" }), steps), {
    startedAt: null,
    finishedAt: null,
    durationMs: null,
  })
})
