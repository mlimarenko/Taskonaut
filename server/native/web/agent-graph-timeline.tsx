import React from "react"
import { Button, TableCell, TableHead, TableRow } from "@/components/ui"
import type { GraphStep } from "./generated/api"
import { formatDate, formatNumber, useI18n } from "./i18n"
import { formatDuration } from "./agent-graph-run-presentation"
import { ProductRecordTable } from "./product-list"
import {
  buildRunTimeline, connectorAttemptCopy, connectorTiming, timelinePoint, timelinePosition,
  type ProductRunWindow, type RunTimeline, type RunWork, type TimelineAttempt,
  type TimelineConnectorAttempt, type TimelineOperation, type TimelineVisit,
} from "./agent-graph-timeline-model"
import { toolLabel } from "./tool-labels"

type Translate = ReturnType<typeof useI18n>["t"]
type StatusKey =
  | "workspace.progressRunning"
  | "graphs.usage.status.completed"
  | "graphs.usage.status.failed"
  | "graphs.usage.status.interrupted"
  | "graphs.usage.status.unknown"

const statusKeys: Record<string, StatusKey> = {
  running: "workspace.progressRunning",
  starting: "workspace.progressRunning",
  stopping: "workspace.progressRunning",
  completed: "graphs.usage.status.completed",
  failed: "graphs.usage.status.failed",
  interrupted: "graphs.usage.status.interrupted",
}

function statusText(t: Translate, status: string): string {
  return t(statusKeys[status] ?? "graphs.usage.status.unknown")
}

function timeText(t: Translate, value: number | null): string {
  return value === null ? t("graphRun.timelineUnknown") : formatDate(value, { dateStyle: "short", timeStyle: "medium" })
}

function clockText(t: Translate, value: number | null): string {
  return value === null ? t("graphRun.timelineUnknown") : formatDate(value, { timeStyle: "medium" })
}

function spanText(t: Translate, start: number | null, end: number | null): string {
  if (start === null) return t("graphRun.timelineStartUnknown")
  if (end === null) return t("graphRun.timelineEndUnknown")
  return formatDuration(end - start)
}

function intervalStyle(timeline: RunTimeline, start: number | null, end: number | null) {
  const position = timelinePosition(start, end, timeline.domainStart, timeline.domainEnd)
  return position ? { left: `${position.left}%`, width: `${position.width}%` } : undefined
}

function IntervalTrack({ timeline, start, end, className }: {
  timeline: RunTimeline
  start: number | null
  end: number | null
  className: string
}) {
  const point = timelinePoint(start, timeline.domainStart, timeline.domainEnd)
  if (point === null) return null
  if (end === null) return <span className="agent-graph-timeline-track" aria-hidden="true">
    <span className={`agent-graph-timeline-point is-open ${className}`} style={{ left: `${point}%` }} />
  </span>
  const style = intervalStyle(timeline, start, end)
  if (!style) return null
  return <span className="agent-graph-timeline-track" aria-hidden="true">
    <span className={`agent-graph-timeline-bar ${className}`} style={style} />
  </span>
}

function ModelInterval({ attempt, timeline }: { attempt: TimelineAttempt; timeline: RunTimeline }) {
  const { t } = useI18n()
  const end = attempt.endKnown ? attempt.end : null
  return <li>
    <span className="agent-graph-timeline-interval-title">
      <span>{t(`graphs.usage.phase.${attempt.phase}`)} · {attempt.model || t("graphRun.timelineModelUnknown")}</span>
      <span className={end === null || attempt.inconsistent ? "agent-graph-timeline-span is-unknown" : "agent-graph-timeline-span"}>
        {attempt.inconsistent ? t("graphRun.timelineEndBeforeStart") : spanText(t, attempt.start, end)}
      </span>
    </span>
    {!attempt.inconsistent && <IntervalTrack timeline={timeline} start={attempt.start} end={end} className="is-attempt" />}
  </li>
}

