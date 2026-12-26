import assert from "node:assert/strict"
import test from "node:test"
import type { AcceptanceSummary, GoalView, PendingRequests, PlanStep } from "./generated/api"
import {
  acceptanceState, advertisedActions, classifyActionFailure, currentPlanStep, deliveryState, goalReason,
  laneLabelKey, laneTone, workStatus, type PlanStepView, type WorkStatusInput,
} from "./work-status-model.ts"

const gitSubject = { kind: "git", origin: "https://gitlab.example/group/project", project_id: "42", sha: "a".repeat(40) } as const

function acceptance(overrides: Partial<AcceptanceSummary> = {}): AcceptanceSummary {
  return {
    advisories: [], candidate: { generation: 1, phase: "runtime", session_id: "session-1", subject: gitSubject },
    decision_id: null, gaps: [], next_action: null, outcome: null,
    pending: false, receipt_references: [], report_artifact_id: null, report_download_url: null,
    research_report: null, review_judgments: [], required_checks: [], settled_at: null, submission_id: "submission-1",
    ...overrides,
  }
}

function goal(status: GoalView["status"], summary?: AcceptanceSummary, reason = ""): NonNullable<WorkStatusInput["goal"]> {
  return { status, acceptance: summary, reason }
}

function turn(status: string, created_at = "2026-11-07T10:00:00Z") {
  return { id: `turn-${status}`, status, created_at }
}

function base(overrides: Partial<WorkStatusInput> = {}): WorkStatusInput {
  return { session: { status: "idle", active_turn: null }, turns: [], plan: [], ...overrides }
}

test("a completed turn stays separate from an unaccepted task", () => {
  const status = workStatus(base({ turns: [turn("completed")], goal: goal("active") }))
  const lanes = Object.fromEntries(status.lanes.map(lane => [lane.key, lane.state]))
  assert.equal(lanes.turn, "completed")
  assert.equal(lanes.run, "idle")
  assert.equal(lanes.task, "active")
  assert.equal(lanes.acceptance, "no_submission")
  assert.equal(lanes.delivery, "answer")
  assert.equal(status.completedTurnNotAccepted, true)
})

test("acceptance is only accepted from its own summary", () => {
  assert.equal(workStatus(base({ turns: [turn("completed")], goal: goal("complete", acceptance({ outcome: "accepted" })) })).completedTurnNotAccepted, false)
  assert.equal(acceptanceState(goal("complete", acceptance({ outcome: "accepted" }))), "accepted")
  assert.equal(acceptanceState(goal("active", acceptance({ pending: true }))), "pending")
  assert.equal(acceptanceState(goal("blocked", acceptance({ outcome: "failed", gaps: [
    { code: "check_not_successful:test:failed", category: "evidence_failed", next_action: "Repair the check." },
  ] }))), "blocked")
  assert.equal(acceptanceState(goal("active", acceptance())), "unsettled")
  assert.equal(acceptanceState(goal("active")), "no_submission")
  assert.equal(acceptanceState(null), "not_configured")
})

test("delivery reports the retained result, not acceptance", () => {
  assert.equal(deliveryState(goal("active", acceptance()), "completed"), "candidate")
  assert.equal(deliveryState(goal("active", acceptance({ report_artifact_id: "file-1", report_download_url: "/api/files/file-1" })), "completed"), "artifact")
  assert.equal(deliveryState(null, "completed"), "answer")
  assert.equal(deliveryState(null, "failed"), "none")
})

test("waiting actions come only from the advertised requests", () => {
  const pending: Pick<PendingRequests, "questions" | "approvals" | "calls"> = {
    questions: [{ id: "q1", questions: [{ header: "Choice", question: "?", options: [], multi_select: false }] }],
    approvals: [{ tool_name: "write_file", args: {}, tool_call_id: "call-1", part_kind: "tool-call",
      id: "part-1", provider_details: null, provider_name: null, tool_kind: "tool" }],
    calls: [{ tool_name: "credentials_request", args: null, tool_call_id: "call-2", part_kind: "tool-call",
      id: "part-2", provider_details: null, provider_name: null, tool_kind: "tool" }],
  }
  const actions = advertisedActions(base({ session: { status: "waiting", active_turn: "turn-1" }, pending }))
  assert.deepEqual(actions, [
    { kind: "provide_input", count: 2 },
    { kind: "confirm_effect", count: 1 },
    { kind: "cancel_run" },
  ])
})

test("an unrecognised pending call offers no action", () => {
  const pending: Pick<PendingRequests, "questions" | "approvals" | "calls"> = {
    questions: [], approvals: [],
    calls: [{ tool_name: "vendor_specific_prompt", args: null, tool_call_id: "call-9", part_kind: "tool-call",
      id: "part-9", provider_details: null, provider_name: null, tool_kind: "tool" }],
  }
  assert.deepEqual(advertisedActions(base({ pending })), [])
})

test("budget denial offers a budget edit and never a replay", () => {
  const status = workStatus(base({ goal: goal("budget_limited", undefined, "The goal's token budget was reached.") }))
  assert.ok(status.reasons.includes("budget_denial"))
  assert.deepEqual(status.actions, [{ kind: "adjust_budget" }])
  assert.equal(status.actions.some(action => action.kind === "cancel_run"), false)
})

