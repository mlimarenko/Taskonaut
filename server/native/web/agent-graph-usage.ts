import type { GraphRunLimit, GraphRunStatus, GraphStep, GraphStepAttempt, GraphUsageAttribution } from "./generated/api"

const terminalAttempt = new Set<GraphStepAttempt["status"]>(["failed", "interrupted", "not_dispatched"])

export type AttemptView = {
  attempt: GraphStepAttempt
  /** The attempt followed a terminal failure inside the same visit. */
  retry: boolean
}

/** Attempt rows in ledger order, marking each attempt that continued a retry chain. */
export function attemptRows(step: GraphStep): AttemptView[] {
  let retrying = false
  return step.attempts.map(attempt => {
    const retry = retrying
    retrying = terminalAttempt.has(attempt.status)
    return { attempt, retry }
  })
}

export type CostView = {
  state: GraphStep["cost"]["state"]
  knownUsd: string | null
  /** Dispatched attempts whose provider amount was never reported. */
  unpriced: number
  pending: number
  notDispatched: number
  /** A recorded worst-case hold; never presented as a price. */
  reservationUsd: string | null
  /** Nothing was priced, so no amount can be shown. */
  unknown: boolean
  /** A known subtotal exists but does not cover every dispatched attempt. */
  incomplete: boolean
}

/** The step's known subtotal and the attempts it does not cover. */
export function costView(step: GraphStep): CostView {
  const { state, known_usd: knownUsd } = step.cost
  return {
    state,
    knownUsd,
    unpriced: step.cost.unpriced_attempts,
    pending: step.cost.pending_attempts,
    notDispatched: step.cost.not_dispatched_attempts,
    reservationUsd: step.cost.reservation_usd,
    unknown: knownUsd === null,
    incomplete: state === "partial",
  }
}

/** A provider amount as an exact decimal string, or null when none was reported. */
export function attemptCost(attempt: GraphStepAttempt): string | null {
  if (attempt.cost_usd === null) return null
  const value = Number(attempt.cost_usd)
  return Number.isFinite(value) && value >= 0 ? attempt.cost_usd : null
}

export type LimitView = {
  name: GraphRunLimit["name"]
  unit: GraphRunLimit["unit"]
  limit: number | null
  used: number | null
  remaining: number | null
  state: GraphRunLimit["state"]
}

/** The admitted allowances with their durable consumption, in report order. */
export function limitRows(run: GraphRunStatus): LimitView[] {
  return run.limits.map(limit => ({
    name: limit.name, unit: limit.unit, limit: limit.limit,
    used: limit.used, remaining: limit.remaining, state: limit.state,
  }))
}

/** The run-wide totals over the same rows; counts and an optional known subtotal. */
export function runUsageView(usage: GraphUsageAttribution): {
  attempts: number
  knownUsd: string | null
  unpriced: number
  pending: number
  unknown: boolean
  repeatedVisits: number
  delegatedVisits: number
  unavailable: GraphUsageAttribution["unavailable_charges"]
} {
  return {
    attempts: usage.attempts,
    knownUsd: usage.known_usd,
    unpriced: usage.unpriced_attempts,
    pending: usage.pending_attempts,
    unknown: usage.known_usd === null,
    repeatedVisits: usage.repeated_visits,
    delegatedVisits: usage.delegated_visits,
    unavailable: usage.unavailable_charges,
  }
}
