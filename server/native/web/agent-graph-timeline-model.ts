import type {
  GraphStep, GraphStepAttempt, ProductRunStatus, TurnWorkProgress, WorkToolProgress,
} from "./generated/api"

/**
 * The admitted and finished boundaries carried by ProductRunStatus. A session
 * turn already exposes the same two fields, so the run panel reads no extra
 * endpoint for them.
 */
export type ProductRunWindow = Pick<ProductRunStatus, "created_at" | "finished_at">

export type TimelineAttempt = {
  id: string
  phase: GraphStepAttempt["phase"]
  status: GraphStepAttempt["status"]
  model: string
  start: number | null
  end: number | null
  endKnown: boolean
  /** The native end was recorded before the native start; no interval is drawn. */
  inconsistent: boolean
}

export type TimelineOperation = {
  id: string
  kind: "tool" | "agent"
  name: string
  status: string
  start: number | null
  end: number | null
  endKnown: boolean
  /** The native end was recorded before the native start; no interval is drawn. */
  inconsistent: boolean
  /** The projection associated this operation with a recorded visit. */
  linked: boolean
}

export type TimelineVisit = {
  ordinal: number
  nodeId: string
  delegated: boolean
  start: number | null
  /**
   * GraphStep.updated_at is the latest recorded attempt boundary, not a visit
   * finish. It is shown only as a clearly labeled observation point.
   */
  observedAt: number | null
  /** 1-based position among visits of this node, and their total. */
  nodeVisitIndex: number
  nodeVisitCount: number
  attempts: TimelineAttempt[]
  operations: TimelineOperation[]
}

export type RunTimeline = {
  admittedAt: number | null
  finishedAt: number | null
  open: boolean
  domainStart: number | null
  domainEnd: number | null
  durationMs: number | null
  visits: TimelineVisit[]
  unlinked: TimelineOperation[]
}

export type RunWindowTiming = {
  startedAt: string | null
  finishedAt: string | null
  durationMs: number | null
}

function instant(value: string | null | undefined): number | null {
  if (!value) return null
  const parsed = Date.parse(value)
  return Number.isFinite(parsed) ? parsed : null
}

/** The summary interval is exactly the admitted and backend-finished bounds. */
export function runWindowTiming(window: ProductRunWindow, open: boolean): RunWindowTiming {
  const start = instant(window.created_at)
  const finish = open ? null : instant(window.finished_at)
  return {
    startedAt: start === null ? null : new Date(start).toISOString(),
    finishedAt: finish === null ? null : new Date(finish).toISOString(),
    durationMs: start !== null && finish !== null && finish >= start ? finish - start : null,
  }
}

function attemptRow(attempt: GraphStepAttempt): TimelineAttempt {
  const start = instant(attempt.started_at)
  const end = instant(attempt.finished_at)
  return {
    id: attempt.id, phase: attempt.phase, status: attempt.status, model: attempt.model,
    start, end, endKnown: end !== null, inconsistent: start !== null && end !== null && end < start,
  }
}

function toolRow(tool: WorkToolProgress): TimelineOperation {
  const start = instant(tool.created_at)
  const end = instant(tool.finished_at)
  return {
    id: tool.id, kind: "tool", name: tool.name, status: tool.status,
    start, end, endKnown: end !== null, inconsistent: start !== null && end !== null && end < start,
    linked: false,
  }
}

/**
 * One scale from admission to backend finish. Visits and subagents have no
 * projected finish. Attempts and subagents attach by explicit visit provenance;
 * tools carry no visit association.
 */