const effect = { id: "effect-1", tool_name: "gitlab_create_commit", turn_id: "turn-1" }

test("pending effects stay neutral until the active turn ends, even before its row arrives", () => {
  for (const state of ["starting", "running", "saving", "waiting", "stopping"]) {
    const status = workStatus(base({
      session: { status: state, active_turn: effect.turn_id },
      turns: state === "starting" ? [] : [{ ...turn(state), id: effect.turn_id }], effects: [effect],
    }))
    assert.equal(status.awaitingEffect, true)
    assert.deepEqual(status.reasons, [])
    assert.deepEqual(status.unresolvedEffects, [])
    assert.deepEqual(status.actions, [{ kind: "cancel_run" }])
  }
  const settled = workStatus(base({ session: { status: "running", active_turn: effect.turn_id }, effects: [] }))
  assert.equal(settled.awaitingEffect, false)
  assert.deepEqual(settled.reasons, [])
})

test("an earlier unresolved action stays visible but cannot be checked during another turn", () => {
  const previous = { ...effect, id: "effect-0", turn_id: "turn-0" }
  const status = workStatus(base({
    session: { status: "waiting", active_turn: effect.turn_id }, effects: [previous, effect],
    pending: { calls: [], approvals: [], questions: [{ id: "q", questions: [{ header: "Choice", question: "?", options: [], multi_select: false }] }] },
  }))
  assert.deepEqual(status.reasons, ["unknown_effect"])
  assert.deepEqual(status.unresolvedEffects, [previous])
  assert.deepEqual(status.actions, [{ kind: "provide_input", count: 1 }, { kind: "cancel_run" }])
})

test("only observation is offered after a turn ends with an unsettled effect", () => {
  for (const state of ["completed", "failed", "stopped"]) {
    const status = workStatus(base({ turns: [{ ...turn(state), id: effect.turn_id }], effects: [effect] }))
    assert.equal(status.awaitingEffect, false)
    assert.deepEqual(status.unresolvedEffects, [effect])
    assert.deepEqual(status.reasons, ["unknown_effect"])
    assert.deepEqual(status.actions, [{ kind: "reconcile_effect", effectId: effect.id, tool: effect.tool_name }])
  }
  assert.deepEqual(advertisedActions(base({ session: { status: "idle", active_turn: null, archived: true }, effects: [effect] })), [])
  assert.deepEqual(advertisedActions(base({ turns: [{ ...turn("running"), id: effect.turn_id }], effects: [effect] })), [])
  assert.deepEqual(workStatus(base({ turns: [turn("completed")], effects: [] })).reasons, [])
})

test("a confirmed observation clears only its own warning before the session refresh", () => {
  const input = base({ turns: [{ ...turn("completed"), id: effect.turn_id }], effects: [effect] })
  for (const outcome of ["confirmed", "not_dispatched"] as const) {
    const checks = { [effect.id]: { outcome } }
    assert.deepEqual(workStatus(input, checks).reasons, [])
    assert.deepEqual(workStatus({ ...input, effects: [effect, { ...effect, id: "another" }] }, checks).reasons, ["unknown_effect"])
  }
  assert.deepEqual(workStatus(input, { [effect.id]: { outcome: "unknown" } }).reasons, ["unknown_effect"])
  assert.deepEqual(workStatus(input, { [effect.id]: { failure: null } }).reasons, ["unknown_effect"])
})

test("a later run supersedes observation of the previous run, unlike an included correction", () => {
  const completed = { ...turn("completed"), id: effect.turn_id }
  const later = turn("included", "2026-11-07T10:01:00Z")
  const input = base({ turns: [later, completed], effects: [effect] })
  assert.equal(advertisedActions(input)[0]?.kind, "reconcile_effect")
  const superseded = workStatus({ ...input, turns: [{ ...later, status: "stopped" }, completed] })
  assert.deepEqual(superseded.actions, [])
  assert.deepEqual(superseded.unresolvedEffects, [effect])
})

test("a paused task offers the advertised resume", () => {
  assert.deepEqual(advertisedActions(base({ goal: goal("paused") })), [{ kind: "resume_task" }])
})

test("stop is acknowledged from the durable turn state", () => {
  const status = workStatus(base({ turns: [turn("stopped")] }))
  assert.equal(status.stopAcknowledged, true)
  assert.equal(workStatus(base({ session: { status: "running", active_turn: "next" }, turns: [turn("stopped")] })).stopAcknowledged, false)
})

test("the newest turn is the lifecycle turn", () => {
  const status = workStatus(base({ turns: [
    { id: "old", status: "completed", created_at: "2026-11-07T09:00:00Z" },
    { id: "new", status: "failed", created_at: "2026-11-07T11:00:00Z" },
  ] }))
  assert.equal(status.lanes.find(lane => lane.key === "turn")?.state, "failed")
})

