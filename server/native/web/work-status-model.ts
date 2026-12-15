import type {
  EffectReconcileResult, FailureRuntimeView, GoalView, PendingRequests, PlanStep, SessionDetail, SessionEffect, TurnView,
} from "./generated/api"

/** Each concept keeps its own durable state. Completion of one never implies another. */
export type LaneKey = "task" | "run" | "turn" | "step" | "acceptance" | "delivery"

export type TaskState = "none" | GoalView["status"]
export type TurnState = "none" | "queued" | "starting" | "running" | "saving" | "waiting" | "stopping"
  | "steering" | "signal_sent" | "accepted"
  | "completed" | "failed" | "stopped" | "interrupted" | "included" | "unknown"
export type RunState = "idle" | "active" | Exclude<TurnState, "none">
export type StepState = "none" | PlanStep["status"]
export type AcceptanceState = "not_configured" | "no_submission" | "pending" | "blocked" | "unsettled" | "accepted"
export type DeliveryState = "none" | "answer" | "candidate" | "artifact"

export type WorkLane =
  | { key: "task"; state: TaskState }
  | { key: "run"; state: RunState }
  | { key: "turn"; state: TurnState }
  | { key: "step"; state: StepState }
  | { key: "acceptance"; state: AcceptanceState }
  | { key: "delivery"; state: DeliveryState }

export type LaneLabelKey =
  | `status.lane.task.${TaskState}`
  | `status.lane.run.${RunState}`
  | `status.lane.turn.${TurnState}`
  | `status.lane.step.${StepState}`
  | `status.lane.acceptance.${AcceptanceState}`
  | `status.lane.delivery.${DeliveryState}`

export type LaneTone = "idle" | "active" | "waiting" | "done" | "blocked" | "failed"

export type FailureReason = "stale_approval" | "budget_denial" | "missing_resource" | "unknown_effect" | "revoked_grant" | "provider_error" | "missing_environment"

export type AdvertisedAction =
  | { kind: "provide_input"; count: number }
  | { kind: "confirm_effect"; count: number }
  | { kind: "cancel_run" }
  | { kind: "resume_task" }
  | { kind: "adjust_budget" }
  | { kind: "reconcile_effect"; effectId: string; tool: string }

/** Only the recorded step state is required; its wording is optional. */
export type PlanStepView = Pick<PlanStep, "id" | "status"> & Partial<Pick<PlanStep, "content" | "active_form">>

export type WorkStatusInput = {
  session: Pick<SessionDetail["session"], "status" | "active_turn"> & Partial<Pick<SessionDetail["session"], "archived">>
  turns: readonly { id: string; status: string; created_at: string }[]
  goal?: Pick<GoalView, "status" | "acceptance" | "reason"> | null
  pending?: Pick<PendingRequests, "questions" | "approvals" | "calls"> | null
  effects?: readonly Pick<SessionEffect, "id" | "tool_name" | "turn_id">[] | null
  plan?: readonly PlanStepView[] | null
}

export type WorkStatus = {
  lanes: WorkLane[]
  reasons: FailureReason[]
  actions: AdvertisedAction[]
  awaitingEffect: boolean
  unresolvedEffects: NonNullable<WorkStatusInput["effects"]>
  /** The latest turn finished but nothing proves the task was accepted. */
  completedTurnNotAccepted: boolean
  /** A stop was requested and recorded; say so instead of implying silence. */
  stopAcknowledged: boolean
}

const turnStates: Record<string, TurnState> = {
  queued: "queued", starting: "starting", running: "running", saving: "saving", waiting: "waiting",
  stopping: "stopping", steering: "steering", signal_sent: "signal_sent", accepted: "accepted",
  completed: "completed", failed: "failed", stopped: "stopped",
  interrupted: "interrupted", included: "included",
}

function turnState(status: string): TurnState {
  return turnStates[status] ?? "unknown"
}

function latestTurn(turns: WorkStatusInput["turns"]) {
  return turns.reduce<WorkStatusInput["turns"][number] | undefined>((latest, turn) =>
    !latest || Date.parse(turn.created_at) > Date.parse(latest.created_at) ? turn : latest, undefined)
}

/** The step the run is actually on: in progress, then blocked, then pending, else the last recorded one. */
export function currentPlanStep(steps: WorkStatusInput["plan"]): PlanStepView | undefined {
  if (!steps?.length) return undefined
  return steps.find(step => step.status === "in_progress")
    ?? steps.find(step => step.status === "blocked")
    ?? steps.find(step => step.status === "pending")
    ?? steps[steps.length - 1]
}

