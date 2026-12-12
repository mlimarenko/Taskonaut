import { useEffect, useId, useRef, useState, type RefObject } from "react"
import { RefreshCw, Terminal } from "lucide-react"
import { Button } from "@/components/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { appendActionWindow, type ActionSide } from "./action-window"
import { ApiError, csrfToken } from "./api"
import { definitiveReadDenial } from "./conversation-read-state"
import { getTurnAction, type WorkActionDetail as ActionDetail } from "./generated/api"
import { useLoadMoreFocus } from "./use-load-more-focus"
import type { ActionSelection } from "./workspace-types"
import { useI18n, formatDate, formatNumber, localizedError, InterfaceError } from "./i18n"
import "./action-panel.css"
import "./page-controls.css"

type Pending = ActionSide | "detail" | null

function useActionPage(side: ActionSide, detail: ActionDetail | null, pending: Pending, error: unknown,
  retry: RefObject<HTMLButtonElement | null>, onMore: (side: ActionSide) => void) {
  const text = useRef<HTMLPreElement>(null)
  const next = detail?.[`${side}_window`].next_offset
  const { buttonProps } = useLoadMoreFocus({
    loading: pending !== null,
    snapshot: () => ({ next, height: text.current?.scrollHeight ?? 0 }),
    resolve: before => {
      if (!detail) return retry.current
      if (!text.current || next === before.next) return null
      // Keep a few lines of context above the start of the new text.
      text.current.scrollTop = Math.max(0, before.height - text.current.clientHeight / 4)
      return text.current
    },
    onMore: () => onMore(side),
  })
  return { side, text, buttonProps, error, loading: pending === side }
}

function ActionValue({ detail, page }: { detail: ActionDetail; page: ReturnType<typeof useActionPage> }) {
  const { t } = useI18n()
  const { side, text, buttonProps, error, loading } = page
  const errorId = useId()
  const value = detail[side], window = detail[`${side}_window`]
  const label = side === "input" ? t("workspace.actionInput") : t("workspace.actionOutput")
  const load = side === "input" ? t("workspace.loadMoreInput") : t("workspace.loadMoreOutput")
  return <section className="action-value" aria-label={label}>
    <h3>{label}</h3>
    {value !== null && <pre className="paged-text" ref={text} tabIndex={0} aria-label={label} aria-busy={loading}>{value || t("workspace.emptyPayload")}</pre>}
    <p role="status">{loading ? t("workspace.loadingAction")
      : window.state === "restricted" ? t("workspace.payloadRestricted")
      : window.state === "unavailable" ? t("workspace.payloadUnavailable")
        : window.next_offset !== null ? window.total_chars === null ? t("workspace.payloadMoreUnknown", { loaded: formatNumber(window.next_offset) }) : t("workspace.payloadMore", { loaded: formatNumber(window.next_offset), total: formatNumber(window.total_chars) })
          : window.state === "partial" ? t("workspace.payloadPartial") : t("workspace.payloadComplete")}</p>
    {error && !loading ? <p id={errorId} role="alert" className="error">{localizedError(error)}</p> : null}
    {window.next_offset !== null && <Button type="button" variant="outline" {...buttonProps}
      aria-describedby={error && !loading ? errorId : undefined} aria-label={error ? `${t("workspace.retry")}: ${label}` : undefined}>
      {error ? t("workspace.retry") : load}
    </Button>}
  </section>
}