test("the current plan step prefers work in progress, then a blocker", () => {
  const steps: Pick<PlanStep, "id" | "status">[] = [
    { id: "a", status: "completed" }, { id: "b", status: "in_progress" }, { id: "c", status: "pending" },
  ]
  assert.equal(workStatus(base({ plan: steps })).lanes.find(lane => lane.key === "step")?.state, "in_progress")
  assert.equal(workStatus(base({ plan: [{ id: "x", status: "blocked" }] })).lanes.find(lane => lane.key === "step")?.state, "blocked")
  assert.equal(workStatus(base()).lanes.find(lane => lane.key === "step")?.state, "none")
})

test("the current step is the one the run is on, with its recorded wording", () => {
  const steps: PlanStepView[] = [
    { id: "a", content: "Read the change", active_form: "Reading the change", status: "completed" },
    { id: "b", content: "Run the checks", active_form: "Running the checks", status: "in_progress" },
    { id: "c", content: "Report the result", active_form: "Reporting the result", status: "pending" },
  ]
  assert.equal(currentPlanStep(steps)?.id, "b")
  assert.equal(currentPlanStep(steps)?.active_form, "Running the checks")
  assert.equal(currentPlanStep([]), undefined)
})

test("action failures keep stale, revoked, missing and unknown distinct", () => {
  const failure = (status: number, details = "") => ({ status, details })
  assert.equal(classifyActionFailure(failure(409, "That question is no longer available."), "answer"), "stale_approval")
  assert.equal(classifyActionFailure(failure(409, "Another response already resumed this request."), "answer"), "stale_approval")
  assert.equal(classifyActionFailure(failure(409, "Resume the swarm before sending more work."), "answer"), null)
  assert.equal(classifyActionFailure(failure(409, "The computer changed. Cancel this request and ask Taskonaut to reopen the sign-in page."), "answer"), null)
  assert.equal(classifyActionFailure(failure(409), "answer"), null)
  assert.equal(classifyActionFailure(failure(422, "Unknown question."), "answer"), "stale_approval")
  assert.equal(classifyActionFailure(failure(422, "Provide a valid response to each question."), "answer"), null)
  assert.equal(classifyActionFailure(failure(422, "Complete every current question, approval, and secure access request."), "answer"), null)
  assert.equal(classifyActionFailure(failure(409, "A computer action is still settling. Wait a moment, then confirm sign-in again."), "answer"), null)
  assert.equal(classifyActionFailure(failure(403), "answer"), "revoked_grant")
  assert.equal(classifyActionFailure(failure(404), "reconcile"), "missing_resource")
  assert.equal(classifyActionFailure(failure(409, "Stop the active task first."), "reconcile"), "unknown_effect")
  assert.equal(classifyActionFailure(failure(403, "The standing inference budget is exhausted."), "goal"), "budget_denial")
  assert.equal(classifyActionFailure(new Error("network"), "answer"), null)
})

test("only exact application-owned goal reasons are classified", () => {
  assert.equal(goalReason("Requester or account access changed. Clear the goal and start again."), "revoked_grant")
  assert.equal(goalReason("The goal's token budget was reached."), "budget_denial")
  assert.equal(goalReason("provider said: secret body"), null)
  assert.equal(goalReason(""), null)
})

test("lanes carry their own labels and tones", () => {
  const status = workStatus(base({ turns: [turn("waiting")], goal: goal("active") }))
  const waiting = status.lanes.find(lane => lane.key === "turn")
  assert.ok(waiting)
  assert.equal(laneLabelKey(waiting), "status.lane.turn.waiting")
  assert.equal(laneTone(waiting), "waiting")
  const accepted = workStatus(base({ turns: [turn("completed")], goal: goal("complete", acceptance({ outcome: "accepted" })) }))
  const acceptanceLane = accepted.lanes.find(lane => lane.key === "acceptance")
  const deliveryLane = accepted.lanes.find(lane => lane.key === "delivery")
  assert.ok(acceptanceLane && deliveryLane)
  assert.equal(acceptanceLane.state, "accepted")
  assert.equal(laneTone(acceptanceLane), "done")
  assert.equal(deliveryLane.state, "candidate")
  assert.equal(laneTone(deliveryLane), "idle")
  const unsettled = workStatus(base({ turns: [turn("completed")], goal: goal("active", acceptance()) }))
  const unsettledLane = unsettled.lanes.find(lane => lane.key === "acceptance")
  assert.ok(unsettledLane)
  assert.equal(unsettledLane.state, "unsettled")
  assert.equal(laneTone(unsettledLane), "waiting")
})

test("a correction admitted to the active run stays a working state", () => {
  for (const state of ["steering", "signal_sent", "accepted"] as const) {
    const status = workStatus(base({ session: { status: "running", active_turn: `turn-${state}` }, turns: [turn(state)] }))
    const turnLane = status.lanes.find(lane => lane.key === "turn")
    const runLane = status.lanes.find(lane => lane.key === "run")
    assert.ok(turnLane && runLane)
    assert.equal(turnLane.state, state)
    assert.equal(runLane.state, state)
    assert.equal(laneTone(turnLane), "active")
    assert.equal(laneTone(runLane), "active")
    assert.notEqual(laneLabelKey(turnLane), "status.lane.turn.unknown")
  }
})
