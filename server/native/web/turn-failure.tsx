import { useEffect, useRef, useState } from "react"
import { AlertCircle, Check, Copy, Download } from "lucide-react"
import { ActionGroup, Button } from "@piping-space/ui"
import { ApiError, csrfToken } from "./api"
import type { Turn } from "./conversation-state"
import { rootTurn } from "./work-timeline"
import { downloadDebugTrace } from "./debug-trace"
import { getTurnFailureDetails, type TurnFailureDetails as FailureDetails } from "./generated/api"
import { useI18n, t, formatDate, formatNumber, localizedError, localizedTurnError, turnFailureNotice, InterfaceError } from "./i18n"
import { closeDetailsOnEscape } from "./disclosure"

function dateLabel(value?: string | null): string {
  if (!value) return t("workspace.notRecorded")
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? formatDate(date, { dateStyle: "short", timeStyle: "short" }) : value
}

export type TurnFailureInput = {
  sessionId: string; turn: Turn; canInspect: boolean; onDenied: () => void; noSavedAnswer?: boolean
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

export function TurnFailure({ sessionId, turn, canInspect, onDenied, noSavedAnswer }: TurnFailureInput) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const [details, setDetails] = useState<FailureDetails | null>(null)
  const [loadError, setLoadError] = useState<unknown>(null)
  const [actionError, setActionError] = useState<unknown>(null)
  const [revision, setRevision] = useState(0)
  const [copied, setCopied] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const denied = useRef(onDenied)
  denied.current = onDenied
  useEffect(() => {
    setDetails(null); setLoadError(null); setActionError(null); setCopied(false)
    if (!open || !canInspect) return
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
  }, [sessionId, turn.id, turn.error, open, canInspect, revision])
  const elapsed = turn.finished_at && turn.created_at
    ? (Date.parse(turn.finished_at) - Date.parse(turn.created_at)) / 1000 : null
  const contextDetails = canInspect ? details : null
  const notice = turnFailureNotice(turn.error)
  const guidance = notice === "rate-limit" ? t("workspace.turnFailureRateLimitGuidance")
    : notice === "overload" ? t("workspace.turnFailureOverloadGuidance")
    : notice === "non-text-input" ? `${localizedTurnError(turn.error)} ${t("workspace.turnFailureNonTextInputGuidance")}`
    : t("workspace.turnFailureGuidance")
  const duration = elapsed !== null && Number.isFinite(elapsed)
    ? elapsed > 0 && elapsed < 1
      ? t("workspace.elapsedUnderSecond")
      : t("workspace.seconds", { count: Math.max(0, Math.round(elapsed)) })
    : t("workspace.notRecorded")
  return <section className="turn-failure" aria-label={t("workspace.workError")}>
    <div className="turn-failure-head" role="alert">
      <AlertCircle size={17} aria-hidden="true" />
      <div>
        <p className="turn-failure-title">{t("workspace.workError")}</p>
        <p className="turn-failure-guidance">{noSavedAnswer ? `${t("workspace.noSavedAnswer")} ` : null}{guidance}</p>
      </div>
    </div>
    <details className="turn-failure-details" onKeyDown={closeDetailsOnEscape} onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>{t("workspace.details")}</summary>
      <div className="turn-failure-body">
        <div className="failure-context">
          <h3>{t("workspace.runContext")}</h3>
          <dl className="failure-metadata failure-metadata-summary">
            <div><dt>{t("workspace.model")}</dt><dd>{contextDetails?.model ?? turn.model ?? t("workspace.notRecorded")}</dd></div>
            <div><dt>{t("workspace.totalTime")}</dt><dd>{duration}</dd></div>
          </dl>
          <dl className="failure-metadata failure-metadata-timing">
            <div><dt>{t("workspace.submitted")}</dt><dd>{dateLabel(contextDetails?.created_at ?? turn.created_at)}</dd></div>
            <div><dt>{t("workspace.finished")}</dt><dd>{dateLabel(contextDetails?.finished_at ?? turn.finished_at)}</dd></div>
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
        {turn.error && <><h3>{t("workspace.turnFailureReason")}</h3>
          <p className="turn-failure-reason">{localizedTurnError(turn.error)}</p></>}
        {!canInspect ? <p className="muted">{t("workspace.privateActivity")}</p>
          : loadError ? <div role="alert"><p className="error">{localizedError(loadError)}</p>
            <Button type="button" variant="outline" size="sm" onClick={() => setRevision(value => value + 1)}>{t("workspace.retryDetails")}</Button></div>
            : !details ? <p className="muted" role="status">{t("workspace.loadingFailure")}</p> : <>
              <ActionGroup className="failure-actions">
                <Button type="button" variant="outline" size="sm" onClick={async () => {
                  setActionError(null)
                  try { await navigator.clipboard.writeText(JSON.stringify(details, null, 2)); setCopied(true) }
                  catch { setActionError(new InterfaceError("workspace.copyFailure")) }
                }}>{copied ? <Check size={14} /> : <Copy size={14} />}{copied ? t("workspace.copiedDetails") : t("workspace.copyDetails")}</Button>
                <Button type="button" variant="outline" size="sm" disabled={downloading} onClick={async () => {
                  setDownloading(true); setActionError(null)
                  try { await downloadDebugTrace(sessionId) }
                  catch (reason) { setActionError(reason) }
                  finally { setDownloading(false) }
                }}><Download size={14} />{downloading ? t("workspace.downloading") : t("workspace.downloadTrace")}</Button>
              </ActionGroup>
              {Boolean(actionError) && <p className="error" role="alert">{localizedError(actionError)}</p>}
              <section aria-label={t("workspace.recentToolFailures")}><h3>{t("workspace.recentToolErrors")}</h3>
                <p className="muted">{t("workspace.errorsRecovered")}</p>
                {details.recent_failures.length === 0 ? <p className="muted">{t("workspace.noFailedTool")}</p>
                  : details.recent_failures.map((failure, index) => <article className="failure-tool" key={`${failure.id}:${index}`}>
                    <header><code>{failure.tool}</code><time dateTime={failure.timestamp ?? undefined}>{dateLabel(failure.timestamp)}</time></header>
                    {failure.restricted ? <p className="muted">{t("workspace.privateTool")}</p>
                      : <pre tabIndex={0} aria-label={t("workspace.toolError", { name: failure.tool })}>{failure.error || t("workspace.noErrorText")}</pre>}
                    {failure.truncated && <p className="muted">{t("workspace.firstCharacters", { number: formatNumber(6000) })}</p>}
                  </article>)}
                {details.failures_limited && <p className="muted">{t("workspace.failuresLimited")}</p>}
              </section>
              {details.runtime && <section aria-label={t("workspace.runtimeCause")}>
                <h3>{t("workspace.runtimeCause")}</h3><ol className="failure-causes">{details.runtime.exception_chain.map((cause, index) => <li key={index}>
                  <code>{cause.application_type ?? cause.type}</code>
                  {cause.activity_type && <span>{t("workspace.activityLabel")}: <code>{cause.activity_type}</code>{cause.activity_id && <> · ID {cause.activity_id}</>}</span>}
                </li>)}</ol>
              </section>}
              {details.last_action && <p className="failure-last-action">{t("workspace.lastAction")}: <code>{details.last_action.tool}</code> · {details.last_action.status}</p>}
              {details.usage.input_tokens !== undefined && <p className="muted">{t("workspace.inputTokens")}: {formatNumber(details.usage.input_tokens)}
                {details.usage.output_tokens !== undefined && <> · {t("workspace.outputTokens")}: {formatNumber(details.usage.output_tokens)}</>}</p>}
              {details.notes.map(note => <p className="muted" key={note}>{note}</p>)}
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
