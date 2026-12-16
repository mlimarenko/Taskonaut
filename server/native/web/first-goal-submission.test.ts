import assert from "node:assert/strict"
import test from "node:test"
import { ApiError } from "./api"
import {
  authoritativeFirstGoalOutcome, goalMatchesFirstGoalSubmission, goalObjective, isDefinitiveSubmissionFailure,
} from "./first-goal-submission"
import { goalPolicyDraft, goalPolicyTerms } from "./goal-policy"
import type { GoalView } from "./generated/api"

function deliveryTerms(reviewOnly = true) {
  return goalPolicyTerms({ ...goalPolicyDraft(null), enabled: true, targets: "grant:git-synth", effects: ["read"],
    policy: "delivery", grant: "git-synth", project: "42", ref: "main", pipeline: "merge_request_event",
    deliveryIdentity: reviewOnly ? { tracker_completion_stage: "review" } : {},
  }, Date.parse("2026-12-16T00:00:00Z"))!
}

function goalView(objective: string, terms: unknown): GoalView {
  return {
    objective, generation: 1, owner_id: "user-1", status: "active", tokens_used: 0, token_budget: null,
    turns: 1, blocked_count: 0, reason: "", created_at: "2026-12-16T00:00:00Z", elapsed_seconds: 0,
    contract: { generation: 1, objective, session_id: "session-1", terms },
  } as GoalView
}

test("first goal objective parsing mirrors the goal command budget syntax", () => {
  assert.equal(goalObjective("/goal synthetic work"), "synthetic work")
  assert.equal(goalObjective("/goal --budget none work now"), "work now")
  assert.equal(goalObjective("/goal --budget 25 work"), "work")
  assert.equal(goalObjective("/goal edit work"), null)
  assert.equal(goalObjective("/goal pause"), null)
  assert.equal(goalObjective("ordinary message"), null)
})

test("authoritative goal matching accepts canonical server terms and rejects changed terms", () => {
  const terms = deliveryTerms()
  const message = { prompt: "/goal --budget none work", request_key: "key-1", engineering_contract: terms }
  const canonical = {
    ...terms,
    required_deliverables: [{ kind: "source_commit" as const, code: "source_commit" }],
  }
  assert.equal(goalMatchesFirstGoalSubmission(goalView("work", canonical), message), true)
  assert.equal(goalMatchesFirstGoalSubmission(goalView("other", canonical), message), false)
  assert.equal(goalMatchesFirstGoalSubmission(goalView("work", deliveryTerms(false)), message), false)
  assert.equal(goalMatchesFirstGoalSubmission(null, message), false)
  assert.equal(authoritativeFirstGoalOutcome(goalView("work", canonical), message), "accepted")
  assert.equal(authoritativeFirstGoalOutcome(null, message), "unknown")
  assert.equal(authoritativeFirstGoalOutcome(goalView("other", canonical), message), "unknown")
  assert.equal(authoritativeFirstGoalOutcome(goalView("work", deliveryTerms(false)), message), "unknown")
})

test("only definitive HTTP failures advance authoritative reconciliation", () => {
  assert.equal(isDefinitiveSubmissionFailure(new ApiError("expired", 422)), true)
  assert.equal(isDefinitiveSubmissionFailure(new ApiError("conflict", 409)), true)
  assert.equal(isDefinitiveSubmissionFailure(new ApiError("", 0, "network")), false)
  assert.equal(isDefinitiveSubmissionFailure(new ApiError("", 503)), false)
  assert.equal(isDefinitiveSubmissionFailure(new Error("raw")), false)
})