function currentStep(steps: WorkStatusInput["plan"]): StepState {
  return currentPlanStep(steps)?.status ?? "none"
}

export function acceptanceState(goal: WorkStatusInput["goal"]): AcceptanceState {
  if (!goal) return "not_configured"
  const summary = goal.acceptance
  if (!summary) return "no_submission"
  if (summary.pending) return "pending"
  if (summary.outcome === "accepted") return "accepted"
  if (summary.outcome === "blocked" || summary.outcome === "failed" || summary.outcome === "cancelled") return "blocked"
  return "unsettled"
}

export function deliveryState(goal: WorkStatusInput["goal"], latest: TurnState): DeliveryState {
  const summary = goal?.acceptance
  if (summary) {
    if (summary.report_download_url && summary.report_artifact_id) return "artifact"
    if (summary.candidate.subject) return "candidate"
  }
  return latest === "completed" ? "answer" : "none"
}

export function runState(input: Pick<WorkStatusInput, "session" | "turns">): RunState {
  if (!input.session.active_turn) return "idle"
  const active = input.turns.find(turn => turn.id === input.session.active_turn)
  // The server advertises an active turn even before the turn row appears.
  if (!active) return "active"
  const state = turnState(active.status)
  return state === "none" ? "active" : state
}

/** Known application-owned explanations. Provider prose and tool payloads never qualify. */
const goalReasons: Record<string, FailureReason> = {
  "The goal's token budget was reached.": "budget_denial",
  "Requester or account access changed. Clear the goal and start again.": "revoked_grant",
  "Required retained acceptance material is missing or corrupt.": "missing_resource",
  "Authenticated provider observation is unavailable.": "unknown_effect",
}

export function goalReason(reason: string | undefined): FailureReason | null {
  return reason ? goalReasons[reason] ?? null : null
}

/**
 * Turn-failure diagnostics carry only whitelisted exception identifiers, so the
 * mapping never reads provider bodies or tool payloads.
 */
export function failureReason(chain: FailureRuntimeView["exception_chain"]): FailureReason | null {
  for (const cause of [...chain].reverse()) {
    const kind = cause.application_type ?? cause.type
    if (/BudgetExceeded|InsufficientQuota/.test(kind)) return "budget_denial"
    if (kind === "UncertainToolOutcome") return "unknown_effect"
    if (kind === "PermissionError" || kind === "CapabilityExpired") return "revoked_grant"
    if (kind === "FileNotFoundError") return "missing_resource"
    if (kind === "WorkspaceUnavailableError") return "missing_environment"
    if (kind === "InferenceAdmissionError" || kind === "ModelError" || kind === "ModelHTTPError"
        || kind === "UnexpectedModelBehavior") return "provider_error"
  }
  return null
}

// A paused team, incomplete answer or busy computer can keep the same pending turn.
const supersededAnswers = new Set([
  "That question is no longer available.",
  "That question is no longer waiting.",
  "That question is no longer waiting. Review the current conversation.",
  "This conversation is not waiting for an answer.",
  "There are no pending requests.",
  "The pending request changed.",
  "Another response already resumed this request.",
  "This answer conflicts with an already admitted request.",
  "This request identity belongs to a different answer.",
  "This browser sign-in request is no longer available.",
  "The pending native request changed.",
  "The pending graph wait authority changed.",
  "The graph wait has no matching deferred request.",
  "The current graph visit is not the pending human wait.",
  "The authored wait has expired.",
  "The graph or goal execution deadline expired while waiting.",
])

/**
 * A failure is only ever explained, never silently replayed: a stale answer,
 * a revoked grant and an unknown external effect need different next steps.
 */
export function classifyActionFailure(error: unknown, intent: "answer" | "reconcile" | "goal"): FailureReason | null {
  if (!error || typeof error !== "object") return null
  const status = "status" in error && typeof error.status === "number" ? error.status : null
  const details = "details" in error && typeof error.details === "string" ? error.details : ""
  if (details === "The standing inference budget is exhausted."
    || details === "The standing inference budget has incomplete coverage.") return "budget_denial"
  if (status === 403) return "revoked_grant"
  if (status === 404) return "missing_resource"
  if (intent === "answer") {
    if (status === 422 && (details === "Unknown question." || details === "Unknown browser sign-in request.")) return "stale_approval"
    if (status === 409 && supersededAnswers.has(details)) return "stale_approval"
  }
  if (status === 409 && intent === "reconcile") return "unknown_effect"
  return null
}

