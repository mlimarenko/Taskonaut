import { useEffect, useId, useRef, useState } from "react"
import { RefreshCw, Terminal } from "lucide-react"
import { Button } from "@piping-space/ui"
import { Badge } from "@/components/ui/badge"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { ApiError, csrfToken } from "./api"
import { getTurnAction, type WorkActionDetail as ActionDetail } from "./generated/api"
import type { ActionSelection } from "./workspace-types"
import { useI18n, formatDate, formatNumber, localizedError, InterfaceError } from "./i18n"
import "./action-panel.css"

function ActionValue({ side, value, window, loading, onMore, completeness }: {
  side: "input" | "output"; value: string | null; window: ActionDetail["input_window"]; loading: boolean; onMore: () => void; completeness: ActionDetail["source_completeness"]
}) {
  const { t } = useI18n()
  const label = side === "input" ? t("workspace.actionInput") : t("workspace.actionOutput")
  const completenessLabel = completeness === "complete" ? t("workspace.completenessComplete") : completeness === "partial" ? t("workspace.completenessPartial") : t("workspace.completenessUnknown")
  let text = value
  if (value) {
    try {
      const parsed = JSON.parse(value)
      text = side === "input" && typeof parsed?.command === "string" && Object.keys(parsed).length === 1
        ? parsed.command : JSON.stringify(parsed, null, 2)
    } catch { /* Plain command/output. */ }
  }
  return <section className="action-value" aria-label={label}>
    <h3>{label}</h3>
    {text !== null ? <pre tabIndex={0} aria-label={label}>{text || t("workspace.emptyPayload")}</pre> : null}
    <p role="status">{window.state === "restricted" ? t("workspace.payloadRestricted")
      : window.state === "unavailable" ? t("workspace.payloadUnavailable")
        : window.next_offset !== null ? window.total_chars === null ? t("workspace.payloadMoreUnknown", { loaded: formatNumber(window.next_offset) }) : t("workspace.payloadMore", { loaded: formatNumber(window.next_offset), total: formatNumber(window.total_chars) })
          : window.state === "partial" ? t("workspace.payloadPartial")
            : t("workspace.payloadComplete", { completeness: completenessLabel })}</p>
    {window.next_offset !== null && <Button type="button" variant="outline" size="sm" disabled={loading} onClick={onMore}>{side === "input" ? t("workspace.loadMoreInput") : t("workspace.loadMoreOutput")}</Button>}
  </section>
}

