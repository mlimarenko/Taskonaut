import React, { useCallback, useEffect, useState } from "react"
import { ChevronDown, ChevronRight } from "lucide-react"
import { Button, TableCell, TableRow } from "@piping-space/ui"
import { getSettingsPerformanceProcesses } from "./generated/api"
import type { PerformanceProcess, PerformanceProcessCost, PerformanceProcessStep, PerformanceProcesses } from "./generated/api"
import type { AnalyticsFilters } from "./analytics-url"
import type { AnalyticsRange } from "./analytics-dates"
import { ReportTable } from "./analytics-shared"
import { dollars, elapsed, spendCount } from "./analytics-format"
import { ProductStatus } from "./product-list"
import type { ProductStatusTone } from "./product-list-status"
import { formatDate, localizedError, t, useI18n } from "./i18n"

const PAGE_SIZE = 12

const statusTones: Record<string, ProductStatusTone> = {
  completed: "success", idle: "success", running: "progress", starting: "progress",
  pending: "progress", queued: "progress", failed: "danger", stopped: "warning",
  interrupted: "warning", not_dispatched: "disabled", unknown: "neutral",
}

const statusKeys: Record<string, string> = {
  completed: "usage.completed", idle: "usage.completed", running: "usage.running", starting: "usage.starting",
  pending: "usage.pending", queued: "usage.queued", failed: "usage.failed", stopped: "usage.stopped",
  interrupted: "usage.processStatusInterrupted", not_dispatched: "usage.processStatusNotDispatched",
  unknown: "usage.unknown",
}

const phaseKeys: Record<string, string> = {
  inference: "usage.processPhaseInference",
  context_preparation: "usage.processPhaseContext",
  unrecorded: "usage.processPhaseUnrecorded",
}

const nodeKindKeys: Record<string, string> = {
  agent: "usage.processKindAgent",
  deterministic: "usage.processKindDeterministic",
  wait: "usage.processKindWait",
}

const translate = t as unknown as (key: string) => string

function statusValue(value: string) {
  return { tone: statusTones[value] ?? "neutral", label: translate(statusKeys[value] ?? "usage.unknown") }
}

function phaseLabel(value: string) {
  return translate(phaseKeys[value] ?? "usage.unknown")
}

function nodeKindLabel(value: string) {
  const key = nodeKindKeys[value]
  return key ? translate(key) : value
}

function exactUsd(value: string | null) {
  if (value === null) return t("usage.unavailable")
  const amount = Number(value)
  return Number.isFinite(amount) ? dollars(amount) : value
}

function processCostNote(cost: PerformanceProcessCost) {
  if (cost.state === "complete") return null
  if (cost.state === "partial") return t("usage.processCoveragePartial")
  return t("usage.processCoverageUnknown")
}

function tokenPair(input: number | null, output: number | null, reasoning: number | null) {
  const parts = [spendCount(input), spendCount(output)]
  const label = `${t("usage.processInput")} ${parts[0]} · ${t("usage.processOutput")} ${parts[1]}`
  return <>{label}{reasoning !== null && <small> · {t("usage.processReasoning")} {spendCount(reasoning)}</small>}</>
}

function attemptRows(step: PerformanceProcessStep) {
  if (!step.attempts.length) return <p className="process-step-empty">{t("usage.processNoAttempts")}</p>
  return <>
    <ReportTable label={t("usage.processModelCalls")} columns={[
      t("usage.processAttempt"), t("usage.status"), t("usage.processDuration"),
      t("usage.tokens"), t("usage.processCost"),
    ]}>
      {step.attempts.map(attempt => <TableRow key={attempt.id}>
        <TableCell>
          <span className="process-attempt-model">{attempt.model}</span>
          <small>{phaseLabel(attempt.phase)}{attempt.effort ? ` · ${t("usage.processEffort")} ${attempt.effort}` : ""}</small>
        </TableCell>
        <TableCell><ProductStatus value={statusValue(attempt.status)} /></TableCell>
        <TableCell title={attempt.started_at}>{attempt.duration_ms === null ? t("usage.processOpen") : elapsed(attempt.duration_ms)}</TableCell>
        <TableCell>{tokenPair(attempt.input_tokens, attempt.output_tokens, null)}</TableCell>
        <TableCell>{attempt.cost_usd === null ? t("usage.unavailable") : exactUsd(attempt.cost_usd)}</TableCell>
      </TableRow>)}
    </ReportTable>
    {step.attempts_limited && <p className="process-step-note">{t("usage.processAttemptsLimited")}</p>}
  </>
}