function ConnectorWaitInterval({ attempt, timeline }: { attempt: TimelineConnectorAttempt; timeline: RunTimeline }) {
  const { t, locale } = useI18n()
  const copy = connectorAttemptCopy(locale)
  const missing = attempt.waitInconsistent ? t("graphRun.timelineEndBeforeStart")
    : attempt.waitBeforeMs === null ? t("workspace.notRecorded") : formatDuration(attempt.waitBeforeMs)
  return <li data-kind="connector-wait">
    <span className="agent-graph-timeline-interval-title">
      <span>{copy.timeline.wait}</span>
      <span className={attempt.waitInconsistent || attempt.waitBeforeMs === null ? "agent-graph-timeline-span is-unknown" : "agent-graph-timeline-span"}>
        {missing}
      </span>
    </span>
    {attempt.waitBeforeMs !== null && !attempt.waitInconsistent && <IntervalTrack timeline={timeline}
      start={attempt.waitStart} end={attempt.waitEnd} className="is-operation" />}
  </li>
}

function ConnectorAttemptInterval({ attempt, timeline }: { attempt: TimelineConnectorAttempt; timeline: RunTimeline }) {
  const { t, locale } = useI18n()
  const copy = connectorAttemptCopy(locale)
  const end = attempt.endKnown ? attempt.end : null
  const details = [
    copy.outcomes[attempt.outcome],
    attempt.reason ? copy.reasons[attempt.reason] : null,
    attempt.statusCode === null ? null : `HTTP ${formatNumber(attempt.statusCode)}`,
  ].filter((part): part is string => part !== null).join(" · ")
  return <li data-kind="connector">
    <span className="agent-graph-timeline-interval-title">
      <span>{copy.timeline.attempt(formatNumber(attempt.attempt))} · {details}</span>
      <span className={end === null || attempt.inconsistent ? "agent-graph-timeline-span is-unknown" : "agent-graph-timeline-span"}>
        {attempt.inconsistent ? t("graphRun.timelineEndBeforeStart") : spanText(t, attempt.start, end)}
      </span>
    </span>
    {!attempt.inconsistent && <IntervalTrack timeline={timeline} start={attempt.start} end={end} className="is-attempt" />}
    {attempt.outcome === "retry" && attempt.retryAt !== null && <span className="agent-graph-timeline-observation">
      {copy.timeline.planned(formatDate(attempt.retryAt, { dateStyle: "medium", timeStyle: "medium" }))}
    </span>}
  </li>
}

function OperationInterval({ operation, timeline, label }: {
  operation: TimelineOperation
  timeline: RunTimeline
  label: string
}) {
  const { t } = useI18n()
  const end = operation.endKnown ? operation.end : null
  return <li data-kind={operation.kind}>
    <span className="agent-graph-timeline-interval-title">
      <span>{label} · {statusText(t, operation.status)}</span>
      <span className={end === null || operation.inconsistent ? "agent-graph-timeline-span is-unknown" : "agent-graph-timeline-span"}>
        {operation.inconsistent ? t("graphRun.timelineEndBeforeStart") : spanText(t, operation.start, end)}
      </span>
    </span>
    {!operation.inconsistent && <IntervalTrack timeline={timeline} start={operation.start} end={end}
      className={`is-operation${operation.linked ? "" : " is-unlinked"}`} />}
  </li>
}

