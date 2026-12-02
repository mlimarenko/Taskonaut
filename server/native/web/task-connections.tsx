import React, { useEffect, useId, useState } from "react"
import { AlertTriangle, Link2, LoaderCircle, X } from "lucide-react"
import { Button, Popover, PopoverClose, PopoverContent, PopoverTrigger } from "@piping-space/ui"
import { Checkbox } from "@/components/ui/checkbox"
import { ApiError } from "./api"
import { listConnections, type ConnectionView } from "./generated/api"
import { connectionProviderLabel } from "./connection-instances"
import { carryConnectionChoice, seedConnectionChoice, connectionChoiceChanged, connectionChoiceChosen, connectionTriggerKind, type ConnectionChoice } from "./task-connections-state"
import { formatNumber, useI18n } from "./i18n"
import "./task-connections.css"

export type TaskConnection = Pick<ConnectionView, "id" | "name" | "kind" | "enabled" | "shared" | "read_only">
const MAX_TASK_CONNECTIONS = 30

export function useTaskConnections(scope: string, privateSession: boolean, defaults: string[] | null | undefined, refreshKey = "", sessionId?: string, enabled = true) {
  const [revision, setRevision] = useState(0)
  const [catalog, setCatalog] = useState<{ scope: string; rows: TaskConnection[]; loading: boolean; failure: "transient" | "denied" | null }>({ scope: "", rows: [], loading: true, failure: null })
  const [selection, setSelection] = useState<ConnectionChoice>(null)
  const [without, setWithout] = useState<string | null>(null)
  const current = catalog.scope === scope
  const rows = current ? catalog.rows : []
  const chosen = connectionChoiceChosen(selection, scope)
  const denied = current && catalog.failure === "denied"
  const skipped = without === scope && !denied
  const ids = skipped ? [] : chosen ? selection.ids : []
  const unavailable = ids.some(id => !rows.some(row => row.id === id))
  const changed = connectionChoiceChanged(selection, scope)
  const loading = !current || catalog.loading
  const failed = current && catalog.failure !== null
  const canContinueWithout = !loading && !denied
  const ready = skipped || (chosen && !loading && !failed && !unavailable && ids.length <= MAX_TASK_CONNECTIONS)
  useEffect(() => {
    // The catalog revision is a refresh, not a context: only an actor, visibility
    // or session change turns the answer into a pending review.
    setSelection(previous => carryConnectionChoice(previous, scope))
    setWithout(null)
    if (!enabled) return
    const controller = new AbortController(), auth = scope
    let disposed = false
    setCatalog({ scope, rows: [], loading: true, failure: null })
    // The timeout bounds a stalled catalog; a write is never retried here.
    const timeout = window.setTimeout(() => controller.abort(), 15000)
    void listConnections({ query: sessionId ? { session_id: sessionId } : { shared: !privateSession }, signal: controller.signal }).then(({ data }) => {
      if (controller.signal.aborted) return
      const eligible = data.filter(row => row.enabled && (privateSession || row.shared))
      setCatalog({ scope: auth, rows: eligible, loading: false, failure: null })
      setSelection(previous => seedConnectionChoice(previous, auth, defaults ?? []))
    }, reason => {
      const refused = reason instanceof ApiError && reason.status >= 400 && reason.status < 500
      if (!disposed) setCatalog({ scope: auth, rows: [], loading: false, failure: refused ? "denied" : "transient" })
    }).finally(() => window.clearTimeout(timeout))
    return () => { disposed = true; controller.abort(); window.clearTimeout(timeout) }
  }, [scope, privateSession, sessionId, enabled, refreshKey, revision])
  const choose = (next: string[]) => {
    const allowed = new Set(rows.map(row => row.id))
    const unique = [...new Set(next)]
    // An oversized saved default may be reduced, never silently truncated.
    if (loading || failed || unique.some(id => !allowed.has(id)) || (unique.length > MAX_TASK_CONNECTIONS && unique.length >= ids.length)) return
    setSelection({ scope, ids: unique }); setWithout(null)
  }
  return { rows, ids, ready, loading, failed, unavailable, changed, skipped, canContinueWithout, choose,
    retry: () => { setWithout(null); setRevision(value => value + 1) },
    continueWithout: () => { if (canContinueWithout) { setSelection({ scope, ids: [] }); setWithout(scope) } } }
}