const knownRequests = new Set(["ask_user_question", "credentials_request", "request_browser_login"])

export function advertisedActions(input: WorkStatusInput): AdvertisedAction[] {
  const actions: AdvertisedAction[] = []
  const pending = input.pending
  if (pending) {
    const recognised = pending.calls.filter(call => knownRequests.has(call.tool_name)).length
    const inputCount = pending.questions.reduce((count, item) => count + item.questions.length, 0) + recognised
    if (inputCount) actions.push({ kind: "provide_input", count: inputCount })
    if (pending.approvals.length) actions.push({ kind: "confirm_effect", count: pending.approvals.length })
  }
  if (input.session.active_turn || input.goal?.status === "active") actions.push({ kind: "cancel_run" })
  if (input.goal?.status === "paused") actions.push({ kind: "resume_task" })
  if (input.goal?.status === "budget_limited") actions.push({ kind: "adjust_budget" })
  if (!input.session.active_turn && !input.session.archived && input.effects?.length) {
    const turns = new Map(input.turns.map(turn => [turn.id, turn]))
    const latest = latestTurn(input.turns.filter(turn => turn.status !== "included"))
    for (const effect of input.effects) {
      const turn = turns.get(effect.turn_id)
      if (turn && !["completed", "failed", "stopped"].includes(turn.status)) continue
      if (turn && latest && Date.parse(latest.created_at) > Date.parse(turn.created_at)) continue
      actions.push({ kind: "reconcile_effect", effectId: effect.id, tool: effect.tool_name })
    }
  }
  return actions
}

export type EffectCheck = { outcome: EffectReconcileResult["observation"]["outcome"] } | { failure: FailureReason | null }

export function workStatus(input: WorkStatusInput, checks: Readonly<Record<string, EffectCheck>> = {}): WorkStatus {
  const latest = latestTurn(input.turns)
  const turn = latest ? turnState(latest.status) : "none"
  const acceptance = acceptanceState(input.goal)
  const reasons: FailureReason[] = []
  const budget = goalReason(input.goal?.reason)
  if (input.goal?.status === "budget_limited" || budget === "budget_denial") reasons.push("budget_denial")
  if (input.goal?.status === "blocked" && budget && budget !== "budget_denial") reasons.push(budget)
  // The pending list also contains calls still in flight on the active turn.
  const effects = input.effects ?? []
  const unresolvedEffects = effects.filter(effect => effect.turn_id !== input.session.active_turn)
  const unknown = unresolvedEffects.some(effect => {
    const result = checks[effect.id]
    return !result || !("outcome" in result) || (result.outcome !== "confirmed" && result.outcome !== "not_dispatched")
  })
  if (unknown && !reasons.includes("unknown_effect")) reasons.push("unknown_effect")
  return {
    lanes: [
      { key: "task", state: input.goal?.status ?? "none" },
      { key: "run", state: runState(input) },
      { key: "turn", state: turn },
      { key: "step", state: currentStep(input.plan) },
      { key: "acceptance", state: acceptance },
      { key: "delivery", state: deliveryState(input.goal, turn) },
    ],
    reasons,
    actions: advertisedActions(input),
    awaitingEffect: effects.length !== unresolvedEffects.length,
    unresolvedEffects,
    completedTurnNotAccepted: turn === "completed" && acceptance !== "accepted",
    stopAcknowledged: !input.session.active_turn && turn === "stopped",
  }
}

export function laneLabelKey(lane: WorkLane): LaneLabelKey {
  switch (lane.key) {
    case "task": return `status.lane.task.${lane.state}`
    case "run": return `status.lane.run.${lane.state}`
    case "turn": return `status.lane.turn.${lane.state}`
    case "step": return `status.lane.step.${lane.state}`
    case "acceptance": return `status.lane.acceptance.${lane.state}`
    case "delivery": return `status.lane.delivery.${lane.state}`
  }
}

export function laneTone(lane: WorkLane): LaneTone {
  switch (lane.state) {
    case "running": case "starting": case "saving": case "stopping": case "active": return "active"
    case "steering": case "signal_sent": case "accepted": return "active"
    case "queued": return "waiting"
    case "waiting": return "waiting"
    case "stopped": case "interrupted": case "cancelled": return "idle"
    case "failed": case "blocked": return "failed"
    case "complete": case "completed": case "accepted": case "artifact": case "included": return "done"
    case "paused": case "budget_limited": return "blocked"
    case "in_progress": return "active"
    case "pending": case "candidate": return "waiting"
    case "unknown": return "blocked"
    default: return "idle"
  }
}
