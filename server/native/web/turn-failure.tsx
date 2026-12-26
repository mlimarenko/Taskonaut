import { useEffect, useRef, useState } from "react"
import { AlertCircle, Check, Copy, Download } from "lucide-react"
import { ActionGroup, Button } from "@/components/ui"
import { ApiError, csrfToken } from "./api"
import type { Turn } from "./conversation-state"
import { rootTurn } from "./work-timeline"
import { downloadDebugTrace } from "./debug-trace"
import { getTurnFailureDetails, type TurnFailureDetails as FailureDetails } from "./generated/api"
import { useI18n, t, admissionNotices, formatDate, formatNumber, gatewayBudgetExhaustedMessage, localizedError, localizedTurnError, turnFailureNotice } from "./i18n"
import { formatDuration } from "./agent-graph-run-presentation"
import { outcomeCause } from "./turn-outcome"
import { closeDetailsOnEscape } from "./disclosure"

function dateLabel(value?: string | null): string {
  if (!value) return t("workspace.notRecorded")
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? formatDate(date, { dateStyle: "short", timeStyle: "short" }) : value
}

export type TurnFailureInput = {
  sessionId: string; turn: Turn; canInspect: boolean; onDenied: () => void; noSavedAnswer?: boolean
  historical?: boolean
  onActivity?: () => void
  failureDetails?: FailureDetails | null
}

/** A newer queued turn does not erase the failure details of the last failed turn. */
export function newestFailedTurn(turns: readonly Turn[]): Turn | undefined {
  return turns.find(turn => turn.status === "failed")
}

/**
 * Every failed root turn keeps its own failure record inline in the transcript.
 * A later failed or successful turn never erases or overwrites an earlier turn's failure.
 */
export function failedTurnsByRoot(turns: readonly Turn[]): Map<string, Turn> {
  const byRoot = new Map<string, Turn>()
  const list = turns as Turn[]
  for (const turn of turns) {
    if (turn.status !== "failed") continue
    const rootId = rootTurn(turn, list)?.id ?? turn.id
    if (!byRoot.has(rootId)) byRoot.set(rootId, turn)
  }
  return byRoot
}

