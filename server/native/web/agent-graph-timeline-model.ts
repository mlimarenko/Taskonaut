import type {
  ConnectorAttempt, GraphRunStatus, GraphStep, GraphStepAttempt, TurnWorkProgress, WorkAgentProgress, WorkToolProgress,
} from "./generated/api"

export function graphRunWindow(run: Pick<GraphRunStatus, "run_id" | "turns">) {
  const root = run.turns.find(turn => turn.id === run.run_id)
  return {
    created_at: root?.created_at ?? null,
    finished_at: root ? run.turns.at(-1)?.finished_at ?? null : null,
  }
}

export type ProductRunWindow = ReturnType<typeof graphRunWindow>
export type RunWork = readonly { turnId: string; data: TurnWorkProgress }[]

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

export type TimelineConnectorAttempt = {
  attempt: number
  outcome: ConnectorAttempt["outcome"]
  reason: ConnectorAttempt["reason"]
  statusCode: number | null
  start: number | null
  end: number | null
  endKnown: boolean
  inconsistent: boolean
  /** Measured connector execution interval, never the gap between calls. */
  callMs: number | null
  /** Planned next retry instant; not an observed interval. */
  retryAt: number | null
  /** Actual elapsed time from the previous failed call to this call's start. */
  waitBeforeMs: number | null
  waitExpected: boolean
  waitStart: number | null
  waitEnd: number | null
  waitInconsistent: boolean
}

export type ConnectorTimeSummary = {
  attempts: number
  callsMs: number | null
  callsComplete: boolean
  waitMs: number | null
  waitComplete: boolean
}

export type ConnectorTimingSummary = ConnectorTimeSummary & {
  rows: TimelineConnectorAttempt[]
  latestOutcome: ConnectorAttempt["outcome"]
  nextRetryAt: number | null
}

export type TimelineOperation = {
  id: string
  turnId: string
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
  end: number | null
  inconsistent: boolean
  /**
   * GraphStep.updated_at is the latest recorded attempt boundary, not a visit
   * finish. It is shown only as a clearly labeled observation point.
   */
  observedAt: number | null
  /** 1-based position among visits of this node, and their total. */
  nodeVisitIndex: number
  nodeVisitCount: number
  attempts: TimelineAttempt[]
  connectorAttempts: TimelineConnectorAttempt[]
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
  connectorTime: ConnectorTimeSummary | null
  unlinked: TimelineOperation[]
}

function instant(value: string | null | undefined): number | null {
  if (!value) return null
  const parsed = Date.parse(value)
  return Number.isFinite(parsed) ? parsed : null
}

function unionMs(intervals: readonly { start: number; end: number }[]): number {
  if (!intervals.length) return 0
  const ordered = [...intervals].sort((a, b) => a.start - b.start || a.end - b.end)
  let total = 0
  let start = ordered[0].start
  let end = ordered[0].end
  for (const interval of ordered.slice(1)) {
    if (interval.start <= end) end = Math.max(end, interval.end)
    else { total += end - start; start = interval.start; end = interval.end }
  }
  return total + end - start
}

/** Connector calls in attempt order, with actual inter-call gaps kept separate from planned retries. */
export function connectorAttemptRows(attempts: readonly ConnectorAttempt[]): TimelineConnectorAttempt[] {
  const ordered = [...attempts].sort((a, b) => a.attempt - b.attempt)
  let previous: { outcome: ConnectorAttempt["outcome"]; end: number | null } | null = null
  return ordered.map(item => {
    const start = instant(item.started_at)
    const end = instant(item.finished_at)
    const inconsistent = start !== null && end !== null && end < start
    const callMs = start !== null && end !== null && end >= start ? end - start : null
    const waitExpected = previous !== null && previous.outcome !== "success"
    const waitStart = waitExpected ? previous!.end : null
    const waitEnd = waitExpected ? start : null
    const waitInconsistent = waitStart !== null && waitEnd !== null && waitEnd < waitStart
    const waitBeforeMs = waitStart !== null && waitEnd !== null && waitEnd >= waitStart ? waitEnd - waitStart : null
    const row: TimelineConnectorAttempt = {
      attempt: item.attempt, outcome: item.outcome, reason: item.reason, statusCode: item.status_code,
      start, end, endKnown: end !== null, inconsistent, callMs, retryAt: instant(item.retry_at),
      waitBeforeMs, waitExpected, waitStart, waitEnd, waitInconsistent,
    }
    previous = { outcome: item.outcome, end }
    return row
  })
}

