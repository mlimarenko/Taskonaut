import React from "react"
import { Button } from "@/components/ui"
import type { GraphStep } from "./generated/api"
import { formatDate, formatNumber, useI18n } from "./i18n"
import { formatDuration } from "./agent-graph-run-presentation"
import {
  buildRunTimeline, timelinePoint, timelinePosition, type ProductRunWindow, type RunTimeline,
  type RunWork, type TimelineAttempt, type TimelineOperation, type TimelineVisit,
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
    {(visit.attempts.length > 0 || visit.operations.length > 0) && <ul className="agent-graph-timeline-intervals">
      {visit.attempts.map(attempt => <ModelInterval key={attempt.id} attempt={attempt} timeline={timeline} />)}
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
  const { t } = useI18n()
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
  </section>
}
