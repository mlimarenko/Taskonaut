import assert from "node:assert/strict"
import test from "node:test"
import type { GraphStep, ModelDescriptor } from "./generated/api"
import { acceptedSelection, planMissing, recordedModels, responseModels } from "./agent-graph-rationale.ts"

const models: ModelDescriptor[] = [{
  alias: "main", label: "Main model", provider: "test", model_id: "main-1",
  transport: "litellm", supported_efforts: ["low", "high"], default_effort: null, capability_source: null,
}]

function step(overrides: Partial<GraphStep> = {}): GraphStep {
  return {
    ordinal: 1, node_id: "agent", started_at: "2026-01-01T00:00:00+00:00",
    output_digest: null, conversation_ref: null, next_visit: null,
    model_reservations: 0, tool_reservations: 0, inference_requests: 0,
    input_tokens: null, output_tokens: null, cost_usd: null,
    outcome: null, summary: null, output_data: null, artifacts: [], error: null,
    wait: null, missing: [],
    node_kind: "agent", operation: null, selection: null, recorded_models: [], response_models: [],
    reasoning_tokens: null, plan: null, context: null,
    attempts: [], attempts_limited: false,
    cost: { state: "unknown", known_usd: null, priced_attempts: 0, unpriced_attempts: 0, pending_attempts: 0, not_dispatched_attempts: 0, reservation_usd: null },
    retried_attempts: 0, delegated: false, updated_at: null,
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