/** Union of recorded call and wait intervals; overlapping parallel branches are never summed as wall time. */
export function connectorSummary(rows: readonly TimelineConnectorAttempt[]): ConnectorTimeSummary | null {
  if (!rows.length) return null
  const callsComplete = rows.every(row => row.callMs !== null)
  const expectedWaits = rows.filter(row => row.waitExpected)
  const waitComplete = expectedWaits.every(row => row.waitBeforeMs !== null && !row.waitInconsistent)
  const calls = rows.flatMap(row => row.callMs !== null && row.start !== null && row.end !== null
    ? [{ start: row.start, end: row.end }] : [])
  const waits = expectedWaits.flatMap(row => row.waitBeforeMs !== null && row.waitStart !== null && row.waitEnd !== null
    ? [{ start: row.waitStart, end: row.waitEnd }] : [])
  return {
    attempts: rows.length,
    callsComplete,
    callsMs: callsComplete ? unionMs(calls) : null,
    waitComplete,
    waitMs: waitComplete ? unionMs(waits) : null,
  }
}

/** One visit's connector timing, absent when the historical row has no connector attempts. */
export function connectorTiming(attempts: readonly ConnectorAttempt[] | undefined | null): ConnectorTimingSummary | null {
  if (!attempts?.length) return null
  const rows = connectorAttemptRows(attempts)
  const summary = connectorSummary(rows)
  const latest = rows[rows.length - 1]
  if (!summary || !latest) return null
  return {
    ...summary, rows, latestOutcome: latest.outcome,
    nextRetryAt: latest.outcome === "retry" ? latest.retryAt : null,
  }
}

