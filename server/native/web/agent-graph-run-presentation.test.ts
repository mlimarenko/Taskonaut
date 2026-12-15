import assert from "node:assert/strict"
import test from "node:test"
import type { GraphRunStatus, GraphStep } from "./generated/api"
import { formatDuration, currentRunStep, inputSources, nextRunAction, nodeVisitSelection, outputPages, parentVisitHref, readableStepLabel, stepAction } from "./agent-graph-run-presentation.ts"
import { formatNumber, setLocale } from "./i18n.ts"

test("output pages retain Unicode and reach the end without exceeding the preview limit", () => {
  const json = JSON.stringify({ result: "a".repeat(19984) + "😀" + "я".repeat(30000) + "QA-END" }, null, 2)
  const pages = outputPages(json)
  assert.equal(pages.length, 3)
  assert.equal(pages.join(""), json)
  assert.ok(pages.every(page => page.length <= 20000 && !/[\uD800-\uDBFF]$/.test(page)))
  assert.ok(pages.at(-1)?.includes("QA-END"))
  assert.deepEqual(outputPages("a".repeat(19999) + "😀"), ["a".repeat(19999), "😀"])
  assert.equal(outputPages("a".repeat(19998) + "😀").length, 1)
})

function step(ordinal: number, startedAt: string, updatedAt: string | null = null): GraphStep {
  return { ordinal, started_at: startedAt, updated_at: updatedAt, outcome: null } as unknown as GraphStep
}

function run(overrides: Partial<GraphRunStatus>): GraphRunStatus {
  return { state: "active", visit: 0, active_visits: overrides.visit ? [overrides.visit] : [], result: null, ...overrides } as unknown as GraphRunStatus
}

test("the current step requires the recorded visit and node, never an earlier visit", () => {
  const previous = { ...step(1, "2026-12-04T10:00:00Z"), node_id: "previous" }
  const current = { ...step(2, "2026-12-04T10:01:00Z"), node_id: "current" }
  assert.equal(currentRunStep(run({ visit: 2, node_id: "current" }), [previous, current]), current)
  assert.equal(currentRunStep(run({ visit: 2, node_id: "current" }), [previous]), undefined)
  assert.equal(currentRunStep(run({ visit: 2, node_id: "different" }), [previous, current]), undefined)
  assert.equal(currentRunStep(run({ visit: 2, node_id: "current", active_visits: [] }), [current]), undefined)
  assert.equal(currentRunStep(run({ visit: 2, node_id: "current" }), [{ ...current, delegated: true }]), undefined)
  assert.equal(currentRunStep(run({ visit: 2, node_id: "current" }), [{ ...current, outcome: "done" }]), undefined)
  assert.deepEqual(nextRunAction(run({ visit: 1, node_id: "previous" }), [previous, { ...current, outcome: "done" }]),
    { kind: "current", ordinal: 1 })
})

test("step inputs follow recorded transitions, not a similarly named parallel or delegated visit", () => {
  const first = { ...step(1, ""), node_id: "read", next_visit: 2, output_data: { value: 1 } }
  const second = { ...first, ordinal: 2, next_visit: 5, output_data: { value: 2 } }
  const parallel = { ...first, ordinal: 3, next_visit: null }
  const nested = { ...first, ordinal: 4, delegated: true, next_visit: 5 }
  const last = { ...step(5, ""), node_id: "finish" }
  const visits = [first, second, parallel, nested, last]
  assert.equal(inputSources(visits, last).get("read"), second)
  assert.equal(inputSources(visits, nested).size, 0)
  assert.equal(inputSources([first, parallel, last], last).size, 0)
})