export function TaskConnectionsControl({ state, disabled = false }: { state: ReturnType<typeof useTaskConnections>; disabled?: boolean }) {
  const { t } = useI18n()
  const label = useId()
  const { rows, ids, loading, failed, skipped } = state
  const available = !loading && !failed && rows.length > 0
  const selectedNames = rows.filter(row => ids.includes(row.id)).map(row => row.name).join(", ")
  const triggerState = connectionTriggerKind({ loading, failed, available, selected: ids.length })
  const triggerLabel = triggerState === "loading" ? t("connections.loadingShort") : triggerState === "failed" ? t("connections.triggerFailed")
    : triggerState === "none-available" ? t("connections.triggerNoneAvailable") : triggerState === "none-selected" ? t("connections.triggerNoneSelected")
      : t("connections.selected", { formattedCount: formatNumber(ids.length) })
  const triggerTitle = loading ? t("connections.loading") : failed ? t("connections.loadFailed")
    : !available ? t("connections.noneAccessible")
      : ids.length === 0 ? t("connections.noneSelectedHint") : selectedNames
  // A mouse tooltip is not an accessible name: expose the count's detail and the
  // empty-choice hint to keyboard and screen-reader users as well.
  const triggerDetail = available && triggerTitle && triggerTitle !== triggerLabel ? triggerTitle : undefined
  // The action name can give way on a narrow pane; the count cannot, and the
  // accessible name always carries the full sentence above.
  const triggerCount = loading || failed ? null : formatNumber(ids.length)
  const TriggerIcon = triggerState === "loading" ? LoaderCircle : triggerState === "failed" ? AlertTriangle : Link2
  return <div className="task-connections">
    <Popover>
      <PopoverTrigger asChild><Button type="button" variant="ghost" size="sm" className="task-connections-trigger" data-connection-state={triggerState} title={triggerTitle}
        aria-label={triggerDetail ? `${triggerLabel}. ${triggerDetail}` : triggerLabel} aria-busy={loading || undefined} disabled={disabled || loading || failed && !skipped}>
        <TriggerIcon size={16} aria-hidden="true" className={triggerState === "loading" ? "task-connections-spinner" : undefined} />
        <span className="task-connections-trigger-label">{t("settings.connections")}</span>
        {triggerCount !== null && <span className="task-connections-trigger-count">{triggerCount}</span>}
      </Button></PopoverTrigger>
      <PopoverContent align="start" side="top" sideOffset={8} collisionPadding={12} aria-labelledby={label} className="task-connections-panel">
        <header className="task-connections-panel-head">
          <div><h2 id={label}>{t("connections.taskTitle")}</h2><p>{t("connections.taskDescription")}</p></div>
          <PopoverClose asChild><Button type="button" size="icon-sm" variant="ghost" className="task-connections-close"
            aria-label={t("common.close")} title={t("common.close")}><X size={16} aria-hidden="true" /></Button></PopoverClose>
        </header>
        <div className="task-connections-panel-body">
        {failed ? <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={state.retry}>{t("connections.retry")}</Button>
          : <div className="task-connections-list">
            {rows.length ? rows.map(row => <label key={row.id} className="task-connection-row">
              <Checkbox checked={ids.includes(row.id)} disabled={disabled || (!ids.includes(row.id) && ids.length >= MAX_TASK_CONNECTIONS)} onCheckedChange={checked => state.choose(checked === true ? [...ids.filter(id => rows.some(item => item.id === id)), row.id] : ids.filter(id => id !== row.id && rows.some(item => item.id === id)))} />
              <span className="task-connection-copy">
                <span className="task-connection-name">{row.name}</span>
                <span className="task-connection-meta">
                  <span>{connectionProviderLabel(row.kind)}</span>
                  <span aria-hidden="true">·</span>
                  <span>{row.shared ? t("settings.shared") : t("connections.private")}</span>
                  <span aria-hidden="true">·</span>
                  <span>{row.read_only ? t("settings.readOnly") : t("connections.readWrite")}</span>
                </span>
              </span>
            </label>) : <p className="task-connections-empty">{t("connections.noneAccessible")} <a href="#settings/connections">{t("settings.manageConnections")}</a></p>}
          </div>}
        {ids.length > 0 && <Button type="button" size="sm" variant="outline" className="task-connections-clear" disabled={disabled} onClick={() => state.choose([])}>{t("connections.useNone")}</Button>}
        {ids.length === MAX_TASK_CONNECTIONS && <p role="status" className="task-connection-meta">{t("connections.limitReached", { formattedCount: formatNumber(MAX_TASK_CONNECTIONS) })}</p>}
        </div>
      </PopoverContent>
    </Popover>
  </div>
}

export function TaskConnectionsNotice({ state, disabled = false }: { state: ReturnType<typeof useTaskConnections>; disabled?: boolean }) {
  const { t } = useI18n()
  const { rows, ids, loading, failed, unavailable, changed, skipped, ready } = state
  if (skipped || ready || (!failed && !changed && !unavailable && !loading && ids.length <= MAX_TASK_CONNECTIONS)) return null
  const message = failed ? t("connections.loadFailed") : loading ? t("connections.loading") : changed ? t("connections.contextChanged")
    : unavailable ? t("connections.selectionUnavailable") : t("connections.limitExceeded", { formattedCount: formatNumber(MAX_TASK_CONNECTIONS) })
  return <div role={failed ? "alert" : "status"} className="task-connections-status">
      <span>{message}</span>
      {failed && <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={state.retry}>{t("connections.retry")}</Button>}
      {unavailable && !loading && !failed && <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={() => state.choose(ids.filter(id => rows.some(row => row.id === id)))}>{t("connections.useAvailable")}</Button>}
      {state.canContinueWithout && <Button type="button" size="sm" variant="ghost" disabled={disabled} onClick={state.continueWithout}>{t("connections.continueWithout")}</Button>}
  </div>
}
