import assert from "node:assert/strict"
import test from "node:test"
import type { GraphStep, ModelDescriptor } from "./generated/api"
import { acceptedSelection, planMissing, recordedModels, recordedReworkStops, responseModels } from "./agent-graph-rationale.ts"

const models: ModelDescriptor[] = [{
  alias: "main", label: "Main model", provider: "test", model_id: "main-1",
  transport: "litellm", protocol: "responses", selectable: true, supported_efforts: ["low", "high"],
  default_effort: null, capability_source: null, decision_bound_configured: false,
}]

function step(overrides: Partial<GraphStep> = {}): GraphStep {
  return {
    ordinal: 1, node_id: "agent", registered_at: null, started_at: "2026-01-01T00:00:00+00:00", finished_at: null,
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
    ...overrides,
  }
}

test("accepted model resolves its public label and effort", () => {
  const selection = { model: "main", effort: "high" } as const
  assert.deepEqual(acceptedSelection(step({ selection }), models), { label: "Main model", effort: "high" })
  assert.equal(acceptedSelection(step(), models), null)
})

test("recorded and response model lists deduplicate without inventing a version", () => {
  assert.deepEqual(recordedModels(step({ recorded_models: ["main-1", "main-1", "main-2"] })), ["main-1", "main-2"])
  assert.deepEqual(responseModels(step({ response_models: ["main-1", "main-1"] })), ["main-1"])
  assert.deepEqual(responseModels(step()), [])
})

test("a missing plan is explicit and never replaced by a guess", () => {
  assert.equal(planMissing(step({ missing: ["plan", "inference_usage"] })), true)
  assert.equal(planMissing(step({ missing: ["cost"] })), false)
})

test("rework reasons and retained attempts come from the recorded subworkflow result", () => {
  const output = {
    results: [{ ordinal: 0, attempt: 0, error_code: "child_failure" }, { ordinal: 1, attempt: 1 }],
    stop_reasons: [
      { ordinal: 0, attempt: 1, code: "budget_exhausted" },
      { ordinal: 1, attempt: 1, code: "attempts_exhausted" },
    ],
  }
  const visit = step({ node_kind: "subworkflow", output_digest: "a".repeat(64), output_data: output })
  assert.deepEqual(recordedReworkStops(visit), [
    { ordinal: 0, attempt: 1, label: "graphs.rework.budgetExhausted", retainedAttempt: 0 },
    { ordinal: 1, attempt: 1, label: "graphs.rework.attemptsExhausted", retainedAttempt: 1 },
  ])
})

test("rework history never infers a reason from child errors, missing receipts or invalid fields", () => {
  const stop = { ordinal: 0, attempt: 1, code: "budget_exhausted" }
  const visit = step({ node_kind: "subworkflow", output_digest: "a".repeat(64), output_data: { stop_reasons: [stop] } })
  assert.deepEqual(recordedReworkStops({ ...visit, missing: ["subworkflow_terminal_receipt"] }), [])
  assert.deepEqual(recordedReworkStops({ ...visit, output_digest: null }), [])
  assert.deepEqual(recordedReworkStops({ ...visit, node_kind: "agent" }), [])
  assert.deepEqual(recordedReworkStops({ ...visit, output_data: {
    results: [{ ordinal: 0, attempt: 1, error_code: "budget_exhausted" }],
    stop_reasons: [{ ...stop, attempt: -1 }, { ...stop, code: 404 }],
  } }), [])
  assert.equal(recordedReworkStops({ ...visit, output_data: { stop_reasons: [{ ...stop, code: "new_reason" }] } })[0]?.label,
    "graphs.rework.otherReason")
})