function VisitRow({ visit, timeline, label, selected, onSelect }: {
  visit: TimelineVisit
  timeline: RunTimeline
  label: string
  selected: boolean
  onSelect: (ordinal: number) => void
}) {
  const { t } = useI18n()
  const startPoint = timelinePoint(visit.start, timeline.domainStart, timeline.domainEnd)
  const observationPoint = timelinePoint(visit.observedAt, timeline.domainStart, timeline.domainEnd)
  const interval = intervalStyle(timeline, visit.start, visit.end)
  return <li className="agent-graph-timeline-visit" data-ordinal={visit.ordinal}
    data-observed-at={visit.observedAt === null ? undefined : new Date(visit.observedAt).toISOString()}>
    <Button type="button" variant={selected ? "secondary" : "ghost"} className="agent-graph-timeline-row"
      aria-current={selected ? "step" : undefined} onClick={() => onSelect(visit.ordinal)}>
      <span className="agent-graph-timeline-row-head">
        <span className="agent-graph-timeline-ordinal">#{formatNumber(visit.ordinal)}</span>
        <span className="agent-graph-timeline-label">{label}</span>
        {visit.nodeVisitCount > 1 && <span className="agent-graph-timeline-repeat">
          {t("graphRun.timelineVisitOf", { index: formatNumber(visit.nodeVisitIndex), count: formatNumber(visit.nodeVisitCount) })}
        </span>}
        <span className="agent-graph-timeline-span">{visit.inconsistent ? t("graphRun.timelineEndBeforeStart") : spanText(t, visit.start, visit.end)}</span>
      </span>
      <span className="agent-graph-timeline-track" aria-hidden="true">
        {interval ? <span className="agent-graph-timeline-bar" style={interval} />
          : startPoint !== null && <span className="agent-graph-timeline-point is-start" style={{ left: `${startPoint}%` }} />}
        {observationPoint !== null && <span className="agent-graph-timeline-point is-observation" style={{ left: `${observationPoint}%` }} />}
      </span>
      {visit.observedAt !== null && <span className="agent-graph-timeline-observation">
        {t("graphRun.timelineObservedAt", { time: clockText(t, visit.observedAt) })}
      </span>}
    </Button>
    {(visit.attempts.length > 0 || visit.connectorAttempts.length > 0 || visit.operations.length > 0) && <ul className="agent-graph-timeline-intervals">
      {visit.attempts.map(attempt => <ModelInterval key={attempt.id} attempt={attempt} timeline={timeline} />)}
      {visit.connectorAttempts.map(attempt => <React.Fragment key={`connector-${attempt.attempt}`}>
        {attempt.waitExpected && <ConnectorWaitInterval attempt={attempt} timeline={timeline} />}
        <ConnectorAttemptInterval attempt={attempt} timeline={timeline} />
      </React.Fragment>)}
      {visit.operations.map(operation => <OperationInterval key={`${operation.turnId}:${operation.kind}:${operation.id}`} operation={operation}
        timeline={timeline} label={operation.kind === "tool" ? toolLabel(operation.name) : operation.name} />)}
    </ul>}
  </li>
}

export function AgentGraphTimeline({ steps, work, turnId, runWindow, open, selectedOrdinal, labelFor, onSelect }: {
  steps: readonly GraphStep[]
  work?: RunWork
  turnId: string
  runWindow: ProductRunWindow
  open: boolean
  selectedOrdinal: number | null
  labelFor: (step: GraphStep) => string
  onSelect: (ordinal: number) => void
}) {
  const { t, locale } = useI18n()
  const copy = connectorAttemptCopy(locale)
  const timeline = buildRunTimeline({ steps, work, turnId, window: runWindow, open })
  const labels = new Map(steps.map(step => [step.ordinal, labelFor(step)]))
  const start = timeline.domainStart
  const end = timeline.domainEnd
  const middle = start !== null && end !== null && end > start ? (start + end) / 2 : null
  const rightLabel = timeline.open ? t("graphRun.timelineOpen")
    : timeline.finishedAt === null ? t("graphRun.timelineFinishUnknown")
      : timeText(t, timeline.finishedAt)
  return <section className="agent-graph-timeline" aria-label={t("graphRun.timelineTitle")}>
    <header className="agent-graph-timeline-head">
      <h4>{t("graphRun.timelineTitle")}</h4>
      <dl className="agent-graph-timeline-window">
        <div><dt>{t("graphRun.timelineAdmitted")}</dt><dd>{timeText(t, timeline.admittedAt)}</dd></div>
        <div><dt>{t("graphRun.timelineFinished")}</dt><dd>{rightLabel}</dd></div>
        <div><dt>{t("graphRun.timelineSpan")}</dt>
          <dd>{timeline.durationMs !== null ? formatDuration(timeline.durationMs)
            : timeline.open ? t("graphRun.timelineSpanOpen") : t("graphRun.timelineUnknown")}</dd></div>
        {timeline.connectorTime && <>
          <div><dt>{copy.title}</dt><dd>{formatNumber(timeline.connectorTime.attempts)}</dd></div>
          <div><dt>{copy.calls}</dt><dd>{timeline.connectorTime.callsMs === null
            ? t("graphRun.timelineUnknown") : formatDuration(timeline.connectorTime.callsMs)}</dd></div>
          <div><dt>{copy.wait}</dt><dd>{timeline.connectorTime.waitMs === null
            ? t("graphRun.timelineUnknown") : formatDuration(timeline.connectorTime.waitMs)}</dd></div>
        </>}
      </dl>
    </header>
    {timeline.admittedAt === null && <p className="muted" role="status">{t("graphRun.timelineNoStart")}</p>}
    {start !== null && middle !== null && <div className="agent-graph-timeline-axis" aria-hidden="true">
      <time dateTime={new Date(start).toISOString()}>{clockText(t, start)}</time>
      <time dateTime={new Date(middle).toISOString()}>{clockText(t, middle)}</time>
      <span>{rightLabel}</span>
    </div>}
    {(work?.some(({ data }) => data.tools_limited || data.subagents_limited) || steps.some(step => step.attempts_limited))
      && <p className="muted">{t("graphRun.timelinePartial")}</p>}
    {timeline.visits.length === 0
      ? <p className="muted">{t("graphRun.timelineNoVisits")}</p>
      : <ol className="agent-graph-timeline-visits">{timeline.visits.map(visit => <VisitRow key={visit.ordinal}
        visit={visit} timeline={timeline} label={labels.get(visit.ordinal) ?? t("graphRun.timelineVisit", { ordinal: formatNumber(visit.ordinal) })}
        selected={selectedOrdinal === visit.ordinal} onSelect={onSelect} />)}</ol>}
    {timeline.unlinked.length > 0 && <section className="agent-graph-timeline-unlinked" aria-label={t("graphRun.timelineUnlinked")}>
      <h5>{t("graphRun.timelineUnlinked")}</h5>
      <p className="muted">{t("graphRun.timelineUnlinkedNote")}</p>
      <ul className="agent-graph-timeline-intervals">
        {timeline.unlinked.map(operation => <OperationInterval key={`${operation.turnId}:${operation.kind}:${operation.id}`}
          operation={operation} timeline={timeline}
          label={operation.kind === "tool" ? toolLabel(operation.name) : operation.name} />)}
      </ul>
    </section>}
    <p className="muted agent-graph-timeline-note">{t("graphRun.timelineScaleNote")}</p>
    {timeline.connectorTime && <p className="muted agent-graph-timeline-note">{copy.note} {copy.parallelNote}</p>}
  </section>
}

