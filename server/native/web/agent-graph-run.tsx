import React, { useEffect, useMemo, useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import {
  getAgentGraphRun, getAgentGraphSteps, listSessionFiles,
  type ContextRevision, type GraphPublication, type GraphRunStatus, type GraphStep,
  type GraphUsageAttribution, type GraphWaitProgress, type ModelDescriptor, type SessionFile,
} from "./generated/api"
import { ApiError } from "./api"
import { useResource } from "./settings-state"
import { useI18n, formatDate, formatNumber } from "./i18n"
import { effortLabel } from "./model-selection"
import { dollars } from "./analytics-format"
import { nodeKindLabelKeys } from "./agent-graph-fields-model"
import { automationSourceLabel } from "./automation-helpers.js"
import { acceptedSelection, planMissing, recordedModels, responseModels } from "./agent-graph-rationale"
import { attemptCost, attemptRows, costView, limitRows, runUsageView } from "./agent-graph-usage"
import { AgentGraphTopology } from "./agent-graph-topology"
import {
  mergeVisits, parseStepSelection, readVisitCursor, resolveVisitSelection, withStepSelection, writeVisitCursor,
  type GraphStepSelection,
} from "./agent-graph-step-state"
import type { OutputResource } from "./workspace-types"
import "./agent-graph-run.css"

const pageSize = 100
const pageBudget = 20
const dataCharacterLimit = 20000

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
  /** The visit list hit the page budget; older history is not shown. */
  truncated: boolean
}

