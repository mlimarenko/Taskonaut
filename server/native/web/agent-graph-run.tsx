import React, { useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react"
import { ChevronRight, Copy } from "lucide-react"
import { Button } from "@piping-space/ui"
import { Badge } from "@/components/ui/badge"
import {
  getAgentGraphRun, getAgentGraphSteps, listSessionFiles,
  type ContextRevision, type GraphPublication, type GraphRunStatus, type GraphStep,
  type GraphUsageAttribution, type GraphWaitProgress, type ModelDescriptor, type SessionFile,
  type TurnWorkProgress,
} from "./generated/api"
import { ApiError } from "./api"
import { useResource } from "./settings-state"
import { closeDetailsOnEscape } from "./disclosure"
import { useI18n, formatDate, formatNumber } from "./i18n"
import { effortLabel } from "./model-selection"
import { dollars } from "./analytics-format"
import { nodeKindLabelKeys } from "./agent-graph-fields-model"
import { automationSourceLabel } from "./automation-helpers.js"
import { acceptedSelection, planMissing, recordedModels, recordedReworkStops, responseModels } from "./agent-graph-rationale"
import { attemptCost, attemptRows, costView, limitRows, runUsageView } from "./agent-graph-usage"
import { AgentGraphTopology } from "./agent-graph-topology"
import {
  isPendingWait, isUnsettledVisit, mergeVisits, needsFinalRefresh, parseStepSelection, readVisitCursor, resolveVisitSelection, visitRecoveryDelay,
  visitState, withStepSelection, writeVisitCursor,
  type GraphStepSelection,
} from "./agent-graph-step-state"
import {
  currentRunStep, formatDuration, nextRunAction, nodeVisitSelection, readableStepLabel, stepAction,
} from "./agent-graph-run-presentation"
import { runWindowTiming, type ProductRunWindow } from "./agent-graph-timeline-model"
import { AgentGraphTimeline } from "./agent-graph-timeline"
import { closeLayerOnEscape } from "./disclosure"
import type { OutputResource } from "./workspace-types"
import "./agent-graph-run.css"

const pageSize = 100
const pageBudget = 20
const dataCharacterLimit = 20000

const stepLinkChanged = "taskonaut:graph-step-change"
export const runInspectorOpenRequested = "taskonaut:open-run-inspector"
const stepSearch = () => window.location.search
function subscribeStepLink(notify: () => void) {
  window.addEventListener("popstate", notify)
  window.addEventListener(stepLinkChanged, notify)
  return () => {
    window.removeEventListener("popstate", notify)
    window.removeEventListener(stepLinkChanged, notify)
  }
}
export function useLinkedGraphStep(): GraphStepSelection | null {
  const search = useSyncExternalStore(subscribeStepLink, stepSearch)
  return useMemo(() => parseStepSelection(search), [search])
}

/** Navigate to an exact graph visit in the current conversation, preserving Browser Back. */
export function navigateToGraphStep(turnId: string, ordinal: number) {
  if (!turnId || !Number.isSafeInteger(ordinal) || ordinal < 1) return
  const next = { turnId, ordinal }
  const url = `${location.pathname}${withStepSelection(location.search, next)}${location.hash}`
  history.pushState(history.state, "", url)
  window.dispatchEvent(new Event(stepLinkChanged))
  window.dispatchEvent(new CustomEvent(runInspectorOpenRequested, { detail: { turnId } }))
}

/** Open the single run inspector for a turn (e.g. from an earlier split segment). */
export function requestOpenRunInspector(turnId: string) {
  window.dispatchEvent(new CustomEvent(runInspectorOpenRequested, { detail: { turnId } }))
}

// A run's first page always sets real totals; this is only the pre-fetch shape.
const emptyUsage: GraphUsageAttribution = {
  attempts: 0, inference_attempts: 0, context_preparation_attempts: 0, unrecorded_attempts: 0,
  retried_attempts: 0, repeated_visits: 0, delegated_visits: 0, priced_attempts: 0,
  unpriced_attempts: 0, pending_attempts: 0, not_dispatched_attempts: 0,
  known_usd: null, reservation_usd: null, cost_state: "unknown", unavailable_charges: [],
  updated_at: null,
}

type RunSnapshot = {
  run: GraphRunStatus
  steps: GraphStep[]
  usage: GraphUsageAttribution
  coverage: string[]
  gaps: string[]
  /** Later visits are not shown if the read reached its page budget. */
  truncated: boolean
}

async function readVisitHistory(turnId: string, runId: string, after: number, signal: AbortSignal) {
  const steps: GraphStep[] = []
  let coverage: string[] = []
  let gaps: string[] = []
  let usage: GraphUsageAttribution = emptyUsage
  let cursor = after
  for (let page = 0; page < pageBudget; page++) {
    const { data } = await getAgentGraphSteps({
      path: { turn_id: turnId }, query: { after: cursor, limit: pageSize }, signal,
    })
    if (data.turn_id !== turnId || data.run_id !== runId) throw new Error("Graph steps identity mismatch")
    steps.push(...data.steps)
    coverage = data.coverage
    gaps = data.gaps
    // Run totals cover every durable visit, so the latest page is authoritative.
    usage = data.usage
    if (data.next_after === null) return { steps, usage, coverage, gaps, truncated: false }
    cursor = data.next_after
  }
  return { steps, usage, coverage, gaps, truncated: true }
}

function visitStorage(): Storage | null {
  try { return window.localStorage } catch { return null }
}

/** Copy one opaque value without changing what the report records. */
function CopyValue({ value, label }: { value: string; label: string }) {
  const { t } = useI18n()
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle")
  useEffect(() => {
    if (state === "idle") return
    const timer = window.setTimeout(() => setState("idle"), 2000)
    return () => window.clearTimeout(timer)
  }, [state])
  async function copy() {
    try {
      if (!navigator.clipboard) throw new Error("Clipboard unavailable")
      await navigator.clipboard.writeText(value)
      setState("copied")
    } catch {
      setState("failed")
    }
  }
  return <span className="agent-graph-copy-value">
    <code>{value}</code>
    <Button type="button" size="icon-xs" variant="ghost" aria-label={t("graphRun.copyValue", { label })}
      onClick={() => void copy()}><Copy size={12} aria-hidden="true" /></Button>
    <span className="visually-hidden" role="status">
      {state === "copied" ? t("graphRun.copiedValue", { label }) : state === "failed" ? t("graphRun.copyFailed", { label }) : ""}
    </span>
  </span>
}

/** One inspector disclosure heading: a full-width summary with a rotating cue. */
function SectionSummary({ children, focusKey }: { children: React.ReactNode; focusKey?: string }) {
  return <summary data-run-focus={focusKey}>
    <ChevronRight className="agent-graph-section-chevron" size={14} aria-hidden="true" />
    <span className="agent-graph-section-title">{children}</span>
  </summary>
}

const waitModes = { timer: "graphs.waitTimer", read_predicate: "graphs.waitPredicate", question: "graphs.waitQuestion", approval: "graphs.waitApproval", external_event: "graphs.waitExternalEvent" } as const
const waitStates = { waiting: "graphs.waitStateWaiting", deferred: "graphs.waitStateDeferred", satisfied: "graphs.waitStateSatisfied", timeout: "graphs.waitStateTimeout", unavailable: "graphs.waitStateUnavailable" } as const

function ResultReasons({ result }: { result: NonNullable<GraphRunStatus["result"]> }) {
  const { t } = useI18n()
  return <section className="agent-graph-result-reasons" aria-label={t("graphs.resultReasons")}>
    <h4>{t("graphs.resultReasons")}</h4>
    {result.reasons.length ? <ul>{result.reasons.map((reason, index) => <li key={`${reason.requirement}:${reason.code}:${index}`}>
       <strong>{t(`graphs.resultRequirement.${reason.requirement}`)}</strong>
      <p>{reason.message}</p>
    </li>)}</ul> : <p className="muted">{t(result.state === "satisfied" ? "graphs.resultSatisfied" : "workspace.notRecorded")}</p>}
  </section>
}

function ResultTechnical({ result }: { result: NonNullable<GraphRunStatus["result"]> }) {
  const { t } = useI18n()
  const evidenceLabels: Record<string, string> = {
    artifact: t("graphs.resultEvidence.artifact"),
    revision: t("graphs.resultEvidence.revision"),
    source: t("graphs.resultEvidence.source"),
    target: t("graphs.resultEvidence.target"),
    acceptance: t("graphs.resultEvidence.acceptance"),
  }
  return <details className="agent-graph-result-technical" onKeyDown={closeDetailsOnEscape}>
    <SectionSummary focusKey="result">{t("graphRun.resultTechnical")}</SectionSummary>
    <dl>
      <dt>{t("graphs.resultTerminalEdge")}</dt><dd><CopyValue value={result.terminal_edge} label={t("graphs.resultTerminalEdge")} /></dd>
      <dt>{t("graphs.resultCondition")}</dt><dd>{result.contract.predicate ? <code>{result.contract.predicate}</code> : t("graphs.none")}</dd>
      <dt>{t("graphs.resultPredicate")}</dt><dd>{result.predicate_result === null ? t("graphs.notEvaluated") : result.predicate_result ? t("graphs.resultTrue") : t("graphs.resultFalse")}</dd>
      <dt>{t("graphs.resultContractDigest")}</dt><dd><CopyValue value={result.contract_digest} label={t("graphs.resultContractDigest")} /></dd>
      <dt>{t("graphs.resultPolicyDigest")}</dt><dd><CopyValue value={result.policy_digest} label={t("graphs.resultPolicyDigest")} /></dd>
      <dt>{t("graphs.resultEvaluatedAt")}</dt><dd>{formatDate(result.evaluated_at, { dateStyle: "medium", timeStyle: "medium" })}</dd>
    </dl>
     <h4>{t("graphs.resultEvidenceTitle")}</h4>
    {result.evidence.length ? <ul className="agent-graph-artifacts">{result.evidence.map(item => <li key={`${item.kind}:${item.reference}`}>
      <span>{evidenceLabels[item.kind] ?? item.kind}</span> ·
      <CopyValue value={item.reference} label={evidenceLabels[item.kind] ?? item.kind} />
      {item.digest && <small className="muted"><CopyValue value={item.digest} label={t("graphRun.evidenceDigest")} /></small>}
     </li>)}</ul> : <p className="muted">{t("graphs.resultNoEvidence")}</p>}
     {result.reasons.length > 0 && <dl className="agent-graph-result-codes">{result.reasons.map((reason, index) =>
       <div key={`${reason.requirement}:${reason.code}:${index}`}>
         <dt>{t(`graphs.resultRequirement.${reason.requirement}`)}</dt><dd><code>{reason.code}</code></dd>
       </div>)}</dl>}
  </details>
}

function ExternalWaitProgress({ wait }: { wait: GraphWaitProgress }) {
  const { t } = useI18n()
  const events = wait.events
  const hasAction = events.some(receipt => Boolean(receipt.action))
  return <section className="agent-graph-external-wait" aria-label={t("graphs.externalWait")}>
    <h5>{t("graphs.externalExpected")}</h5>
    <dl>
      {wait.provider && <><dt>{t("graphs.externalEventProvider")}</dt><dd>{automationSourceLabel(wait.provider)}</dd></>}
      {wait.event && <><dt>{t("graphs.externalEventName")}</dt><dd><code>{wait.event}</code></dd></>}
      {wait.action && <><dt>{t("graphs.externalEventAction")}</dt><dd>{wait.action}</dd></>}
      <dt>{t("graphs.externalCorrelation")}</dt><dd>{wait.correlation ? <code>{wait.correlation}</code> : t("graphs.none")}</dd>
      <dt>{t("graphs.externalResource")}</dt><dd>{wait.resource ? <code>{wait.resource}</code> : t("graphs.none")}</dd>
      <dt>{t("graphs.externalVersion")}</dt><dd>{wait.version ? <code>{wait.version}</code> : t("graphs.none")}</dd>
      <dt>{t("graphs.externalCycles")}</dt>
      <dd>{t("graphs.externalCyclesValue", { used: formatNumber(wait.cycles), limit: formatNumber(wait.max_cycles ?? 0) })}</dd>
    </dl>
    <h5>{t("graphs.externalEvents")}</h5>
    {events.length ? <div className="agent-graph-events" role="region" tabIndex={0} aria-label={t("graphs.externalEvents")}>
      <table>
        <thead><tr>
          <th scope="col">{t("graphs.externalEventState")}</th>
          <th scope="col">{t("graphs.externalEventName")}</th>
          {hasAction && <th scope="col">{t("graphs.externalEventAction")}</th>}
          <th scope="col">{t("graphs.externalEventItem")}</th>
          <th scope="col">{t("graphs.externalVersion")}</th>
          <th scope="col">{t("graphs.externalEventReceived")}</th>
          <th scope="col">{t("graphs.externalEventReason")}</th>
        </tr></thead>
        <tbody>{events.map((receipt, index) => {
          const accepted = receipt.status === "accepted"
          return <tr key={`${receipt.received_at}:${receipt.item ?? ""}:${index}`}>
            <th scope="row"><Badge variant={accepted ? "default" : "destructive"}>
              {t(accepted ? "graphs.externalEventAccepted" : "graphs.externalEventRejected")}
            </Badge></th>
            <td>{automationSourceLabel(receipt.provider)} · <code>{receipt.event}</code></td>
            {hasAction && <td>{receipt.action || t("graphs.none")}</td>}
            <td>{receipt.item ? <code>{receipt.item}</code> : t("graphs.none")}</td>
            <td>{receipt.version ? <code>{receipt.version}</code> : t("graphs.none")}</td>
            <td>{formatDate(receipt.received_at, { dateStyle: "medium", timeStyle: "medium" })}</td>
            <td>{receipt.reason || t("graphs.none")}</td>
          </tr>
        })}</tbody>
      </table>
    </div> : <p className="muted">{t("graphs.externalNoEvents")}</p>}
  </section>
}

function WaitProgress({ wait, historical }: { wait: GraphWaitProgress; historical: boolean }) {
  const { t } = useI18n()
  return <section className="agent-graph-wait" aria-label={t("graphs.waitProgress")}>
    <h4>{t("graphs.visitWait")} · {t(waitModes[wait.mode])}</h4>
    <p>{wait.reason}</p>
    <dl><dt>{t(historical ? "graphs.waitRecordedState" : "graphs.waitState")}</dt><dd>{t(waitStates[wait.state])}</dd>
      <dt>{t("graphs.waitDeadline")}</dt><dd>{formatDate(wait.deadline, { dateStyle: "medium", timeStyle: "medium" })}</dd>
      {wait.ready_at && <><dt>{t("graphs.waitReadyAt")}</dt><dd>{formatDate(wait.ready_at, { dateStyle: "medium", timeStyle: "medium" })}</dd></>}
      {!historical && wait.next_check_at && <><dt>{t("graphs.waitNextCheck")}</dt><dd>{formatDate(wait.next_check_at, { dateStyle: "medium", timeStyle: "medium" })}</dd></>}
      {wait.mode === "read_predicate" && <><dt>{t("graphs.waitAttemptsLabel")}</dt><dd>{formatNumber(wait.attempts)}{wait.max_attempts != null ? ` / ${formatNumber(wait.max_attempts)}` : ""}</dd></>}
    </dl>
    {!historical && wait.mode === "approval" && <p className="muted">{t("graphs.waitApprovalNotice")}</p>}
    {wait.mode === "external_event" && <ExternalWaitProgress wait={wait} />}
  </section>
}

function tokenText(value: number | null): string {
  return value === null ? "—" : formatNumber(value)
}

function VisitUsage({ step }: { step: GraphStep }) {
  const { t } = useI18n()
  const cost = costView(step)
  const rows = attemptRows(step)
  const attemptCostText = (attempt: GraphStep["attempts"][number]) => {
    if (attempt.cost_status === "pending") return t("graphs.usage.status.pending")
    const value = attemptCost(attempt)
    return value === null ? t("graphs.usage.notReported") : dollars(Number(value))
  }
  return <section aria-label={t("graphs.usage.title")}>
    <dl>
      <dt>{t("graphs.usage.knownSubtotal")}</dt>
      <dd>{cost.knownUsd === null ? t("graphs.usage.unknown") : dollars(Number(cost.knownUsd))}</dd>
      <dt>{t("graphs.usage.stateHeader")}</dt><dd>{t(`graphs.usage.state.${cost.state}`)}</dd>
      <dt>{t("graphs.usage.lastUpdate")}</dt>
      <dd>{step.updated_at ? formatDate(step.updated_at, { dateStyle: "medium", timeStyle: "medium" }) : t("graphs.rationale.notRecorded")}</dd>
      <dt>{t("graphs.usage.retried")}</dt><dd>{formatNumber(step.retried_attempts)}</dd>
      {cost.reservationUsd !== null && <><dt>{t("graphs.usage.reserved")}</dt><dd>{dollars(Number(cost.reservationUsd))}</dd></>}
    </dl>
    {cost.unknown && <p role="status" className="agent-graph-cost-unknown">{t("graphs.usage.unknownNotice")}</p>}
    {cost.incomplete && <p className="muted">{t("graphs.usage.partialNotice", {
      priced: formatNumber(step.cost.priced_attempts),
      total: formatNumber(step.cost.priced_attempts + step.cost.unpriced_attempts),
    })}</p>}
    {cost.notDispatched > 0 && <p className="muted">{t("graphs.usage.notDispatched", { number: formatNumber(cost.notDispatched) })}</p>}
    {rows.length ? <div className="agent-graph-attempts" role="region" tabIndex={0} aria-label={t("graphs.usage.attempts")}>
      <table>
        <thead><tr>
          <th scope="col">{t("graphs.usage.phaseHeader")}</th>
          <th scope="col">{t("graphs.usage.modelHeader")}</th>
          <th scope="col">{t("graphs.usage.tokensHeader")}</th>
          <th scope="col">{t("graphs.usage.costHeader")}</th>
          <th scope="col">{t("graphs.usage.retryHeader")}</th>
        </tr></thead>
        <tbody>{rows.map(({ attempt, retry }) => <tr key={attempt.id}>
          <th scope="row">{t(`graphs.usage.phase.${attempt.phase}`)} · {t(`graphs.usage.status.${attempt.status}`)}</th>
          <td>{attempt.response_model && attempt.response_model !== attempt.model ? `${attempt.model} → ${attempt.response_model}` : attempt.model}</td>
          <td>{tokenText(attempt.input_tokens)} / {tokenText(attempt.output_tokens)}</td>
          <td>{attemptCostText(attempt)}</td>
          <td>{retry ? t("graphs.usage.retryMark") : "—"}</td>
        </tr>)}</tbody>
      </table>
    </div> : <p className="muted">{t("graphs.usage.noAttempts")}</p>}
    {step.attempts_limited && <p className="muted" role="status">{t("graphs.usage.attemptsLimited", { length: formatNumber(step.attempts.length) })}</p>}
  </section>
}

const contextStates = {
  complete: "graphs.context.state.complete",
  partial: "graphs.context.state.partial",
  blocked: "graphs.context.state.blocked",
} as const

function contextRevisionText(item: ContextRevision) {
  return item.values.length ? `${item.facet}: ${item.values.join(", ")}` : item.facet
}

const visitStateLabels = {
  error: "graphs.traceVisit.error",
  waiting: "graphs.traceVisit.waiting",
  unfinished: "graphs.traceVisit.unfinished",
  finished: "workspace.statusCompleted",
  stopped: "workspace.statusStopped",
} as const satisfies Record<ReturnType<typeof visitState>, string>

function VisitDetail({ step, turnId, label, isFallbackLabel, state, pending, files, filesLoading, filesError, retryFiles, sessionId, models, onOpenArtifact }: {
  step: GraphStep
  turnId: string
  label: string
  isFallbackLabel: boolean
  state: ReturnType<typeof visitState>
  pending: boolean
  models: readonly ModelDescriptor[]
  files: readonly SessionFile[] | undefined
  filesLoading: boolean
  filesError: string
  retryFiles: () => void
  sessionId: string
  onOpenArtifact?: (resource: OutputResource, sessionId: string) => void
}) {
  const { t } = useI18n()
  const missingLabels: Record<string, string> = {
    node_output: t("graphs.missing.node_output"),
    inference_usage: t("graphs.missing.inference_usage"),
    cost: t("graphs.missing.cost"),
    tokens: t("graphs.missing.tokens"),
    output_digest: t("graphs.missing.output_digest"),
    conversation_ref: t("graphs.missing.conversation_ref"),
    context_manifest: t("graphs.missing.context_manifest"),
    subworkflow_terminal_receipt: t("graphs.rework.notRecorded"),
  }
  const filesById = new Map((files ?? []).map(file => [file.id, file]))
  const outputJson = step.output_data ? JSON.stringify(step.output_data, null, 2) : null
  const truncated = outputJson !== null && outputJson.length > dataCharacterLimit
  const shownOutput = outputJson === null ? null : truncated ? outputJson.slice(0, dataCharacterLimit) : outputJson
  const accepted = acceptedSelection(step, models)
  const requested = recordedModels(step).filter(model => model !== step.selection?.model)
  const answered = responseModels(step).filter(model => model !== step.selection?.model)
  const reworkStops = recordedReworkStops(step)
  const action = stepAction(step, pending)
  return <>
    <header className="agent-graph-visit-heading">
      <div>
        <h3>{isFallbackLabel ? label : `${formatNumber(step.ordinal)} · ${label}`}</h3>
        <p className="muted">{t("graphs.startedAt")}: <time dateTime={step.started_at}>{formatDate(step.started_at, { dateStyle: "medium", timeStyle: "medium" })}</time></p>
      </div>
      <Badge variant={state === "error" ? "destructive" : state === "finished" ? "secondary" : "outline"}>{t(visitStateLabels[state])}</Badge>
    </header>
    {(step.summary || step.outcome || pending) && <section className="agent-graph-step-summary" aria-label={t("graphs.visitSummary")}>
      {step.outcome && <Badge variant="outline">{step.outcome}</Badge>}
      {step.summary ? <p className="agent-graph-summary">{step.summary}</p>
        : <p className="muted">{pending ? t("graphs.visitUnsettled") : t("graphs.visitNoOutput")}</p>}
    </section>}
    {action !== "none" && <p className="agent-graph-step-actions"><strong>{t("graphRun.stepActions")}:</strong> <span>{t(action === "answer" ? "graphRun.actionAnswer" : "graphRun.actionStop")}</span></p>}
    {step.error && <section aria-label={t("graphs.visitError")}><h4>{t("graphs.visitError")}</h4><p className="error">{step.error}</p></section>}
    {reworkStops.length > 0 && <section aria-label={t("graphs.rework.stopTitle")}>
      <h4>{t("graphs.rework.stopTitle")}</h4>
      <ul className="agent-graph-missing">{reworkStops.map(({ ordinal, attempt, label, retainedAttempt }, index) =>
        <li key={`${ordinal}:${attempt}:${index}`}>
          <strong>{t("graphs.rework.stopAttempt", { item: formatNumber(ordinal + 1), attempt: formatNumber(attempt + 1) })}:</strong> {t(label)}
          {retainedAttempt !== undefined && retainedAttempt !== attempt && <>
            <br /><span className="muted">{t("graphs.rework.retainedAttempt", { attempt: formatNumber(retainedAttempt + 1) })}</span>
          </>}
        </li>)}
      </ul>
    </section>}
    <div className="agent-graph-step-sections">
      <details className="agent-graph-step-section">
        <SectionSummary>{t("graphRun.stepParameters")}</SectionSummary>
        <dl>
          <dt>{t("graphs.rationale.nodeKind")}</dt><dd>{t(nodeKindLabelKeys[step.node_kind])}{step.operation ? <> · <code>{step.operation}</code></> : null}</dd>
          {accepted && <><dt>{t("graphs.rationale.acceptedModel")}</dt><dd>{accepted.label}{accepted.effort ? ` · ${effortLabel(accepted.effort)}` : ""}</dd></>}
          {requested.length > 0 && <><dt>{t("graphs.rationale.recordedModels")}</dt><dd>{requested.join(", ")}</dd></>}
          {answered.length > 0 && <><dt>{t("graphs.rationale.responseModels")}</dt><dd>{answered.join(", ")}</dd></>}
          {step.reasoning_tokens !== null && <><dt>{t("graphs.rationale.reasoningTokens")}</dt><dd>{formatNumber(step.reasoning_tokens)}</dd></>}
          {step.plan && <>
            <dt>{t("graphs.rationale.planKind")}</dt><dd>{t(nodeKindLabelKeys[step.plan.kind])} · {step.plan.graph.id} r{formatNumber(step.plan.graph.revision)}</dd>
            <dt>{t("graphs.rationale.planItems")}</dt><dd>{formatNumber(step.plan.items)} · {t("graphs.rationale.planConcurrency")}: {formatNumber(step.plan.max_concurrency)}</dd>
            <dt>{t("graphs.rationale.planPolicy")}</dt><dd>{step.plan.on_error} · {t(`graphs.rationale.workspace.${step.plan.workspace}`)}</dd>
            <dt>{t("graphs.rationale.planDeadline")}</dt><dd>{formatDate(step.plan.deadline, { dateStyle: "medium", timeStyle: "medium" })}</dd>
          </>}
          {step.context && <><dt>{t("graphs.context.status")}</dt><dd><Badge variant="outline">{t(contextStates[step.context.status])}</Badge></dd></>}
        </dl>
        {planMissing(step) && <p className="error">{t("graphs.rationale.planMissing")}</p>}
        {step.context && (step.context.used.length > 0 || step.context.refreshed.length > 0) && <details className="agent-graph-step-more">
          <SectionSummary>{t("graphs.context.title")}</SectionSummary>
          <dl>
            <dt>{t("graphs.context.manifest")}</dt><dd><CopyValue value={step.context.manifest.artifact_id} label={t("graphs.context.manifest")} />
              <CopyValue value={step.context.manifest.digest} label={t("graphs.visitDigest")} /></dd>
            <dt>{t("graphs.context.used")}</dt><dd>{step.context.used.length
              ? <ul className="agent-graph-context-revisions">{step.context.used.map(item => <li key={item.facet}>{contextRevisionText(item)}</li>)}</ul>
              : <span className="muted">{t("graphs.context.none")}</span>}</dd>
            <dt>{t("graphs.context.refreshed")}</dt><dd>{step.context.refreshed.length
              ? <ul className="agent-graph-context-revisions">{step.context.refreshed.map(item => <li key={item.facet}>{contextRevisionText(item)}</li>)}</ul>
              : <span className="muted">{t("graphs.context.none")}</span>}</dd>
          </dl>
        </details>}
        <p className="muted agent-graph-note">{t("graphs.rationale.hypothesisBody")}</p>
      </details>
      <details className="agent-graph-step-section">
        <SectionSummary>{t("graphRun.stepOutput")}</SectionSummary>
        {shownOutput === null ? <p className="muted">{t("graphs.visitDataEmpty")}</p>
          : <pre className="agent-graph-data" tabIndex={0} aria-label={t("graphs.visitData")}><code>{shownOutput}</code></pre>}
        {truncated && <p className="muted" role="status">{t("graphs.visitDataTruncated", { length: formatNumber(dataCharacterLimit) })}</p>}
        {step.missing.length > 0 && <section aria-label={t("graphs.visitMissing")}>
          <h4>{t("graphs.visitMissing")}</h4>
          <ul className="agent-graph-missing">{step.missing.map(code => <li key={code}>{missingLabels[code] ?? <code>{code}</code>}</li>)}</ul>
        </section>}
      </details>
      <details className="agent-graph-step-section">
        <SectionSummary>{t("graphRun.usageShort")}</SectionSummary>
        <VisitUsage step={step} />
      </details>
      <details className="agent-graph-step-section">
        <SectionSummary>{t("graphs.visitArtifacts")}</SectionSummary>
        {step.artifacts.length ? <ul className="agent-graph-artifacts">{step.artifacts.map(id => {
          const file = filesById.get(id)
          const resource: OutputResource | null = file ? {
            kind: "artifact", id: file.id, name: file.name, url: `/api/files/${encodeURIComponent(file.id)}`,
            media_type: file.media_type, size: file.size,
            origin: { kind: "step-created", turnId, ordinal: step.ordinal, stepLabel: label },
          } : null
          return <li key={id}>
            {resource && onOpenArtifact
              ? <Button type="button" size="sm" variant="outline" onClick={() => onOpenArtifact(resource, sessionId)}>{t("graphs.visitArtifactOpen", { name: resource.name })}</Button>
              : resource ? <span>{resource.name}</span> : <code>{id}</code>}
            {!resource && files && <small className="muted">{t("graphs.visitArtifactUnknown", { id })}</small>}
          </li>
        })}</ul> : <p className="muted">{t("graphs.visitNoArtifacts")}</p>}
        {filesLoading && <p className="muted" role="status">{t("graphs.visitArtifactsLoading")}</p>}
        {filesError && <p className="error" role="alert">{t("graphs.visitArtifactsUnavailable")} <Button type="button" size="sm" variant="ghost" onClick={retryFiles}>{t("graphs.retryArtifacts")}</Button></p>}
        {step.wait && <WaitProgress wait={step.wait} historical={!pending && isPendingWait(step.wait)} />}
      </details>
      <details className="agent-graph-visit-technical" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphRun.visitTechnical")}</SectionSummary>
        <dl>
          <dt>{t("graphRun.nodeId")}</dt><dd><CopyValue value={step.node_id} label={t("graphRun.nodeId")} /></dd>
          <dt>{t("graphs.visitDigest")}</dt><dd>{step.output_digest ? <CopyValue value={step.output_digest} label={t("graphs.visitDigest")} /> : t("workspace.notRecorded")}</dd>
          <dt>{t("graphs.visitConversation")}</dt><dd>{step.conversation_ref ? <CopyValue value={step.conversation_ref} label={t("graphs.visitConversation")} /> : t("workspace.notRecorded")}</dd>
          {step.effect_id && <><dt>{t("graphRun.effectId")}</dt><dd><CopyValue value={step.effect_id} label={t("graphRun.effectId")} /></dd></>}
          <dt>{t("graphs.visitNext")}</dt><dd>{step.next_visit === null ? t("graphs.none") : formatNumber(step.next_visit)}</dd>
          <dt>{t("graphs.visitAttempts")}</dt><dd>{formatNumber(step.inference_requests)}</dd>
          <dt>{t("graphs.visitReservations")}</dt><dd>{t("graphs.model")}: {formatNumber(step.model_reservations)} · {t("graphs.toolCalls")}: {formatNumber(step.tool_reservations)}</dd>
          <dt>{t("graphs.visitTokens")}</dt><dd>{tokenText(step.input_tokens)} / {tokenText(step.output_tokens)}</dd>
          <dt>{t("graphs.visitCost")}</dt><dd>{step.cost_usd !== null && Number.isFinite(Number(step.cost_usd)) ? dollars(Number(step.cost_usd)) : t("graphs.usage.unknown")}</dd>
        </dl>
      </details>
    </div>
  </>
}

export function AgentGraphRun({ turnId, sessionId, linkedVisit, active, savedAnswer = false, scope, models, publications = [], onOpenArtifact, onProgress, admin = false, show, onHideFocus, openRequested, onOpenConsumed, collapseRevision, runWindow, work }: {
  turnId?: string
  sessionId: string
  linkedVisit: number | null
  active: boolean
  savedAnswer?: boolean
  scope: string
  models: readonly ModelDescriptor[]
  publications?: readonly GraphPublication[]
  onOpenArtifact?: (resource: OutputResource, sessionId: string) => void
  onProgress?: () => void
  admin?: boolean
  show: boolean
  onHideFocus: () => void
  openRequested: boolean
  onOpenConsumed: () => void
  collapseRevision: number
  /** Admitted and backend-finished turn bounds, the same fields ProductRunStatus projects. */
  runWindow: ProductRunWindow
  /** Saved activity projection for unlinked operations and linked subagents. */
  work?: TurnWorkProgress
}) {
  const { t } = useI18n()
  const viewKey = JSON.stringify([scope, sessionId, turnId])
  const snapshot = useRef<{ key: string; viewKey: string; data: RunSnapshot } | null>(null)
  const retryable = useRef(false)
  const recovery = useRef(0)
  const resource = useResource<RunSnapshot | null>(turnId ? JSON.stringify(["graph-run", scope, sessionId, turnId]) : null, async signal => {
    if (!turnId) return null
    try {
      const { data: run } = await getAgentGraphRun({ path: { turn_id: turnId }, signal })
      if (run.turn_id !== turnId) throw new Error("Graph run turn mismatch")
      const key = JSON.stringify([scope, sessionId, turnId, run.run_id])
      const previous = snapshot.current?.key === key ? snapshot.current.data : null
      const firstPending = previous?.steps.find(isUnsettledVisit)
      // Parallel branches can settle out of order. Reread their suffix in pages, not once per visit.
      const after = firstPending ? firstPending.ordinal - 1 : previous?.steps.at(-1)?.ordinal ?? 0
      const page = await readVisitHistory(turnId, run.run_id, after, signal)
      if (signal.aborted) return null
      const merged = mergeVisits(previous?.steps ?? [], page.steps)
      const data = { ...page, run, steps: merged.slice(0, pageSize * pageBudget),
        truncated: Boolean(previous?.truncated || page.truncated || merged.length > pageSize * pageBudget) }
      snapshot.current = { key, viewKey, data }
      retryable.current = false
      return data
    } catch (error) {
      if (!signal.aborted && error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        snapshot.current = null
      }
      if (!signal.aborted) retryable.current = !(error instanceof ApiError) || error.status >= 500 || [408, 429].includes(error.status)
      if (!signal.aborted && error instanceof ApiError && error.status === 404) return null
      throw error
    }
  })
  const [open, setOpen] = useState(linkedVisit !== null || openRequested)
  const previousCollapseRevision = useRef(collapseRevision)
  const [viewMode, setViewMode] = useState<"steps" | "graph">("steps")
  const [chooserNodeId, setChooserNodeId] = useState<string | null>(null)
  const [focusTarget, setFocusTarget] = useState<"limits" | "diagnostics" | "result" | `visit-${number}` | null>(null)
  const inspectorRef = useRef<HTMLElement>(null)
  const toggleRef = useRef<HTMLButtonElement>(null)
  const files = useResource<SessionFile[] | undefined>(open && sessionId ? JSON.stringify(["graph-run-files", scope, sessionId]) : null, async signal =>
    (await listSessionFiles({ path: { session_id: sessionId }, signal })).data)
  const previousActive = useRef({ turnId, sessionId, scope, active })
  useEffect(() => {
    const last = previousActive.current
    const current = { turnId, sessionId, scope, active }
    previousActive.current = current
    if (needsFinalRefresh(last, current, resource.data?.run.state)) resource.refresh()
  }, [turnId, sessionId, scope, active, resource.data, resource.refresh])
  useEffect(() => {
    if (!turnId || !active || resource.loading || resource.error || (resource.data && resource.data.run.state !== "active")) return
    const refresh = () => { if (!document.hidden) resource.refresh() }
    const interval = window.setInterval(refresh, 2000)
    document.addEventListener("visibilitychange", refresh)
    return () => { window.clearInterval(interval); document.removeEventListener("visibilitychange", refresh) }
  }, [turnId, active, resource.loading, resource.error, resource.data, resource.refresh])
  useEffect(() => {
    recovery.current = 0
  }, [viewKey])
  useEffect(() => {
    if (resource.loading) return
    if (!resource.error) { recovery.current = 0; return }
    const delay = visitRecoveryDelay(recovery.current, active, resource.loading, true, retryable.current)
    if (delay === null) return
    const timer = window.setTimeout(() => { recovery.current += 1; resource.refresh() }, delay)
    return () => window.clearTimeout(timer)
  }, [active, resource.error, resource.loading, resource.refresh])
  useEffect(() => {
    if (previousCollapseRevision.current === collapseRevision) return
    previousCollapseRevision.current = collapseRevision
    setOpen(false)
    setChooserNodeId(null)
  }, [collapseRevision])
  useEffect(() => {
    if (!turnId || linkedVisit === null) return
    setOpen(true)
    writeVisitCursor(visitStorage(), turnId, linkedVisit)
  }, [turnId, linkedVisit])
  useEffect(() => {
    if (!openRequested) return
    setOpen(true)
    onOpenConsumed()
    requestAnimationFrame(() => {
      traceElement.current?.scrollIntoView({ block: "nearest" })
      inspectorRef.current?.focus({ preventScroll: true })
    })
  }, [openRequested, onOpenConsumed])
  useEffect(() => {
    if (!open || focusTarget === null) return
    const container = inspectorRef.current
    const target = container?.querySelector<HTMLElement>(`[data-run-focus="${focusTarget}"]`)
      ?? toggleRef.current
    for (let layer = target?.parentElement; layer && layer !== container; layer = layer.parentElement) {
      if (layer instanceof HTMLDetailsElement) layer.open = true
    }
    target?.focus()
    setFocusTarget(null)
  }, [open, focusTarget])
  const data = resource.data ?? (resource.error && retryable.current && snapshot.current?.viewKey === viewKey
    ? snapshot.current.data : undefined)
  const run = data?.run
  const steps = data?.steps ?? []
  const traceElement = useRef<HTMLElement>(null)
  useLayoutEffect(() => {
    const element = traceElement.current
    if (!element || !onProgress || open) return
    // The run arrives after the messages. Follow it only while the reader is at the end.
    const observer = new ResizeObserver(onProgress)
    observer.observe(element)
    return () => observer.disconnect()
  }, [Boolean(run), open, onProgress])
  const selectedOrdinal = useMemo(() => {
    if (!turnId || !run) return null
    const cursor = linkedVisit ?? readVisitCursor(visitStorage(), turnId)
    const restored = cursor > 0 ? { turnId, ordinal: cursor } : null
    return resolveVisitSelection(steps, restored, turnId, run.visit)
  }, [turnId, run?.visit, steps, linkedVisit])
  const selectedStep = selectedOrdinal === null ? undefined : steps.find(item => item.ordinal === selectedOrdinal)
  const visitCounts = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const item of steps) if (!item.delegated) counts[item.node_id] = (counts[item.node_id] ?? 0) + 1
    return counts
  }, [steps])
  function selectVisit(ordinal: number) {
    if (!turnId) return
    const next = { turnId, ordinal }
    setOpen(true)
    history.replaceState(history.state, "", `${location.pathname}${withStepSelection(location.search, next)}${location.hash}`)
    // replaceState emits no popstate. The disclosure must see the selection before the next click.
    window.dispatchEvent(new Event(stepLinkChanged))
  }
  const loadFailure = resource.error && <p role="alert" className="error">{t("graphs.visitsError")} <Button variant="ghost" size="sm" onClick={() => { recovery.current = 0; resource.refresh() }}>{t("graphs.retryVisits")}</Button></p>
  if (loadFailure && !data) return <div hidden={!show}>{loadFailure}</div>
  if (!data || !run) return !resource.loading ? <p hidden={!show} className="agent-graph-trace">{t("graphs.traceUnknown")}</p> : null
  const publication = publications.find(item => item.graph.id === run.graph.id && item.graph.revision === run.graph.revision)
  const stepFormats = {
    step: (ordinal: number) => t("graphRun.fallbackStepName", { number: formatNumber(ordinal) }),
    delegated: (ordinal: number) => t("graphRun.fallbackDelegatedStepName", { number: formatNumber(ordinal) }),
  }
  const visitInfo = (step: GraphStep) => readableStepLabel(step, publication, stepFormats)
  const visitLabel = (step: GraphStep) => visitInfo(step).label
  const activeView: "steps" | "graph" = viewMode === "graph" && publication ? "graph" : "steps"
  const chooserVisits = chooserNodeId ? nodeVisitSelection(steps, chooserNodeId) : null
  const chooserNodeLabel = chooserNodeId
    ? publication?.definition.nodes.find(node => node.id === chooserNodeId)?.label?.trim() || chooserNodeId
    : ""
  const cursor = steps.find(step => step.ordinal === run.visit)
  const working = (step: GraphStep) => active && run.state === "active" && isUnsettledVisit(step)
  const coverageLabels: Record<string, string> = {
    agent_graph_visits: t("graphs.coverage.agent_graph_visits"),
    agent_graph_reservations: t("graphs.coverage.agent_graph_reservations"),
    inference_usage_by_visit: t("graphs.coverage.inference_usage_by_visit"),
    inference_usage_attempts: t("graphs.coverage.inference_usage_attempts"),
    product_inference_reservations: t("graphs.coverage.product_inference_reservations"),
    typed_node_outputs: t("graphs.coverage.typed_node_outputs"),
  }
  const gapLabels: Record<string, string> = {
    effect_to_visit_not_recorded: t("graphs.gap.effect_to_visit_not_recorded"),
    prompts_and_reasoning_not_returned: t("graphs.gap.prompts_and_reasoning_not_returned"),
    attempt_phase_not_recorded: t("graphs.gap.attempt_phase_not_recorded"),
    tool_charges_not_recorded: t("graphs.gap.tool_charges_not_recorded"),
    compute_charges_not_recorded: t("graphs.gap.compute_charges_not_recorded"),
  }
  const runUsage = runUsageView(data.usage)
  const nodeModelLabel = (node: GraphPublication["definition"]["nodes"][number]) => node.kind === "decision" ? node.selection.model : "selection" in node && node.selection
    ? (models.find(model => model.alias === node.selection?.model)?.label ?? node.selection.model)
    : t(nodeKindLabelKeys[node.kind])
  const timing = runWindowTiming(runWindow, run.state === "active")
  const action = nextRunAction(run, steps)
  const activeStep = currentRunStep(run, steps)
  const actionLabel = !action ? null : action.kind === "current" ? t("graphRun.openCurrent")
    : action.kind === "latest" ? t("graphRun.openLatest")
      : action.kind === "result" ? t(run.result?.state === "satisfied" ? "graphRun.reviewResult" : "graphRun.reviewResultIssues")
        : action.kind === "limits" ? t("graphRun.reviewLimits") : t("graphRun.reviewDiagnostics")
  const runModel = run.selection
    ? `${models.find(model => model.alias === run.selection?.model)?.label ?? run.selection.model}${run.selection.effort ? ` · ${effortLabel(run.selection.effort)}` : ""}`
    : null
  const resultVariant = run.result?.state === "satisfied" ? "default" : run.result?.state === "failed" ? "destructive" : "secondary"
  function runAction() {
    if (!action) return
     if ("ordinal" in action) {
      selectVisit(action.ordinal)
      setFocusTarget(`visit-${action.ordinal}`)
      return
    }
    setOpen(true)
    setFocusTarget(action.kind === "limits" ? "limits" : action.kind === "result" ? "result" : "diagnostics")
  }
  function closeInspector() {
    setOpen(false)
    setChooserNodeId(null)
    if (!show) onHideFocus()
    else toggleRef.current?.focus({ preventScroll: true })
  }
  function handleTopologySelect(nodeId: string) {
    const selection = nodeVisitSelection(steps, nodeId)
    if (selection.kind === "unvisited") return
    if (selection.kind === "single") {
      setChooserNodeId(null)
      selectVisit(selection.ordinal)
      return
    }
    setChooserNodeId(previous => previous === nodeId ? null : nodeId)
  }
  return <section ref={traceElement} hidden={!show} className="agent-graph-trace" aria-label={t("graphs.traceTitle")}
    onKeyDown={event => {
      if (chooserNodeId) {
        closeLayerOnEscape(event, () => {
          const targetId = chooserNodeId
          setChooserNodeId(null)
          inspectorRef.current?.querySelector<HTMLButtonElement>(`[data-node-id="${CSS.escape(targetId)}"]`)?.focus({ preventScroll: true })
        })
        return
      }
      if (open) closeLayerOnEscape(event, closeInspector)
    }}>
    {loadFailure}
    <div className="agent-graph-now" data-state={run.state}>
      <div className="agent-graph-now-copy">
        <div className="agent-graph-now-kicker">
          <span className="agent-graph-now-state">{t(`graphs.state.${run.state}`)}</span>
        </div>
        <div className="agent-graph-now-step" aria-label={run.state === "active" && activeStep
          ? `${t("graphRun.currentStep", { number: formatNumber(activeStep.ordinal) })}: ${visitLabel(activeStep)}` : undefined}>
          {run.state === "active"
            ? activeStep
              ? <><span className="agent-graph-now-ordinal" aria-hidden="true">{formatNumber(activeStep.ordinal)}</span><span>{visitLabel(activeStep)}</span></>
              : t("graphRun.waitingFirstStep")
            : run.result
              ? <><span>{t("graphRun.resultShort")}</span><Badge variant={resultVariant}>{t(`graphs.resultState.${run.result.state}`)}</Badge></>
              : t("graphRun.resultNotRecorded")}
        </div>
        <div className="agent-graph-now-meta">
          {timing.startedAt && <time dateTime={timing.startedAt}>{formatDate(timing.startedAt, { dateStyle: "short", timeStyle: "short" })}</time>}
          {timing.durationMs !== null && <span>{formatDuration(timing.durationMs)}</span>}
          {runModel && <span>{runModel}</span>}
          {runUsage.knownUsd !== null
            ? <span title={runUsage.pending > 0 || runUsage.unpriced > 0 ? t("graphRun.costPartialHint") : undefined}>
                {dollars(Number(runUsage.knownUsd))}{runUsage.pending > 0 || runUsage.unpriced > 0 ? "+" : ""}
              </span>
            : runUsage.attempts > 0 && <span>{t("graphRun.attemptsShort", { count: formatNumber(runUsage.attempts) })}</span>}
        </div>
      </div>
      <div className="agent-graph-now-actions">
        {action && actionLabel && <Button type="button" size="sm" onClick={runAction}>{actionLabel}</Button>}
        <Button ref={toggleRef} type="button" size="sm" variant="outline" aria-expanded={open}
          onClick={() => open ? closeInspector() : setOpen(true)}>
          {t(open ? "graphRun.closeDetails" : "graphRun.openDetails")} <span className="agent-graph-details-hint">{formatNumber(steps.length)}</span>
        </Button>
      </div>
    </div>
    {open && <section ref={inspectorRef} tabIndex={-1} className="agent-graph-inspector agent-graph-run" aria-label={t("graphs.visitInspector")}>
      {publication && <div className="agent-graph-view-tabs" role="tablist" aria-label={t("graphRun.viewMode")}>
        <Button type="button" role="tab" size="sm" variant={activeView === "steps" ? "secondary" : "ghost"}
          aria-selected={activeView === "steps"} onClick={() => { setViewMode("steps"); setChooserNodeId(null) }}>
          {t("graphRun.viewSteps")} <span className="agent-graph-details-hint">{formatNumber(steps.length)}</span>
        </Button>
        <Button type="button" role="tab" size="sm" variant={activeView === "graph" ? "secondary" : "ghost"}
          aria-selected={activeView === "graph"} onClick={() => setViewMode("graph")}>
          {t("graphRun.viewGraph")}
        </Button>
      </div>}
      <AgentGraphTimeline steps={steps} work={work} turnId={turnId ?? run.turn_id} runWindow={runWindow}
        open={run.state === "active"} selectedOrdinal={selectedOrdinal} labelFor={visitLabel}
        onSelect={ordinal => { selectVisit(ordinal); setFocusTarget(`visit-${ordinal}`) }} />
      {activeView === "steps" && steps.length > 0 && <nav className="agent-graph-stepper" aria-label={t("graphRun.steps")}>
        <ol>{steps.map(item => {
          const chosen = item.ordinal === selectedOrdinal
           const state = visitState(item, run.state)
          return <li key={item.ordinal}><Button type="button" variant={chosen ? "secondary" : "ghost"}
            className="agent-graph-step" aria-current={chosen ? "step" : undefined}
            data-run-focus={`visit-${item.ordinal}`}
            aria-label={t("graphs.openVisit", { number: formatNumber(item.ordinal), node: visitLabel(item) })}
            onClick={() => selectVisit(item.ordinal)}>
            <span className="agent-graph-step-ordinal">{formatNumber(item.ordinal)}</span>
            <span className="agent-graph-step-label">{visitLabel(item)}</span>
             <span className="agent-graph-step-state">{t(visitStateLabels[state])}</span>
          </Button></li>
        })}</ol>
      </nav>}
      {activeView === "graph" && publication && <div className="agent-graph-scheme">
        <AgentGraphTopology
          nodes={publication.definition.nodes.map(item => ({ id: item.id, label: item.label, modelLabel: nodeModelLabel(item), kind: item.kind }))}
          edges={publication.definition.edges.map(edge => ({ id: edge.id, source: edge.source_node_id, target: edge.target_node_id, label: edge.on_outcome }))}
          entry={publication.definition.entry_node_id} selected={selectedStep?.delegated ? undefined : selectedStep?.node_id}
          active={run.state === "active" && !cursor?.delegated ? run.node_id : undefined} visits={visitCounts}
          onSelect={handleTopologySelect} />
        {chooserVisits?.kind === "multiple" && <section className="agent-graph-visit-chooser"
          aria-label={t("graphRun.visitChooserTitle", { node: chooserNodeLabel })}>
          <div className="agent-graph-visit-chooser-head">
            <strong>{t("graphRun.visitChooserTitle", { node: chooserNodeLabel })}</strong>
            <span className="muted">{t("graphRun.visitChooserHint")}</span>
            <Button type="button" size="xs" variant="ghost" aria-label={t("graphRun.visitChooserClose")}
              onClick={() => setChooserNodeId(null)}>×</Button>
          </div>
          <ol className="agent-graph-visit-chooser-list">{chooserVisits.visits.map(item => {
            const isCurrent = item.ordinal === selectedOrdinal
            const state = visitState(item, run.state)
            return <li key={item.ordinal}><Button type="button" size="sm"
              variant={isCurrent ? "secondary" : "outline"} aria-current={isCurrent ? "step" : undefined}
              onClick={() => { selectVisit(item.ordinal); setChooserNodeId(null) }}>
              <span>#{formatNumber(item.ordinal)}</span>
              <span>{t(visitStateLabels[state])}</span>
              <time dateTime={item.started_at}>{formatDate(item.started_at, { timeStyle: "short" })}</time>
              {isCurrent && <Badge variant="default">{t("graphRun.visitChooserCurrent")}</Badge>}
            </Button></li>
          })}</ol>
        </section>}
      </div>}
      {run.result && <section className="agent-graph-result-inline" aria-label={t("graphRun.result")}>
        <ResultReasons result={run.result} />
      </section>}
      <div className="agent-graph-visit-detail">
        {selectedStep ? (() => {
          const info = visitInfo(selectedStep)
          return <VisitDetail turnId={turnId ?? run.turn_id} label={info.label} isFallbackLabel={info.isFallback}
             step={selectedStep} state={visitState(selectedStep, run.state)} pending={working(selectedStep)}
            files={files.data} filesLoading={files.loading} filesError={files.error} retryFiles={files.refresh}
            sessionId={sessionId} models={models} onOpenArtifact={onOpenArtifact} />
        })() : <p className="muted">{t("graphs.visitNoSteps")}</p>}
      </div>
       <details className="agent-graph-service" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphRun.service")}</SectionSummary>
        <div className="agent-graph-service-body">
          <dl className="agent-graph-run-facts">
            <dt>{t("graphs.nodeVisit")}</dt><dd>{formatNumber(run.visit)}</dd>
            <dt>{t("graphs.transitions")}</dt><dd>{formatNumber(run.transitions)}</dd>
            <dt>{t("graphs.model")}</dt><dd>{run.selection ? ((models.find(model => model.alias === run.selection?.model)?.label ?? run.selection.model) + (run.selection.effort ? ` · ${effortLabel(run.selection.effort)}` : "")) : t("graphs.noModel")}</dd>
            <dt>{t("graphs.modelSteps")}</dt><dd>{formatNumber(run.model_steps)}</dd>
            <dt>{t("graphs.inferenceRequests")}</dt><dd>{formatNumber(run.inference_requests)}</dd>
            <dt>{t("graphs.toolCalls")}</dt><dd>{formatNumber(run.tool_calls)}</dd>
            <dt>{t("graphs.deadline")}</dt><dd>{formatDate(run.deadline, { dateStyle: "short", timeStyle: "short" })}</dd>
            <dt>{t("graphs.callableTools")}</dt><dd>{run.tools.length ? run.tools.map(tool => tool.kind === "builtin" ? tool.name : tool.operation).join(", ") : t("graphs.none")}</dd>
          </dl>
          <details className="agent-graph-run-diagnostics" onKeyDown={closeDetailsOnEscape}>
            <SectionSummary focusKey="diagnostics">{t("graphRun.diagnostics")}</SectionSummary>
            <dl>
              <dt>{t("graphRun.runId")}</dt><dd><CopyValue value={run.run_id} label={t("graphRun.runId")} /></dd>
              {turnId && <><dt>{t("graphRun.turnId")}</dt><dd><CopyValue value={turnId} label={t("graphRun.turnId")} /></dd></>}
              <dt>{t("graphRun.graphRef")}</dt><dd><CopyValue value={`${run.graph.id} r${run.graph.revision}`} label={t("graphRun.graphRef")} /></dd>
              <dt>{t("graphs.admittedManifest")}</dt><dd><CopyValue value={run.manifest_digest} label={t("graphs.admittedManifest")} /></dd>
            </dl>
          </details>
          <section className="agent-graph-run-limits" aria-label={t("graphs.limits.title")}>
            <h4 tabIndex={-1} data-run-focus="limits">{t("graphs.limits.title")}</h4>
            <div className="agent-graph-limits" role="region" tabIndex={0} aria-label={t("graphs.limits.title")}>
              <table>
                <thead><tr>
                  <th scope="col">{t("graphs.limits.header")}</th>
                  <th scope="col">{t("graphs.limits.limit")}</th>
                  <th scope="col">{t("graphs.limits.used")}</th>
                  <th scope="col">{t("graphs.limits.remaining")}</th>
                  <th scope="col">{t("graphs.limits.stateHeader")}</th>
                </tr></thead>
                <tbody>{limitRows(run).map(item => <tr key={item.name}>
                  <th scope="row">{t(`graphs.limits.name.${item.name}`)}</th>
                  <td>{item.limit === null ? t("graphs.limits.none") : item.unit === "seconds"
                    ? t("graphs.limits.seconds", { value: formatNumber(item.limit) })
                    : formatNumber(item.limit)}</td>
                  <td>{item.used === null ? t("graphs.limits.none") : item.unit === "seconds"
                    ? t("graphs.limits.seconds", { value: formatNumber(item.used) })
                    : formatNumber(item.used)}</td>
                  <td>{item.remaining === null ? t("graphs.limits.none") : item.unit === "seconds"
                    ? t("graphs.limits.seconds", { value: formatNumber(item.remaining) })
                    : formatNumber(item.remaining)}</td>
                  <td>{t(`graphs.limits.state.${item.state}`)}</td>
                </tr>)}</tbody>
              </table>
            </div>
            {run.exhaustion_reason && <p role="status">{t("graphs.limits.refused", {
              name: t(`graphs.limits.name.${run.exhaustion_reason}`),
            })}</p>}
          </section>
          {run.result && <ResultTechnical result={run.result} />}
          <section className="agent-graph-coverage" aria-label={t("graphs.visitCoverage")}>
            <h4>{t("graphs.usage.run")}</h4>
            <dl className="agent-graph-run-usage">
              <dt>{t("graphs.usage.attempts")}</dt><dd>{formatNumber(runUsage.attempts)}</dd>
              <dt>{t("graphs.usage.knownSubtotal")}</dt>
              <dd>{runUsage.knownUsd === null ? t("graphs.usage.unknown") : dollars(Number(runUsage.knownUsd))}</dd>
              <dt>{t("graphs.usage.unpriced")}</dt><dd>{formatNumber(runUsage.unpriced)}</dd>
              <dt>{t("graphs.usage.visits")}</dt>
              <dd>{t("graphs.usage.visitCounts", {
                repeated: formatNumber(runUsage.repeatedVisits), delegated: formatNumber(runUsage.delegatedVisits),
              })}</dd>
            </dl>
            {runUsage.unavailable.map(charge => <p className="muted" key={charge.kind}>{charge.kind === "tool"
              ? t("graphs.usage.unavailable.tool", { number: charge.count === null ? t("graphs.usage.unknown") : formatNumber(charge.count) })
              : t("graphs.usage.unavailable.computer")}</p>)}
            <h4>{t("graphs.visitCoverage")}</h4>
            <ul>{data.coverage.map(code => <li key={code}>{coverageLabels[code] ?? code}</li>)}</ul>
            <h4>{t("graphs.visitGaps")}</h4>
            <ul>{data.gaps.map(code => <li key={code}>{gapLabels[code] ?? code}</li>)}</ul>
            {data.truncated && <p role="status">{t("graphs.visitHistoryTruncated", { length: formatNumber(pageSize * pageBudget) })}</p>}
          </section>
        </div>
      </details>
      {admin && <a href={`#settings/agent-graphs/${run.graph.id}/revisions/${run.graph.revision}`}>{t("graphs.openSettings")}</a>}
    </section>}
  </section>
}
