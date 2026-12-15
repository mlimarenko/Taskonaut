import assert from "node:assert/strict"
import test from "node:test"
import type { GraphRunStatus, GraphStep, GraphStepAttempt, GraphUsageAttribution } from "./generated/api"
import { attemptCost, attemptRows, costView, limitRows, runUsageView } from "./agent-graph-usage.ts"

function attempt(overrides: Partial<GraphStepAttempt> = {}): GraphStepAttempt {
  return {
    id: "row-1", phase: "inference", status: "completed", model: "main",
    response_model: null, effort: null, started_at: "2026-01-01T00:00:00+00:00",
    finished_at: "2026-01-01T00:00:05+00:00", input_tokens: 10, output_tokens: 5,
    cost_usd: "0.001", cost_status: "actual", cost_source: "gateway",
    reserved_usd: null, coverage_error: null,
    ...overrides,
  }
}

function step(overrides: Partial<GraphStep> = {}): GraphStep {
  return {
    ordinal: 1, node_id: "agent", node_kind: "agent", operation: null, selection: null,
    recorded_models: [], response_models: [], reasoning_tokens: null, plan: null, context: null,
    registered_at: null, started_at: "2026-01-01T00:00:00+00:00", finished_at: null, output_digest: null, conversation_ref: null,
    next_visit: null, model_reservations: 0, tool_reservations: 0, inference_requests: 0,
    input_tokens: null, output_tokens: null, cost_usd: null,
    attempts: [], attempts_limited: false,
    cost: { state: "unknown", known_usd: null, priced_attempts: 0, unpriced_attempts: 0, pending_attempts: 0, not_dispatched_attempts: 0, reservation_usd: null },
    retried_attempts: 0, delegated: false, branch: null, updated_at: null,
    outcome: null, summary: null, output_data: null, handoffs: {}, artifacts: [], error: null,
    wait: null, missing: [],
    ...overrides,
  }
}

function run(overrides: Partial<GraphRunStatus> = {}): GraphRunStatus {
  return {
    turn_id: "turn", run_id: "turn", turns: [], active_visits: [], graph: { id: "graph", revision: 1 },
    manifest_digest: "a".repeat(64), node_id: "agent", selection: null, tools: [],
    visit: 1, transitions: 0, model_steps: 1, tool_calls: 0, inference_requests: 1,
    state: "completed", deadline: "2026-01-01T01:00:00+00:00", limits: [],
    exhaustion_reason: null, capabilities: [], runner: null, result: null,
    ...overrides,
  }
}

test("an attempt after a terminal failure is marked as a retry, a success ends the chain", () => {
  const rows = attemptRows(step({
    attempts: [
      attempt({ id: "row-1", status: "failed" }),
      attempt({ id: "row-2", status: "interrupted" }),
      attempt({ id: "row-3", status: "completed" }),
      attempt({ id: "row-4", status: "completed" }),
    ],
  }))
  assert.deepEqual(rows.map(row => [row.attempt.id, row.retry]),
    [["row-1", false], ["row-2", true], ["row-3", true], ["row-4", false]])
})

test("an unknown amount is never rendered as a priced zero", () => {
  const unknown = costView(step({
    cost: { state: "unknown", known_usd: null, priced_attempts: 0, unpriced_attempts: 1, pending_attempts: 0, not_dispatched_attempts: 0, reservation_usd: null },
  }))
  assert.equal(unknown.knownUsd, null)
  assert.equal(unknown.unknown, true)
  assert.equal(attemptCost(attempt({ cost_usd: null, cost_status: "missing" })), null)
  assert.equal(attemptCost(attempt({ cost_usd: "0" })), "0")
  assert.equal(attemptCost(attempt({ cost_usd: "not-a-price" })), null)
})

test("a partial subtotal keeps its coverage counts", () => {
  const partial = costView(step({
    cost: { state: "partial", known_usd: "0.001", priced_attempts: 1, unpriced_attempts: 1, pending_attempts: 1, not_dispatched_attempts: 1, reservation_usd: null },
  }))
  assert.equal(partial.knownUsd, "0.001")
  assert.equal(partial.incomplete, true)
  assert.equal(partial.unknown, false)
  assert.deepEqual([partial.unpriced, partial.pending, partial.notDispatched], [1, 1, 1])
})

test("allowances keep limit, consumption and remaining separate", () => {
  const rows = limitRows(run({
    limits: [
      { name: "visits", unit: "count", limit: 7, used: 7, remaining: 0, state: "exhausted" },
      { name: "deadline", unit: "seconds", limit: 3600, used: 60, remaining: 3540, state: "available" },
    ],
    exhaustion_reason: "visits",
  }))
  assert.deepEqual(rows, [
    { name: "visits", unit: "count", limit: 7, used: 7, remaining: 0, state: "exhausted" },
    { name: "deadline", unit: "seconds", limit: 3600, used: 60, remaining: 3540, state: "available" },
  ])
  assert.equal(run({ limits: [], exhaustion_reason: "deadline" }).exhaustion_reason, "deadline")
})

test("run totals stay unknown until a provider reported an amount", () => {
  const usage: GraphUsageAttribution = {
    attempts: 2, inference_attempts: 1, context_preparation_attempts: 1, unrecorded_attempts: 0,
    retried_attempts: 1, repeated_visits: 1, delegated_visits: 1, priced_attempts: 0,
    unpriced_attempts: 2, pending_attempts: 0, not_dispatched_attempts: 0,
    known_usd: null, reservation_usd: null, cost_state: "unknown", unavailable_charges: [],
    updated_at: null,
  }
  assert.deepEqual(runUsageView(usage), {
    attempts: 2, knownUsd: null, unpriced: 2, pending: 0, unknown: true,
    repeatedVisits: 1, delegatedVisits: 1, unavailable: [],
  })
})