async function readVisitHistory(turnId: string, after: number, signal: AbortSignal) {
  const steps: GraphStep[] = []
  let coverage: string[] = []
  let gaps: string[] = []
  let usage: GraphUsageAttribution = emptyUsage
  let cursor = after
  for (let page = 0; page < pageBudget; page++) {
    const { data } = await getAgentGraphSteps({
      path: { turn_id: turnId }, query: { after: cursor, limit: pageSize }, signal,
    })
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

const waitModes = { timer: "graphs.waitTimer", read_predicate: "graphs.waitPredicate", question: "graphs.waitQuestion", approval: "graphs.waitApproval", external_event: "graphs.waitExternalEvent" } as const
const waitStates = { waiting: "graphs.waitStateWaiting", deferred: "graphs.waitStateDeferred", satisfied: "graphs.waitStateSatisfied", timeout: "graphs.waitStateTimeout", unavailable: "graphs.waitStateUnavailable" } as const

function ResultContractSummary({ result }: { result: NonNullable<GraphRunStatus["result"]> }) {
  const { t } = useI18n()
  const stateVariant = result.state === "satisfied" ? "default" : result.state === "failed" ? "destructive" : "secondary"
  const evidenceLabels: Record<string, string> = {
    artifact: t("graphs.resultEvidence.artifact"),
    revision: t("graphs.resultEvidence.revision"),
    source: t("graphs.resultEvidence.source"),
    target: t("graphs.resultEvidence.target"),
    acceptance: t("graphs.resultEvidence.acceptance"),
  }
  return <section className="agent-graph-result" aria-label={t("graphs.resultContract")}>
    <h3>{t("graphs.resultContract")} <Badge variant={stateVariant}>{t(`graphs.resultState.${result.state}`)}</Badge></h3>
    <dl>
      <dt>{t("graphs.resultTerminalEdge")}</dt><dd><code>{result.terminal_edge}</code></dd>
      <dt>{t("graphs.resultCondition")}</dt><dd>{result.contract.predicate ? <code>{result.contract.predicate}</code> : t("graphs.none")}</dd>
      <dt>{t("graphs.resultPredicate")}</dt><dd>{result.predicate_result === null ? t("graphs.notEvaluated") : result.predicate_result ? t("graphs.resultTrue") : t("graphs.resultFalse")}</dd>
      <dt>{t("graphs.resultContractDigest")}</dt><dd><code>{result.contract_digest}</code></dd>
      <dt>{t("graphs.resultPolicyDigest")}</dt><dd><code>{result.policy_digest}</code></dd>
      <dt>{t("graphs.resultEvaluatedAt")}</dt><dd>{formatDate(result.evaluated_at, { dateStyle: "medium", timeStyle: "medium" })}</dd>
    </dl>
    <h4>{t("graphs.resultReasons")}</h4>
    {result.reasons.length ? <ul className="agent-graph-missing">{result.reasons.map((reason, index) => <li key={`${reason.requirement}:${reason.code}:${index}`}>
      <strong>{t(`graphs.resultRequirement.${reason.requirement}`)}</strong> · <code>{reason.code}</code>
      <p>{reason.message}</p>
    </li>)}</ul> : <p className="muted">{t("graphs.resultSatisfied")}</p>}
    <h4>{t("graphs.resultEvidenceTitle")}</h4>
    {result.evidence.length ? <ul className="agent-graph-artifacts">{result.evidence.map(item => <li key={`${item.kind}:${item.reference}`}>
      <span>{evidenceLabels[item.kind] ?? item.kind}</span> · <code>{item.reference}</code>
      {item.digest && <small className="muted"> {item.digest}</small>}
    </li>)}</ul> : <p className="muted">{t("graphs.resultNoEvidence")}</p>}
  </section>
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

function WaitProgress({ wait }: { wait: GraphWaitProgress }) {
  const { t } = useI18n()
  return <section className="agent-graph-wait" aria-label={t("graphs.waitProgress")}>
    <h4>{t("graphs.visitWait")} · {t(waitModes[wait.mode])}</h4>
    <p>{wait.reason}</p>
    <dl><dt>{t("graphs.waitState")}</dt><dd>{t(waitStates[wait.state])}</dd>
      <dt>{t("graphs.waitDeadline")}</dt><dd>{formatDate(wait.deadline, { dateStyle: "medium", timeStyle: "medium" })}</dd>
      {wait.ready_at && <><dt>{t("graphs.waitReadyAt")}</dt><dd>{formatDate(wait.ready_at, { dateStyle: "medium", timeStyle: "medium" })}</dd></>}
      {wait.next_check_at && <><dt>{t("graphs.waitNextCheck")}</dt><dd>{formatDate(wait.next_check_at, { dateStyle: "medium", timeStyle: "medium" })}</dd></>}
      {wait.mode === "read_predicate" && <><dt>{t("graphs.waitAttemptsLabel")}</dt><dd>{formatNumber(wait.attempts)}{wait.max_attempts != null ? ` / ${formatNumber(wait.max_attempts)}` : ""}</dd></>}
    </dl>
    {wait.mode === "approval" && <p className="muted">{t("graphs.waitApprovalNotice")}</p>}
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
    <h4>{t("graphs.usage.title")}</h4>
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

function VisitDetail({ step, pending, files, filesLoading, filesError, retryFiles, sessionId, models, onOpenArtifact }: {
  step: GraphStep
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
  }
  const filesById = new Map((files ?? []).map(file => [file.id, file]))
  const outputJson = step.output_data ? JSON.stringify(step.output_data, null, 2) : null
  const truncated = outputJson !== null && outputJson.length > dataCharacterLimit
  const shownOutput = outputJson === null ? null : truncated ? outputJson.slice(0, dataCharacterLimit) : outputJson
  const emptyOutput = !step.outcome && !step.summary && !step.output_data && !step.error
  const accepted = acceptedSelection(step, models)
  const recorded = recordedModels(step)
  const responses = responseModels(step)
  return <>
    <header className="agent-graph-visit-heading">
      <h3>{t("graphs.visitNumber", { number: formatNumber(step.ordinal) })} · <code>{step.node_id}</code></h3>
      <p className="muted">{t("graphs.startedAt")}: {formatDate(step.started_at, { dateStyle: "medium", timeStyle: "medium" })}</p>
    </header>
    <section aria-label={t("graphs.rationale.facts")}>
      <h4>{t("graphs.rationale.facts")}</h4>
      <dl>
        <dt>{t("graphs.rationale.nodeKind")}</dt><dd>{t(nodeKindLabelKeys[step.node_kind])}</dd>
        <dt>{t("graphs.rationale.operation")}</dt><dd>{step.operation ? <code>{step.operation}</code> : t("graphs.rationale.notRecorded")}</dd>
        <dt>{t("graphs.rationale.acceptedModel")}</dt><dd>{accepted ? <>
          {accepted.label}{accepted.effort ? ` · ${effortLabel(accepted.effort)}` : ""}
        </> : t("graphs.rationale.notRecorded")}</dd>
        <dt>{t("graphs.rationale.recordedModels")}</dt><dd>{recorded.length ? recorded.join(", ") : t("graphs.rationale.notRecorded")}</dd>
        <dt>{t("graphs.rationale.responseModels")}</dt><dd>{responses.length ? responses.join(", ") : t("graphs.rationale.notRecorded")}</dd>
        <dt>{t("graphs.rationale.reasoningTokens")}</dt><dd>{step.reasoning_tokens === null ? t("graphs.rationale.notRecorded") : formatNumber(step.reasoning_tokens)}</dd>
      </dl>
    </section>
    <section aria-label={t("graphs.rationale.intention")}>
      <h4>{t("graphs.rationale.intention")}</h4>
      {step.plan ? <dl>
        <dt>{t("graphs.rationale.planKind")}</dt><dd>{t(nodeKindLabelKeys[step.plan.kind])} · {step.plan.graph.id} r{formatNumber(step.plan.graph.revision)}</dd>
        <dt>{t("graphs.rationale.planReceipt")}</dt><dd><code>{step.plan.receipt}</code></dd>
        <dt>{t("graphs.rationale.planItems")}</dt><dd>{formatNumber(step.plan.items)} · {t("graphs.rationale.planConcurrency")}: {formatNumber(step.plan.max_concurrency)}</dd>
        <dt>{t("graphs.rationale.planPolicy")}</dt><dd>{step.plan.on_error} · {t(`graphs.rationale.workspace.${step.plan.workspace}`)}</dd>
        <dt>{t("graphs.rationale.planDeadline")}</dt><dd>{formatDate(step.plan.deadline, { dateStyle: "medium", timeStyle: "medium" })}</dd>
      </dl> : planMissing(step) ? <p className="error">{t("graphs.rationale.planMissing")}</p>
        : <p className="muted">{t("graphs.rationale.planNone")}</p>}
    </section>
    {step.context && <section aria-label={t("graphs.context.title")}>
      <h4>{t("graphs.context.title")}</h4>
      <dl>
        <dt>{t("graphs.context.manifest")}</dt><dd><code>{step.context.manifest.artifact_id}</code> · <code>{step.context.manifest.digest}</code></dd>
        <dt>{t("graphs.context.status")}</dt><dd><Badge variant="outline">{t(contextStates[step.context.status])}</Badge></dd>
        <dt>{t("graphs.context.used")}</dt><dd>{step.context.used.length
          ? <ul className="agent-graph-context-revisions">{step.context.used.map(item => <li key={item.facet}>{contextRevisionText(item)}</li>)}</ul>
          : <span className="muted">{t("graphs.context.none")}</span>}</dd>
        <dt>{t("graphs.context.refreshed")}</dt><dd>{step.context.refreshed.length
          ? <ul className="agent-graph-context-revisions">{step.context.refreshed.map(item => <li key={item.facet}>{contextRevisionText(item)}</li>)}</ul>
          : <span className="muted">{t("graphs.context.none")}</span>}</dd>
      </dl>
    </section>}
    <section aria-label={t("graphs.rationale.hypothesis")}>
      <h4>{t("graphs.rationale.hypothesis")}</h4>
      <p className="muted">{t("graphs.rationale.hypothesisBody")}</p>
    </section>
    <section aria-label={t("graphs.rationale.notes")}>
      <h4>{t("graphs.rationale.notes")}</h4>
      <p className="muted">{t("graphs.rationale.notesBody")}</p>
    </section>
    {(step.outcome || step.summary) && <section aria-label={t("graphs.visitOutcome")}>
      <h4>{t("graphs.visitOutcome")}</h4>
      <p>{step.outcome ? <Badge variant="outline">{step.outcome}</Badge> : t("graphs.visitNoOutcome")}</p>
      {step.summary && <><h4>{t("graphs.visitSummary")}</h4><p className="agent-graph-summary">{step.summary}</p></>}
    </section>}
    {step.error && <section aria-label={t("graphs.visitError")}><h4>{t("graphs.visitError")}</h4><p className="error">{step.error}</p></section>}
    {pending ? <p className="muted">{t("graphs.visitUnsettled")}</p>
      : emptyOutput ? <p className="muted">{t("graphs.visitNoOutput")}</p> : null}
    <section aria-label={t("graphs.visitData")}>
      <h4>{t("graphs.visitData")}</h4>
      {shownOutput === null ? <p className="muted">{t("graphs.visitDataEmpty")}</p>
        : <pre className="agent-graph-data" tabIndex={0} aria-label={t("graphs.visitData")}><code>{shownOutput}</code></pre>}
      {truncated && <p className="muted" role="status">{t("graphs.visitDataTruncated", { length: formatNumber(dataCharacterLimit) })}</p>}
    </section>
    <dl>
      <dt>{t("graphs.visitDigest")}</dt><dd>{step.output_digest ? <code>{step.output_digest}</code> : t("workspace.notRecorded")}</dd>
      <dt>{t("graphs.visitConversation")}</dt><dd>{step.conversation_ref ? <code>{step.conversation_ref}</code> : t("workspace.notRecorded")}</dd>
      <dt>{t("graphs.visitNext")}</dt><dd>{step.next_visit === null ? t("graphs.none") : formatNumber(step.next_visit)}</dd>
      <dt>{t("graphs.visitAttempts")}</dt><dd>{formatNumber(step.inference_requests)}</dd>
      <dt>{t("graphs.visitReservations")}</dt><dd>{t("graphs.model")}: {formatNumber(step.model_reservations)} · {t("graphs.toolCalls")}: {formatNumber(step.tool_reservations)}</dd>
      <dt>{t("graphs.visitTokens")}</dt><dd>{tokenText(step.input_tokens)} / {tokenText(step.output_tokens)}</dd>
      <dt>{t("graphs.visitCost")}</dt><dd>{step.cost_usd !== null && Number.isFinite(Number(step.cost_usd)) ? dollars(Number(step.cost_usd)) : t("graphs.usage.unknown")}</dd>
    </dl>
    <VisitUsage step={step} />
    <section aria-label={t("graphs.visitArtifacts")}>
      <h4>{t("graphs.visitArtifacts")}</h4>
      {step.artifacts.length ? <ul className="agent-graph-artifacts">{step.artifacts.map(id => {
        const file = filesById.get(id)
        const resource: OutputResource | null = file ? {
          kind: "artifact", id: file.id, name: file.name, url: `/api/files/${encodeURIComponent(file.id)}`,
          media_type: file.media_type, size: file.size,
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
    </section>
    {step.wait && <WaitProgress wait={step.wait} />}
    {step.missing.length > 0 && <section aria-label={t("graphs.visitMissing")}>
      <h4>{t("graphs.visitMissing")}</h4>
      <ul className="agent-graph-missing">{step.missing.map(code => <li key={code}>{missingLabels[code] ?? <code>{code}</code>}</li>)}</ul>
    </section>}
  </>
}

export function AgentGraphRun({ turnId, sessionId, active, scope, models, publications = [], onOpenArtifact, admin = false }: {
  turnId?: string
  sessionId: string
  active: boolean
  scope: string
  models: readonly ModelDescriptor[]
  publications?: readonly GraphPublication[]
  onOpenArtifact?: (resource: OutputResource, sessionId: string) => void
  admin?: boolean
}) {
  const { t } = useI18n()
  // Visits are append-only; the ref keeps the merged history across polls so a
  // replayed page never duplicates a visit.
  const collected = useRef<{ key: string; steps: GraphStep[] }>({ key: "", steps: [] })
  const resource = useResource<RunSnapshot | null>(turnId ? `graph-run:${scope}:${turnId}` : null, async signal => {
    if (!turnId) return null
    try {
      const { data: run } = await getAgentGraphRun({ path: { turn_id: turnId }, signal })
      const key = `${scope}:${turnId}`
      const previous = collected.current.key === key ? collected.current.steps : []
      // Re-read the last settled visit so its outcome can replace a running snapshot.
      const after = previous.length ? previous[previous.length - 1].ordinal - 1 : 0
      const page = await readVisitHistory(turnId, after, signal)
      const steps = mergeVisits(previous, page.steps)
      collected.current = { key, steps }
      return { run, steps, usage: page.usage, coverage: page.coverage, gaps: page.gaps, truncated: page.truncated }
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null
      throw error
    }
  })
  const files = useResource<SessionFile[] | undefined>(sessionId ? `graph-run-files:${scope}:${sessionId}` : null, async signal => {
    if (!sessionId) return undefined
    return (await listSessionFiles({ path: { session_id: sessionId }, signal })).data
  })
  const [requested, setRequested] = useState<GraphStepSelection | null>(() => parseStepSelection(window.location.search))
  const [open, setOpen] = useState(() => {
    const initial = parseStepSelection(window.location.search)
    return Boolean(turnId && initial?.turnId === turnId)
  })
  const previousActive = useRef({ turnId, scope, active })
  useEffect(() => {
    const last = previousActive.current
    previousActive.current = { turnId, scope, active }
    if (turnId && last.turnId === turnId && last.scope === scope && last.active && !active) resource.refresh()
  }, [turnId, scope, active, resource.refresh])
  useEffect(() => {
    if (!turnId || !active || resource.loading || resource.error) return
    const refresh = () => { if (!document.hidden) resource.refresh() }
    const interval = window.setInterval(refresh, 2000)
    document.addEventListener("visibilitychange", refresh)
    return () => { window.clearInterval(interval); document.removeEventListener("visibilitychange", refresh) }
  }, [turnId, active, resource.loading, resource.error, resource.refresh])
  useEffect(() => {
    const sync = () => setRequested(parseStepSelection(window.location.search))
    window.addEventListener("popstate", sync)
    return () => window.removeEventListener("popstate", sync)
  }, [])
  useEffect(() => {
    if (requested?.turnId === turnId) setOpen(true)
    if (turnId && requested?.turnId === turnId) writeVisitCursor(visitStorage(), turnId, requested.ordinal)
  }, [turnId, requested])
  const data = resource.data
  const run = data?.run
  const steps = data?.steps ?? []
  const selectedOrdinal = useMemo(() => {
    if (!turnId || !run) return null
    const deepLink = requested?.turnId === turnId ? requested : null
    const cursor = readVisitCursor(visitStorage(), turnId)
    const restored = cursor > 0 ? { turnId, ordinal: cursor } : null
    return resolveVisitSelection(steps, deepLink ?? restored, turnId, run.visit)
  }, [turnId, run?.visit, steps, requested])
  const selectedStep = selectedOrdinal === null ? undefined : steps.find(item => item.ordinal === selectedOrdinal)
  const visitCounts = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const item of steps) counts[item.node_id] = (counts[item.node_id] ?? 0) + 1
    return counts
  }, [steps])
  function selectVisit(ordinal: number) {
    if (!turnId) return
    const next = { turnId, ordinal }
    setRequested(next)
    setOpen(true)
    history.replaceState(null, "", `${location.pathname}${withStepSelection(location.search, next)}${location.hash}`)
  }
  if (resource.error) return <p role="alert" className="error">{t("graphs.visitsError")} <Button variant="ghost" size="sm" onClick={resource.refresh}>{t("graphs.retryVisits")}</Button></p>
  if (!data || !run) return null
  const publication = publications.find(item => item.graph.id === run.graph.id && item.graph.revision === run.graph.revision)
  const graphName = publication?.definition.name ?? run.graph.id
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
  const nodeModelLabel = (node: GraphPublication["definition"]["nodes"][number]) => "selection" in node && node.selection
    ? (models.find(model => model.alias === node.selection?.model)?.label ?? node.selection.model)
    : t(nodeKindLabelKeys[node.kind])
  return <details className="agent-graph-run" open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{t("graphs.graph")} {graphName} · r{run.graph.revision} · {run.node_id} · {t(`graphs.state.${run.state}`)} · {t("graphs.visitNumber", { number: formatNumber(run.visit) })}</summary>
    <section className="agent-graph-inspector" aria-label={t("graphs.visitInspector")}>
      <dl className="agent-graph-run-facts">
        <dt>{t("graphs.nodeVisit")}</dt><dd>{formatNumber(run.visit)}</dd>
        <dt>{t("graphs.transitions")}</dt><dd>{formatNumber(run.transitions)}</dd>
        <dt>{t("graphs.model")}</dt><dd>{run.selection ? ((models.find(model => model.alias === run.selection?.model)?.label ?? run.selection.model) + (run.selection.effort ? ` · ${effortLabel(run.selection.effort)}` : "")) : t("graphs.noModel")}</dd>
        <dt>{t("graphs.modelSteps")}</dt><dd>{formatNumber(run.model_steps)}</dd>
        <dt>{t("graphs.inferenceRequests")}</dt><dd>{formatNumber(run.inference_requests)}</dd>
        <dt>{t("graphs.toolCalls")}</dt><dd>{formatNumber(run.tool_calls)}</dd>
        <dt>{t("graphs.deadline")}</dt><dd>{formatDate(run.deadline, { dateStyle: "short", timeStyle: "short" })}</dd>
        <dt>{t("graphs.callableTools")}</dt><dd>{run.tools.length ? run.tools.map(tool => tool.kind === "builtin" ? tool.name : tool.operation).join(", ") : t("graphs.none")}</dd>
        <dt>{t("graphs.admittedManifest")}</dt><dd><code>{run.manifest_digest}</code></dd>
      </dl>
      <section className="agent-graph-run-limits" aria-label={t("graphs.limits.title")}>
        <h4>{t("graphs.limits.title")}</h4>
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
      {run.result && <ResultContractSummary result={run.result} />}
      <div className="agent-graph-inspector-layout">
        <nav className="agent-graph-visits" aria-label={t("graphs.visitTimeline")}>
          <h3>{t("graphs.visitTimeline")} <Badge variant="secondary">{formatNumber(steps.length)}</Badge></h3>
          {!steps.length ? <p className="muted">{t("graphs.visitNoSteps")}</p> : <ol>{steps.map(item => {
            const chosen = item.ordinal === selectedOrdinal
            return <li key={item.ordinal}><Button type="button" variant={chosen ? "secondary" : "ghost"}
              className="agent-graph-visit-button" aria-current={chosen ? "step" : undefined}
              aria-label={t("graphs.openVisit", { number: formatNumber(item.ordinal), node: item.node_id })}
              onClick={() => selectVisit(item.ordinal)}>
              <span className="agent-graph-visit-ordinal">{formatNumber(item.ordinal)}</span>
              <span className="agent-graph-visit-node">{item.node_id}</span>
              <small>{item.outcome ?? t("graphs.visitNoOutcome")}</small>
              {item.ordinal === run.visit && <Badge variant="outline">{t("graphs.visitCurrent")}</Badge>}
            </Button></li>
          })}</ol>}
        </nav>
        <div className="agent-graph-visit-detail">
          {selectedStep ? <VisitDetail step={selectedStep} pending={selectedStep.ordinal === run.visit && run.state === "active"}
            files={files.data} filesLoading={files.loading} filesError={files.error} retryFiles={files.refresh}
            sessionId={sessionId} models={models} onOpenArtifact={onOpenArtifact} />
            : <p className="muted">{t("graphs.visitNoSteps")}</p>}
        </div>
      </div>
      {publication && <section className="agent-graph-run-topology" aria-label={t("graphs.topology")}>
        <AgentGraphTopology
          nodes={publication.definition.nodes.map(item => ({ id: item.id, label: item.label, modelLabel: nodeModelLabel(item) }))}
          edges={publication.definition.edges.map(edge => ({ id: edge.id, source: edge.source_node_id, target: edge.target_node_id, label: edge.on_outcome }))}
          entry={publication.definition.entry_node_id} selected={selectedStep?.node_id}
          active={run.state === "active" ? run.node_id : undefined} visits={visitCounts}
          onSelect={nodeId => {
            const latest = steps.filter(item => item.node_id === nodeId).at(-1)
            if (latest) selectVisit(latest.ordinal)
          }} />
      </section>}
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
      {admin && <a href={`#settings/agent-graphs/${run.graph.id}`}>{t("graphs.openSettings")}</a>}
    </section>
  </details>
}