test("an active run opens its current visit, then the latest recorded visit", () => {
  const steps = [{ ...step(1, "2026-12-04T10:00:00Z"), node_id: "first" }, { ...step(2, "2026-12-04T10:01:00Z"), node_id: "second" }]
  assert.deepEqual(nextRunAction(run({ visit: 2, node_id: "second" }), steps), { kind: "current", ordinal: 2 })
  assert.deepEqual(nextRunAction(run({ visit: 2, node_id: "different" }), steps), { kind: "latest", ordinal: 2 })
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

test("only an unresolved question or approval in progress points into the chat", () => {
  const waiting = (mode: string, state = "deferred") => ({ wait: { mode, state } }) as unknown as GraphStep
  assert.equal(stepAction(waiting("question"), true), "answer")
  assert.equal(stepAction(waiting("approval"), true), "answer")
  assert.equal(stepAction(waiting("timer"), true), "stop")
  assert.equal(stepAction({ wait: null } as GraphStep, true), "stop")
  assert.equal(stepAction({ wait: null } as GraphStep, false), "none")
  assert.equal(stepAction(waiting("question"), false), "none")
  assert.equal(stepAction(waiting("approval"), false), "none")
  assert.equal(stepAction(waiting("question", "satisfied"), true), "stop")
})

test("readableStepLabel prefers recorded name and falls back without leaking node_id", () => {
  const publication = {
    definition: {
      nodes: [
        { id: "node_review_42", label: "Review changes" },
        { id: "node_blank", label: "   " },
      ],
    },
  } as unknown as Parameters<typeof readableStepLabel>[1]
  const format = {
    step: (n: number) => `Step ${n}`,
    delegated: (n: number) => `Delegated step ${n}`,
  }
  assert.deepEqual(
    readableStepLabel({ ordinal: 1, node_id: "node_review_42", delegated: false }, publication, format),
    { label: "Review changes", isFallback: false },
  )
  // Missing publication or blank label never exposes raw opaque node_id.
  assert.deepEqual(
    readableStepLabel({ ordinal: 2, node_id: "node_review_42", delegated: false }, undefined, format),
    { label: "Step 2", isFallback: true },
  )
  assert.deepEqual(
    readableStepLabel({ ordinal: 3, node_id: "node_blank", delegated: false }, publication, format),
    { label: "Step 3", isFallback: true },
  )
  // Delegated step never borrows a root node's label even if node_id collides.
  assert.deepEqual(
    readableStepLabel({ ordinal: 4, node_id: "node_review_42", delegated: true }, publication, format),
    { label: "Delegated step 4", isFallback: true },
  )
})

test("nodeVisitSelection distinguishes unvisited, single visit, and repeated visits", () => {
  const steps = [
    { ordinal: 1, node_id: "plan", delegated: false },
    { ordinal: 2, node_id: "work", delegated: false },
    { ordinal: 3, node_id: "work", delegated: true },
    { ordinal: 4, node_id: "work", delegated: false },
  ]
  assert.deepEqual(nodeVisitSelection(steps, "never_run"), { kind: "unvisited" })
  assert.deepEqual(nodeVisitSelection(steps, "plan"), { kind: "single", ordinal: 1 })
  const repeated = nodeVisitSelection(steps, "work")
  assert.equal(repeated.kind, "multiple")
  if (repeated.kind === "multiple") {
    assert.deepEqual(repeated.visits.map(v => v.ordinal), [2, 4])
  }
})

test("parentVisitHref deep-links to recorded parent visit and falls back cleanly", () => {
  assert.equal(parentVisitHref("parent-sess", "turn-1", 3), "?step=turn-1.3#parent-sess")
  assert.equal(parentVisitHref("parent-sess", "turn-1", 3, "?view=details&step=child.1"), "?view=details&step=turn-1.3#parent-sess")
  assert.equal(parentVisitHref("parent-sess", null, null), "#parent-sess")
  assert.equal(parentVisitHref("parent-sess", "turn-1", 0), "#parent-sess")
})

test("durations keep native subsecond precision in the active locale", () => {
  setLocale("en")
  assert.equal(formatDuration(804), formatNumber(0.804, {
    style: "unit", unit: "second", unitDisplay: "narrow", maximumFractionDigits: 3,
  }))
  assert.match(formatDuration(804), /0\.804/)
  assert.equal(formatDuration(5_000), "5s")
  setLocale("ru")
  assert.match(formatDuration(804), /0,804/)
  assert.equal(formatDuration(5_000), "5 с")
  setLocale("en")
})