function StepRow({ step, expanded, onToggle }: {
  step: PerformanceProcessStep; expanded: boolean; onToggle: () => void
}) {
  const { t } = useI18n()
  const duration = step.duration_ms
  const total = step.duration_ms && step.duration_ms > 0 ? step.duration_ms : step.model_ms + step.other_ms
  const modelShare = total > 0 ? Math.min(100, step.model_ms / total * 100) : 0
  const title = step.model || step.operation || step.node_id
  return <li className="process-step" data-expanded={expanded}>
    <button type="button" className="process-step-summary" aria-expanded={expanded} onClick={onToggle}>
      <span className="process-step-index" aria-hidden="true">{step.ordinal}</span>
      <span className="process-step-name">
        <strong>{step.node_id}</strong>
        <small>{[nodeKindLabel(step.node_kind), title].filter(Boolean).join(" · ")}</small>
      </span>
      <span className="process-step-time">
        <span className="process-step-duration">{duration === null ? t("usage.processOpen") : elapsed(duration)}</span>
        <span className="process-step-bar" aria-hidden="true">
          <i className="is-model" style={{ width: `${modelShare}%` }} />
          <i className="is-other" style={{ width: `${100 - modelShare}%` }} />
        </span>
        <small>{t("usage.processModelCalls")}: {spendCount(step.inference_requests)} · {exactUsd(step.cost.known_usd)}</small>
      </span>
      <span className="process-step-chevron" aria-hidden="true">{expanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}</span>
    </button>
    {expanded && <div className="process-step-detail">
      <dl className="process-step-facts">
        <div><dt>{t("usage.processStarted")}</dt><dd><time dateTime={step.started_at}>{formatDate(step.started_at, { dateStyle: "medium", timeStyle: "medium", timeZone: "UTC" })}</time></dd></div>
        <div><dt>{t("usage.processModelTime")}</dt><dd>{elapsed(step.model_ms)}</dd></div>
        <div><dt>{t("usage.processOtherTime")}</dt><dd>{elapsed(step.other_ms)}</dd></div>
        <div><dt>{t("usage.tokens")}</dt><dd>{tokenPair(step.input_tokens, step.output_tokens, step.reasoning_tokens)}</dd></div>
      </dl>
      {processCostNote(step.cost) && <p className="process-step-note">{processCostNote(step.cost)}</p>}
      {attemptRows(step)}
    </div>}
  </li>
}

function RunDetail({ process }: { process: PerformanceProcess }) {
  const { t } = useI18n()
  const [expanded, setExpanded] = useState<Set<number>>(() => {
    const longest = [...process.steps].sort((a, b) => b.model_ms - a.model_ms)[0]
    return new Set(longest ? [longest.ordinal] : [])
  })
  useEffect(() => {
    const longest = [...process.steps].sort((a, b) => b.model_ms - a.model_ms)[0]
    setExpanded(new Set(longest ? [longest.ordinal] : []))
  }, [process.turn_id])
  const toggle = (ordinal: number) => setExpanded(current => {
    const next = new Set(current)
    if (next.has(ordinal)) next.delete(ordinal)
    else next.add(ordinal)
    return next
  })
  const modelMs = process.steps.reduce((total, step) => total + step.model_ms, 0)
  const attemptCount = process.steps.reduce((total, step) => total + step.attempts.length, 0)
  const costNote = processCostNote(process.cost)
  return <article className="process-detail" aria-labelledby="process-detail-title">
    <header className="process-detail-header">
      <div className="process-detail-copy">
        <p className="process-detail-kicker">{t("usage.processRun")}</p>
        <h3 id="process-detail-title">{process.graph.name} <span>rev {process.graph.revision}</span></h3>
        {process.session_title && <p className="process-detail-session" title={process.session_title}>{process.session_title}</p>}
      </div>
      <ProductStatus value={statusValue(process.status)} />
    </header>
    <dl className="process-detail-metrics">
      <div><dt>{t("usage.processDuration")}</dt><dd>{process.duration_ms === null ? t("usage.processOpen") : elapsed(process.duration_ms)}</dd></div>
      <div><dt>{t("usage.processModelTime")}</dt><dd>{elapsed(modelMs)}<small>{t("usage.processModelCalls")}: {spendCount(attemptCount)}</small></dd></div>
      <div><dt>{t("usage.processSpend")}</dt><dd>{exactUsd(process.cost.known_usd)}{costNote && <small>{t("usage.processKnownSubtotal")}</small>}</dd></div>
      <div><dt>{t("usage.tokens")}</dt><dd>{tokenPair(process.input_tokens, process.output_tokens, process.reasoning_tokens)}</dd></div>
    </dl>
    {costNote && <p className="process-detail-note">{costNote}</p>}
    {process.steps.length ? <>
      <div className="process-legend" aria-hidden="true">
        <span><i className="is-model" />{t("usage.processModelTime")}</span>
        <span><i className="is-other" />{t("usage.processOtherTime")}</span>
      </div>
      <ol className="process-steps" aria-label={t("usage.processSteps")}>
      {process.steps.map(step => <StepRow key={step.ordinal} step={step}
        expanded={expanded.has(step.ordinal)} onToggle={() => toggle(step.ordinal)} />)}
      </ol>
    </> : <div className="ns-empty" role="status">
      <h3>{t("usage.processNoSteps")}</h3><p>{t("usage.processNoStepsHint")}</p>
    </div>}
  </article>
}