/** One visit's recorded connector calls and timing, shared by run history and the step inspector. */
export function ConnectorAttemptDetails({ attempts }: { attempts: GraphStep["connector_attempts"] }) {
  const { t, locale } = useI18n()
  const copy = connectorAttemptCopy(locale)
  const timing = connectorTiming(attempts)
  if (!timing) return null
  const timeText = (value: number) => formatDate(value, { dateStyle: "medium", timeStyle: "medium" })
  const duration = (value: number | null, missing: string, inconsistent = false) =>
    inconsistent ? t("graphRun.timelineEndBeforeStart") : value === null ? missing : formatDuration(value)
  return <section aria-label={copy.title}>
    <h4>{copy.title}</h4>
    <dl>
      <dt>{copy.attempts}</dt><dd>{formatNumber(timing.attempts)}</dd>
      <dt>{copy.calls}</dt><dd>{duration(timing.callsMs, t("workspace.notRecorded"))}</dd>
      <dt>{copy.wait}</dt><dd>{duration(timing.waitMs, t("workspace.notRecorded"))}</dd>
      <dt>{copy.outcome}</dt><dd>{copy.outcomes[timing.latestOutcome]}</dd>
      {timing.nextRetryAt !== null && <><dt>{copy.planned}</dt><dd>{timeText(timing.nextRetryAt)}</dd></>}
    </dl>
    <ProductRecordTable className="agent-graph-attempts" label={copy.title} headings={[
      copy.columns.attempt, copy.columns.outcome, copy.columns.reason, copy.columns.status,
      copy.columns.call, copy.columns.waitBefore, copy.columns.planned,
    ]}>
      {timing.rows.map(attempt => <TableRow key={attempt.attempt}>
        <TableHead scope="row">{formatNumber(attempt.attempt)}</TableHead>
        <TableCell>{copy.outcomes[attempt.outcome]}</TableCell>
        <TableCell>{attempt.reason ? copy.reasons[attempt.reason] : copy.none}</TableCell>
        <TableCell>{attempt.statusCode === null ? copy.none : `HTTP ${formatNumber(attempt.statusCode)}`}</TableCell>
        <TableCell>{duration(attempt.callMs, copy.none, attempt.inconsistent)}</TableCell>
        <TableCell>{attempt.waitExpected ? duration(attempt.waitBeforeMs, copy.none, attempt.waitInconsistent) : copy.none}</TableCell>
        <TableCell>{attempt.outcome === "retry" && attempt.retryAt !== null ? timeText(attempt.retryAt) : copy.none}</TableCell>
      </TableRow>)}
    </ProductRecordTable>
    <p className="muted">{copy.note}</p>
  </section>
}
