import React, { useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react"
import { ChevronLeft, ChevronRight, Copy } from "lucide-react"
import { ActionGroup, Button, TableCell, TableHead, TableRow } from "@/components/ui"
import { Badge } from "@/components/ui/badge"
import { Card } from "@/components/ui/card"
import {
  getAgentGraphRun, getAgentGraphSteps, listSessionFiles,
  type ContextRevision, type GraphPublication, type GraphRunStatus, type GraphStep,
  type GraphUsageAttribution, type GraphWaitProgress, type ModelDescriptor, type ResultReason, type SessionFile,
  type TurnWorkProgress,
} from "./generated/api"
import { ApiError } from "./api"
import { useResource } from "./settings-state"
import { closeDetailsOnEscape, closeLayerOnEscape } from "./disclosure"
import { useI18n, formatDate, formatNumber, type catalogs } from "./i18n"
import { effortLabel } from "./model-selection"
import { UsdAmount } from "./usd-amount"
import { nodeKindLabelKeys } from "./agent-graph-fields-model"
import { automationSourceLabel } from "./automation-helpers.js"
import { ProductRecordTable } from "./product-list"
import { acceptedSelection, planMissing, recordedModels, recordedReworkStops, responseModels } from "./agent-graph-rationale"
import { attemptCost, attemptRows, costView, limitRows, runUsageView } from "./agent-graph-usage"
import { AgentGraphTopology } from "./agent-graph-topology"
import {
  isPendingWait, isRetryableVisitError, isRunningVisit, isUnsettledVisit, mergeVisits, needsFinalRefresh, parseStepSelection, readVisitCursor, resolveVisitSelection, visitRecoveryDelay,
  visitCursorKey, visitState, withStepSelection, writeVisitCursor,
  type GraphStepSelection,
} from "./agent-graph-step-state"
import {
  currentRunStep, nextRunAction, nodeVisitSelection, outputPages, readableStepLabel, stepAction, type VisitLabel,
} from "./agent-graph-run-presentation"
import { connectorAttemptCopy, graphRunWindow, visitActivity, visitTiming, type VisitActivity } from "./agent-graph-timeline-model"
import type { WorkProgress } from "./use-work-progress"
import { AgentGraphTimeline, ConnectorAttemptDetails } from "./agent-graph-timeline"
import { RunPath, visitStateLabels } from "./agent-graph-run-path"
import { StepInputs } from "./agent-graph-step-settings"
import { downloadBlob } from "./file-links"
import { PageControls } from "./page-controls"
import type { OutputResource } from "./workspace-types"
import "./agent-graph-run.css"

const pageSize = 100
const pageBudget = 20

function VisitOutput({ output, ordinal }: { output: NonNullable<GraphStep["output_data"]>; ordinal: number }) {
  const { t } = useI18n()
  const json = useMemo(() => JSON.stringify(output, null, 2), [output])
  const pages = useMemo(() => outputPages(json), [json])
  const [page, setPage] = useState(0)
  return <>
    <pre key={page} className="agent-graph-data" tabIndex={0} aria-label={t("graphs.visitData")}><code>{pages[page]}</code></pre>
    <ActionGroup align="start" className="agent-graph-output-actions">
      {pages.length > 1 && <PageControls
        status={t("common.partCount", { page: formatNumber(page + 1), total: formatNumber(pages.length) })}
        previous={page > 0 ? page - 1 : null} next={page + 1 < pages.length ? page + 1 : null} onChange={setPage} />}
      <Button type="button" variant="outline"
        onClick={() => downloadBlob(new Blob([json], { type: "application/json;charset=utf-8" }), `taskonaut-step-${ordinal}.json`)}>{t("graphs.outputDownload")}</Button>
    </ActionGroup>
  </>
}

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
  if (url !== `${location.pathname}${location.search}${location.hash}`) {
    history.pushState(history.state, "", url)
    window.dispatchEvent(new Event(stepLinkChanged))
  }
  requestOpenRunInspector(turnId)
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

class VisitIdentityMismatch extends Error {}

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
    if (data.turn_id !== turnId || data.run_id !== runId) throw new VisitIdentityMismatch()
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

type MessageKey = keyof typeof catalogs.en
const resultReasonKeys = new Map<string, MessageKey>([
  ["input_missing", "graphRun.resultReason.input_missing"],
  ["input_type", "graphRun.resultReason.input_type"],
  ["output_missing", "graphRun.resultReason.output_missing"],
  ["output_type", "graphRun.resultReason.output_type"],
  ["artifact_unavailable", "graphRun.resultReason.artifact_unavailable"],
  ["artifact_foreign", "graphRun.resultReason.artifact_foreign"],
  ["artifact_stale", "graphRun.resultReason.artifact_stale"],
  ["artifact_missing", "graphRun.resultReason.artifact_missing"],
  ["artifact_mismatch", "graphRun.resultReason.artifact_mismatch"],
  ["acceptance_corrupt", "graphRun.resultReason.acceptance_corrupt"],
  ["source_missing", "graphRun.resultReason.source_missing"],
  ["source_foreign", "graphRun.resultReason.source_foreign"],
  ["source_stale", "graphRun.resultReason.source_stale"],
  ["target_missing", "graphRun.resultReason.target_missing"],
  ["target_foreign", "graphRun.resultReason.target_foreign"],
  ["target_stale", "graphRun.resultReason.target_stale"],
  ["target_unaccepted", "graphRun.resultReason.target_unaccepted"],
  ["acceptance_missing", "graphRun.resultReason.acceptance_missing"],
  ["acceptance_foreign", "graphRun.resultReason.acceptance_foreign"],
  ["acceptance_stale", "graphRun.resultReason.acceptance_stale"],
  ["acceptance_not_accepted", "graphRun.resultReason.acceptance_not_accepted"],
  ["assertion_not_executed", "graphRun.resultReason.assertion_not_executed"],
  ["assertion_corrupt", "graphRun.resultReason.assertion_corrupt"],
  ["assertion_stale", "graphRun.resultReason.assertion_stale"],
  ["assertion_mismatch", "graphRun.resultReason.assertion_mismatch"],
  ["browser_refusal", "graphRun.resultReason.browser_refusal"],
  ["assertion_origin", "graphRun.resultReason.assertion_origin"],
  ["assertion_target", "graphRun.resultReason.assertion_target"],
  ["assertion_viewport", "graphRun.resultReason.assertion_viewport"],
  ["browser_artifact_missing", "graphRun.resultReason.browser_artifact_missing"],
  ["browser_artifact_mismatch", "graphRun.resultReason.browser_artifact_mismatch"],
  ["assertion_failed", "graphRun.resultReason.assertion_failed"],
  ["predicate_missing", "graphRun.resultReason.predicate_missing"],
  ["predicate_error", "graphRun.resultReason.predicate_error"],
  ["predicate_false", "graphRun.resultReason.predicate_false"],
])
const resultReasonRequirementKeys = new Map<ResultReason["requirement"], MessageKey>([
  ["input", "graphRun.resultReasonFallback.input"],
  ["output", "graphRun.resultReasonFallback.output"],
  ["artifact", "graphRun.resultReasonFallback.artifact"],
  ["evidence", "graphRun.resultReasonFallback.evidence"],
  ["predicate", "graphRun.resultReasonFallback.predicate"],
])

function resultReasonKey(reason: Pick<ResultReason, "code" | "requirement">): MessageKey {
  return resultReasonKeys.get(reason.code)
    ?? resultReasonRequirementKeys.get(reason.requirement)
    ?? "graphRun.resultReasonFallback.other"
}

export function ResultReasons({ result }: { result: Pick<NonNullable<GraphRunStatus["result"]>, "reasons" | "state"> }) {
  const { t } = useI18n()
  return <section className="agent-graph-result-reasons" aria-label={t("graphs.resultReasons")}>
    <h4>{t("graphs.resultReasons")}</h4>
    {result.reasons.length ? <ul>{result.reasons.map((reason, index) => <li key={`${reason.requirement}:${reason.code}:${index}`}>
       <strong>{t(`graphs.resultRequirement.${reason.requirement}`)}</strong>
      <p>{t(resultReasonKey(reason))}</p>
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
  return <Card inset asChild><details className="agent-graph-result-technical" onKeyDown={closeDetailsOnEscape}>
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
  </details></Card>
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
    {events.length ? <ProductRecordTable className="agent-graph-events" label={t("graphs.externalEvents")} headings={[
      t("graphs.externalEventState"), t("graphs.externalEventName"), ...(hasAction ? [t("graphs.externalEventAction")] : []),
      t("graphs.externalEventItem"), t("graphs.externalVersion"), t("graphs.externalEventReceived"), t("graphs.externalEventReason"),
    ]}>
      {events.map((receipt, index) => {
        const accepted = receipt.status === "accepted"
        return <TableRow key={`${receipt.received_at}:${receipt.item ?? ""}:${index}`}>
          <TableHead scope="row"><Badge variant={accepted ? "default" : "destructive"}>
            {t(accepted ? "graphs.externalEventAccepted" : "graphs.externalEventRejected")}
          </Badge></TableHead>
          <TableCell>{automationSourceLabel(receipt.provider)} · <code>{receipt.event}</code></TableCell>
          {hasAction && <TableCell>{receipt.action || t("graphs.none")}</TableCell>}
          <TableCell>{receipt.item ? <code>{receipt.item}</code> : t("graphs.none")}</TableCell>
          <TableCell>{receipt.version ? <code>{receipt.version}</code> : t("graphs.none")}</TableCell>
          <TableCell>{formatDate(receipt.received_at, { dateStyle: "medium", timeStyle: "medium" })}</TableCell>
          <TableCell>{receipt.reason || t("graphs.none")}</TableCell>
        </TableRow>
      })}
    </ProductRecordTable> : <p className="muted">{t("graphs.externalNoEvents")}</p>}
  </section>
}

function WaitProgress({ wait, historical }: { wait: GraphWaitProgress; historical: boolean }) {
  const { t } = useI18n()
  return <Card asChild><section className="agent-graph-wait" aria-label={t("graphs.waitProgress")}>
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
  </section></Card>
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
    return value === null ? t("graphs.usage.notReported") : <UsdAmount value={value} />
  }
  return <section aria-label={t("graphs.usage.title")}>
    <dl>
      <dt>{t("graphs.usage.knownSubtotal")}</dt>
      <dd>{cost.knownUsd === null ? t("graphs.usage.unknown") : <UsdAmount value={cost.knownUsd} />}</dd>
      <dt>{t("graphs.usage.stateHeader")}</dt><dd>{t(`graphs.usage.state.${cost.state}`)}</dd>
      <dt>{t("graphs.usage.lastUpdate")}</dt>
      <dd>{step.updated_at ? formatDate(step.updated_at, { dateStyle: "medium", timeStyle: "medium" }) : t("graphs.rationale.notRecorded")}</dd>
      <dt>{t("graphs.usage.retried")}</dt><dd>{formatNumber(step.retried_attempts)}</dd>
      {cost.reservationUsd !== null && <><dt>{t("graphs.usage.reserved")}</dt><dd><UsdAmount value={cost.reservationUsd} /></dd></>}
    </dl>
    {cost.unknown && <p role="status" className="agent-graph-cost-unknown">{t("graphs.usage.unknownNotice")}</p>}
    {cost.incomplete && <p className="muted">{t("graphs.usage.partialNotice", {
      priced: formatNumber(step.cost.priced_attempts),
      total: formatNumber(step.cost.priced_attempts + step.cost.unpriced_attempts),
    })}</p>}
    {cost.notDispatched > 0 && <p className="muted">{t("graphs.usage.notDispatched", { number: formatNumber(cost.notDispatched) })}</p>}
    {rows.length ? <ProductRecordTable className="agent-graph-attempts" label={t("graphs.usage.attempts")} headings={[
      t("graphs.usage.phaseHeader"), t("graphs.usage.modelHeader"), t("graphs.usage.tokensHeader"),
      t("graphs.usage.costHeader"), t("graphs.usage.retryHeader"),
    ]}>
      {rows.map(({ attempt, retry }) => <TableRow key={attempt.id}>
        <TableHead scope="row">{t(`graphs.usage.phase.${attempt.phase}`)} · {t(`graphs.usage.status.${attempt.status}`)}</TableHead>
        <TableCell>{attempt.response_model && attempt.response_model !== attempt.model ? `${attempt.model} → ${attempt.response_model}` : attempt.model}</TableCell>
        <TableCell>{tokenText(attempt.input_tokens)} / {tokenText(attempt.output_tokens)}</TableCell>
        <TableCell>{attemptCostText(attempt)}</TableCell>
        <TableCell>{retry ? t("graphs.usage.retryMark") : "—"}</TableCell>
      </TableRow>)}
    </ProductRecordTable> : <p className="muted">{t("graphs.usage.noAttempts")}</p>}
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

function VisitDetail({ step, turnId, label, pending, files, filesLoading, filesError, retryFiles, sessionId, models, onOpenArtifact,
  publication, steps, activity, toolsLimited, children, next, onSelect }: {
  step: GraphStep
  turnId: string
  label: string
  steps: GraphStep[]
  pending: boolean
  publication?: GraphPublication
  activity: VisitActivity
  toolsLimited?: TurnWorkProgress["tools_limited"]
  children: React.ReactNode
  next?: { ordinal: number; label: string }
  onSelect: (ordinal: number) => void
  models: readonly ModelDescriptor[]
  files: readonly SessionFile[] | undefined
  filesLoading: boolean
  filesError: string
  retryFiles: () => void
  sessionId: string
  onOpenArtifact?: (resource: OutputResource, sessionId: string) => void
}) {
  const { t, locale } = useI18n()
  const connectorCopy = connectorAttemptCopy(locale)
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
  const accepted = acceptedSelection(step, models)
  const requested = recordedModels(step).filter(model => model !== step.selection?.model)
  const answered = responseModels(step).filter(model => model !== step.selection?.model)
  const reworkStops = recordedReworkStops(step)
  const node = step.delegated ? undefined : publication?.definition.nodes.find(item => item.id === step.node_id)
  const { start, end, inconsistent } = visitTiming(step)
  const modelStep = Boolean(accepted || step.inference_requests || step.node_kind === "agent" || step.node_kind === "decision")
  const hasInputs = Object.keys(step.handoffs).length > 0 || (node && Object.keys(node.inputs).length > 0)
  const hasOutput = step.output_data != null
  const hasUsage = modelStep || step.cost.known_usd !== null || step.cost.reservation_usd !== null
  const action = stepAction(step, pending)
  const parent = step.branch && steps.find(item => item.ordinal === step.branch?.parent_visit)
  return <>
    {step.error && <p className="error">{step.error}</p>}
    {!step.wait && step.summary && <p className="agent-graph-summary">{step.summary}</p>}
    <div className="run-step-facts">
      {!step.wait && <span>{t(nodeKindLabelKeys[step.node_kind])}{step.operation && <> · <code>{step.operation}</code></>}</span>}
      {accepted && <span>{accepted.label}{accepted.effort && ` · ${effortLabel(accepted.effort)}`}</span>}
      {requested.length > 0 && <span>{t("graphs.rationale.recordedModels")}: {requested.join(", ")}</span>}
      {answered.length > 0 && <span>{t("graphs.rationale.responseModels")}: {answered.join(", ")}</span>}
      {step.started_at && start !== null && <span>{t("graphs.startedAt")}: <time dateTime={step.started_at}>{formatDate(start, { timeStyle: "medium" })}</time></span>}
      {inconsistent ? <span>{t("graphRun.timelineEndBeforeStart")}</span>
        : end === null && !pending && <span>{t("graphRun.timelineEndUnknown")}</span>}
      {modelStep && <span>{t("graphs.visitAttempts")}: {step.missing.includes("inference_usage")
        ? t("workspace.notRecorded") : formatNumber(step.inference_requests)}</span>}
      {(step.input_tokens != null || step.output_tokens != null) && <span>{t("graphs.visitTokens")}: {tokenText(step.input_tokens)} / {tokenText(step.output_tokens)}
        {step.missing.includes("tokens") && ` (${t("graphs.usage.state.partial")})`}</span>}
      {step.reasoning_tokens !== null && <span>{t("graphs.rationale.reasoningTokens")}: {formatNumber(step.reasoning_tokens)}</span>}
      {activity.tools.length > 0 && <span>{t(toolsLimited ? "graphRun.recentCalls" : "graphRun.recordedCalls")}: {formatNumber(activity.tools.length)}</span>}
      {modelStep && !activity.tools.length && toolsLimited === false && <span>{t("graphRun.noLinkedTools")}</span>}
      {step.connector_attempts?.length ? <span>{connectorCopy.title}: {formatNumber(step.connector_attempts.length)}</span> : null}
      {step.cost.state === "partial" && <span>{t("graphRun.costPartialHint")}</span>}
    </div>
    {action !== "none" && <p className="muted">{t(action === "answer" ? "graphRun.actionAnswer" : "graphRun.actionStop")}</p>}
    {step.wait && <WaitProgress wait={step.wait} historical={!pending && isPendingWait(step.wait)} />}
    <ConnectorAttemptDetails attempts={step.connector_attempts} />
    {children}
    {(parent || step.outcome || next) && <div className="run-step-route">
      {parent && <Button type="button" size="sm" variant="ghost" onClick={() => onSelect(parent.ordinal)}>
        <ChevronLeft size={14} aria-hidden="true" />{t("graphRun.backToStep", { number: formatNumber(parent.ordinal) })}
      </Button>}
      {step.outcome && <span>{t("graphs.visitOutcome")}: <code>{step.outcome}</code></span>}
      {next && <Button type="button" size="sm" variant="ghost" onClick={() => onSelect(next.ordinal)}>
        {t("graphRun.nextStep", { number: formatNumber(next.ordinal) })} · {next.label}<ChevronRight size={14} aria-hidden="true" />
      </Button>}
    </div>}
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
      {hasInputs && <details className="agent-graph-step-section" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphRun.inputSources")}</SectionSummary>
        <StepInputs step={node} definition={publication?.definition} visit={step} steps={steps} />
      </details>}
      {hasOutput && <details className="agent-graph-step-section" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphRun.stepOutput")}</SectionSummary>
        <VisitOutput key={`${turnId}:${step.ordinal}:${step.output_digest}`} output={step.output_data!} ordinal={step.ordinal} />
      </details>}
      {hasUsage && <details className="agent-graph-step-section" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphRun.usageShort")}</SectionSummary>
        <VisitUsage step={step} />
      </details>}
      {(step.plan || planMissing(step) || step.context) && <details className="agent-graph-step-section" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphRun.stepParameters")}</SectionSummary>
        <dl>
          {step.plan && <>
            <dt>{t("graphs.rationale.planKind")}</dt><dd>{t(nodeKindLabelKeys[step.plan.kind])} · {step.plan.graph.id} r{formatNumber(step.plan.graph.revision)}</dd>
            <dt>{t("graphs.rationale.planItems")}</dt><dd>{formatNumber(step.plan.items)} · {t("graphs.rationale.planConcurrency")}: {formatNumber(step.plan.max_concurrency)}</dd>
            <dt>{t("graphs.rationale.planPolicy")}</dt><dd>{step.plan.on_error} · {t(`graphs.rationale.workspace.${step.plan.workspace}`)}</dd>
            <dt>{t("graphs.rationale.planDeadline")}</dt><dd>{formatDate(step.plan.deadline, { dateStyle: "medium", timeStyle: "medium" })}</dd>
          </>}
          {step.context && <><dt>{t("graphs.context.status")}</dt><dd><Badge variant="outline">{t(contextStates[step.context.status])}</Badge></dd></>}
        </dl>
        {planMissing(step) && <p className="error">{t("graphs.rationale.planMissing")}</p>}
        {step.context && (step.context.used.length > 0 || step.context.refreshed.length > 0) && <details className="agent-graph-step-more" onKeyDown={closeDetailsOnEscape}>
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
      </details>}
      {step.artifacts.length > 0 && <details className="agent-graph-step-section" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphs.visitArtifacts")} · {formatNumber(step.artifacts.length)}</SectionSummary>
        <ul className="agent-graph-artifacts">{step.artifacts.map(id => {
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
        })}</ul>
        {filesLoading && <p className="muted" role="status">{t("graphs.visitArtifactsLoading")}</p>}
        {filesError && <p className="error" role="alert">{t("graphs.visitArtifactsUnavailable")} <Button type="button" size="sm" variant="ghost" onClick={retryFiles}>{t("graphs.retryArtifacts")}</Button></p>}
      </details>}
      <details className="agent-graph-visit-technical" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphRun.visitTechnical")}</SectionSummary>
        <dl>
          {step.wait && step.operation && <><dt>{t("graphs.rationale.operation")}</dt><dd><code>{step.operation}</code></dd></>}
          {step.wait && step.summary && <><dt>{t("graphs.visitSummary")}</dt><dd>{step.summary}</dd></>}
          {step.registered_at && <><dt>{t("graphRun.registered")}</dt><dd>{formatDate(step.registered_at, { dateStyle: "medium", timeStyle: "medium" })}</dd></>}
          <dt>{t("graphs.startedAt")}</dt><dd>{start === null ? t("workspace.notRecorded") : formatDate(start, { dateStyle: "medium", timeStyle: "medium" })}</dd>
          {step.finished_at && <><dt>{t("graphRun.ended")}</dt><dd>{formatDate(step.finished_at, { dateStyle: "medium", timeStyle: "medium" })}</dd></>}
          <dt>{t("graphRun.nodeId")}</dt><dd><CopyValue value={step.node_id} label={t("graphRun.nodeId")} /></dd>
          <dt>{t("graphs.visitDigest")}</dt><dd>{step.output_digest ? <CopyValue value={step.output_digest} label={t("graphs.visitDigest")} /> : t("workspace.notRecorded")}</dd>
          <dt>{t("graphs.visitConversation")}</dt><dd>{step.conversation_ref ? <CopyValue value={step.conversation_ref} label={t("graphs.visitConversation")} /> : t("workspace.notRecorded")}</dd>
          {step.effect_id && <><dt>{t("graphRun.effectId")}</dt><dd><CopyValue value={step.effect_id} label={t("graphRun.effectId")} /></dd></>}
          <dt>{t("graphs.visitNext")}</dt><dd>{step.next_visit === null ? t("graphs.none") : formatNumber(step.next_visit)}</dd>
          <dt>{t("graphs.visitReservations")}</dt><dd>{t("graphs.model")}: {formatNumber(step.model_reservations)} · {t("graphs.toolCalls")}: {formatNumber(step.tool_reservations)}</dd>
          <dt>{t("graphs.visitTokens")}</dt><dd>{tokenText(step.input_tokens)} / {tokenText(step.output_tokens)}</dd>
          <dt>{t("graphs.visitCost")}</dt><dd>{step.cost_usd !== null && Number.isFinite(Number(step.cost_usd)) ? <UsdAmount value={step.cost_usd} /> : t("graphs.usage.unknown")}</dd>
        </dl>
        {!hasOutput && <p className="muted">{t("graphs.visitDataEmpty")}</p>}
        {step.missing.length > 0 && <section aria-label={t("graphs.visitMissing")}>
          <h4>{t("graphs.visitMissing")}</h4>
          <ul className="agent-graph-missing">{step.missing.map(code => <li key={code}>{missingLabels[code] ?? <code>{code}</code>}</li>)}</ul>
        </section>}
        {modelStep && <p className="muted agent-graph-note">{t("graphs.rationale.hypothesisBody")}</p>}
      </details>
    </div>
  </>
}

export type RunSource = {
  sessionId: string
  activeTurnId?: string
  scope: string
  models: readonly ModelDescriptor[]
  publications?: readonly GraphPublication[]
  onOpenArtifact?: (resource: OutputResource, sessionId: string) => void
  admin?: boolean
}

export function AgentGraphRun({ turnId, sessionId, linkedVisit, activeTurnId, scope, models, publications = [], onOpenArtifact, onProgress,
  admin, open, openRequested, onOpenConsumed, progress, renderActivity, render }: RunSource & {
  turnId?: string
  linkedVisit: number | null
  onProgress?: () => void
  open: boolean
  openRequested: boolean
  onOpenConsumed: () => void
  progress: WorkProgress
  renderActivity: (activity: VisitActivity) => React.ReactNode
  render: (summary?: React.ReactNode, inspector?: React.ReactNode, hasPath?: boolean, continued?: boolean) => React.ReactNode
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
      if (signal.aborted) return null
      if (run.turn_id !== turnId) {
        snapshot.current = null
        throw new VisitIdentityMismatch()
      }
      const key = JSON.stringify([scope, sessionId, turnId, run.run_id, run.graph.id, run.graph.revision])
      const previous = snapshot.current?.key === key ? snapshot.current.data : null
      if (!previous) snapshot.current = null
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
      if (!signal.aborted && (error instanceof VisitIdentityMismatch || (error instanceof ApiError && [401, 403, 404].includes(error.status)))) {
        snapshot.current = null
      }
      if (!signal.aborted) retryable.current = !(error instanceof VisitIdentityMismatch) && isRetryableVisitError(error)
      if (!signal.aborted && error instanceof ApiError && error.status === 404) return null
      throw error
    }
  })
  const [viewMode, setViewMode] = useState<"steps" | "time" | "graph">("steps")
  const [chooserNodeId, setChooserNodeId] = useState<string | null>(null)
  const [focusTarget, setFocusTarget] = useState<"inspector" | "limits" | "diagnostics" | "result" | `visit-${number}` | null>(null)
  const inspectorRef = useRef<HTMLElement>(null)
  const data = resource.data ?? ((resource.error || resource.loading) && retryable.current && snapshot.current?.viewKey === viewKey
    ? snapshot.current.data : undefined)
  const run = data?.run
  const steps = data?.steps ?? []
  const active = Boolean(activeTurnId && (turnId === activeTurnId || run?.turns.some(turn => turn.id === activeTurnId)))
  const { entries, load } = progress
  // Use the same scoped cache as the thread. Load earlier turns one at a time, only on disclosure.
  const missing = open && run?.turns.find(turn => {
    const entry = entries[turn.id]
    return turn.id !== turnId && (!entry?.data || entry.status !== turn.status || entry.error)
  })
  const loading = missing && entries[missing.id]?.loading
  const failed = missing && entries[missing.id]?.error
  useEffect(() => {
    if (missing && !loading && !failed) void load(missing)
  }, [missing, loading, failed, load])
  const work = useMemo(() => run?.turns.flatMap(({ id }) => {
    const data = entries[id]?.data
    return data ? [{ turnId: id, data }] : []
  }) ?? [], [entries, run])
  const toolsLimited = work.some(({ data }) => data.tools_limited) ? true
    : !missing && work.length === run?.turns.length && work.every(({ data }) => data.tools_limited === false) ? false : null
  const cursorOrdinal = linkedVisit ?? (turnId ? readVisitCursor(visitStorage(), turnId) : 0)
  const selectedOrdinal = turnId && run ? resolveVisitSelection(steps, { turnId, ordinal: cursorOrdinal }, turnId, run.visit) : null
  const byOrdinal = useMemo(() => new Map(steps.map(step => [step.ordinal, step])), [steps])
  const selectedStep = cursorOrdinal === selectedOrdinal ? byOrdinal.get(cursorOrdinal) : undefined
  const activity = useMemo(() => visitActivity(steps, work, run?.run_id ?? ""), [steps, work, run?.run_id])
  const files = useResource<SessionFile[] | undefined>(open && sessionId && selectedStep?.artifacts.length ? JSON.stringify(["graph-run-files", scope, sessionId]) : null, async signal =>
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
    if (!active || !resource.error || !retryable.current) return
    const reconnect = () => resource.refresh()
    window.addEventListener("online", reconnect)
    return () => window.removeEventListener("online", reconnect)
  }, [active, resource.error, resource.refresh])
  useEffect(() => {
    if (open) return
    setViewMode("steps")
    setChooserNodeId(null)
  }, [open])
  useEffect(() => {
    if (!turnId || linkedVisit === null) return
    writeVisitCursor(visitStorage(), turnId, linkedVisit)
    setViewMode("steps")
    setChooserNodeId(null)
  }, [turnId, linkedVisit])
  useEffect(() => {
    if (!openRequested) return
    if (linkedVisit !== null) {
      setViewMode("steps")
      setChooserNodeId(null)
    }
    setFocusTarget(linkedVisit === null ? "inspector" : `visit-${linkedVisit}`)
    onOpenConsumed()
  }, [openRequested, linkedVisit, onOpenConsumed])
  useLayoutEffect(() => {
    if (focusTarget === null) return
    const container = inspectorRef.current
    if (!open || (focusTarget.startsWith("visit-") && focusTarget !== `visit-${linkedVisit}`)) {
      setFocusTarget(null)
      return
    }
    if (!container && resource.loading) {
      // Do not reclaim focus if the reader moves on while the steps load.
      const cancel = () => setFocusTarget(null)
      document.addEventListener("pointerdown", cancel, true)
      document.addEventListener("keydown", cancel, true)
      return () => {
        document.removeEventListener("pointerdown", cancel, true)
        document.removeEventListener("keydown", cancel, true)
      }
    }
    const target = focusTarget === "inspector" ? container
      : container?.querySelector<HTMLElement>(`[data-run-focus="${focusTarget}"]`) ?? container
    for (let layer = target?.parentElement; layer && layer !== container; layer = layer.parentElement) {
      if (layer instanceof HTMLDetailsElement) layer.open = true
    }
    target?.focus({ preventScroll: true })
    target?.scrollIntoView({ block: focusTarget.startsWith("visit-") ? "start" : "nearest", inline: "nearest" })
    setFocusTarget(null)
  }, [open, focusTarget, linkedVisit, resource.loading])
  const traceElement = useRef<HTMLSpanElement>(null)
  useLayoutEffect(() => {
    const element = traceElement.current?.parentElement
    if (!element || !onProgress || open) return
    // The run arrives after the messages. Follow it only while the reader is at the end.
    const observer = new ResizeObserver(onProgress)
    observer.observe(element)
    return () => observer.disconnect()
  }, [Boolean(run), open, onProgress])
  const visitCounts = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const item of steps) if (!item.delegated) counts[item.node_id] = (counts[item.node_id] ?? 0) + 1
    return counts
  }, [steps])
  function selectVisit(ordinal: number | null) {
    if (!turnId) return
    const next = ordinal === null ? null : { turnId, ordinal }
    if (next === null) {
      try { visitStorage()?.removeItem(visitCursorKey(turnId)) } catch { /* Optional browser storage. */ }
    } else {
      setFocusTarget(`visit-${next.ordinal}`)
    }
    setViewMode("steps")
    setChooserNodeId(null)
    history.replaceState(history.state, "", `${location.pathname}${withStepSelection(location.search, next)}${location.hash}`)
    // replaceState emits no popstate. The disclosure must see the selection before the next click.
    window.dispatchEvent(new Event(stepLinkChanged))
  }
  const loadFailure = (resource.error || (!resource.data && data && resource.loading)) && <p role="alert" className="error">
    {t(data ? "graphRun.panelStale" : "graphs.visitsError")}
    <Button type="button" variant="ghost" size="sm" onClick={() => {
      recovery.current = 0
      setFocusTarget(viewMode === "steps" && selectedStep && linkedVisit !== null ? `visit-${linkedVisit}` : "inspector")
      resource.refresh()
    }}>{t("graphs.retryVisits")}</Button>
  </p>
  if (!data || !run) return render(undefined, loadFailure || (turnId && !resource.loading
    ? <p className="muted">{t("graphs.traceUnknown")}</p> : null))
  const publication = publications.find(item => item.graph.id === run.graph.id && item.graph.revision === run.graph.revision)
  const stepFormats = {
    step: (ordinal: number) => t("graphRun.fallbackStepName", { number: formatNumber(ordinal) }),
    delegated: (ordinal: number) => t("graphRun.fallbackDelegatedStepName", { number: formatNumber(ordinal) }),
  }
  const visitInfo = (step: GraphStep): VisitLabel => {
    const branch = step.branch
    if (!branch) return readableStepLabel(step, publication, stepFormats)
    const pin = byOrdinal.get(branch.parent_visit)?.plan?.graph
    const child = pin && publications.find(item => item.graph.id === pin.id && item.graph.revision === pin.revision)
    const name = child?.definition.nodes.find(node => node.id === step.node_id)?.label?.trim()
    const parts = [branch.item_ordinal === null
      ? t("graphRun.parentStep", { number: formatNumber(branch.parent_visit) })
      : t("graphRun.branch", { number: formatNumber(branch.item_ordinal + 1) })]
    if (branch.attempt > 0) parts.push(t("graphRun.attempt", { number: formatNumber(branch.attempt + 1) }))
    return { label: name || t(nodeKindLabelKeys[step.node_kind]), isFallback: !name, branch: parts.join(" · ") }
  }
  const visitLabel = (step: GraphStep) => {
    const { label, branch } = visitInfo(step)
    return branch ? `${label} · ${branch}` : label
  }
  const activeView = viewMode === "graph" && !publication ? "steps" : viewMode
  const chooserVisits = chooserNodeId ? nodeVisitSelection(steps, chooserNodeId) : null
  const chooserNodeLabel = chooserNodeId
    ? publication?.definition.nodes.find(node => node.id === chooserNodeId)?.label?.trim() || chooserNodeId
    : ""
  const pending = new Set(active && !loadFailure && run.state === "active" ? run.active_visits : [])
  const working = (step: GraphStep) => isRunningVisit(step, pending)
  const runningSteps = steps.filter(working)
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
  const runWindow = graphRunWindow(run)
  const continued = run.turns.length > 1
  const nodeModelLabel = (node: GraphPublication["definition"]["nodes"][number]) => node.kind === "decision" ? node.selection.model : "selection" in node && node.selection
    ? (models.find(model => model.alias === node.selection?.model)?.label ?? node.selection.model)
    : t(nodeKindLabelKeys[node.kind])
  const action = loadFailure ? null : nextRunAction(run, steps)
  const activeStep = currentRunStep(run, steps)
  const actionLabel = !action ? null : action.kind === "current" ? t("graphRun.openCurrent")
    : action.kind === "latest" ? t("graphRun.openLatest")
      : action.kind === "result" ? t(run.result?.state === "satisfied" ? "graphRun.reviewResult" : "graphRun.reviewResultIssues")
        : action.kind === "limits" ? t("graphRun.reviewLimits") : t("graphRun.reviewDiagnostics")
  const runModel = run.selection
    ? `${models.find(model => model.alias === run.selection?.model)?.label ?? run.selection.model}${run.selection.effort ? ` · ${effortLabel(run.selection.effort)}` : ""}`
    : null
  function runAction() {
    if (!action) return
    if ("ordinal" in action) {
      selectVisit(action.ordinal)
      return
    }
    setFocusTarget(action.kind === "limits" ? "limits" : action.kind === "result" ? "result" : "diagnostics")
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
  const next = selectedStep?.next_visit ? byOrdinal.get(selectedStep.next_visit) : undefined
  const current = activeStep && working(activeStep) ? activeStep : null
  const selectedActivity = selectedStep && activity.visits.get(selectedStep.ordinal)
  const alertInStep = activeView === "steps" && selectedStep && selectedActivity
  const summary = <span ref={traceElement} className="run-overview">
    {run.state === "active" && !loadFailure && <span className="run-current">
      {runningSteps.length > 1 ? t("graphRun.currentSteps", { numbers: runningSteps.map(step => formatNumber(step.ordinal)).join(", ") })
        : current ? <>{t("graphRun.currentStep", { number: formatNumber(current.ordinal) })} · {visitLabel(current)}</>
        : t(steps.length ? "graphs.traceInProgress" : "graphRun.waitingFirstStep")}
    </span>}
    {run.result && <span>{t("graphRun.resultShort")}: {t(`graphs.resultState.${run.result.state}`)}</span>}
    {runModel && <span>{runModel}</span>}
    {runUsage.knownUsd !== null
      ? <UsdAmount value={runUsage.knownUsd} suffix={runUsage.pending || runUsage.unpriced ? "+" : undefined}
          hint={runUsage.pending || runUsage.unpriced ? t("graphRun.costPartialHint") : undefined} />
      : runUsage.attempts > 0 && <span>{t("graphRun.attemptsShort", { count: formatNumber(runUsage.attempts) })}</span>}
    {!open && steps.length > 0 && <span>{t("graphRun.viewSteps")}: {formatNumber(steps.length)}</span>}
    {!open && loadFailure && <span className="error">{t("graphRun.panelStale")}</span>}
  </span>
  const inspector = open && <Card asChild><section ref={inspectorRef} tabIndex={-1}
    className="agent-graph-run" aria-label={t("graphs.visitInspector")}
    onKeyDown={event => {
      if (chooserNodeId) {
        closeLayerOnEscape(event, () => {
          const targetId = chooserNodeId
          setChooserNodeId(null)
          inspectorRef.current?.querySelector<HTMLButtonElement>(`[data-node-id="${CSS.escape(targetId)}"]`)?.focus({ preventScroll: true })
        })
        return
      }
    }}>
    {!alertInStep && loadFailure}
      <div className="agent-graph-run-views" role="group" aria-label={t("graphRun.viewMode")}>
        {(["steps", "time", "graph"] as const).map(mode => mode === "graph" && !publication ? null :
          <Button key={mode} type="button" size="sm" variant={activeView === mode ? "secondary" : "ghost"}
            aria-pressed={activeView === mode} onClick={() => { setViewMode(mode); setChooserNodeId(null) }}>
            {mode === "steps" ? `${t("graphRun.viewSteps")} · ${formatNumber(steps.length)}`
              : t(mode === "time" ? "graphRun.viewTime" : "graphRun.viewGraph")}
          </Button>)}
        {action && actionLabel && <Button type="button" className="run-jump" variant="ghost" size="sm" onClick={runAction} title={actionLabel}>
          {"ordinal" in action && <span className="run-jump-short">{t("graphRun.jumpTo", { number: formatNumber(action.ordinal) })}</span>}
          <span>{actionLabel}</span>
        </Button>}
      </div>
      {data.truncated && <p role="status">{t("graphs.visitHistoryTruncated", { length: formatNumber(pageSize * pageBudget) })}</p>}
      {run.result && run.result.state !== "satisfied" && <ResultReasons result={run.result} />}
      {missing && (failed ? <p className="error" role="alert">{t("workspace.refreshWorkError")}
        <Button type="button" size="sm" variant="ghost" disabled={loading} onClick={() => {
          setFocusTarget(viewMode === "steps" && selectedStep && linkedVisit !== null ? `visit-${linkedVisit}` : "inspector")
          void load(missing)
        }}>{t("workspace.retry")}</Button>
      </p> : <p className="muted" role="status">{t("workspace.loadingSavedActivity")}</p>)}
      {activeView === "time" && <AgentGraphTimeline steps={steps} work={work} turnId={run.run_id} runWindow={runWindow}
        open={run.state === "active"} selectedOrdinal={selectedOrdinal} onSelect={selectVisit}
        labelFor={step => step.branch?.interruption
          ? `${visitLabel(step)} · ${t(visitStateLabels[visitState(step, run.state)])}` : visitLabel(step)} />}
      {activeView === "graph" && publication && <div className="agent-graph-scheme">
        <AgentGraphTopology
          nodes={publication.definition.nodes.map(item => ({ id: item.id, label: item.label, modelLabel: nodeModelLabel(item), kind: item.kind, step: item }))}
          edges={publication.definition.edges.map(edge => ({ id: edge.id, source: edge.source_node_id, target: edge.target_node_id, label: edge.on_outcome }))}
          entry={publication.definition.entry_node_id} selected={steps.find(item => item.ordinal === selectedOrdinal && !item.delegated)?.node_id}
          active={new Set(runningSteps.filter(step => !step.delegated).map(step => step.node_id))} visits={visitCounts}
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
              {item.started_at && <time dateTime={item.started_at}>{formatDate(item.started_at, { timeStyle: "short" })}</time>}
              {isCurrent && <Badge variant="default">{t("graphRun.visitChooserCurrent")}</Badge>}
            </Button></li>
          })}</ol>
        </section>}
      </div>}
      {activeView === "steps" && <>
        {linkedVisit !== null && !selectedStep && <p role="status">{t("graphRun.stepUnavailable", { number: formatNumber(linkedVisit) })}</p>}
        {steps.length ? <RunPath steps={steps} state={run.state} current={current?.ordinal ?? null} running={runningSteps}
          expanded={selectedStep?.ordinal ?? null} labelFor={visitInfo} activity={activity.visits} onSelect={selectVisit}>
          {loadFailure}
          {selectedStep && selectedActivity && <VisitDetail turnId={turnId ?? run.turn_id} steps={steps} label={visitLabel(selectedStep)}
            step={selectedStep} pending={working(selectedStep)} publication={publication}
            activity={selectedActivity} toolsLimited={toolsLimited}
            next={next && { ordinal: next.ordinal, label: visitLabel(next) }} onSelect={selectVisit}
            files={files.data} filesLoading={files.loading} filesError={files.error} retryFiles={files.refresh}
            sessionId={sessionId} models={models} onOpenArtifact={onOpenArtifact}>
            {renderActivity(selectedActivity)}
          </VisitDetail>}
        </RunPath> : run.state !== "active" && !loadFailure && <p className="muted">{t("graphs.visitNoSteps")}</p>}
        {(steps.length > 0 || continued) && (toolsLimited || work.some(({ data }) => data.subagents_limited)) &&
          <p className="muted">{t("workspace.recentWorkDetails")}</p>}
        {Boolean(steps.length && (activity.unlinked.tools.length || activity.unlinked.agents.length)) && <details className="agent-graph-service" onKeyDown={closeDetailsOnEscape}>
          <SectionSummary>{t("graphRun.timelineUnlinked")} · {formatNumber(activity.unlinked.tools.length + activity.unlinked.agents.length)}</SectionSummary>
          {renderActivity(activity.unlinked)}
        </details>}
      </>}
      <details className="agent-graph-service" onKeyDown={closeDetailsOnEscape}>
        <SectionSummary>{t("graphRun.service")}</SectionSummary>
        <div className="agent-graph-service-body">
          <dl className="agent-graph-run-facts">
            <dt>{t("graphRun.summary")}</dt><dd>{t(`graphs.state.${run.state}`)}</dd>
            <dt>{t("graphs.nodeVisit")}</dt><dd>{formatNumber(run.visit)}</dd>
            <dt>{t("graphs.transitions")}</dt><dd>{formatNumber(run.transitions)}</dd>
            <dt>{t("graphs.model")}</dt><dd>{runModel ?? t("graphs.noModel")}</dd>
            <dt>{t("graphRun.modelReservations")}</dt><dd>{formatNumber(run.model_steps)}</dd>
            <dt>{t("graphs.inferenceRequests")}</dt><dd>{formatNumber(run.inference_requests)}</dd>
            <dt>{t("graphRun.toolReservations")}</dt><dd>{formatNumber(run.tool_calls)}</dd>
            <dt>{t("graphs.deadline")}</dt><dd>{formatDate(run.deadline, { dateStyle: "short", timeStyle: "short" })}</dd>
            <dt>{t("graphs.callableTools")}</dt><dd>{run.tools.length ? run.tools.map(tool => tool.kind === "builtin" ? tool.name : tool.operation).join(", ") : t("graphs.none")}</dd>
          </dl>
          <Card inset asChild><details className="agent-graph-run-diagnostics" onKeyDown={closeDetailsOnEscape}>
            <SectionSummary focusKey="diagnostics">{t("graphRun.diagnostics")}</SectionSummary>
            <dl>
              <dt>{t("graphRun.runId")}</dt><dd><CopyValue value={run.run_id} label={t("graphRun.runId")} /></dd>
              {turnId && <><dt>{t("graphRun.turnId")}</dt><dd><CopyValue value={turnId} label={t("graphRun.turnId")} /></dd></>}
              <dt>{t("graphRun.graphRef")}</dt><dd><CopyValue value={`${run.graph.id} r${run.graph.revision}`} label={t("graphRun.graphRef")} /></dd>
              <dt>{t("graphs.admittedManifest")}</dt><dd><CopyValue value={run.manifest_digest} label={t("graphs.admittedManifest")} /></dd>
            </dl>
          </details></Card>
          <section className="agent-graph-run-limits" aria-label={t("graphs.limits.title")}>
            <h4 tabIndex={-1} data-run-focus="limits">{t("graphs.limits.title")}</h4>
            <ProductRecordTable className="agent-graph-limits" label={t("graphs.limits.title")} headings={[
              t("graphs.limits.header"), t("graphs.limits.limit"), t("graphs.limits.used"),
              t("graphs.limits.remaining"), t("graphs.limits.stateHeader"),
            ]}>
              {limitRows(run).map(item => <TableRow key={item.name}>
                <TableHead scope="row">{t(`graphs.limits.name.${item.name}`)}</TableHead>
                {(["limit", "used", "remaining"] as const).map(field => <TableCell key={field}>
                  {item[field] === null ? t("graphs.limits.none") : item.unit === "seconds"
                    ? t("graphs.limits.seconds", { value: formatNumber(item[field]) })
                    : formatNumber(item[field])}
                </TableCell>)}
                <TableCell>{t(`graphs.limits.state.${item.state}`)}</TableCell>
              </TableRow>)}
            </ProductRecordTable>
            {run.exhaustion_reason && <p role="status">{t("graphs.limits.refused", {
              name: t(`graphs.limits.name.${run.exhaustion_reason}`),
            })}</p>}
          </section>
          {run.result?.state === "satisfied" && <ResultReasons result={run.result} />}
          {run.result && <ResultTechnical result={run.result} />}
          {admin && <a href={`#settings/agent-graphs/${run.graph.id}/revisions/${run.graph.revision}`}>{t("graphs.openSettings")}</a>}
          <section className="agent-graph-coverage" aria-label={t("graphs.visitCoverage")}>
            <h4>{t("graphs.usage.run")}</h4>
            <dl className="agent-graph-run-usage">
              <dt>{t("graphs.usage.attempts")}</dt><dd>{formatNumber(runUsage.attempts)}</dd>
              <dt>{t("graphs.usage.knownSubtotal")}</dt>
              <dd>{runUsage.knownUsd === null ? t("graphs.usage.unknown") : <UsdAmount value={runUsage.knownUsd} />}</dd>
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
          </section>
        </div>
      </details>
  </section></Card>
  return render(summary, inspector, steps.length > 0, continued)
}