/** Component-local bilingual copy; connector retry keys reuse no shared dictionary. */
export function connectorAttemptCopy(locale: string) {
  const ru = locale.startsWith("ru")
  return {
    title: ru ? "Попытки коннектора" : "Connector attempts",
    attempts: ru ? "Попытки" : "Attempts",
    calls: ru ? "Время вызовов коннектора" : "Connector call time",
    wait: ru ? "Фактическая пауза между вызовами" : "Actual wait between calls",
    planned: ru ? "Следующий повтор (план)" : "Next retry (planned)",
    outcome: ru ? "Итог" : "Outcome",
    note: ru
      ? "Показаны только вызовы коннектора и паузы между ними; остальное время шага может включать другую работу."
      : "Only connector calls and gaps between them are shown; other visit time may include other work.",
    parallelNote: ru
      ? "Пересекающиеся параллельные интервалы считаются один раз."
      : "Overlapping parallel intervals count once.",
    none: "—",
    outcomes: {
      retry: ru ? "Повтор" : "Retry",
      success: ru ? "Успешно" : "Succeeded",
      failed: ru ? "Ошибка" : "Failed",
      exhausted: ru ? "Исчерпано" : "Exhausted",
    },
    reasons: {
      network: ru ? "Сеть" : "Network",
      timeout: ru ? "Тайм-аут" : "Timeout",
      rate_limit: ru ? "Лимит частоты" : "Rate limit",
      server_error: ru ? "Ошибка сервера" : "Server error",
    },
    columns: {
      attempt: ru ? "Попытка" : "Attempt",
      outcome: ru ? "Итог" : "Outcome",
      reason: ru ? "Причина" : "Reason",
      status: ru ? "HTTP" : "HTTP",
      call: ru ? "Вызов" : "Call",
      waitBefore: ru ? "Пауза перед" : "Wait before",
      planned: ru ? "План повтора" : "Retry plan",
    },
    timeline: {
      attempt: (number: string) => ru ? `Вызов коннектора ${number}` : `Connector attempt ${number}`,
      wait: ru ? "Фактическая пауза между вызовами" : "Actual wait between calls",
      planned: (time: string) => ru ? `Повтор по плану: ${time}` : `Retry planned: ${time}`,
    },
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

function toolRow(tool: VisitActivity["tools"][number], linked: boolean): TimelineOperation {
  const start = instant(tool.created_at)
  const end = instant(tool.finished_at)
  return {
    id: tool.id, turnId: tool.actionTurnId, kind: "tool", name: tool.name, status: tool.status,
    start, end, endKnown: end !== null, inconsistent: start !== null && end !== null && end < start,
    linked,
  }
}

export type VisitActivity = {
  tools: (WorkToolProgress & { actionTurnId: string })[]
  agents: (WorkAgentProgress & { actionTurnId: string })[]
}

/** Call IDs, node names and wall time cannot distinguish repeated or parallel visits. */
export function visitActivity(steps: readonly GraphStep[], work: RunWork | undefined, runId: string) {
  const visits = new Map<number, VisitActivity>()
  for (const step of steps) visits.set(step.ordinal, { tools: [], agents: [] })
  const unlinked: VisitActivity = { tools: [], agents: [] }
  function group(item: WorkToolProgress | WorkAgentProgress) {
    return item.source_turn_id === runId && item.source_step_ordinal != null
      ? visits.get(item.source_step_ordinal) ?? unlinked : unlinked
  }
  for (const { turnId: actionTurnId, data } of work ?? []) {
    for (const tool of data.tools ?? []) group(tool).tools.push({ ...tool, actionTurnId })
    for (const agent of data.subagents ?? []) group(agent).agents.push({ ...agent, actionTurnId })
  }
  return { visits, unlinked }
}

export function visitTiming(step: Pick<GraphStep, "started_at" | "finished_at">) {
  const start = instant(step.started_at), end = instant(step.finished_at)
  return {
    start, end, inconsistent: start !== null && end !== null && end < start,
    durationMs: start !== null && end !== null && end >= start ? end - start : null,
  }
}

export function buildRunTimeline({ steps, work, turnId, window, open }: {
  steps: readonly GraphStep[]
  work?: RunWork
  turnId: string
  window: ProductRunWindow
  open: boolean
}): RunTimeline {
  const observed: number[] = []
  const observe = (value: number | null) => { if (value !== null) observed.push(value) }

  // Node IDs are local to an invocation. Unknown siblings cannot prove a repeat.
  const keys = steps.map(({ node_id, delegated, branch, ordinal }) => branch
    ? JSON.stringify([branch.parent_visit, branch.item_ordinal, branch.attempt, node_id])
    : JSON.stringify([delegated ? ordinal : null, node_id]))
  const nodeCounts = new Map<string, number>()
  for (const key of keys) nodeCounts.set(key, (nodeCounts.get(key) ?? 0) + 1)
  const nodeSeen = new Map<string, number>()
  const activity = visitActivity(steps, work, turnId)
  function operations(group: VisitActivity, linked: boolean) {
    const rows: TimelineOperation[] = group.tools.map(tool => toolRow(tool, linked))
    for (const agent of group.agents) rows.push({
      id: agent.id, turnId: agent.actionTurnId, kind: "agent", name: agent.name, status: agent.status,
      start: instant(agent.created_at), end: null, endKnown: false, inconsistent: false, linked,
    })
    for (const row of rows) { observe(row.start); observe(row.end) }
    return rows.sort((a, b) => (a.start ?? Number.MAX_SAFE_INTEGER) - (b.start ?? Number.MAX_SAFE_INTEGER)
      || a.name.localeCompare(b.name) || a.id.localeCompare(b.id))
  }

  const visits: TimelineVisit[] = steps.map((step, index) => {
    const { start, end, inconsistent } = visitTiming(step)
    let observedAt = instant(step.updated_at)
    // An observation before the visit start is not evidence for this visit.
    if (start !== null && observedAt !== null && observedAt < start) observedAt = null
    observe(start); observe(observedAt); if (!inconsistent) observe(end)
    const attempts = step.attempts
      // A never-dispatched ledger row has no measured operation interval.
      .filter(attempt => attempt.status !== "not_dispatched")
      .map(attemptRow)
    for (const attempt of attempts) { observe(attempt.start); observe(attempt.end) }
    const connectorAttempts = connectorAttemptRows(step.connector_attempts ?? [])
    for (const attempt of connectorAttempts) { observe(attempt.start); observe(attempt.end) }
    const key = keys[index]
    const nodeVisitIndex = (nodeSeen.get(key) ?? 0) + 1
    nodeSeen.set(key, nodeVisitIndex)
    return {
      ordinal: step.ordinal, nodeId: step.node_id, delegated: step.delegated,
      start, end, inconsistent, observedAt, nodeVisitIndex, nodeVisitCount: nodeCounts.get(key) ?? 1,
      attempts, connectorAttempts, operations: operations(activity.visits.get(step.ordinal)!, true),
    }
  })

  const unlinked = operations(activity.unlinked, false)
  const connectorTime = connectorSummary(visits.flatMap(visit => visit.connectorAttempts))

  const admittedAt = instant(window.created_at)
  const finishedAt = open ? null : instant(window.finished_at)
  const domainStart = admittedAt ?? (observed.length ? Math.min(...observed) : null)
  const domainEnd = finishedAt ?? (observed.length ? Math.max(...observed) : null)

  return {
    admittedAt, finishedAt, open, domainStart, domainEnd,
    durationMs: admittedAt !== null && finishedAt !== null && finishedAt >= admittedAt ? finishedAt - admittedAt : null,
    visits, connectorTime, unlinked,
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
