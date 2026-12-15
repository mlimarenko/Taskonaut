import React, { useEffect, useId, useState } from "react"
import { Check, ChevronRight, CircleDashed, CircleStop, CircleX, Clock, Minus, Play } from "lucide-react"
import { Button } from "@/components/ui"
import type { GraphRunStatus, GraphStep } from "./generated/api"
import { dollars } from "./analytics-format"
import { formatDate, formatNumber, useI18n } from "./i18n"
import { closeLayerOnEscape } from "./disclosure"
import { formatDuration, type VisitLabel } from "./agent-graph-run-presentation"
import { visitState } from "./agent-graph-step-state"
import { visitTiming, type VisitActivity } from "./agent-graph-timeline-model"
import { costView } from "./agent-graph-usage"
import { nodeKindLabelKeys } from "./agent-graph-fields-model"

export const visitStateLabels = {
  error: "graphs.traceVisit.error", waiting: "graphs.traceVisit.waiting",
  unfinished: "graphs.traceVisit.unfinished", finished: "workspace.statusCompleted",
  stopped: "workspace.statusStopped", running: "graphs.traceInProgress",
  registered: "graphRun.registered", cancelled: "status.lane.step.cancelled",
} as const

const icons = {
  error: CircleX, waiting: Clock, unfinished: CircleDashed, finished: Check, stopped: CircleStop,
  running: Play, cancelled: CircleStop, registered: Clock,
}

function Elapsed({ start }: { start: number }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])
  return now >= start ? formatDuration(Math.floor((now - start) / 1000) * 1000) : null
}

function moveFocus(event: React.KeyboardEvent<HTMLButtonElement>) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
  const keys = ["Home", "End", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]
  if (!keys.includes(event.key)) return
  const rows = [...event.currentTarget.closest("ol")!.querySelectorAll<HTMLButtonElement>(".agent-graph-step")]
  const index = rows.indexOf(event.currentTarget)
  const next = event.key === "Home" ? 0 : event.key === "End" ? rows.length - 1
    : index + (event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1 : 1)
  event.preventDefault()
  rows[next]?.focus()
}

export function RunPath({ steps, state, current, running, expanded, labelFor, activity, onSelect, children }: {
  steps: GraphStep[]
  state: GraphRunStatus["state"]
  current: number | null
  running: readonly GraphStep[]
  expanded: number | null
  labelFor: (step: GraphStep) => VisitLabel
  activity: Map<number, VisitActivity>
  onSelect: (ordinal: number | null) => void
  children: React.ReactNode
}) {
  const { t } = useI18n()
  const id = useId()
  const showCost = steps.some(step => step.inference_requests > 0 || step.cost.known_usd !== null)
  const showTime = running.length > 0 || steps.some(step => step.finished_at != null)
  const timeLabel = t(showTime ? "graphRun.elapsed" : "graphs.startedAt")
  const unknown = <><Minus size={13} aria-hidden="true" /><span className="visually-hidden">{t("workspace.notRecorded")}</span></>
  return <div className="run-path" data-cost={showCost}>
    <div className="run-path-head" aria-hidden="true">
      <span>{t("graphRun.block")}</span><span>{timeLabel}</span>{showCost && <span>{t("graphs.visitCost")}</span>}
    </div>
    <ol aria-label={t("graphRun.steps")}>
      {steps.map(step => {
        const { ordinal } = step
        const selected = ordinal === expanded
        const active = running.includes(step)
        const recorded = visitState(step, state)
        const status = active && recorded === "unfinished" ? "running" : recorded
        const Icon = icons[status]
        const { label, isFallback, branch } = labelFor(step)
        const { start, durationMs } = visitTiming(step)
        const cost = costView(step)
        const calls = activity.get(ordinal)?.tools ?? []
        const failed = calls.filter(item => item.status === "failed").length
        const rowId = `${id}-${ordinal}`
        return <li key={ordinal} data-status={status} onKeyDown={event => {
          if (selected) closeLayerOnEscape(event, () => {
            document.getElementById(rowId)?.focus()
            onSelect(null)
          })
        }}>
          <Button type="button" variant="ghost" id={rowId} className="agent-graph-step"
            aria-expanded={selected} aria-controls={selected ? `${rowId}-detail` : undefined}
            aria-current={ordinal === current ? "step" : undefined} data-run-focus={`visit-${ordinal}`}
            onKeyDown={moveFocus} onClick={() => onSelect(selected ? null : ordinal)}>
            <span className="run-path-name">
              <span className="run-path-number">{formatNumber(ordinal)}</span>
              <Icon size={15} aria-hidden="true" />
              <span className="run-path-label">
                <span className="agent-graph-step-label">{isFallback && !step.delegated ? t(nodeKindLabelKeys[step.node_kind]) : label}</span>
                {branch && <span className="run-path-branch">{branch}</span>}
                <span className={status === "finished" ? "visually-hidden" : "run-path-status"}>{t(visitStateLabels[status])}</span>
                {failed > 0 && <span className="work-tool-error">{t("chat.failedActions", { total: formatNumber(failed) })}</span>}
              </span>
            </span>
            <span className="run-path-metrics">
              <span className="run-path-time">
                <span className="visually-hidden">{timeLabel}: </span>
                {!showTime && step.started_at && start !== null ? <time dateTime={step.started_at}>{formatDate(start, { timeStyle: "medium" })}</time>
                  : durationMs !== null ? formatDuration(durationMs)
                    : active && start !== null && step.finished_at == null ? <Elapsed start={start} /> : unknown}
              </span>
              {showCost && <span className="run-path-cost">
                <span className="visually-hidden">{t("graphs.visitCost")}: </span>
                {cost.knownUsd !== null ? <>{dollars(Number(cost.knownUsd))}
                  {cost.incomplete && <span title={t("graphRun.costPartialHint")}>+<span className="visually-hidden">{t("graphs.usage.state.partial")}</span></span>}
                </> : cost.pending ? t("graphs.usage.status.pending") : unknown}
              </span>}
            </span>
            <ChevronRight className="run-path-toggle" size={14} aria-hidden="true" />
          </Button>
          {selected && <div className="agent-graph-visit-detail" id={`${rowId}-detail`} role="region" aria-labelledby={rowId}>
            {children}
          </div>}
        </li>
      })}
    </ol>
  </div>
}
