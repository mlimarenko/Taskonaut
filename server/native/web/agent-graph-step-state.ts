import type { GraphRunStatus, GraphStep } from "./generated/api"
import { ApiError } from "./api"

export function isRetryableVisitError(error: unknown): boolean {
  return !(error instanceof ApiError) || error.kind === "network" || error.status >= 500 || [408, 429].includes(error.status)
}

/** Deep links carry the turn and the visit ordinal, never a node label or list index. */
export type GraphStepSelection = { turnId: string; ordinal: number }
type CursorStore = Pick<Storage, "getItem" | "setItem">

export const stepSelectionParameter = "step"
export const visitCursorPrefix = "taskonaut:graph-visit-cursor:"

export function visitCursorKey(turnId: string) {
  return `${visitCursorPrefix}${turnId}`
}

export function parseStepSelection(search: string): GraphStepSelection | null {
  const value = new URLSearchParams(search).get(stepSelectionParameter)
  if (!value) return null
  const separator = value.lastIndexOf(".")
  if (separator <= 0) return null
  const turnId = value.slice(0, separator)
  const ordinal = Number(value.slice(separator + 1))
  if (!turnId || !Number.isSafeInteger(ordinal) || ordinal < 1) return null
  return { turnId, ordinal }
}

/** Only the inspector's own parameter changes; unrelated query state is preserved. */
export function withStepSelection(search: string, selection: GraphStepSelection | null): string {
  const parameters = new URLSearchParams(search)
  if (selection) parameters.set(stepSelectionParameter, `${selection.turnId}.${selection.ordinal}`)
  else parameters.delete(stepSelectionParameter)
  const query = parameters.toString()
  return query ? `?${query}` : ""
}

/**
 * Durable visits are append-only. A reconnect or a re-read returns known
 * ordinals again and only new visits extend the list.
 */
export function mergeVisits(existing: readonly GraphStep[], incoming: readonly GraphStep[]): GraphStep[] {
  const byOrdinal = new Map<number, GraphStep>()
  for (const step of existing) byOrdinal.set(step.ordinal, step)
  for (const step of incoming) byOrdinal.set(step.ordinal, step)
  return [...byOrdinal.values()].sort((left, right) => left.ordinal - right.ordinal)
}

export function isUnsettledVisit(step: Pick<GraphStep, "error" | "outcome" | "branch">): boolean {
  return !step.error && step.outcome === null && !step.branch?.interruption
}

export function isRunningVisit(step: GraphStep, active: ReadonlySet<number>): boolean {
  return active.has(step.ordinal) && isUnsettledVisit(step)
    && (!step.delegated || Boolean(step.branch && step.started_at))
}

export function isPendingWait(wait: GraphStep["wait"]): boolean {
  return wait?.state === "waiting" || wait?.state === "deferred"
}

export function visitState(step: GraphStep, runState: GraphRunStatus["state"]) {
  if (step.error) return "error"
  if (step.outcome !== null) return "finished"
  if (step.branch?.interruption === "cancelled") return "cancelled"
  if (step.branch?.interruption === "failed") return "error"
  if (runState === "stopped" && !step.delegated) return "stopped"
  if (runState === "active" && isPendingWait(step.wait)) return "waiting"
  if (runState === "active" && step.branch && step.registered_at && !step.started_at) return "registered"
  return "unfinished"
}

export function needsFinalRefresh(
  previous: { turnId?: string; sessionId: string; scope: string; active: boolean },
  current: { turnId?: string; sessionId: string; scope: string; active: boolean },
  recordedState: string | undefined,
): boolean {
  return Boolean(current.turnId && previous.turnId === current.turnId && previous.sessionId === current.sessionId
    && previous.scope === current.scope && previous.active && !current.active
    && (recordedState === undefined || recordedState === "active"))
}

/**
 * A deep-linked visit wins only inside its own turn; otherwise the run's
 * current visit or the newest durable visit is shown.
 */
export function resolveVisitSelection(
  steps: readonly GraphStep[], requested: GraphStepSelection | null, turnId: string, currentVisit: number,
): number | null {
  if (!steps.length) return null
  if (requested?.turnId === turnId && steps.some(step => step.ordinal === requested.ordinal)) return requested.ordinal
  if (steps.some(step => step.ordinal === currentVisit)) return currentVisit
  return steps[steps.length - 1].ordinal
}

export function readVisitCursor(store: CursorStore | null, turnId: string): number {
  try {
    const value = Number(store?.getItem(visitCursorKey(turnId)))
    return Number.isSafeInteger(value) && value > 0 ? value : 0
  } catch { return 0 }
}

/**
 * A failed visit read retries itself while the turn is active. Authorization
 * and missing-admission failures stay manual because repeating them cannot
 * change the answer.
 */
export const visitRecoveryDelays = [2000, 4000, 8000] as const

export function visitRecoveryDelay(
  attempt: number, active: boolean, loading: boolean, failed: boolean, retryable: boolean,
): number | null {
  if (!active || loading || !failed || !retryable || attempt < 0 || attempt >= visitRecoveryDelays.length) return null
  return visitRecoveryDelays[attempt]
}

/** Stored paging is best effort; an unavailable store must not block reading. */
export function writeVisitCursor(store: CursorStore | null, turnId: string, cursor: number) {
  if (!Number.isSafeInteger(cursor) || cursor < 1) return
  try { store?.setItem(visitCursorKey(turnId), String(cursor)) } catch { /* Unavailable browser storage. */ }
}