export function ActionPanel({ action, active, onDenied }: {
  action: ActionSelection; active: boolean; onDenied: () => void
}) {
  const { t } = useI18n()
  const [detail, setDetail] = useState<ActionDetail | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [pageErrors, setPageErrors] = useState<Partial<Record<ActionSide, unknown>>>({})
  const [pending, setPending] = useState<Pending>(null)
  const loading = pending !== null
  const [revision, setRevision] = useState(0)
  const [capture, setCapture] = useState<{ owner: string; id: string } | null>(null)
  const versionId = useId()
  const request = useRef<((side: ActionSide) => void) | null>(null)
  const retry = useRef<HTMLButtonElement>(null)
  const refresh = useRef<HTMLButtonElement>(null)
  const more = (side: ActionSide) => request.current?.(side)
  const input = useActionPage("input", detail, pending, pageErrors.input, retry, more)
  const output = useActionPage("output", detail, pending, pageErrors.output, retry, more)
  const denied = useRef(onDenied)
  denied.current = onDenied
  const token = csrfToken()
  const owner = `${action.sessionId}:${action.turnId}:${action.toolId}:${action.agentId ?? ""}:${token}`
  const captureId = capture?.owner === owner ? capture.id : undefined
  useEffect(() => {
    setDetail(null); setError(null); setPageErrors({}); setPending(null)
    if (!active) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let settlingReads = 0
    let currentDetail: ActionDetail | null = null
    let inFlight = false
    let paged = false
    const options = {
      path: { session_id: action.sessionId, turn_id: action.turnId, action_id: action.toolId },
      signal: controller.signal,
    }
    async function read(side?: ActionSide) {
      if (inFlight) return
      const previous = currentDetail
      const offset = side && previous ? previous[`${side}_window`].next_offset : null
      if (side && (offset === null || !previous)) return
      clearTimeout(timer)
      if (side) paged = true
      inFlight = true
      setPending(side ?? "detail")
      try {
        const { data: value } = await getTurnAction({ ...options, query: {
          agent_id: action.agentId, limit: 100000, capture_id: previous?.source_capture?.id ?? captureId,
          ...(side && previous ? { revision: previous.revision, input_offset: side === "input" ? offset! : 0, output_offset: side === "output" ? offset! : 0 } : {}),
        } })
        if (controller.signal.aborted || csrfToken() !== token) return
        if (side && previous) {
          currentDetail = appendActionWindow(previous, value, side)
          setPageErrors(errors => ({ ...errors, [side]: undefined }))
        } else currentDetail = value
        setDetail(currentDetail); setError(null)
        // Lifecycle events can arrive just before their result snapshot is saved.
        if (!paged && !value.source_capture && (value.status === "running" || (!value.restricted && value.output === null && settlingReads++ < 3)))
          timer = setTimeout(() => void read(), 2000)
      } catch (reason) {
        if (controller.signal.aborted || csrfToken() !== token) return
        const deniedAccess = definitiveReadDenial(reason)
        const conflict = reason instanceof ApiError && reason.status === 409
        if (side && previous && !deniedAccess && !conflict && !(reason instanceof InterfaceError)) {
          setPageErrors(errors => ({ ...errors, [side]: reason }))
        } else {
          currentDetail = null; setDetail(null); setPageErrors({})
          setError(conflict ? new InterfaceError("workspace.payloadChanged") : reason)
          if (deniedAccess) denied.current()
        }
      } finally {
        inFlight = false
        if (!controller.signal.aborted && csrfToken() === token) setPending(null)
      }
    }
    request.current = side => { void read(side) }
    void read()
    return () => { request.current = null; controller.abort(); clearTimeout(timer) }
  }, [action.sessionId, action.turnId, action.toolId, action.agentId, active, revision, token, captureId])
  const elapsed = detail?.finished_at ? (Date.parse(detail.finished_at) - Date.parse(detail.created_at)) / 1000 : null
  const status = detail?.status === "running" ? t("workspace.statusWorking") : detail?.status === "completed" ? t("workspace.statusCompleted") : detail?.status === "failed" ? t("workspace.statusFailed") : t("workspace.statusInterrupted")
  const source = detail?.source_completeness === "complete" ? t("workspace.sourceComplete")
    : detail?.source_completeness === "partial" ? t("workspace.sourcePartial") : t("workspace.sourceUnknown")
  function reload() {
    if (!active || loading) return
    refresh.current?.focus()
    setRevision(value => value + 1)
  }
  return <section className="action-panel" aria-label={t("workspace.actionDetails")}>
    <header><Terminal size={18} aria-hidden="true" /><div><h2>{action.name}</h2>
      {detail && <p role="status" className={detail.status === "failed" ? "error" : "muted"}>
        {status}{elapsed !== null && Number.isFinite(elapsed) ? ` · ${formatNumber(Math.max(0, Math.round(elapsed)), { style: "unit", unit: "second", unitDisplay: "narrow" })}` : ""}
      </p>}</div>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button ref={refresh} type="button" variant="ghost" size="icon-sm" aria-label={t("workspace.refreshAction")}
            aria-disabled={!active || loading} onClick={reload}><RefreshCw size={15} aria-hidden="true" /></Button>
        </TooltipTrigger>
        <TooltipContent>{t("workspace.refreshAction")}</TooltipContent>
      </Tooltip>
    </header>
    {error ? <div className="panel-load-error" role="alert"><p className="error">{localizedError(error)}</p><Button ref={retry} type="button" variant="outline" onClick={reload}>{t("workspace.retry")}</Button></div>
      : !detail ? <p className="muted" role="status">{active ? t("workspace.loadingAction") : t("workspace.openAction")}</p>
        : detail.restricted ? <p className="muted">{t("workspace.actionPrivate")}</p> : <>
           <p className="action-scope">{detail.content_scope === "original_source_capture" ? t("workspace.originalCapture") : t("workspace.retainedPayload")} {source} {t("workspace.privateRedacted")}</p>
           {detail.source_capture && <section className="action-capture" aria-label={t("workspace.sourceCapture")}>
             {detail.source_capture.kind === "search" && <p>{t("workspace.searchNotFullSource")}</p>}
             <label htmlFor={versionId}>{t("workspace.immutableObservation")}</label>
             <Select value={detail.source_capture.id} disabled={loading} onValueChange={id => {
               if (id === detail.source_capture?.id) return
               refresh.current?.focus()
               setDetail(null)
               setCapture({ owner, id })
             }}>
               <SelectTrigger id={versionId} title={detail.source_capture.versions.find(version => version.id === detail.source_capture?.id)?.created_at}>
                 <SelectValue />
               </SelectTrigger>
               <SelectContent>
                 {detail.source_capture.versions.map((version, index) => (
                   <SelectItem key={version.id} value={version.id}>
                     {index === 0 ? t("workspace.firstObservation") : t("workspace.observationNumber", { number: formatNumber(index + 1) })} · {formatDate(version.created_at, { dateStyle: "short", timeStyle: "short" })} · {t("workspace.bytes", { count: version.bytes })}
                   </SelectItem>
                 ))}
               </SelectContent>
             </Select>
             <dl><dt>{t("workspace.selectedScope")}</dt><dd>{detail.source_capture.selected_scope}</dd><dt>{t("workspace.observedScope")}</dt><dd>{detail.source_capture.observed_scope}</dd>
               <dt>{t("workspace.sourceRevision")}</dt><dd>{detail.source_capture.source_revision ?? t("workspace.notRetained")}</dd>
               <dt>{t("workspace.originalCoordinates")}</dt><dd>{detail.source_capture.original_coordinates.start == null ? "?" : formatNumber(detail.source_capture.original_coordinates.start)}–{detail.source_capture.original_coordinates.end == null ? "?" : formatNumber(detail.source_capture.original_coordinates.end)} / {detail.source_capture.original_coordinates.total == null ? "?" : formatNumber(detail.source_capture.original_coordinates.total)} {detail.source_capture.original_coordinates.unit === "bytes" ? t("workspace.unitBytes") : detail.source_capture.original_coordinates.unit === "chars" ? t("workspace.unitCharacters") : t("workspace.completenessUnknown")}{detail.source_capture.original_coordinates.has_more === true ? ` · ${t("workspace.moreSource")}` : ""}</dd>
               <dt>{t("workspace.readability")}</dt><dd>{detail.source_capture.readability === "readable" ? t("workspace.readable") : detail.source_capture.readability === "processing" ? t("workspace.processing") : detail.source_capture.readability === "failed" ? t("workspace.statusFailed") : detail.source_capture.readability === "unavailable" ? t("workspace.unavailable") : t("workspace.completenessUnknown")}</dd><dt>{t("workspace.retention")}</dt><dd>{detail.source_capture.retention === "budget_exhausted" ? t("workspace.captureBudgetExhausted") : t("workspace.completeObservation")} · {t("workspace.observedCharacters", { retained: formatNumber(detail.source_capture.retained_output_chars), observed: formatNumber(detail.source_capture.observed_output_chars) })}</dd>
             </dl>
             {detail.source_capture.staleness === "observed_revision_changed" && <p role="status">{t("workspace.laterRevision", { revision: detail.source_capture.later_source_revision ?? "—" })}</p>}
           </section>}
            <ActionValue detail={detail} page={input} />
            <ActionValue detail={detail} page={output} />
        </>}
  </section>
}
