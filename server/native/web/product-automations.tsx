import React, { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react"
import { CalendarClock, ChevronLeft, History, Plus, RefreshCw, Search, Trash2 } from "lucide-react"
import { Button, Checkbox, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, Input, Table, TableBody, TableCell, TableHead, TableHeader, TableRegion, TableRow, Textarea } from "@piping-space/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { automationDefaultSchedule, automationEventFields, automationFieldLabel, automationFieldPlaceholder, automationSetupNote, automationSourceLabel, automationTriggers } from "./automation-helpers.js"
import { automationHistoryMerge, automationRunStatus, automationTiming } from "./automation-helpers.js"
import { ApiError, csrfToken } from "./api"
import { formatDate, formatNumber, InterfaceError, localizedError, t, useI18n } from "./i18n"
import { AgentGraphSelectionControl, AgentGraphSelectionNotice, useAgentGraphSelection } from "./agent-graph-selection"
import { sameGraph } from "./agent-graph-selection-state"
import { LaunchParameterFields } from "./process-launch"
import { parseLaunchParameters } from "./process-launch-state"
import { ProductList, ProductListCount, ProductListEmpty, ProductListRow, ProductRunHistory, automationRunTone } from "./product-list"
import { WorkflowErrors } from "./workflow-errors"
import {
  configureProductAutomationWebhook, createProductAutomation, getMe, getProductAutomationPreview, getProductAutomationWebhook,
  listProductAutomationHistory, listProductAutomations, migrateProductAutomation, previewProductAutomationLaunchFields, runProductAutomation, setProductAutomationState,
  testProductAutomationEvent, updateProductAutomation, listSessions, type AutomationLaunchFields, type AutomationLaunchFieldsQuery, type SessionListItem,
} from "./generated/api"
import {
  AutomationRequestKeys, automationActions, automationBlocker, automationEditRevision, automationEditorKey, automationGraphSeed, automationLaunchParameters, automationLaunchTriggers, automationReadFailureData, automationMetadata, automationSamplePayload, automationStatus, beginAutomationLaunchGraph, calendarFrequencies, changeAutomationEvent, changeAutomationEventField, changeAutomationRepository, eventFieldVisible, historySessionHash, initialAutomationLaunchDraft, initialWebhookMapping, isAutomationProvider, setAutomationLaunchValue,
  onceUtcInput, onceUtcInstant, validateAutomation,
  type AutomationDefinition, type AutomationHistoryPage, type AutomationInventory, type AutomationPreview,
  type AutomationSchedule, type AutomationTiming, type AutomationTrigger, type AutomationEvent, type ProductAutomation, type AutomationRunResult,
  type AutomationWebhookResult, type AutomationEnvironment, type AutomationConnection,
} from "./product-automation-data"
import { listConnections, listProductEnvironments } from "./generated/api"
import { connectionProviderLabel } from "./connection-instances"
import "./product-automations.css"

const base = "/product/automations"
const timeLabel = (value: string) => Number.isFinite(Date.parse(value)) ? formatDate(value, { dateStyle: "short", timeStyle: "medium" }) : t("automation.notRecorded")
const errorLabel = (reason: unknown) => reason instanceof ApiError && reason.status === 404
  ? t("automation.serviceUnavailable")
  : localizedError(reason)
/** `path` identifies the resource; `load` fetches it with a generated SDK call. */
function useRead<T>(path: string | null, load: (signal: AbortSignal) => Promise<T>, retainOnFailure = false, refreshKey = 0) {
  useI18n()
  const loader = useRef(load); loader.current = load
  const [version, setVersion] = useState(0)
  const [state, setState] = useState<{ path: string | null; data?: T; loading: boolean; error: unknown }>({ path: null, loading: false, error: null })
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    const requestAuth = csrfToken()
    setState(previous => ({ path, data: previous.path === path ? previous.data : undefined, loading: true, error: "" }))
    void loader.current(controller.signal).then(data => {
      if (!controller.signal.aborted && csrfToken() === requestAuth) setState({ path, data, loading: false, error: "" })
    }, error => { if (!controller.signal.aborted && csrfToken() === requestAuth) setState(previous => ({ path, data: automationReadFailureData(path, previous, error, retainOnFailure), loading: false, error })) })
    return () => controller.abort()
  }, [path, version, retainOnFailure, refreshKey])
  const refresh = useCallback(() => setVersion(value => value + 1), [])
  return { ...(state.path === path ? state : { path, loading: Boolean(path), error: null, data: undefined }), reason: state.path === path ? state.error : null, error: state.path === path && state.error ? errorLabel(state.error) : "", refresh }
}
function Choice({ value, onChange, label, options, disabled, id }: {
  value: string; onChange: (value: string) => void; label: string; options: { value: string; label: string }[]; disabled?: boolean; id?: string
}) {
  return <Select value={value} onValueChange={onChange} disabled={disabled}><SelectTrigger id={id} aria-label={label}><SelectValue /></SelectTrigger>
    <SelectContent className="native-settings-select">{options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent>
  </Select>
}
function TriggerSummary({ trigger }: { trigger: AutomationTrigger }) {
  const { t } = useI18n()
  if (trigger.event) return <span>{automationSourceLabel(trigger.event.provider)} · {trigger.event.event}</span>
  if (!trigger.schedule) return <span>{t("automation.scheduleUnavailable")}</span>
  return <span>{automationTiming(trigger.schedule)}{trigger.schedule.frequency === "once" ? ` · ${Intl.DateTimeFormat().resolvedOptions().timeZone || t("automation.localTime")}` : ""}</span>
}
export function ProductAutomationList({ rows, onReview }: { rows: ProductAutomation[]; onReview: (id: string) => void }) {
  const { t } = useI18n()
  return <ProductList label={t("settings.navAutomations")}>{rows.map(row => <ProductListRow key={row.id} icon={CalendarClock} title={row.name}
    status={automationStatus(row)}
    actions={<Button variant="ghost" size="sm" onClick={() => onReview(row.id)}>{t("automation.review")}<span className="visually-hidden"> {row.name}</span></Button>}>
    <ul className="pa-triggers">{row.triggers.map(trigger => <li key={trigger.id}><TriggerSummary trigger={trigger} /></li>)}</ul>
    {!row.native && <p>{t("automation.reviewMigration")}</p>}
    {row.owned === false && <p className="ns-muted">{t("automation.ownerManaged")}</p>}
    {row.native?.last_error && <p className="pa-warning" role="status">{row.native.last_error}</p>}
  </ProductListRow>)}</ProductList>
}

/** This page reads canonical product definitions. Temporal owns all scheduling. */
export function ProductAutomationsPage({ userId }: { userId: string }) {
  const { t } = useI18n()
  const searchInput = useRef<HTMLInputElement>(null)
  const [version, setVersion] = useState(0)
  const [search, setSearch] = useState(""), [debouncedSearch, setDebouncedSearch] = useState("")
  const [filter, setFilter] = useState<"all" | "unmigrated" | "active" | "paused" | "blocked">("all")
  const [state, setState] = useState<{
    queryKey: string; data?: AutomationInventory; loading: boolean; loadingMore: boolean; error: unknown; loadMoreError: unknown
  }>({ queryKey: "", loading: true, loadingMore: false, error: null, loadMoreError: null })
  const [dialog, setDialog] = useState<{ id?: string; mode: "new" | "review" | "edit" } | null>(null)
  const opener = useRef<HTMLElement | null>(null)
  const generation = useRef(0)
  const loadMoreController = useRef<AbortController | null>(null)
  const refresh = useCallback(() => setVersion(value => value + 1), [])
  useEffect(() => {
    const trimmed = search.trim()
    if (!trimmed) { setDebouncedSearch(""); return }
    const timer = setTimeout(() => setDebouncedSearch(trimmed), 200)
    return () => clearTimeout(timer)
  }, [search])
  useEffect(() => {
    const revoked = () => {
      loadMoreController.current?.abort()
      setDialog(null)
      setState({ queryKey: "", loading: true, loadingMore: false, error: null, loadMoreError: null })
      refresh()
    }
    window.addEventListener("taskonaut:access-changed", revoked)
    return () => window.removeEventListener("taskonaut:access-changed", revoked)
  }, [refresh])
  const queryKey = JSON.stringify([userId, debouncedSearch, filter])
  useEffect(() => {
    loadMoreController.current?.abort()
    loadMoreController.current = null
    const versionNum = ++generation.current
    const controller = new AbortController()
    const requestAuth = csrfToken()
    setState(previous => ({
      queryKey,
      data: previous.queryKey === queryKey ? previous.data : undefined,
      loading: true,
      loadingMore: false,
      error: null,
      loadMoreError: null,
    }))
    void (async () => {
      try {
        const { data: next } = await listProductAutomations({
          query: { limit: 50, offset: 0, q: debouncedSearch || undefined, state: filter },
          signal: controller.signal,
        })
        if (controller.signal.aborted || versionNum !== generation.current || csrfToken() !== requestAuth) return
        if (next.source !== "canonical_product") throw new InterfaceError("automation.canonicalSourceMissing")
        setState({ queryKey, data: next, loading: false, loadingMore: false, error: null, loadMoreError: null })
      } catch (reason) {
        if (!controller.signal.aborted && versionNum === generation.current && csrfToken() === requestAuth) {
          setState({ queryKey, loading: false, loadingMore: false, error: reason, loadMoreError: null })
          setDialog(null)
        }
      }
    })()
    return () => { controller.abort(); loadMoreController.current?.abort(); ++generation.current }
  }, [userId, debouncedSearch, filter, queryKey, version])
  async function loadMore() {
    const currentData = state.queryKey === queryKey ? state.data : undefined
    if (!currentData || currentData.next_offset === null || state.loading || state.loadingMore) return
    const nextOffset = currentData.next_offset
    const versionNum = generation.current
    const requestAuth = csrfToken()
    loadMoreController.current?.abort()
    const controller = new AbortController()
    loadMoreController.current = controller
    setState(previous => previous.queryKey === queryKey ? { ...previous, loadingMore: true, loadMoreError: null } : previous)
    try {
      const { data: next } = await listProductAutomations({
        query: { limit: 50, offset: nextOffset, q: debouncedSearch || undefined, state: filter },
        signal: controller.signal,
      })
      if (controller.signal.aborted || versionNum !== generation.current || csrfToken() !== requestAuth) return
      if (next.source !== "canonical_product") throw new InterfaceError("automation.canonicalSourceMissing")
      setState(previous => {
        if (previous.queryKey !== queryKey || !previous.data) return previous
        const rows = new Map<string, ProductAutomation>(previous.data.automations.map(row => [row.id, row]))
        for (const row of next.automations) rows.set(row.id, row)
        const nextPageOffset = next.next_offset !== null && next.next_offset > nextOffset ? next.next_offset : null
        return {
          ...previous,
          data: { ...next, automations: [...rows.values()], next_offset: nextPageOffset },
          loadingMore: false,
          loadMoreError: null,
        }
      })
    } catch (reason) {
      if (!controller.signal.aborted && versionNum === generation.current && csrfToken() === requestAuth) {
        // Keep already-loaded partial results visible on continuation failure; clear only on 401/403.
        const denied = reason instanceof ApiError && [401, 403].includes(reason.status)
        if (denied) {
          setState({ queryKey, loading: false, loadingMore: false, error: reason, loadMoreError: null })
          setDialog(null)
        } else {
          setState(previous => previous.queryKey === queryKey ? { ...previous, loadingMore: false, loadMoreError: reason } : previous)
        }
      }
    }
  }
  const open = (mode: "new" | "review", id?: string) => { opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null; setDialog({ mode, id }) }
  const activeData = state.queryKey === queryKey ? state.data : undefined
  const loading = state.queryKey !== queryKey || state.loading
  const loadError = state.queryKey === queryKey ? state.error : null
  const rows = activeData?.automations ?? []
  const filtered = Boolean(debouncedSearch) || filter !== "all"
  return <section className="product-automations" aria-label={t("automation.savedLabel")}>
    <p className="ns-help">{t("automation.sharedHelp")}</p>
    <div className="ns-toolbar">
      <div className="ns-search"><Search size={16} aria-hidden="true" /><Input ref={searchInput} type="search" aria-label={t("automation.search")} placeholder={t("automation.searchPlaceholder")} value={search} onChange={event => setSearch(event.target.value)} /></div>
      <Choice label={t("automation.state")} value={filter} onChange={value => { if (value === "all" || value === "unmigrated" || value === "active" || value === "paused" || value === "blocked") setFilter(value) }} options={[{ value: "all", label: t("automation.allStates") }, { value: "unmigrated", label: t("automation.notMigrated") }, { value: "active", label: t("automation.enabled") }, { value: "paused", label: t("automation.paused") }, { value: "blocked", label: t("automation.blocked") }]} />
      <Button variant="ghost" disabled={loading} onClick={refresh}><RefreshCw size={16} />{t("automation.refresh")}</Button>
      {activeData?.capabilities?.create === true && <Button onClick={() => open("new")}><Plus size={16} />{t("automation.create")}</Button>}
    </div>
    {loading && <p className="ns-muted" role="status">{debouncedSearch ? t("automation.searching") : t("automation.loading")}</p>}
    {loadError ? <ProductListEmpty kind="unavailable" title={t("automation.listUnavailable")} description={errorLabel(loadError)} action={<Button variant="outline" onClick={refresh}>{t("automation.retry")}</Button>} /> : null}
    {activeData && <><ProductListCount shown={rows.length} note={activeData.next_offset !== null ? t("automation.moreAvailable") : undefined} />
      {rows.length ? <ProductAutomationList rows={rows} onReview={id => open("review", id)} /> : !loading && <ProductListEmpty kind={filtered ? "filter" : "records"}
        title={filtered ? t("automation.noMatches") : t("automation.noSaved")}
        description={filtered ? t("automation.tryAnotherSearch") : activeData.capabilities?.create === true ? t("automation.createHelp") : t("automation.createUnavailableHelp")}
         action={filtered ? <Button variant="ghost" onClick={() => {
           setSearch(""); setDebouncedSearch(""); setFilter("all"); searchInput.current?.focus()
         }}>{t("automation.clearFilters")}</Button> : undefined} />}
      {activeData.next_offset !== null && <>
        {Boolean(state.loadMoreError) && <p className="ns-error" role="alert">{t("automation.loadMoreFailed")}</p>}
        <Button className="pa-load-more" variant="outline" disabled={loading || state.loadingMore} onClick={() => void loadMore()}>
          {state.loadingMore ? t("automation.loadingMore") : t("automation.loadMore")}
        </Button>
      </>}
    </>}
      {dialog && <AutomationDialog key={dialog.id ?? "new"} mode={dialog.mode} id={dialog.id} canCreate={activeData?.capabilities?.create === true} eventChoices={activeData?.event_choices ?? {}}
      onMode={mode => setDialog(current => current ? { ...current, mode } : null)} onSaved={refresh} onClose={() => setDialog(null)} opener={opener} />}
  </section>
}

export function AutomationReadiness({ preview }: { preview: AutomationPreview }) {
  const { t } = useI18n()
  return <div className="pa-readiness">
    <div className="ns-record-title"><h3>{t("automation.migrationReadiness")}</h3><span className="ns-badge">{preview.supported && !preview.blockers.length ? t("automation.supportedDefinition") : t("automation.blocked")}</span></div>
    <p>{preview.sharing_notice || t("automation.sharedResources")}</p>
    {preview.blockers.length > 0 && <ul className="pa-blockers">{preview.blockers.map(code => <li key={code}>{automationBlocker(code)}</li>)}</ul>}
    {preview.native?.last_error && <p className="pa-warning" role="status">{preview.native.last_error}</p>}
    {preview.native && <p>{automationStatus(preview).label}{preview.native.sync_state !== "ready" ? ` · ${t("automation.refreshScheduler")}` : ""}</p>}
    <p>{t("automation.readinessHelp")}</p>
  </div>
}
const wallClock = (local: string) => {
  const [day, clock = "00:00:00"] = local.split("T")
  return formatDate(`${day}T${clock.slice(0, 8)}Z`, { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" })
}
const utcClock = (value: string) => formatDate(value, { dateStyle: "medium", timeStyle: "medium", timeZone: "UTC" })
const offsetText = (seconds: number) => {
  const total = Math.abs(Math.round(seconds / 60)), sign = seconds < 0 ? "-" : "+"
  return `UTC${sign}${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`
}
/** Next fires, DST handling, admission fences and the last actual receipt. */
function AutomationSchedulePanel({ preview, onClose }: { preview: AutomationPreview; onClose: () => void }) {
  const { t } = useI18n()
  const schedule = preview.schedule
  if (!schedule) return null
  const desired: Record<AutomationSchedule["desired"], string> = {
    enabled: t("automation.desiredEnabled"), disabled: t("automation.desiredDisabled"),
    retired: t("automation.desiredRetired"), not_migrated: t("automation.desiredNotMigrated"),
  }
  const sync: Record<AutomationSchedule["sync"], string> = {
    ready: t("automation.schedulerReady"), pending: t("automation.schedulerPending"), blocked: t("automation.schedulerBlocked"),
    not_migrated: t("automation.desiredNotMigrated"),
  }
  const admission: Record<AutomationSchedule["admission"], string> = {
    accept: t("automation.admissionAccept"), fenced_disabled: t("automation.admissionDisabled"),
    fenced_retired: t("automation.admissionRetired"), fenced_stale: t("automation.admissionStale"),
    fenced_blocked: t("automation.admissionBlocked"), not_migrated: t("automation.admissionNotMigrated"),
  }
  const dst: Record<AutomationSchedule["occurrences"][number]["dst"], string> = {
    normal: t("automation.dstNormal"), fold_first: t("automation.dstFoldFirst"), fold_second: t("automation.dstFoldSecond"),
  }
  const missed = schedule.missed_reason ? ({
    catchup_window: t("automation.missedCatchupWindow"), disabled: t("automation.missedDisabled"),
    authority_revoked: t("automation.missedAuthorityRevoked"), rate_limited: t("automation.missedRateLimited"),
    legacy_active: t("automation.missedLegacyActive"), context_requires_owner: t("automation.missedContext"),
  } as Record<string, string>)[schedule.missed_reason] : ""
  const next = schedule.next_fire ? schedule.occurrences.find(item => item.utc === schedule.next_fire) : undefined
  const last = schedule.last_outcome
  const triggerNumber = new Map(preview.definition.triggers.map((trigger, index) => [trigger.id, index + 1]))
  const manyTriggers = preview.definition.triggers.filter(trigger => trigger.schedule).length > 1
  return <section className="pa-schedule" aria-label={t("automation.scheduleTitle")}>
    <div className="ns-record-title"><h3>{t("automation.scheduleTitle")}</h3><span className="ns-badge">{desired[schedule.desired]}</span><span className="ns-badge">{sync[schedule.sync]}</span></div>
    <p>{t("automation.scheduleLifecycle")}</p>
    {schedule.admission !== "accept" && <p className="pa-warning" role="status">{admission[schedule.admission]}</p>}
    {schedule.authority === "revoked" && <p className="pa-warning" role="status">{t("automation.authorityRevoked")}</p>}
    <dl>
      <dt>{t("automation.nextFire")}</dt>
      <dd>{schedule.next_fire ? <>{utcClock(schedule.next_fire)}{next ? <> · {wallClock(next.local)} {offsetText(next.offset_seconds)}</> : null}</> : t("automation.nextFireNone")}
        {schedule.next_fire && <small>{schedule.next_fire_source === "temporal" ? t("automation.nextFireTemporal") : t("automation.nextFireComputed")}</small>}</dd>
      <dt>{t("automation.ownerScope")}</dt>
      <dd>{schedule.owned ? t("automation.ownerYou") : t("automation.ownerOther", { owner: schedule.owner_id })}</dd>
      <dt>{t("automation.schedulePolicy")}</dt>
      <dd>{t("automation.schedulePolicyValue", {
        minutes: formatNumber(schedule.catchup_seconds / 60),
        jitter: schedule.jitter_seconds === 0 ? t("automation.jitterNone") : t("automation.jitterSeconds", { count: schedule.jitter_seconds }),
        overlap: t("automation.overlapAll"),
      })}</dd>
    </dl>
    <h4>{t("automation.occurrencesTitle")}</h4>
    {schedule.occurrences.length ? <TableRegion className="ns-table" aria-label={t("automation.occurrencesTitle")}>
      <Table><TableHeader><TableRow>{manyTriggers && <TableHead>{t("automation.triggerColumn")}</TableHead>}<TableHead>{t("automation.localTime")}</TableHead><TableHead>{t("automation.utcTime")}</TableHead><TableHead>{t("automation.dstColumn")}</TableHead></TableRow></TableHeader>
        <TableBody>{schedule.occurrences.map((item, index) => <TableRow key={`${item.trigger_id}:${item.utc}:${index}`}>
          {manyTriggers && <TableCell>{t("automation.triggerNumber", { number: formatNumber(triggerNumber.get(item.trigger_id) ?? 0) })}</TableCell>}
          <TableCell>{wallClock(item.local)}<small>{offsetText(item.offset_seconds)}</small></TableCell>
          <TableCell>{utcClock(item.utc)}</TableCell>
          <TableCell>{dst[item.dst]}</TableCell>
        </TableRow>)}</TableBody></Table>
    </TableRegion> : <p className="ns-muted">{t("automation.noOccurrences")}</p>}
    {schedule.gaps.length > 0 && <ul className="pa-gaps">{schedule.gaps.map((gap, index) => <li key={`${gap.trigger_id}:${gap.local}:${index}`}>{t("automation.dstGap", { time: wallClock(gap.local) })}</li>)}</ul>}
    <h4>{t("automation.lastOutcome")}</h4>
    {last ? <dl>
      <dt>{t("settings.status")}</dt><dd>{automationRunStatus({ status: last.status, outcome: last.outcome })}</dd>
      <dt>{t("automation.scheduledAt")}</dt><dd>{last.scheduled_at ? utcClock(last.scheduled_at) : "—"}</dd>
      <dt>{t("automation.admittedAt")}</dt><dd>{last.admitted_at ? utcClock(last.admitted_at) : "—"}</dd>
      <dt>{t("automation.recordedAt")}</dt><dd>{utcClock(last.recorded_at)}</dd>
      <dt>{t("automation.detail")}</dt><dd>{last.detail || "—"}</dd>
    </dl> : <p className="ns-muted">{t("automation.lastOutcomeNone")}</p>}
    {last?.session_id && <a className="ns-link" href={`#${encodeURIComponent(last.session_id)}`} onClick={onClose}>{t("automation.openSession")}</a>}
    <p className="ns-field-hint">{t("automation.missedOverlap", {
      catchup: formatNumber(schedule.missed_catchup), overlap: formatNumber(schedule.skipped_overlap),
    })}{missed ? ` · ${missed}` : ""}</p>
  </section>
}
function HistoryRows({ id }: { id: string }) {
  const { t } = useI18n()
  const [cursor, setCursor] = useState<string | null>(null), [saved, setSaved] = useState<AutomationHistoryPage["history"]>([])
  const resource = useRead(`${base}/${encodeURIComponent(id)}/history?limit=20${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
    signal => listProductAutomationHistory({ path: { identity: id }, query: { limit: 20, ...cursor ? { cursor } : {} }, signal }).then(({ data }) => data))
  useEffect(() => { if (resource.error) setSaved([]) }, [resource.error])
  const rows = resource.error ? [] : resource.data ? automationHistoryMerge(saved, resource.data.history) : saved
  return <section className="pa-history"><h3><History size={16} />{t("automation.runHistory")}</h3>
    {resource.loading && <p className="ns-muted" role="status">{t("automation.loadingHistory")}</p>}
    {resource.error ? <ProductListEmpty kind="unavailable" level={3} title={t("automation.historyUnavailable")} description={resource.error}
      action={<Button variant="outline" onClick={resource.refresh}>{t("automation.retryHistory")}</Button>} />
      : rows.length > 0 ? <ProductRunHistory label={t("automation.runHistory")} rows={rows.map(row => ({
        key: row.occurrence,
        at: <>{timeLabel(row.created_at)}<small>{row.engine === "legacy" ? t("automation.savedLegacyRun") : row.engine}</small></>,
        status: { tone: automationRunTone(row.status || row.outcome), label: automationRunStatus(row) },
        detail: row.detail || undefined,
        href: historySessionHash(row),
      }))} />
        : !resource.loading && <ProductListEmpty kind="records" level={3} title={t("automation.noExecutions")} />}
    {resource.data?.next_cursor && <Button variant="outline" disabled={resource.loading} onClick={() => { setSaved(rows); setCursor(resource.data!.next_cursor) }}>{t("automation.loadEarlierRuns")}</Button>}
  </section>
}

function EventTools({ preview, busy, version, onSetup }: {
  preview: AutomationPreview; busy: boolean; version: number
  onSetup: (provider: string, secret: string, done: (result: AutomationWebhookResult) => void) => Promise<void>
}) {
  const { t } = useI18n()
  const resource = useRead(`${base}/${encodeURIComponent(preview.id)}/webhook`,
    signal => getProductAutomationWebhook({ path: { identity: preview.id }, signal }).then(({ data }) => data), false, version)
  const [provider, setProvider] = useState(""), [secret, setSecret] = useState(""), [generated, setGenerated] = useState("")
  const [setupNotice, setSetupNotice] = useState<"" | "saved" | "unconfirmed" | "copied" | "copyUnavailable">(""), [sampleIndex, setSampleIndex] = useState("0")
  const [payload, setPayload] = useState<string | null>(null), [eventHeader, setEventHeader] = useState<string | null>(null)
  const [testResult, setTestResult] = useState<{ matches: boolean; count?: number } | null>(null), [testError, setTestError] = useState<unknown>(null), [testing, setTesting] = useState(false)
  const request = useRef<AbortController | null>(null), secretOutput = useRef<HTMLInputElement>(null)
  const id = useId()
  useEffect(() => () => request.current?.abort(), [])
  useEffect(() => {
    const clear = () => { setSecret(""); setGenerated(""); setPayload(null); setTestResult(null); resource.refresh(); request.current?.abort() }
    window.addEventListener("taskonaut:access-changed", clear)
    return () => window.removeEventListener("taskonaut:access-changed", clear)
  }, [resource.refresh])
  const receivers = resource.data?.providers.filter(row => !["session", "slack"].includes(row.provider)) ?? []
  const selected = receivers.find(row => row.provider === provider) ?? receivers[0]
  const samples = resource.data?.providers.flatMap(row => row.examples.map(sample => ({ ...sample, provider: row.provider }))) ?? []
  const sample = samples[Number(sampleIndex)] ?? samples[0]
  const currentPayload = payload ?? (sample ? JSON.stringify(sample.payload, null, 2) : "")
  const requiredSecret = selected && ["linear", "pagerduty"].includes(selected.provider)
  return <section className="pa-event-tools"><h3>{t("automation.eventSources")}</h3>
    {resource.loading && <p className="ns-muted" role="status">{t("automation.loadingReceiver")}</p>}
    {resource.error && <p className="ns-error" role="alert">{resource.error}<Button variant="outline" onClick={resource.refresh}>{t("automation.retryEventSources")}</Button></p>}
    {resource.data && <ul className="pa-triggers">{resource.data.providers.map(row => <li key={row.provider}>{automationSourceLabel(row.provider)} · {row.ready ? t("automation.receiverReady") : t("automation.receiverSetupRequired")}</li>)}</ul>}
    {preview.capabilities?.webhook && selected && <details><summary>{t("automation.configureReceiver")}</summary>
      <form className="ns-fields pa-tool-form" onSubmit={event => {
        event.preventDefault(); setGenerated(""); setSetupNotice("")
        void onSetup(selected.provider, secret, result => {
          setSecret(""); setGenerated(result.secret || "")
          setSetupNotice(result.configured ? "saved" : "unconfirmed")
          resource.refresh()
        })
      }}>
        <div className="ns-field"><label htmlFor={`${id}-provider`}>{t("automation.provider")}</label><Choice id={`${id}-provider`} label={t("automation.webhookProvider")} value={selected.provider} disabled={busy} options={receivers.map(row => ({ value: row.provider, label: automationSourceLabel(row.provider) }))} onChange={value => { setProvider(value); setSecret(""); setGenerated(""); setSetupNotice("") }} /></div>
        <div className="ns-field"><label htmlFor={`${id}-url`}>{t("automation.webhookUrl")}</label><Input id={`${id}-url`} readOnly value={selected.url} onFocus={event => event.currentTarget.select()} /></div>
        <p className="ns-field-hint">{automationSetupNote(selected.provider)}</p>
        <div className="ns-field"><label htmlFor={`${id}-secret`}>{requiredSecret ? t("automation.signingSecret") : t("automation.signingSecretOptional")}</label><Input id={`${id}-secret`} type="password" autoComplete="new-password" required={requiredSecret} minLength={16} maxLength={512} disabled={busy} value={secret} onChange={event => setSecret(event.target.value)} /></div>
        <p className="ns-field-hint">{t("automation.receiverSaveHelp")}</p>
        <Button type="submit" variant="outline" disabled={busy}>{busy ? t("settings.saving") : t("automation.saveReceiverSecret")}</Button>
        {setupNotice && <p className="ns-notice" role="status">{setupNotice === "saved" ? t("automation.receiverSaved") : setupNotice === "unconfirmed" ? t("automation.receiverUnconfirmed") : setupNotice === "copied" ? t("automation.secretCopied") : t("automation.copyUnavailable")}</p>}
        {generated && <div className="ns-field"><label htmlFor={`${id}-generated`}>{t("automation.generatedSecret")}</label><Input ref={secretOutput} id={`${id}-generated`} type="password" autoComplete="off" readOnly value={generated} />
          <Button type="button" variant="outline" onClick={async () => {
            try { await navigator.clipboard.writeText(generated); setSetupNotice("copied") }
            catch { secretOutput.current?.focus(); secretOutput.current?.select(); setSetupNotice("copyUnavailable") }
          }}>{t("automation.copyGeneratedSecret")}</Button>
        </div>}
      </form>
    </details>}
    {preview.capabilities?.test_event && sample && <details><summary>{t("automation.testEventFilters")}</summary>
      <form className="ns-fields pa-tool-form" onSubmit={async event => {
        event.preventDefault()
        if (testing || busy) return
        const controller = new AbortController(), requestAuth = csrfToken()
        request.current?.abort(); request.current = controller; setTesting(true); setTestError(null); setTestResult(null)
        try {
          const { data: result } = await testProductAutomationEvent({ path: { identity: preview.id }, body: {
            provider: sample.provider, event_header: eventHeader ?? sample.event_header, payload: automationSamplePayload(currentPayload),
          }, signal: controller.signal })
          if (controller.signal.aborted || csrfToken() !== requestAuth) return
          if (result.started !== false) throw new InterfaceError("automation.filterOnlyUnconfirmed")
          setTestResult({ matches: result.matches, count: result.context?.matched_trigger_ids?.length })
        } catch (reason) {
          if (!controller.signal.aborted && csrfToken() === requestAuth) {
            setTestError(reason)
          }
        } finally { if (request.current === controller && csrfToken() === requestAuth) setTesting(false) }
      }}>
        <p className="ns-field-hint">{t("automation.testFiltersHelp")}</p>
        <div className="ns-field"><label htmlFor={`${id}-sample`}>{t("automation.sample")}</label><Choice id={`${id}-sample`} label={t("automation.sampleEvent")} value={String(samples.indexOf(sample))} disabled={busy || testing} options={samples.map((value, index) => ({ value: String(index), label: `${automationSourceLabel(value.provider)} · ${t("automation.triggerNumber", { number: formatNumber(preview.definition.triggers.findIndex(trigger => trigger.id === value.trigger_id) + 1) })}` }))} onChange={value => { setSampleIndex(value); setPayload(null); setEventHeader(null); setTestResult(null); setTestError(null) }} /></div>
        {sample.provider === "github" && <div className="ns-field"><label htmlFor={`${id}-header`}>{t("automation.githubEventHeader")}</label><Input id={`${id}-header`} value={eventHeader ?? sample.event_header} maxLength={80} disabled={busy || testing} onChange={event => { setEventHeader(event.target.value); setTestResult(null) }} /></div>}
        <div className="ns-field"><label htmlFor={`${id}-payload`}>{t("automation.sampleJson")}</label><Textarea id={`${id}-payload`} rows={9} required disabled={busy || testing} value={currentPayload} onChange={event => { setPayload(event.target.value); setTestResult(null) }} /></div>
        <Button type="submit" variant="outline" disabled={busy || testing}>{testing ? t("automation.testing") : t("automation.testFilters")}</Button>
        {testResult && <p className="ns-notice" role="status">{testResult.matches ? testResult.count !== undefined ? t("automation.testMatchedCount", { count: testResult.count }) : t("automation.testMatched") : t("automation.testNoMatch")}</p>}
        <WorkflowErrors error={testError} />
      </form>
    </details>}
    {Boolean(resource.data?.deliveries.length) && <details><summary>{t("automation.recentDeliveries")}</summary><TableRegion className="ns-table" aria-label={t("automation.recentDeliveries")}><Table><TableHeader><TableRow><TableHead>{t("automation.received")}</TableHead><TableHead>{t("settings.status")}</TableHead><TableHead>{t("automation.detail")}</TableHead></TableRow></TableHeader><TableBody>
      {resource.data!.deliveries.map((row, index) => <TableRow key={`${row.received_at}:${index}`}><TableCell>{timeLabel(row.received_at)}</TableCell><TableCell>{automationRunStatus({ status: row.status, outcome: row.status })}</TableCell><TableCell>{row.detail || "—"}</TableCell></TableRow>)}
    </TableBody></Table></TableRegion></details>}
  </section>
}

type AutomationLaunchFieldsState = {
  requestKey: string; graphKey: string; data?: AutomationLaunchFields; loading: boolean; error: boolean
}

/** Preview typed launch fields for the exact graph, selection, session and triggers. */
function useAutomationLaunchParameters({ identity, authScope, graph, sessionId, triggers, seed, seedGraphKey }: {
  identity: string | null; authScope: string; graph: ReturnType<typeof useAgentGraphSelection>
  sessionId: string | null; triggers: AutomationTrigger[]
  seed: AutomationDefinition["parameters"]; seedGraphKey: string
}) {
  const [draft, setDraft] = useState(() => initialAutomationLaunchDraft())
  const [state, setState] = useState<AutomationLaunchFieldsState>({ requestKey: "", graphKey: "", loading: false, error: false })
  const [version, setVersion] = useState(0)
  const graphKey = graph.reference ? `${graph.reference.id}:${graph.reference.revision}` : ""
  const triggerInput = automationLaunchTriggers(triggers)
  const requestBody = ((): AutomationLaunchFieldsQuery | null => {
    if (!graphKey || !graph.ready || !triggerInput) return null
    try {
      const configuration = graph.admission()
      return { identity, graph: configuration.graph, selection: configuration.selection, session_id: sessionId, triggers: triggerInput }
    } catch { return null }
  })()
  const requestKey = requestBody ? JSON.stringify([authScope, version, requestBody]) : ""
  const currentRequest = useRef(requestKey)
  useLayoutEffect(() => { currentRequest.current = requestKey }, [requestKey])
  useEffect(() => {
    setDraft(previous => beginAutomationLaunchGraph(previous, graphKey, seedGraphKey === graphKey ? seed : undefined))
  }, [graphKey, seed, seedGraphKey])
  useEffect(() => {
    if (!requestBody || !requestKey) {
      setState(previous => previous.requestKey === "" && previous.graphKey === graphKey
        ? previous : { requestKey: "", graphKey, loading: false, error: false })
      return
    }
    const body = requestBody, key = requestKey
    const controller = new AbortController(), requestAuth = csrfToken()
    const timer = setTimeout(() => {
      setState({ requestKey: key, graphKey, loading: true, error: false })
      void previewProductAutomationLaunchFields({ body, signal: controller.signal }).then(({ data }) => {
        if (controller.signal.aborted || csrfToken() !== requestAuth || currentRequest.current !== key) return
        setState({ requestKey: key, graphKey, data, loading: false, error: false })
      }, () => {
        if (controller.signal.aborted || csrfToken() !== requestAuth || currentRequest.current !== key) return
        setState({ requestKey: key, graphKey, data: undefined, loading: false, error: true })
      })
    }, 300)
    return () => { clearTimeout(timer); controller.abort() }
    // requestKey carries auth scope, version and the exact body.
  }, [requestKey, graphKey])
  const retry = useCallback(() => setVersion(value => value + 1), [])
  // Only the exact current trigger/session/graph answer is interactive; older
  // fields stay out of view while a different preview is pending.
  const current = requestKey && state.graphKey === graphKey && state.requestKey === requestKey ? state : null
  const fields = current?.data?.fields ?? []
  const incompatible = current?.data?.incompatible ?? []
  const raw = draft.graphKey === graphKey ? draft.values : {}
  const parsed = parseLaunchParameters(fields, raw)
  return {
    graphKey, fields, incompatible, raw, issues: parsed.issues, valid: parsed.valid,
    requestable: Boolean(requestKey), ready: Boolean(current && current.data && !current.loading && !current.error),
    loading: Boolean(requestKey && (state.requestKey !== requestKey || state.loading)),
    error: Boolean(current?.error),
    retry,
    setValue: (key: string, value: string | undefined) => setDraft(previous => setAutomationLaunchValue(previous, graphKey, key, value)),
  }
}

function AutomationLaunchParameterFields({ launch, disabled }: {
  launch: ReturnType<typeof useAutomationLaunchParameters>; disabled: boolean
}) {
  const { t } = useI18n()
  if (!launch.requestable) return null
  return <section className="pa-editor-section pa-launch-parameters">
    <p className="ns-field-hint">{t("automation.launchParametersHelp")}</p>
    {launch.error && <p className="ns-error" role="alert">
      {t("automation.launchParametersUnavailable")}
      <Button type="button" variant="outline" onClick={launch.retry}>{t("automation.retryLaunchParameters")}</Button>
    </p>}
    {launch.incompatible.length > 0 && <p className="pa-warning" role="alert">
      {t("automation.launchParametersIncompatible", { names: launch.incompatible.join(", ") })}
    </p>}
    <LaunchParameterFields declarations={launch.fields} values={launch.raw} disabled={disabled}
      scope={launch.graphKey} legend={t("parameters.title")} onChange={launch.setValue} />
    {!launch.fields.length && launch.ready && launch.incompatible.length === 0 && <p className="ns-muted">{t("parameters.empty")}</p>}
    {launch.loading && <p className="ns-muted" role="status">{t("automation.launchParametersLoading")}</p>}
    {launch.fields.length > 0 && launch.issues.length > 0 && <p className="ns-error">{t("automation.launchParametersIncomplete")}</p>}
  </section>
}

function AutomationDialog({ id, mode, canCreate, eventChoices, onMode, onSaved, onClose, opener }: {
  id?: string; mode: "new" | "review" | "edit"; canCreate: boolean; onMode: (mode: "new" | "review" | "edit") => void
  eventChoices: Record<string, [string, string][]>
  onSaved: () => void; onClose: () => void; opener: React.MutableRefObject<HTMLElement | null>
}) {
  const { t } = useI18n()
  const preview = useRead(id ? `${base}/${encodeURIComponent(id)}/preview` : null,
    signal => getProductAutomationPreview({ path: { identity: id! }, signal }).then(({ data }) => data), mode === "edit")
  const models = useRead("/me", signal => getMe({ signal }).then(({ data }) => data))
  const chats = useRead(mode !== "review" ? "/sessions" : null, signal => listSessions({ signal }).then(({ data }) => data))
  const environments = useRead(mode !== "review" ? "/product/environments" : null, signal => listProductEnvironments({ signal }).then(({ data }) => data))
  const connections = useRead<AutomationConnection[]>(mode !== "review" ? "/api/connections?shared=true" : null, signal => listConnections({ query: { shared: true }, signal }).then(({ data }) => data))
  const [busy, setBusy] = useState(false), [error, setError] = useState<unknown>(null), [historyVersion, setHistoryVersion] = useState(0)
  const [editConflict, setEditConflict] = useState(false), [editorVersion, setEditorVersion] = useState(0)
  const editRevision = useRef<number | null>(null)
  const [fetchingConflict, setFetchingConflict] = useState(false), [conflictFetched, setConflictFetched] = useState(false)
  const sawConflictLoading = useRef(false)
  const [confirm, setConfirm] = useState<"migrate" | "enable" | "pause" | "run" | "retire" | null>(null)
  const [runResult, setRunResult] = useState<AutomationRunResult | null>(null)
  const pending = useRef(false), alive = useRef(true), keys = useRef(new AutomationRequestKeys())
  const title = useRef<HTMLHeadingElement>(null)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => {
    const reason = preview.reason instanceof ApiError && [401, 403, 404].includes(preview.reason.status) ? preview.reason
      : models.reason instanceof ApiError && [401, 403, 404].includes(models.reason.status) ? models.reason : null
    if (!reason) return
    onClose(); onSaved()
  }, [preview.reason, models.reason, onClose, onSaved])
  useEffect(() => {
    if (!fetchingConflict) return
    if (preview.loading) sawConflictLoading.current = true
    else if (sawConflictLoading.current) { setFetchingConflict(false); setConflictFetched(!preview.error); sawConflictLoading.current = false }
  }, [fetchingConflict, preview.loading, preview.error])
  useEffect(() => { if (mode === "review") title.current?.focus() }, [mode])
  /** `intent` names the change; a retry of the same intent and body reuses its request key. */
  async function write<B extends object, T>(intent: string, body: B, send: (body: B & { request_key: string }) => Promise<{ data: T }>, close: boolean, done?: (result: T) => void) {
    if (pending.current) return
    const requestAuth = csrfToken()
    pending.current = true; setBusy(true); setError("")
    try {
      const { data: result } = await send({ ...body, request_key: keys.current.forIntent(intent, body) })
      if (!alive.current || csrfToken() !== requestAuth) return
      keys.current.complete()
      done?.(result)
      onSaved()
      if (close) onClose()
      else { setConfirm(null); preview.refresh(); setHistoryVersion(value => value + 1) }
    } catch (reason) {
      if (!alive.current || csrfToken() !== requestAuth) return
      if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) {
        onClose(); onSaved()
        return
      }
      setError(reason)
      if (mode === "edit" && reason instanceof ApiError && reason.status === 409) { setConflictFetched(false); setEditConflict(true) }
    } finally { pending.current = false; if (alive.current && csrfToken() === requestAuth) setBusy(false) }
  }
  const ready = preview.data, actions = ready ? automationActions(ready) : null
  const caps = ready?.capabilities
  return <Dialog open onOpenChange={open => { if (!open && !pending.current) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog pa-dialog"
    onEscapeKeyDown={event => { if (pending.current) event.preventDefault() }}
    onCloseAutoFocus={event => { event.preventDefault(); if (opener.current?.isConnected) opener.current.focus({ preventScroll: true }) }}>
    <DialogHeader><DialogTitle ref={title} tabIndex={-1}>{mode === "new" ? t("automation.create") : mode === "edit" ? t("automation.editAutomation") : ready?.definition.name || t("automation.reviewAutomation")}</DialogTitle>
      <DialogDescription>{mode === "review" ? t("automation.reviewDescription") : t("automation.savePausedDescription")}</DialogDescription></DialogHeader>
    {(preview.error || models.error) && <p className="ns-error" role="alert">{preview.error || models.error}<Button variant="outline" onClick={() => { if (preview.error) preview.refresh(); if (models.error) models.refresh() }}>{t("automation.retry")}</Button></p>}
    {id && !ready && preview.loading && <p role="status">{t("automation.loadingDefinition")}</p>}
    {Boolean(error) && <><WorkflowErrors error={error} /><p className="ns-error">{error instanceof ApiError && error.status === 409 ? t("automation.revisionConflictHelp") : t("automation.retryIdentityHelp")}</p></>}
    {mode === "review" && ready && <>
      <AutomationReadiness preview={ready} />
      <ul className="pa-triggers">{automationTriggers(ready.definition).map(trigger => <li key={trigger.id}><TriggerSummary trigger={trigger} /></li>)}</ul>
      <AutomationSchedulePanel preview={ready} onClose={onClose} />
      <details><summary>{t("automation.workflowInstructions")}</summary><pre>{ready.definition.prompt}</pre></details>
      <p>{ready.definition.session_id ? <><a className="ns-link" href={`#${encodeURIComponent(ready.definition.session_id)}`} onClick={onClose}>{t("automation.continueExistingChat")}</a> · {t("automation.existingChatSummary")}</> : t("automation.newChatSummary")}</p>
      <UnsupportedSettings definition={ready.definition} />
      <div className="ns-row-actions pa-actions">
        {actions?.edit && <Button variant="outline" disabled={busy || preview.loading} onClick={() => { setError(null); setEditConflict(false); editRevision.current = ready.revision; onMode("edit") }}>{t("automation.editDefinition")}</Button>}
        <Button variant="ghost" disabled={busy || preview.loading} onClick={() => { setConfirm(null); setError(null); preview.refresh(); setHistoryVersion(value => value + 1) }}><RefreshCw size={16} />{t("automation.refreshReadiness")}</Button>
        {caps?.migrate && <Button disabled={busy || preview.loading || !actions?.migrate} onClick={() => setConfirm("migrate")}>{ready.native ? t("automation.retryMigrationPaused") : t("automation.migratePaused")}</Button>}
        {ready.native?.state === "paused" && caps?.enable && <Button disabled={busy || preview.loading || !actions?.enable} onClick={() => setConfirm("enable")}>{t("automation.resumeAutomation")}</Button>}
        {actions?.pause && <Button variant="outline" disabled={busy || preview.loading} onClick={() => setConfirm("pause")}>{t("automation.pause")}</Button>}
        {caps?.run && <Button variant="outline" disabled={busy || preview.loading || !actions?.run} onClick={() => setConfirm("run")}>{t("automation.runNow")}</Button>}
        {actions?.retire && <Button variant="outline" disabled={busy || preview.loading} onClick={() => setConfirm("retire")}>{t("automation.retireAutomation")}</Button>}
      </div>
      {confirm && <div className="pa-confirm" role="group" aria-label={t("automation.confirmChange")}>
        <h3>{{ migrate: t("automation.confirmMigrate"), enable: t("automation.confirmEnable"), pause: t("automation.confirmPause"), run: t("automation.confirmRun"), retire: t("automation.confirmRetire") }[confirm]}</h3>
        <p>{confirm === "migrate" ? t("automation.confirmMigrateHelp")
          : confirm === "enable" ? t("automation.confirmEnableHelp")
            : confirm === "run" ? t("automation.confirmRunHelp")
              : confirm === "retire" ? t("automation.confirmRetireHelp")
                : t("automation.confirmPauseHelp")}</p>
        <div className="ns-dialog-actions"><Button autoFocus variant="outline" disabled={busy} onClick={() => setConfirm(null)}>{t("settings.cancel")}</Button><Button disabled={busy || preview.loading || !actions?.[confirm]} onClick={() => {
          if (!actions?.[confirm]) return
          const path = { identity: id! }, intent = `${base}/${encodeURIComponent(id!)}/${confirm}`
          if (confirm === "run") void write(intent, { revision: ready.revision }, body => runProductAutomation({ path, body }), false, setRunResult)
          else if (confirm === "migrate") void write(intent, { revision: ready.revision, activate: false }, body => migrateProductAutomation({ path, body }), false)
          else void write(intent, { revision: ready.revision }, body => setProductAutomationState({ path: { ...path, action: confirm }, body }), false)
        }}>{busy ? t("settings.saving") : { migrate: t("automation.migrateKeepPaused"), enable: t("automation.enableAutomation"), pause: t("automation.pauseAutomation"), run: t("automation.runOnce"), retire: t("automation.retireAutomation") }[confirm]}</Button></div>
      </div>}
      {runResult && <p className="ns-notice" role="status">{t("automation.runStatus", { status: automationRunStatus({ status: runResult.status, outcome: runResult.status }) })} {runResult.session_id && <a className="ns-link" href={`#${encodeURIComponent(runResult.session_id)}`} onClick={onClose}>{t("automation.openSession")}</a>}</p>}
      {ready.definition.triggers.some(trigger => trigger.event) && (caps?.webhook || caps?.test_event) && <EventTools preview={ready} busy={busy || preview.loading} version={historyVersion}
        onSetup={(provider, secret, done) => write(`${base}/${encodeURIComponent(id!)}/webhook`, { revision: ready.revision, provider, secret }, body => configureProductAutomationWebhook({ path: { identity: id! }, body }), false, done)} />}
      <HistoryRows key={historyVersion} id={id!} />
    </>}
    {mode !== "review" && models.data && (mode === "new" ? canCreate : ready && caps?.update) && <DefinitionEditor
      key={mode === "new" ? "new" : automationEditorKey(ready!.id, editorVersion)} existing={mode === "new" ? undefined : ready!.definition} identity={mode === "new" ? null : id ?? null} pinnedGraph={mode === "new" ? null : ready!.pinned_graph} authScope={`${models.data.user.id}:${models.data.user.role}:${csrfToken()}`} admin={models.data.user.role === "admin"} eventChoices={eventChoices}
      chats={(chats.data ?? []).filter(chat => chat.owner_id === models.data!.user.id && chat.visibility === "shared" && chat.surface === "web" && !chat.archived && !chat.deleted)} chatError={chats.error} chatLoading={chats.loading} onRefreshChats={chats.refresh}
      environments={environments.data ?? []} environmentError={environments.error} environmentLoading={environments.loading} onRefreshEnvironments={environments.refresh} busy={busy} saveDisabled={editConflict}
      connections={connections.data ?? []} connectionError={connections.error} connectionLoading={connections.loading} onRefreshConnections={connections.refresh}
      onCancel={mode === "new" ? onClose : () => { setError(""); setEditConflict(false); onMode("review") }}
      onSave={definition => {
        if (!id) return write(base, { revision: 0, definition }, body => createProductAutomation({ body }), true)
        const revision = automationEditRevision(editRevision.current, editConflict)
        return revision === null ? Promise.resolve() : write(`${base}/${encodeURIComponent(id)}`, { revision, definition }, body => updateProductAutomation({ path: { identity: id }, body }), true)
      }} />}
    {mode === "edit" && editConflict && <div role="alert"><p>{t("automation.conflictDraftHeld")}</p><div className="ns-row-actions">
      <Button type="button" variant="outline" disabled={preview.loading || fetchingConflict} onClick={() => { setConflictFetched(false); setFetchingConflict(true); preview.refresh() }}>{t("automation.conflictFetch")}</Button>
      <Button type="button" variant="outline" disabled={!conflictFetched || fetchingConflict || preview.loading || !ready} onClick={() => { editRevision.current = ready!.revision; setEditorVersion(value => value + 1); setEditConflict(false); setError(null) }}>{t("automation.conflictDiscardReload")}</Button>
      </div>
    </div>}
    {mode !== "review" && !models.data && models.loading && <p role="status">{t("automation.loadingAccountAccess")}</p>}
  </DialogContent></Dialog>
}

export function UnsupportedSettings({ definition }: { definition: AutomationDefinition }) {
  const { t } = useI18n()
  const entries = [
    [t("automation.agentGraph"), definition.graph ? t("automation.graphRevision", { id: definition.graph.id, revision: formatNumber(definition.graph.revision) }) : t("automation.graphRequiredBeforeActivation")],
    !definition.session_id && definition.connection_ids.length ? [t("settings.connections"), t("automation.connectionsSelected", { count: definition.connection_ids.length })] : null,
    !definition.session_id && (definition.repo_url || definition.github_repository_id) ? [t("automation.repository"), definition.repo_url || t("automation.repositoryId", { id: String(definition.github_repository_id) })] : null,
    definition.session_id ? [t("automation.projectConnections"), t("automation.fromSelectedChat")] : [t("automation.environment"), definition.environment_id],
    definition.mode !== "modal" ? [t("automation.executionMode"), definition.mode] : null,
    definition.self_management.instructions || definition.self_management.schedule ? [t("automation.selfManagement"), t("automation.selfManagementEnabled")] : null,
    Object.keys(definition.metadata).length ? [t("automation.metadata"), Object.entries(definition.metadata).map(([key, value]) => `${key}: ${value}`).join("\n")] : null,
    [t("automation.hourlyLimit"), definition.max_runs_per_hour === null ? t("automation.noCap") : t("automation.runsCount", { count: definition.max_runs_per_hour })],
    [t("automation.eventHandling"), definition.session_id ? t("automation.waitForChat") : definition.queue_events ? t("automation.queueWhileActive") : t("automation.allowOverlapping")],
  ].filter((entry): entry is string[] => Boolean(entry))
  return entries.length > 0 && <div className="pa-preserved"><h3>{t("automation.savedExecutionSettings")}</h3><p>{t("automation.savedExecutionSettingsHelp")}</p><dl>{entries.map(([name, value]) => <React.Fragment key={name}><dt>{name}</dt><dd>{value}</dd></React.Fragment>)}</dl></div>
}

export function TimingFields({ timing, onChange, disabled, label }: { timing: AutomationTiming; onChange: (value: AutomationTiming) => void; disabled: boolean; label: string }) {
  const { t, locale } = useI18n()
  const id = useId(), change = (patch: Partial<AutomationTiming>) => onChange({ ...timing, ...patch })
  return <div className="pa-timing">
    <div className="ns-field"><label htmlFor={`${id}-frequency`}>{t("automation.repeat")}</label><Choice id={`${id}-frequency`} label={t("automation.repeatFor", { name: label })} value={timing.frequency} options={calendarFrequencies.map(item => ({ ...item, label: item.value === "hourly" ? t("automation.frequencyHourly") : item.value === "daily" ? t("automation.frequencyDaily") : item.value === "weekdays" ? t("automation.frequencyWeekdays") : item.value === "weekly" ? t("automation.frequencyWeekly") : item.value === "cron" ? t("automation.frequencyCron") : t("automation.frequencyOnce") }))} disabled={disabled} onChange={value => change({ frequency: value as AutomationTiming["frequency"] })} /></div>
    {timing.frequency === "once" ? <div className="ns-field"><label htmlFor={`${id}-once`}>{t("automation.dateTimeUtc")}</label><Input id={`${id}-once`} type="datetime-local" step={1} required disabled={disabled} value={onceUtcInput(timing.run_at)} onChange={event => { try { change({ run_at: event.target.value ? onceUtcInstant(event.target.value) : null }) } catch { /* Native date inputs can be incomplete during entry. */ } }} /><p className="ns-field-hint">{t("automation.onceUtcHelp")}</p></div> : <>
      {timing.frequency === "weekly" && <div className="ns-field"><label htmlFor={`${id}-weekday`}>{t("automation.day")}</label><Choice id={`${id}-weekday`} label={t("automation.weekdayFor", { name: label })} value={String(timing.weekday)} options={Array.from({ length: 7 }, (_, value) => ({ value: String(value), label: new Intl.DateTimeFormat(locale, { weekday: "long", timeZone: "UTC" }).format(new Date(Date.UTC(2024, 0, 7 + value))) }))} disabled={disabled} onChange={value => change({ weekday: Number(value) })} /></div>}
      <div className="ns-field"><label htmlFor={`${id}-time`}>{timing.frequency === "cron" ? t("automation.cronExpression") : timing.frequency === "hourly" ? t("automation.hourlyMinute") : t("automation.time")}</label>
        {timing.frequency === "cron" ? <Input id={`${id}-time`} required maxLength={200} disabled={disabled} value={timing.cron} placeholder="0 9 * * 1-5" onChange={event => change({ cron: event.target.value })} />
          : timing.frequency === "hourly" ? <Input id={`${id}-time`} type="number" min={0} max={59} required disabled={disabled} value={Number(timing.time.slice(3))} onChange={event => change({ time: `00:${event.target.value.padStart(2, "0")}` })} />
            : <Input id={`${id}-time`} type="time" required disabled={disabled} value={timing.time} onChange={event => change({ time: event.target.value })} />}
      </div>
      <div className="ns-field"><label htmlFor={`${id}-zone`}>{t("automation.timezone")}</label><Input id={`${id}-zone`} required disabled={disabled} maxLength={100} value={timing.timezone} placeholder="America/Los_Angeles" onChange={event => change({ timezone: event.target.value })} /><p className="ns-field-hint">{t("automation.timezoneHelp")}</p></div>
      {timing.frequency === "cron" && <p className="ns-field-hint">{t("automation.cronHelp")}</p>}
    </>}
  </div>
}

function CheckField({ label, checked, disabled, onChange }: { label: string; checked: boolean; disabled: boolean; onChange: (value: boolean) => void }) {
  const id = useId()
  return <div className="pa-check"><Checkbox id={id} checked={checked} disabled={disabled} onChange={event => onChange(event.target.checked)} /><label htmlFor={id}>{label}</label></div>
}

const eventFieldLimits: Record<string, number> = {
  session_id: 36, repository: 200, team_id: 36, assignee_id: 128, label_id: 36, label: 100, channel_id: 32,
  text_contains: 200, text_starts_with: 200, mention: 255, reaction: 100, action: 80, status: 100, conclusion: 60,
  branch: 200, project: 100, epic: 100, service_id: 100, urgency: 30, payload_pattern: 500, account: 2048,
}
type WebhookMapping = NonNullable<AutomationEvent["webhook_mapping"]>
const webhookTypes = ["string", "integer", "boolean"] as const

function WebhookMappingFields({ mapping, disabled, onChange }: {
  mapping: WebhookMapping; disabled: boolean; onChange: (mapping: WebhookMapping) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const showPath = (path: readonly string[]) => path.map(part => part.replaceAll("~", "~0").replaceAll("/", "~1")).join("/")
  const readPath = (value: string) => value.split("/").map(part => part.replaceAll("~1", "/").replaceAll("~0", "~"))
  const typeChoices = webhookTypes.map(value => ({
    value,
    label: t(value === "string" ? "automation.webhookString" : value === "integer" ? "automation.webhookInteger" : "automation.webhookBoolean"),
  }))
  const changeInput = (index: number, patch: Partial<WebhookMapping["inputs"][number]>) =>
    onChange({ ...mapping, inputs: mapping.inputs.map((input, i) => i === index ? { ...input, ...patch } : input) })
  return <div className="pa-event-fields">
    <p id={`${id}-help`} className="ns-field-hint">{t("automation.webhookPathHelp")}</p>
    <div className="pa-timing">{([
      ["event_path", "automation.webhookEventPath"], ["resource_path", "automation.webhookResourcePath"],
      ["version_path", "automation.webhookVersionPath"],
    ] as const).map(([field, label]) => <div className="ns-field" key={field}>
      <label htmlFor={`${id}-${field}`}>{t(label)}</label>
      <Input id={`${id}-${field}`} required disabled={disabled} aria-describedby={`${id}-help`}
        value={showPath(mapping[field] ?? [])} onChange={event => onChange({ ...mapping, [field]: readPath(event.target.value) })} />
    </div>)}
      <div className="ns-field">
        <label htmlFor={`${id}-response`}>{t("automation.webhookResponseCode")}</label>
        <Choice id={`${id}-response`} label={t("automation.webhookResponseCode")} value={String(mapping.success_status ?? 202)}
          disabled={disabled} options={[{ value: "202", label: "202" }, { value: "200", label: "200" }]}
          onChange={value => onChange({ ...mapping, success_status: value === "200" ? 200 : 202 })} />
      </div>
    </div>
    {mapping.inputs.map((item, index) => <fieldset className="pa-timing" key={index} disabled={disabled}>
      <legend>{t("automation.webhookInput", { number: index + 1 })}</legend>
      <div className="ns-field">
        <label htmlFor={`${id}-${index}-name`}>{t("automation.webhookInputName")}</label>
        <Input id={`${id}-${index}-name`} required pattern="[A-Za-z][A-Za-z0-9_]{0,63}" maxLength={64}
          value={item.name} onChange={event => changeInput(index, { name: event.target.value })} />
      </div>
      <div className="ns-field">
        <label htmlFor={`${id}-${index}-path`}>{t("automation.webhookInputPath")}</label>
        <Input id={`${id}-${index}-path`} required value={showPath(item.path)}
          onChange={event => changeInput(index, { path: readPath(event.target.value) })} />
      </div>
      <div className="ns-field">
        <label htmlFor={`${id}-${index}-type`}>{t("automation.webhookInputType")}</label>
        <Choice id={`${id}-${index}-type`} label={t("automation.webhookInputType")} value={item.type}
          disabled={disabled} options={typeChoices} onChange={value => {
            const type = webhookTypes.find(type => type === value)
            if (type) changeInput(index, { type })
          }} />
      </div>
      <Button type="button" variant="ghost" size="sm" disabled={disabled || mapping.inputs.length === 1}
        onClick={() => onChange({ ...mapping, inputs: mapping.inputs.filter((_, i) => i !== index) })}>
        {t("automation.webhookRemoveInput", { number: index + 1 })}
      </Button>
    </fieldset>)}
    <div><Button type="button" variant="outline" size="sm" disabled={disabled || mapping.inputs.length >= 32}
      onClick={() => onChange({ ...mapping, inputs: [...mapping.inputs, { name: "", path: [], type: "string" }] })}>
      {t("automation.webhookAddInput")}
    </Button></div>
  </div>
}

export function EventFields({ event, choices, disabled, requireWebhookMapping = false, onChange }: {
  event: AutomationEvent; choices: [string, string][]; disabled: boolean; onChange: (event: AutomationEvent) => void
  requireWebhookMapping?: boolean
}) {
  const { t } = useI18n()
  const id = useId()
  const options = choices.map(([value, label]) => ({ value, label }))
  if (event.event && !options.some(option => option.value === event.event)) options.unshift({ value: event.event, label: t("automation.savedEvent", { event: event.event }) })
  return <div className="pa-event-fields">
    <div className="ns-field"><label htmlFor={`${id}-event`}>{t("automation.event")}</label>{event.provider === "webhook"
      ? <Input id={`${id}-event`} required maxLength={80} value={event.event} disabled={disabled} placeholder={t("automation.anyEventPlaceholder")} onChange={input => onChange(changeAutomationEvent(event, input.target.value))} />
      : <Choice id={`${id}-event`} label={t("automation.eventType")} value={event.event} options={options} disabled={disabled} onChange={value => onChange(changeAutomationEvent(event, value))} />}</div>
    {event.provider === "webhook" && !requireWebhookMapping && <CheckField label={t("automation.webhookMapInputs")} checked={Boolean(event.webhook_mapping)}
      disabled={disabled} onChange={checked => onChange({
        ...event, event: checked && event.event === "*" ? "" : event.event,
        payload_pattern: "", webhook_mapping: checked ? initialWebhookMapping() : null,
      })} />}
    {event.webhook_mapping && event.provider === "webhook" && <WebhookMappingFields mapping={event.webhook_mapping} disabled={disabled}
      onChange={webhook_mapping => onChange({ ...event, webhook_mapping })} />}
    <div className="pa-timing">{(Object.hasOwn(automationEventFields, event.provider) ? automationEventFields[event.provider] : []).filter(([field]) => (event.provider === "planfix" || !event.webhook_mapping) && eventFieldVisible(event, field)).map(([field, label, placeholder, required]) => {
      const numeric = field === "priority" || field === "repository_id"
      return <div className="ns-field" key={field}>
      <label htmlFor={`${id}-${field}`}>{automationFieldLabel(label)}</label><Input id={`${id}-${field}`} type={numeric ? "number" : "text"} min={field === "priority" ? 0 : numeric ? 1 : undefined} max={field === "priority" ? 4 : numeric ? Number.MAX_SAFE_INTEGER : undefined} step={numeric ? 1 : undefined}
        required={field === "reaction" ? event.event === "reaction.added" : field === "repository" && event.provider === "github" && typeof event.repository_id === "number" ? false : required}
        maxLength={eventFieldLimits[field]} placeholder={automationFieldPlaceholder(placeholder)} disabled={disabled} value={typeof event[field] === "string" || typeof event[field] === "number" ? String(event[field]) : ""}
        onChange={input => onChange(changeAutomationEventField(event, field, numeric ? Number.isSafeInteger(input.target.valueAsNumber) ? input.target.valueAsNumber : null : input.target.value))} />
      </div>
    })}</div>
    {["slack", "github", "gitlab"].includes(event.provider) && eventFieldVisible(event, "sender_type") && <div className="ns-field"><label htmlFor={`${id}-sender`}>{t("automation.sender")}</label><Choice id={`${id}-sender`} label={t("automation.eventSender")} value={typeof event.sender_type === "string" ? event.sender_type : "any"} disabled={disabled} options={[{ value: "any", label: t("automation.anyone") }, { value: "human", label: t("automation.peopleOnly") }, { value: "bot", label: t("automation.botsOnly") }]} onChange={value => onChange(changeAutomationEventField(event, "sender_type", value))} /></div>}
    {event.provider === "slack" && eventFieldVisible(event, "include_thread_replies") && <CheckField label={t("automation.includeThreadReplies")} checked={event.include_thread_replies === true} disabled={disabled} onChange={value => onChange({ ...event, include_thread_replies: value })} />}
    {event.provider === "session" && <p className="ns-field-hint">{t("automation.sessionEventHelp")}</p>}
    {event.provider === "slack" && <p className="ns-field-hint">{t("automation.slackEventHelp")}</p>}
    {event.provider === "github" && typeof event.repository_id === "number" && <p className="ns-field-hint">{t("automation.savedRepositoryId", { id: formatNumber(event.repository_id, { useGrouping: false }) })}</p>}
  </div>
}

export function DefinitionEditor({ existing, identity = null, pinnedGraph = null, authScope, admin = false, chats = [], chatError = "", chatLoading = false, onRefreshChats, eventChoices = {}, environments = [], environmentError = "", environmentLoading = false, onRefreshEnvironments, connections = [], connectionError = "", connectionLoading = false, onRefreshConnections, busy, saveDisabled = false, onCancel, onSave }: {
  existing?: AutomationDefinition; identity?: string | null; pinnedGraph?: AutomationPreview["pinned_graph"]; authScope: string; admin?: boolean; busy: boolean; saveDisabled?: boolean
  chats?: SessionListItem[]; chatError?: string; chatLoading?: boolean; onRefreshChats?: () => void
  eventChoices?: Record<string, [string, string][]>
  environments?: AutomationEnvironment[]; environmentError?: string; environmentLoading?: boolean; onRefreshEnvironments?: () => void
  connections?: AutomationConnection[]; connectionError?: string; connectionLoading?: boolean; onRefreshConnections?: () => void
  onCancel: () => void; onSave: (definition: AutomationDefinition) => Promise<void>
}) {
  const { t } = useI18n()
  const [definition, setDefinition] = useState<AutomationDefinition>(() => existing ? structuredClone(existing) : {
    name: "", prompt: "", session_id: null, model: "", graph: null, selection: null, mode: "modal", harness: "pydantic-v1", repo_url: "", github_repository_id: null,
    environment_id: "auto", connection_ids: [], metadata: {}, queue_events: false, overlap: "allow_all", max_runs_per_hour: 50,
    self_management: { instructions: false, schedule: false },
    triggers: [{ id: crypto.randomUUID(), schedule: { ...automationDefaultSchedule(), cron: "", run_at: null } }],
  })
  const [useGraphModel, setUseGraphModel] = useState(false)
  const savedGraph = automationGraphSeed(existing, useGraphModel)
  const graph = useAgentGraphSelection(authScope, undefined, true, savedGraph, undefined, pinnedGraph)
  const resetSavedModel = savedGraph?.selection && graph.override && !graph.catalog.loading && sameGraph(graph.reference, savedGraph.graph)
    ? () => setUseGraphModel(true) : undefined
  const launch = useAutomationLaunchParameters({
    identity, authScope, graph, sessionId: definition.session_id, triggers: definition.triggers,
    seed: definition.parameters, seedGraphKey: definition.graph ? `${definition.graph.id}:${definition.graph.revision}` : "",
  })
  const [error, setError] = useState<unknown>(null), nameRef = useRef<HTMLInputElement>(null)
  const [metadata, setMetadata] = useState(() => Object.entries(existing?.metadata ?? {}).map(([key, value]) => ({ id: crypto.randomUUID(), key, value })))
  const capEdited = useRef(Boolean(existing))
  const id = useId()
  useEffect(() => { nameRef.current?.focus() }, [])
  const change = (patch: Partial<AutomationDefinition>) => setDefinition(previous => ({ ...previous, ...patch }))
  const changeTriggers = (triggers: AutomationTrigger[]) => change({ triggers, ...(!capEdited.current ? { max_runs_per_hour: triggers.some(trigger => trigger.event?.provider === "slack" && trigger.event.event === "message.posted") ? 150 : 50 } : {}) })
  const changeTrigger = (id: string, trigger: AutomationTrigger) => changeTriggers(definition.triggers.map(item => item.id === id ? trigger : item))
  const sourceOptions = [{ value: "schedule", label: t("automation.sourceSchedule") }, ...Object.keys(eventChoices).filter(provider => Object.hasOwn(automationEventFields, provider)).map(value => ({ value, label: automationSourceLabel(value) }))]
  const chatOptions = [
    { value: "__new__", label: t("automation.newChatEachRun") },
    ...chats.map(chat => ({ value: chat.id, label: chat.title })),
    ...(definition.session_id && !chats.some(chat => chat.id === definition.session_id)
      ? [{ value: definition.session_id, label: t("automation.savedChatUnavailable") }] : []),
  ]
  const environmentOptions = [
    { value: "auto", label: t("automation.environmentAuto") },
    { value: "none", label: t("automation.environmentNone") },
    ...environments.map(environment => ({ value: environment.id, label: `${environment.name}${environment.ready ? "" : ` · ${environment.enabled ? environment.phase || t("automation.environmentNotReady") : t("settings.disabled")}`}${environment.is_default ? ` · ${t("automation.environmentDefault")}` : ""}` })),
    ...(!["none", "auto"].includes(definition.environment_id) && !environments.some(environment => environment.id === definition.environment_id)
      ? [{ value: definition.environment_id, label: t("automation.environmentSavedUnavailable", { id: definition.environment_id }) }] : []),
  ]
  const unavailableConnections = definition.connection_ids.filter(id => !connections.some(connection => connection.id === id))
  return <form className="pa-editor" onSubmit={async event => {
    event.preventDefault(); setError(null)
    try {
      if (!launch.ready || launch.incompatible.length > 0 || !launch.valid) return
      const saved = { ...definition, model: "", ...graph.admission(), metadata: automationMetadata(metadata) }
      const parameters = automationLaunchParameters(saved, launch.fields, launch.raw)
      if (parameters.parameters === undefined) delete saved.parameters
      else saved.parameters = parameters.parameters
      validateAutomation(saved, Date.now(), !existing)
      await onSave(saved)
    }
    catch (reason) { setError(reason) }
  }}>
    <p className="ns-help">{t("automation.editorSharedHelp")}</p>
    <div className="ns-fields">
      <div className="ns-field"><label htmlFor={`${id}-name`}>{t("automation.name")}</label><Input id={`${id}-name`} ref={nameRef} value={definition.name} required minLength={2} maxLength={100} disabled={busy} onChange={event => change({ name: event.target.value })} /></div>
      <div className="ns-field"><label htmlFor={`${id}-prompt`}>{t("settings.instructions")}</label><Textarea id={`${id}-prompt`} rows={6} required minLength={3} maxLength={500000} disabled={busy} value={definition.prompt} onChange={event => change({ prompt: event.target.value })} /></div>
      <div className="ns-field"><label htmlFor={`${id}-destination`}>{t("automation.runIn")}</label><Choice id={`${id}-destination`} label={t("automation.runIn")} value={definition.session_id || "__new__"} options={chatOptions} disabled={busy || chatLoading} onChange={value => change({ session_id: value === "__new__" ? null : value })} />
        <p className="ns-field-hint">{definition.session_id ? t("automation.existingChatHelp") : t("automation.newChatHelp")}</p>
        {chatLoading && <p role="status" className="ns-field-hint">{t("automation.loadingChats")}</p>}
        {chatError && <p className="ns-error" role="alert">{chatError}{onRefreshChats && <Button type="button" variant="outline" onClick={onRefreshChats}>{t("automation.retryChats")}</Button>}</p>}
      </div>
      <div className="ns-field"><AgentGraphSelectionNotice state={graph} admin={admin} /><AgentGraphSelectionControl state={graph} disabled={busy} onResetSavedModel={resetSavedModel} /><p className="ns-field-hint">{t("automation.graphRevisionHelp")}</p></div>
      <AutomationLaunchParameterFields launch={launch} disabled={busy} />
      {!definition.session_id && <><div className="ns-field"><label htmlFor={`${id}-repository`}>{t("automation.repository")}</label><Input id={`${id}-repository`} type="url" maxLength={500} placeholder="https://github.com/owner/repository" value={definition.repo_url} disabled={busy} onChange={event => setDefinition(previous => changeAutomationRepository(previous, event.target.value))} /><p className="ns-field-hint">{t("automation.repositoryHelp")}</p></div>
      <div className="ns-field"><label htmlFor={`${id}-environment`}>{t("automation.executionEnvironment")}</label><Choice id={`${id}-environment`} label={t("automation.executionEnvironment")} value={definition.environment_id} options={environmentOptions} disabled={busy || environmentLoading} onChange={value => change({ environment_id: value })} />
        {environmentLoading && <p className="ns-field-hint" role="status">{t("automation.loadingEnvironments")}</p>}
        {environmentError && <p className="ns-error" role="alert">{environmentError}{onRefreshEnvironments && <Button type="button" variant="outline" onClick={onRefreshEnvironments}>{t("automation.retryEnvironments")}</Button>}</p>}
        <p className="ns-field-hint">{t("automation.environmentHelp")}</p></div></>}
    </div>
    <fieldset className="pa-trigger-editor"><legend>{t("automation.anyTriggerMatches")}</legend>
      {definition.triggers.map((trigger, index) => {
        const source = trigger.event?.provider || "schedule", known = sourceOptions.some(option => option.value === source)
        return <section className="pa-trigger-card" key={trigger.id}>
          <header><h3>{t("automation.triggerNumber", { number: formatNumber(index + 1) })}</h3><Button type="button" size="icon-sm" variant="ghost" aria-label={t("automation.removeTrigger", { number: formatNumber(index + 1) })} disabled={busy || definition.triggers.length === 1} onClick={() => changeTriggers(definition.triggers.filter(item => item.id !== trigger.id))}><Trash2 size={16} /></Button></header>
          <div className="ns-field"><label htmlFor={`${id}-source-${trigger.id}`}>{t("automation.source")}</label><Choice id={`${id}-source-${trigger.id}`} label={t("automation.triggerSource", { number: formatNumber(index + 1) })} value={source} disabled={busy} options={known ? sourceOptions : [...sourceOptions, { value: source, label: t("automation.savedSource", { name: automationSourceLabel(source) }) }]} onChange={value => {
            changeTrigger(trigger.id, value === "schedule"
              ? { id: trigger.id, schedule: { ...automationDefaultSchedule(), cron: "", run_at: null } }
              : isAutomationProvider(value, eventChoices) ? { id: trigger.id, event: { provider: value, event: eventChoices[value]?.[0]?.[0] || "*" } } : trigger)
          }} /></div>
          {trigger.schedule ? <TimingFields label={t("automation.triggerNumber", { number: formatNumber(index + 1) })} disabled={busy} timing={trigger.schedule} onChange={schedule => changeTrigger(trigger.id, { ...trigger, schedule })} />
            : trigger.event && known ? <EventFields event={trigger.event} choices={eventChoices[source] || []} disabled={busy} onChange={event => changeTrigger(trigger.id, { ...trigger, event })} />
              : <><p className="pa-warning">{t("automation.savedSourceUnsupported")}</p><pre>{JSON.stringify(trigger.event, null, 2)}</pre></>}
        </section>
      })}
      <Button type="button" variant="outline" disabled={busy || definition.triggers.length >= 16} onClick={() => changeTriggers([...definition.triggers, { id: crypto.randomUUID(), schedule: { ...automationDefaultSchedule(), cron: "", run_at: null } }])}><Plus size={16} />{t("automation.addTrigger")}</Button>
    </fieldset>
    {!definition.session_id && <section className="pa-editor-section"><h3>{t("automation.connectionsTools")}</h3><p className="ns-field-hint">{t("automation.connectionsHelp")}</p>
      {connectionLoading && <p role="status" className="ns-muted">{t("automation.loadingApps")}</p>}
      {connectionError && <p className="ns-error" role="alert">{connectionError}{onRefreshConnections && <Button type="button" variant="outline" onClick={onRefreshConnections}>{t("connections.retry")}</Button>}</p>}
      {!connectionLoading && !connectionError && connections.length === 0 && <p className="ns-muted">{t("automation.noConnections")}</p>}
      {connections.map(connection => {
        const selected = definition.connection_ids.includes(connection.id)
        return <div className="pa-connection" key={connection.id}><CheckField label={`${connection.name} · ${connectionProviderLabel(connection.kind)} · ${connection.shared ? t("settings.shared") : t("connections.private")} · ${connection.read_only ? t("settings.readOnly") : t("connections.readWrite")}`}
          checked={selected} disabled={busy || (!selected && !connection.enabled)} onChange={checked => change({ connection_ids: checked ? [...definition.connection_ids, connection.id] : definition.connection_ids.filter(value => value !== connection.id) })} />
          {!connection.enabled && <p className="pa-warning">{t("settings.disabled")}</p>}
        </div>
      })}
      {unavailableConnections.map(id => <div className="pa-connection" key={id}>
        <CheckField label={`${t("automation.connectionUnavailable")} · ${id}`} checked disabled={busy} onChange={() => change({ connection_ids: definition.connection_ids.filter(value => value !== id) })} />
        <p className="pa-warning" role="alert">{t("automation.selectionChanged")}</p>
      </div>)}
    </section>}
    <section className="pa-editor-section"><h3>{t("automation.selfManagement")}</h3><p className="ns-field-hint">{t("automation.selfManagementHelp")}</p>
      <CheckField label={t("automation.mayReviseInstructions")} disabled={busy} checked={definition.self_management.instructions} onChange={instructions => change({ self_management: { ...definition.self_management, instructions } })} />
      <CheckField label={t("automation.mayAdjustSchedules")} disabled={busy} checked={definition.self_management.schedule} onChange={schedule => change({ self_management: { ...definition.self_management, schedule } })} />
    </section>
    <section className="pa-editor-section"><h3>{t("automation.metadata")}</h3><p className="ns-field-hint">{t("automation.metadataHelp")}</p>
      {metadata.map((entry, index) => <div className="pa-metadata" key={entry.id}>
        <div className="ns-field"><label htmlFor={`${id}-key-${entry.id}`}>{t("automation.metadataKeyNumber", { number: formatNumber(index + 1) })}</label><Input id={`${id}-key-${entry.id}`} required value={entry.key} disabled={busy} onChange={event => setMetadata(rows => rows.map(row => row.id === entry.id ? { ...row, key: event.target.value } : row))} /></div>
        <div className="ns-field"><label htmlFor={`${id}-value-${entry.id}`}>{t("automation.metadataValueNumber", { number: formatNumber(index + 1) })}</label><Textarea id={`${id}-value-${entry.id}`} rows={2} value={entry.value} disabled={busy} onChange={event => setMetadata(rows => rows.map(row => row.id === entry.id ? { ...row, value: event.target.value } : row))} /></div>
        <Button type="button" variant="ghost" size="icon-sm" aria-label={t("automation.removeMetadata", { number: formatNumber(index + 1) })} disabled={busy} onClick={() => setMetadata(rows => rows.filter(row => row.id !== entry.id))}><Trash2 size={16} /></Button>
      </div>)}
      <Button type="button" variant="outline" disabled={busy} onClick={() => setMetadata(rows => [...rows, { id: crypto.randomUUID(), key: "", value: "" }])}><Plus size={16} />{t("automation.addMetadata")}</Button>
    </section>
    <section className="pa-editor-section"><h3>{t("automation.limitsQueueing")}</h3>
      <div className="ns-field"><label htmlFor={`${id}-limit`}>{t("automation.maxRunsHourly")}</label><Input id={`${id}-limit`} type="number" min={1} step={1} disabled={busy} value={definition.max_runs_per_hour ?? ""} placeholder={t("automation.noHourlyCap")} onChange={event => { capEdited.current = true; change({ max_runs_per_hour: event.target.value === "" ? null : Number(event.target.value) }) }} /><p className="ns-field-hint">{t("automation.hourlyCapHelp")}</p></div>
      <CheckField label={t("automation.queueOverlapping")} checked={definition.queue_events} disabled={busy} onChange={queue_events => change({ queue_events })} /><p className="ns-field-hint">{t("automation.queueHelp")}</p>
    </section>
    {definition.mode !== "modal" && <p className="pa-warning">{t("automation.unsupportedExecutionMode", { mode: definition.mode })}</p>}
    {!existing?.graph && <p className="pa-warning">{t("automation.graphPinHelp")}</p>}
    <WorkflowErrors error={error} />
    <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={busy} onClick={onCancel}>{existing ? <><ChevronLeft size={16} />{t("automation.backToReview")}</> : t("settings.cancel")}</Button><Button type="submit" disabled={busy || saveDisabled || !graph.ready || !launch.ready || launch.incompatible.length > 0 || !launch.valid}>{busy ? t("settings.saving") : t("automation.savePaused")}</Button></div>
  </form>
}