function RunSummary({ process, selected, onSelect }: { process: PerformanceProcess; selected: boolean; onSelect: () => void }) {
  const { t } = useI18n()
  const total = process.steps.reduce((value, step) => value + (step.duration_ms ?? 0), 0) || 1
  return <li>
    <button type="button" className="process-run" data-selected={selected} aria-pressed={selected} onClick={onSelect}>
      <span className="process-run-head">
        <strong>{process.graph.name}</strong>
        <span className="process-run-revision">rev {process.graph.revision}</span>
        <ProductStatus value={statusValue(process.status)} />
      </span>
      <span className="process-run-meta">
        <time dateTime={process.created_at}>{formatDate(process.created_at, { dateStyle: "short", timeStyle: "short", timeZone: "UTC" })}</time>
        <span>{process.duration_ms === null ? t("usage.processOpen") : elapsed(process.duration_ms)}</span>
        <span>{exactUsd(process.cost.known_usd)}</span>
      </span>
      <span className="process-run-strip" aria-hidden="true">
        {process.steps.map(step => <i key={step.ordinal}
          data-state={step.attempts.some(attempt => attempt.status === "failed") ? "failed" : "ok"}
          style={{ width: `${Math.max(1, (step.duration_ms ?? 0) / total * 100)}%` }} />)}
      </span>
    </button>
  </li>
}

export function ProcessExplorer({ range, filters, revision }: {
  range: AnalyticsRange; filters: AnalyticsFilters; revision: number
}) {
  const { t } = useI18n()
  const [offset, setOffset] = useState(0)
  const [state, setState] = useState<{ data?: PerformanceProcesses; error?: unknown; loading: boolean }>({ loading: true })
  const [selected, setSelected] = useState<string | null>(null)
  const key = JSON.stringify({ range, filters, offset, revision })
  const load = useCallback((signal: AbortSignal) => {
    const query = {
      ...range,
      model: filters.model === "all" ? undefined : filters.model,
      status: filters.status === "all" ? undefined : filters.status,
      user_id: filters.user_id === "all" ? undefined : filters.user_id,
      limit: PAGE_SIZE, offset,
    }
    setState(current => ({ ...current, loading: true }))
    return getSettingsPerformanceProcesses({ query, signal }).then(({ data }) => {
      if (signal.aborted) return
      setState({ data, loading: false })
      setSelected(current => current && data.processes.some(process => process.turn_id === current)
        ? current : data.processes[0]?.turn_id ?? null)
    }).catch(error => {
      if (!signal.aborted) setState({ error, loading: false })
    })
  }, [range, filters, offset])
  useEffect(() => {
    const controller = new AbortController()
    void load(controller.signal)
    return () => controller.abort()
  }, [load, revision])
  useEffect(() => { setOffset(0) }, [range, filters])
  const data = state.data
  const selectedProcess = data?.processes.find(process => process.turn_id === selected) ?? data?.processes[0]
  const total = data?.total ?? 0
  return <section className="analytics-section process-explorer" aria-labelledby="process-explorer-heading">
    <div className="analytics-section-heading process-explorer-heading">
      <div>
        <h2 id="process-explorer-heading">{t("usage.processExplorer")}</h2>
        <p>{t("usage.processExplorerDescription")}</p>
      </div>
      <div className="process-explorer-actions">
        <span className="process-explorer-count">{t("usage.processShown", { shown: data?.processes.length ?? 0, total })}</span>
      </div>
    </div>
    {state.error ? <div className="ns-empty" role="alert">
      <h3>{t("usage.processUnavailable")}</h3><p>{localizedError(state.error)}</p>
      <Button variant="outline" onClick={() => void load(new AbortController().signal)}>{t("usage.processRetry")}</Button>
    </div> : state.loading && !data ? <div className="process-explorer-loading" role="status" aria-busy="true">
      <span className="process-loading-line" /><span className="process-loading-line" /><span className="process-loading-line" />
    </div> : data && !data.processes.length ? <div className="ns-empty" role="status">
      <h3>{t("usage.processNoRuns")}</h3><p>{t("usage.processNoRunsHint")}</p>
    </div> : <>
      <div className="process-explorer-layout">
        <ol className="process-runs" aria-label={t("usage.processRuns")}>
          {data!.processes.map(process => <RunSummary key={process.turn_id} process={process}
            selected={process.turn_id === selectedProcess?.turn_id}
            onSelect={() => setSelected(process.turn_id)} />)}
        </ol>
        {selectedProcess ? <RunDetail key={`${key}:${selectedProcess.turn_id}`} process={selectedProcess} /> : null}
      </div>
      {total > PAGE_SIZE && <div className="process-explorer-pagination">
        <Button variant="outline" size="sm" disabled={offset === 0 || state.loading} onClick={() => setOffset(value => Math.max(0, value - PAGE_SIZE))}>{t("usage.processPrevious")}</Button>
        <span>{t("usage.processShown", { shown: data!.processes.length, total })}</span>
        <Button variant="outline" size="sm" disabled={offset + PAGE_SIZE >= total || state.loading} onClick={() => setOffset(value => value + PAGE_SIZE)}>{t("usage.processNext")}</Button>
      </div>}
    </>}
  </section>
}