export function buildRunTimeline({ steps, work, turnId, window, open }: {
  steps: readonly GraphStep[]
  work?: TurnWorkProgress
  turnId: string
  window: ProductRunWindow
  open: boolean
}): RunTimeline {
  const observed: number[] = []
  const observe = (value: number | null) => { if (value !== null) observed.push(value) }

  const nodeCounts = new Map<string, number>()
  for (const step of steps) nodeCounts.set(step.node_id, (nodeCounts.get(step.node_id) ?? 0) + 1)
  const nodeSeen = new Map<string, number>()
  const ordinals = new Set(steps.map(step => step.ordinal))

  const agentRows: { operation: TimelineOperation; ordinal: number | null }[] = []
  for (const agent of work?.subagents ?? []) {
    const start = instant(agent.created_at)
    observe(start)
    const linkedOrdinal = agent.source_step_ordinal !== null && ordinals.has(agent.source_step_ordinal)
      && agent.source_turn_id === turnId
      ? agent.source_step_ordinal : null
    agentRows.push({
      ordinal: linkedOrdinal,
      operation: {
        id: agent.id, kind: "agent", name: agent.name, status: agent.status,
        start, end: null, endKnown: false, inconsistent: false,
        linked: linkedOrdinal !== null,
      },
    })
  }

  const visits: TimelineVisit[] = steps.map(step => {
    const start = instant(step.started_at)
    let observedAt = instant(step.updated_at)
    // An observation before the visit start is not evidence for this visit.
    if (start !== null && observedAt !== null && observedAt < start) observedAt = null
    observe(start); observe(observedAt)
    const attempts = step.attempts
      // A never-dispatched ledger row has no measured operation interval.
      .filter(attempt => attempt.status !== "not_dispatched")
      .map(attemptRow)
    for (const attempt of attempts) { observe(attempt.start); observe(attempt.end) }
    const nodeVisitIndex = (nodeSeen.get(step.node_id) ?? 0) + 1
    nodeSeen.set(step.node_id, nodeVisitIndex)
    return {
      ordinal: step.ordinal, nodeId: step.node_id, delegated: step.delegated,
      start, observedAt, nodeVisitIndex, nodeVisitCount: nodeCounts.get(step.node_id) ?? 1,
      attempts, operations: [],
    }
  })

  for (const row of agentRows) {
    if (row.ordinal === null) continue
    visits.find(visit => visit.ordinal === row.ordinal)?.operations.push(row.operation)
  }

  const unlinked: TimelineOperation[] = [
    ...(work?.tools ?? []).map(toolRow),
    ...agentRows.filter(row => row.ordinal === null).map(row => row.operation),
  ]
  for (const operation of unlinked) { observe(operation.start); observe(operation.end) }
  unlinked.sort((left, right) => (left.start ?? Number.MAX_SAFE_INTEGER) - (right.start ?? Number.MAX_SAFE_INTEGER)
    || left.name.localeCompare(right.name) || left.id.localeCompare(right.id))

  const admittedAt = instant(window.created_at)
  const finishedAt = open ? null : instant(window.finished_at)
  const domainStart = admittedAt ?? (observed.length ? Math.min(...observed) : null)
  const domainEnd = finishedAt ?? (observed.length ? Math.max(...observed) : null)

  return {
    admittedAt, finishedAt, open, domainStart, domainEnd,
    durationMs: admittedAt !== null && finishedAt !== null && finishedAt >= admittedAt ? finishedAt - admittedAt : null,
    visits, unlinked,
  }
}

/** Move a measured interval onto the one scale; inverted bounds are not intervals. */
export function timelinePosition(start: number | null, end: number | null, domainStart: number | null, domainEnd: number | null) {
  if (start === null || end === null || end < start
    || domainStart === null || domainEnd === null || domainEnd <= domainStart) return null
  const clamp = (value: number) => Math.min(100, Math.max(0, value * 100))
  const left = clamp((start - domainStart) / (domainEnd - domainStart))
  const right = clamp((end - domainStart) / (domainEnd - domainStart))
  return { left, width: Math.max(right - left, 0.6) }
}

/** Position one observed point on the same scale, never a measured span. */
export function timelinePoint(at: number | null, domainStart: number | null, domainEnd: number | null) {
  if (at === null || domainStart === null) return null
  if (domainEnd === null || domainEnd <= domainStart) return at === domainStart ? 0 : null
  return Math.min(100, Math.max(0, ((at - domainStart) / (domainEnd - domainStart)) * 100))
}