export function ActionPanel({ action, active, onDenied }: {
  action: ActionSelection; active: boolean; onDenied: () => void
}) {
  const { t } = useI18n()
  const [detail, setDetail] = useState<ActionDetail | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [loading, setLoading] = useState(false)
  const [revision, setRevision] = useState(0)
  const [capture, setCapture] = useState<{ owner: string; id: string } | null>(null)
  const versionId = useId()
  const request = useRef<((side: "input" | "output") => void) | null>(null)
  const denied = useRef(onDenied)
  denied.current = onDenied
  const token = csrfToken()
  const owner = `${action.sessionId}:${action.turnId}:${action.toolId}:${action.agentId ?? ""}:${token}`
  const captureId = capture?.owner === owner ? capture.id : undefined
  useEffect(() => {
    setDetail(null); setError(""); setLoading(false)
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
    async function read(side?: "input" | "output") {
      if (inFlight) return
      const previous = currentDetail
      const offset = side && previous ? previous[`${side}_window`].next_offset : null
      if (side && (offset === null || !previous)) return
      clearTimeout(timer)
      if (side) paged = true
      inFlight = true
      setLoading(true)
      try {
        const { data: value } = await getTurnAction({ ...options, query: {
          agent_id: action.agentId, limit: 100000, capture_id: previous?.source_capture?.id ?? captureId,
          ...(side && previous ? { revision: previous.revision, input_offset: side === "input" ? offset! : 0, output_offset: side === "output" ? offset! : 0 } : {}),
        } })
        if (controller.signal.aborted || csrfToken() !== token) return
        if (side && previous) {
          if (value.revision !== previous.revision || value[`${side}_window`].offset !== offset) {
            currentDetail = null; setDetail(null)
            setError(new InterfaceError("workspace.payloadChanged"))
            return
          }
          currentDetail = { ...previous, [side]: (previous[side] ?? "") + (value[side] ?? ""),
            [`${side}_window`]: value[`${side}_window`], [`${side}_truncated`]: value[`${side}_truncated`] }
        } else currentDetail = value
        setDetail(currentDetail); setError("")
        // Lifecycle events can arrive just before their result snapshot is saved.
        if (!paged && !value.source_capture && (value.status === "running" || (!value.restricted && value.output === null && settlingReads++ < 3)))
          timer = setTimeout(() => void read(), 2000)
      } catch (reason) {
        if (controller.signal.aborted || csrfToken() !== token) return
        currentDetail = null; setDetail(null)
        setError(reason instanceof ApiError && reason.status === 409
          ? new InterfaceError("workspace.payloadChanged") : reason)
        if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) denied.current()
      } finally {
        inFlight = false
        if (!controller.signal.aborted && csrfToken() === token) setLoading(false)
      }
    }
    request.current = side => { void read(side) }
    void read()
    return () => { request.current = null; controller.abort(); clearTimeout(timer) }
  }, [action.sessionId, action.turnId, action.toolId, action.agentId, active, revision, token, captureId])
  const elapsed = detail?.finished_at ? (Date.parse(detail.finished_at) - Date.parse(detail.created_at)) / 1000 : null
  const status = detail?.status === "running" ? t("workspace.statusWorking") : detail?.status === "completed" ? t("workspace.statusCompleted") : detail?.status === "failed" ? t("workspace.statusFailed") : t("workspace.statusInterrupted")
  const completeness = detail?.source_completeness === "complete" ? t("workspace.completenessComplete") : detail?.source_completeness === "partial" ? t("workspace.completenessPartial") : t("workspace.completenessUnknown")
  return <section className="action-panel" aria-label={t("workspace.actionDetails")}>
    <header><Terminal size={18} aria-hidden="true" /><div><h2>{action.name}</h2>
      {detail && <p role="status" className={detail.status === "failed" ? "error" : "muted"}>
        {status}{elapsed !== null && Number.isFinite(elapsed) ? ` · ${formatNumber(Math.max(0, Math.round(elapsed)), { style: "unit", unit: "second", unitDisplay: "narrow" })}` : ""}
      </p>}</div>
      <Button type="button" variant="ghost" size="icon-sm" aria-label={t("workspace.refreshAction")} disabled={!active || loading}
        onClick={() => setRevision(value => value + 1)}><RefreshCw size={15} /></Button>
    </header>
    <p className="action-scope">{detail?.content_scope === "original_source_capture" ? t("workspace.originalCapture") : t("workspace.retainedPayload")} · {t("workspace.sourceCompleteness", { completeness })}</p>
    {error ? <div role="alert"><p className="error">{localizedError(error)}</p><Button variant="outline" size="sm" onClick={() => setRevision(value => value + 1)}>{t("workspace.retry")}</Button></div>
      : !detail ? <p className="muted" role="status">{active ? t("workspace.loadingAction") : t("workspace.openAction")}</p>
        : detail.restricted ? <p className="muted">{t("workspace.actionPrivate")}</p> : <>
           {detail.source_capture && <section className="action-capture" aria-label={t("workspace.sourceCapture")}>
             <div className="action-capture-heading"><h3>{t("workspace.retainedContext")}</h3><Badge variant="outline">{detail.source_capture.kind === "search" ? t("workspace.searchNotFullSource") : detail.source_capture.read_window === "complete" ? t("workspace.completenessComplete") : detail.source_capture.read_window === "search_result" ? t("workspace.searchResult") : t("workspace.unavailable")}</Badge></div>
             <label htmlFor={versionId}>{t("workspace.immutableObservation")}</label>
             <Select value={detail.source_capture.id} disabled={loading} onValueChange={id => {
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
           <ActionValue side="input" value={detail.input} window={detail.input_window} completeness={detail.source_completeness} loading={loading} onMore={() => request.current?.("input")} />
           <ActionValue side="output" value={detail.output} window={detail.output_window} completeness={detail.source_completeness} loading={loading} onMore={() => request.current?.("output")} />
        </>}
  </section>
}