export function TurnFailure({ sessionId, turn, canInspect, onDenied, noSavedAnswer, historical, onActivity, failureDetails }: TurnFailureInput) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const [details, setDetails] = useState<FailureDetails | null>(failureDetails ?? null)
  const [loadError, setLoadError] = useState<unknown>(null)
  const [actionError, setActionError] = useState<unknown>(null)
  const [revision, setRevision] = useState(0)
  const [copied, setCopied] = useState(false)
  const [manualCopy, setManualCopy] = useState(false)
  const copyText = useRef<HTMLTextAreaElement>(null)
  useEffect(() => {
    if (manualCopy) copyText.current?.select()
  }, [manualCopy])
  const [downloading, setDownloading] = useState(false)
  const denied = useRef(onDenied)
  denied.current = onDenied
  const inspect = canInspect && (!historical || open)
  useEffect(() => {
    setDetails(failureDetails ?? null); setLoadError(null); setActionError(null); setCopied(false); setManualCopy(false)
    if (!inspect || failureDetails) return
    const controller = new AbortController()
    const token = csrfToken()
    void getTurnFailureDetails({
      path: { session_id: sessionId, turn_id: turn.id }, signal: controller.signal,
    }).then(({ data }) => {
      if (!controller.signal.aborted && csrfToken() === token) setDetails(data)
    }).catch(reason => {
      if (controller.signal.aborted || csrfToken() !== token) return
      setLoadError(reason)
      if (reason instanceof ApiError && [401, 403].includes(reason.status)) denied.current()
    })
    return () => controller.abort()
  }, [sessionId, turn.id, turn.error, inspect, revision, failureDetails])
  const elapsed = typeof turn.elapsed_seconds === "number" ? turn.elapsed_seconds
    : turn.finished_at && turn.created_at
      ? (Date.parse(turn.finished_at) - Date.parse(turn.created_at)) / 1000 : null
  const contextDetails = inspect && details?.session_id === sessionId && details.turn_id === turn.id ? details : null
  const notice = turnFailureNotice(turn.error)
  const chainCause = outcomeCause(contextDetails?.runtime?.exception_chain, contextDetails?.reasoning_only)
  const cause = chainCause !== "unknown" ? chainCause
    : turn.error === gatewayBudgetExhaustedMessage ? "gateway_budget"
    : (Object.keys(admissionNotices) as (keyof typeof admissionNotices)[]).find(key => admissionNotices[key] === turn.error) ?? "unknown"
  const guidance = cause === "prior_dispatch" ? t("runOutcome.priorHelp")
    : cause === "catalog_unavailable" ? t("runOutcome.catalogUnavailableHelp")
    : cause === "inference_access_denied" ? t("runOutcome.inferenceAccessDeniedHelp")
    : cause === "admission_timeout" ? t("runOutcome.admissionTimeoutHelp")
    : cause === "holds" ? t("runOutcome.holdsHelp")
    : cause === "budget" ? t("runOutcome.budgetHelp")
    : cause === "gateway_budget" ? t("runOutcome.gatewayBudgetHelp")
    : cause === "connection" ? t("runOutcome.connectionHelp")
    : contextDetails?.unverified_actions ? null
    : notice === "rate-limit" ? t("workspace.turnFailureRateLimitGuidance")
    : notice === "overload" ? t("workspace.turnFailureOverloadGuidance")
    : notice === "unavailable" ? t("workspace.turnFailureUnavailableGuidance")
    : notice === "quota-exceeded" ? t("workspace.turnFailureQuotaExceededGuidance")
    : notice === "non-text-input" ? `${localizedTurnError(turn.error)} ${t("workspace.turnFailureNonTextInputGuidance")}`
    : t("workspace.turnFailureGuidance")
  const duration = elapsed === null || !Number.isFinite(elapsed) || elapsed < 0 ? null
    : elapsed > 0 && elapsed < 1 ? t("workspace.elapsedUnderSecond") : formatDuration(Math.round(elapsed) * 1000)
  const title = cause === "unknown" ? t("workspace.workError") : t("runOutcome.title", { cause: t(`runOutcome.cause.${cause}`) })
  const summary = <div className="turn-failure-head">
      {!historical && <AlertCircle size={17} aria-hidden="true" />}
      <div>
        <p className="turn-failure-title">{title}{duration && ` · ${duration}`}</p>
        <p className="turn-failure-guidance">
          {noSavedAnswer && `${t("workspace.noSavedAnswer")} `}
          {contextDetails && `${contextDetails.confirmed_actions
            ? t("runOutcome.confirmed", { number: formatNumber(contextDetails.confirmed_actions) })
            : t("runOutcome.noConfirmed")} `}
          {guidance}
          {contextDetails && contextDetails.unverified_actions > 0 && ` ${t("runOutcome.unverified", { number: formatNumber(contextDetails.unverified_actions) })}`}
        </p>
        {contextDetails && (contextDetails.completed_steps > 0 || contextDetails.completed_tool_calls > 0) && <p className="turn-failure-guidance">
          {t("workspace.turnFailureCompletedWork", {
            steps: formatNumber(contextDetails.completed_steps),
            tools: formatNumber(contextDetails.completed_tool_calls),
          })}
          {contextDetails.last_completed_step && ` ${t("workspace.turnFailureLastCompletedStep", { step: contextDetails.last_completed_step })}`}
        </p>}
        {canInspect && onActivity && <Button type="button" size="sm" variant="outline" className="failure-activity" onClick={onActivity}>
          {t("chat.activity")}
        </Button>}
      </div>
    </div>
  return <section className={`turn-failure${historical ? " is-historical" : ""}`} aria-label={t("workspace.workError")}>
    {!historical && summary}
    <details className="turn-failure-details" onKeyDown={closeDetailsOnEscape} onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{historical ? t("runOutcome.history") : t("workspace.details")}</summary>
      {historical && open && summary}
      <div className="turn-failure-body">
        <div className="failure-context">
          <dl className="failure-metadata failure-metadata-timing">
            <div><dt>{t("workspace.submitted")}</dt><dd>{dateLabel(contextDetails?.created_at ?? turn.created_at)}</dd></div>
            <div><dt>{t("workspace.finished")}</dt><dd>{dateLabel(contextDetails?.finished_at ?? turn.finished_at)}</dd></div>
            {Boolean(contextDetails?.models.length) && <div><dt>{t("runOutcome.models")}</dt><dd>{contextDetails?.models.join(", ")}</dd></div>}
            {contextDetails?.usage.requests !== undefined && <div><dt>{t("runOutcome.requests")}</dt><dd>{formatNumber(contextDetails.usage.requests)}</dd></div>}
          </dl>
          <details className="failure-diagnostics" onKeyDown={closeDetailsOnEscape}>
            <summary>{t("workspace.diagnostics")}</summary>
            <dl className="failure-metadata failure-metadata-identifiers">
              <div><dt>{t("workspace.turnId")}</dt><dd><code>{turn.id}</code></dd></div>
              <div><dt>{t("workspace.sessionId")}</dt><dd><code>{sessionId}</code></dd></div>
              {contextDetails && <div><dt>{t("workspace.workflowId")}</dt><dd><code>{contextDetails.workflow_id}</code></dd></div>}
            </dl>
          </details>
        </div>
        {turn.error && cause === "unknown" && !notice && <><h3>{t("workspace.turnFailureReason")}</h3>
          <p className="turn-failure-reason">{localizedTurnError(turn.error)}</p></>}
        {!canInspect ? <p className="muted">{t("workspace.privateActivity")}</p>
          : loadError ? <div role="status"><p>{t("workspace.refreshWorkError")}</p>
            <Button type="button" variant="outline" size="sm" onClick={() => setRevision(value => value + 1)}>{t("workspace.retryDetails")}</Button></div>
            : !contextDetails ? open && <p className="muted" role="status">{t("workspace.loadingFailure")}</p> : <>
              <ActionGroup className="failure-actions">
                <Button type="button" variant="outline" size="sm" onClick={async () => {
                  setActionError(null); setCopied(false)
                  try { await navigator.clipboard.writeText(JSON.stringify(contextDetails, null, 2)); setCopied(true); setManualCopy(false) }
                  catch { setManualCopy(true); copyText.current?.select() }
                }}>{copied ? <Check size={14} /> : <Copy size={14} />}{copied ? t("workspace.copiedDetails") : t("workspace.copyDetails")}</Button>
                <Button type="button" variant="outline" size="sm" disabled={downloading} onClick={async () => {
                  setDownloading(true); setActionError(null)
                  try { await downloadDebugTrace(sessionId) }
                  catch (reason) { setActionError(reason) }
                  finally { setDownloading(false) }
                }}><Download size={14} />{downloading ? t("workspace.downloading") : t("workspace.downloadTrace")}</Button>
              </ActionGroup>
              {Boolean(actionError) && <p className="error" role="alert">{localizedError(actionError)}</p>}
              {manualCopy && <label className="failure-copy"><span role="status">{t("runOutcome.copyManual")}</span>
                <textarea className="turn-failure-record" ref={copyText} readOnly rows={5} value={JSON.stringify(contextDetails, null, 2)} /></label>}
              {contextDetails.recent_failures.length > 0 && <details className="failure-diagnostics" onKeyDown={closeDetailsOnEscape}>
                <summary>{t("workspace.recentToolErrors")} ({contextDetails.recent_failures.length})</summary>
                <p className="muted">{t("workspace.errorsRecovered")}</p>
                {contextDetails.recent_failures.map((failure, index) => <article className="failure-tool" key={`${failure.id}:${index}`}>
                    <header><code>{failure.tool}</code><time dateTime={failure.timestamp ?? undefined}>{dateLabel(failure.timestamp)}</time></header>
                    {failure.restricted ? <p className="muted">{t("workspace.privateTool")}</p>
                      : <pre tabIndex={0} aria-label={t("workspace.toolError", { name: failure.tool })}>{failure.error || t("workspace.noErrorText")}</pre>}
                    {failure.truncated && <p className="muted">{t("workspace.firstCharacters", { number: formatNumber(6000) })}</p>}
                  </article>)}
                {contextDetails.failures_limited && <p className="muted">{t("workspace.failuresLimited")}</p>}
              </details>}
              {contextDetails.runtime && <details className="failure-diagnostics" onKeyDown={closeDetailsOnEscape}>
                <summary>{t("workspace.runtimeCause")}</summary><ol className="failure-causes">{contextDetails.runtime.exception_chain.map((cause, index) => <li key={index}>
                  <code>{cause.application_type ?? cause.type}</code>
                  {cause.activity_type && <span>{t("workspace.activityLabel")}: <code>{cause.activity_type}</code>{cause.activity_id && <> · ID {cause.activity_id}</>}</span>}
                </li>)}</ol>
              </details>}
              {contextDetails.last_action && <p className="failure-last-action">{t("workspace.lastAction")}: <code>{contextDetails.last_action.tool}</code> · {contextDetails.last_action.status}</p>}
              {contextDetails.usage.input_tokens !== undefined && <p className="muted">{t("workspace.inputTokens")}: {formatNumber(contextDetails.usage.input_tokens)}</p>}
              {contextDetails.usage.output_tokens !== undefined && <p className="muted">{t("workspace.outputTokens")}: {formatNumber(contextDetails.usage.output_tokens)}</p>}
              {contextDetails.usage.partial_tokens && <p className="muted">{t("runOutcome.partialTokens")}</p>}
            </>}
      </div>
    </details>
  </section>
}

export function SaveWarningNotice({ warning }: { warning: string }) {
  const { t } = useI18n()
  return <section className="turn-failure is-session-warning" aria-label={t("workspace.sessionWarning")}>
    <div className="turn-failure-head" role="status">
      <AlertCircle size={17} aria-hidden="true" />
      <div><p className="turn-failure-title">{t("workspace.sessionWarning")}</p></div>
    </div>
    <details className="turn-failure-details" onKeyDown={closeDetailsOnEscape}>
      <summary>{t("workspace.details")}</summary>
      <div className="turn-failure-body">
        <h3>{t("workspace.saveWarningTechnical")}</h3>
        <pre className="turn-failure-record" tabIndex={0}>{warning}</pre>
      </div>
    </details>
  </section>
}
