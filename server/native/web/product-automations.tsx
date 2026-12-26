import React, { useCallback, useEffect, useEffectEvent, useId, useLayoutEffect, useRef, useState } from "react"
import { CalendarClock, ChevronLeft, Pause, Pencil, Play, Plus, Trash2 } from "lucide-react"
import { Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, Input, Table, TableBody, TableCell, TableHead, TableHeader, TableRegion, TableRow, Tabs, TabsContent, TabsList, TabsTrigger, Textarea } from "@/components/ui"
import { Card } from "@/components/ui/card"
import { Choice, keepSessionSearchOpen, SessionChoice, useSessionChoices } from "./settings-choice"
import { automationDefaultSchedule, automationEventFields, automationSetupNote, automationSourceLabel, automationTriggers } from "./automation-helpers.js"
import { automationHistoryMerge, automationRunStatus, automationTiming } from "./automation-helpers.js"
import { ApiError, csrfToken } from "./api"
import { definitiveReadDenial } from "./conversation-read-state"
import { formatDate, formatNumber, InterfaceError, localizedError, t, useI18n } from "./i18n"
import { AgentGraphSelectionControl, AgentGraphSelectionNotice, useAgentGraphSelection } from "./agent-graph-selection"
import { sameGraph, type GraphChoice } from "./agent-graph-selection-state"
import { LaunchParameterFields } from "./process-launch"
import { parseLaunchParameters } from "./process-launch-state"
import { ProductList, ProductListCount, ProductListEmpty, ProductListPages, ProductListRow, ProductListSearch, ProductRunHistory, ProductStatus, RefreshButton, automationRunTone, useRemoteListSearch, type ListActionRef } from "./product-list"
import { WorkflowErrors } from "./workflow-errors"
import type { RebaseChoice } from "./draft-rebase"
import { DraftRebaseReview } from "./draft-rebase-review"
import { IssuedSecret } from "./settings-copy"
import {
  configureProductAutomationWebhook, createProductAutomation, getMe, getProductAutomationPreview, getProductAutomationWebhook,
  listProductAutomationHistory, listProductAutomations, migrateProductAutomation, previewProductAutomationLaunchFields, runProductAutomation, setProductAutomationState,
  testProductAutomationEvent, updateProductAutomation, type AutomationLaunchFields, type AutomationLaunchFieldsQuery, type ListProductAutomationsData,
} from "./generated/api"
import {
  AutomationRequestKeys, automationActions, automationBlocker, automationEditRevision, automationEnvironmentLabel, automationGraphSeed, automationLaunchParameters, automationLaunchSeed, automationLaunchTriggers, automationReadFailureData, automationMetadata, automationNativeError, automationOutcomeDetail, automationOverlapLabel, automationRebase, automationRebaseFieldLabel, automationSamplePayload, automationStatus, beginAutomationLaunchGraph, changeAutomationRepository, connectorEventSummary, historySessionHash, initialAutomationLaunchDraft, isAutomationProvider, setAutomationLaunchValue,
  automationRevisionConflict, receiverName, validateAutomation,
  type AutomationDefinition, type AutomationHistoryPage, type AutomationInventory, type AutomationPreview,
  type AutomationRebase,
  type AutomationSchedule, type AutomationTrigger, type ProductAutomation, type AutomationRunResult,
  type AutomationWebhookResult, type AutomationEnvironment, type AutomationConnection,
} from "./product-automation-data"
import { listConnections, listProductEnvironments } from "./generated/api"
import { connectionCaption } from "./connection-instances"
import { CheckField, EventFields, TimingFields } from "./automation-trigger-fields"
import "./product-automations.css"

const base = "/product/automations"
type AutomationFilter = NonNullable<NonNullable<ListProductAutomationsData["query"]>["state"]>
const filterLabels = {
  all: "automation.workingList", unmigrated: "automation.notMigrated", active: "automation.enabled",
  paused: "automation.paused", blocked: "automation.blocked", retired: "automation.retired",
} as const satisfies Record<AutomationFilter, string>
const filters = Object.keys(filterLabels) as AutomationFilter[]
const timeLabel = (value: string) => Number.isFinite(Date.parse(value)) ? formatDate(value, { dateStyle: "short", timeStyle: "medium" }) : t("automation.notRecorded")
const errorLabel = (reason: unknown) => reason instanceof ApiError && reason.status === 404
  ? t("automation.serviceUnavailable")
  : localizedError(reason)
/** `path` identifies the resource; `load` fetches it with a generated SDK call. */
function useRead<T>(path: string | null, load: (signal: AbortSignal) => Promise<T>, retainOnFailure = false, refreshKey = 0) {
  useI18n()
  const loadNow = useEffectEvent(load)
  const [version, setVersion] = useState(0)
  const [state, setState] = useState<{ path: string | null; data?: T; loading: boolean; error: unknown }>({ path: null, loading: false, error: null })
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    const requestAuth = csrfToken()
    setState(previous => ({ path, data: previous.path === path ? previous.data : undefined, loading: true, error: "" }))
    void loadNow(controller.signal).then(data => {
      if (!controller.signal.aborted && csrfToken() === requestAuth) setState({ path, data, loading: false, error: "" })
    }, error => { if (!controller.signal.aborted && csrfToken() === requestAuth) setState(previous => ({ path, data: automationReadFailureData(path, previous, error, retainOnFailure), loading: false, error })) })
    return () => controller.abort()
  }, [path, version, retainOnFailure, refreshKey])
  const refresh = useCallback(() => {
    setState(previous => ({ ...previous, loading: true, error: null }))
    setVersion(value => value + 1)
  }, [])
  return { ...(state.path === path ? state : { path, loading: Boolean(path), error: null, data: undefined }), reason: state.path === path ? state.error : null, error: state.path === path && state.error ? errorLabel(state.error) : "", refresh }
}
function TriggerSummary({ trigger }: { trigger: AutomationTrigger }) {
  const { t } = useI18n()
  if (trigger.event) return <span>{triggerSummaryText(trigger)}</span>
  if (!trigger.schedule) return <span>{t("automation.scheduleUnavailable")}</span>
  return <span>{automationTiming(trigger.schedule)}{trigger.schedule.frequency === "once" ? ` · ${Intl.DateTimeFormat().resolvedOptions().timeZone || t("automation.localTime")}` : ""}</span>
}
export function ProductAutomationList({ rows, onReview, actionRef }: { rows: ProductAutomation[]; onReview: (id: string) => void; actionRef: ListActionRef }) {
  const { t } = useI18n()
  return <ProductList label={t("settings.navAutomations")}>{rows.map(row => <ProductListRow key={row.id} icon={CalendarClock} title={row.name}
    status={automationStatus(row)}
    meta={row.triggers.length === 1 ? <TriggerSummary trigger={row.triggers[0]} /> : undefined}
    actions={<Button ref={actionRef(row.id)} variant="ghost" size="sm" onClick={() => onReview(row.id)}>{t("automation.open")}<span className="visually-hidden"> {row.name}</span></Button>}>
    {row.triggers.length > 1 && <ul className="pa-triggers">{row.triggers.map(trigger => <li key={trigger.id}><TriggerSummary trigger={trigger} /></li>)}</ul>}
    {!row.native && <p className="ns-muted">{t("automation.reviewMigration")}</p>}
    {row.owned === false && <p className="ns-muted">{t("automation.ownerManaged")}</p>}
    {row.native?.last_error && <p className="pa-warning" role="status">{automationNativeError(row.native.last_error)}</p>}
  </ProductListRow>)}</ProductList>
}

/** This page reads canonical product definitions. Temporal owns all scheduling. */
export function ProductAutomationsPage({ userId }: { userId: string }) {
  const { t } = useI18n()
  const search = useRemoteListSearch()
  const query = search.query
  const debouncedSearch = query.kind === "ready" ? query.term : ""
  const [version, setVersion] = useState(0)
  const [filter, setFilter] = useState<AutomationFilter>("all")
  const [state, setState] = useState<{
    queryKey: string; data?: AutomationInventory; loading: boolean; loadingMore: boolean; error: unknown; loadMoreError: unknown
  }>({ queryKey: "", loading: true, loadingMore: false, error: null, loadMoreError: null })
  const [dialog, setDialog] = useState<{ id?: string; mode: "new" | "review" | "edit" } | null>(null)
  const opener = useRef<HTMLElement | null>(null)
  const generation = useRef(0)
  const loadMoreController = useRef<AbortController | null>(null)
  const refresh = useCallback(() => setVersion(value => value + 1), [])
  const refreshAfterWrite = useCallback(() => {
    // The old button can still be mounted when a changed row no longer matches the filter.
    opener.current = null
    refresh()
  }, [refresh])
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
  const queryKey = JSON.stringify([userId, filter, query])
  useEffect(() => {
    loadMoreController.current?.abort()
    loadMoreController.current = null
    const versionNum = ++generation.current
    if (query.kind !== "ready") {
      setState({ queryKey, data: undefined, loading: query.kind === "pending", loadingMore: false, error: null, loadMoreError: null })
      return
    }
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
  const emptyRetired = !debouncedSearch && filter === "retired"
  return <section className="product-automations" aria-label={t("automation.savedLabel")}>
    <div className="ns-toolbar">
      <ProductListSearch label={t("automation.search")} placeholder={t("automation.searchTrigger")} search={search} />
      <Choice label={t("automation.state")} value={filter} onChange={value => { if (isAutomationFilter(value)) setFilter(value) }}
        options={filters.map(value => ({ value, label: t(filterLabels[value]) }))} />
      <RefreshButton loading={loading} retry={Boolean(loadError)} disabled={query.kind === "blocked"} onClick={refresh}>{t("automation.refresh")}</RefreshButton>
      {activeData?.capabilities?.create === true && <Button onClick={() => open("new")}><Plus size={16} />{t("automation.create")}</Button>}
    </div>
    {loading && <p className="ns-muted" role="status">{debouncedSearch ? t("automation.searching") : t("automation.loading")}</p>}
    {loadError ? <ProductListEmpty kind="unavailable" title={t("automation.listUnavailable")} description={errorLabel(loadError)} /> : null}
    {activeData && <><ProductListCount shown={rows.length} note={activeData.next_offset !== null ? t("automation.moreAvailable") : undefined} />
      {rows.length ? <ProductListPages rows={rows} hasMore={activeData.next_offset !== null} loading={loading} loadingMore={state.loadingMore}
        label={t("automation.loadMore")} loadingLabel={t("automation.loadingMore")} onMore={loadMore}
        error={state.loadMoreError ? t("automation.loadMoreFailed") : undefined}>
        {actionRef => <ProductAutomationList rows={rows} actionRef={actionRef} onReview={id => open("review", id)} />}
      </ProductListPages> : !loading && <ProductListEmpty kind={filtered ? "filter" : "records"}
        title={emptyRetired ? t("automation.noRetired") : filtered ? t("automation.noMatches") : t("automation.noSaved")}
        description={emptyRetired ? undefined : filtered ? t("automation.tryAnotherSearch") : activeData.capabilities?.create === true ? t("automation.eventCreateHelp") : t("automation.createUnavailableHelp")}
         action={filtered ? <Button variant="ghost" onClick={() => {
           search.clear(); setFilter("all")
         }}>{t("automation.clearFilters")}</Button> : undefined} />}
    </>}
      {dialog && <AutomationDialog key={dialog.id ?? "new"} mode={dialog.mode} id={dialog.id} canCreate={activeData?.capabilities?.create === true} eventChoices={activeData?.event_choices ?? {}}
      onMode={mode => setDialog(current => current ? { ...current, mode } : null)} onSaved={refreshAfterWrite} onClose={() => setDialog(null)}
      restoreFocus={() => (opener.current?.isConnected ? opener.current : search.input.current)?.focus({ preventScroll: true })} />}
  </section>
}

function isAutomationFilter(value: string): value is AutomationFilter {
  return Object.hasOwn(filterLabels, value)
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

function triggerSummaryText(trigger: AutomationTrigger): string {
  if (trigger.event) return connectorEventSummary(trigger.event) ?? `${automationSourceLabel(trigger.event.provider)} · ${trigger.event.event}`
  if (!trigger.schedule) return t("automation.scheduleUnavailable")
  return automationTiming(trigger.schedule)
}

function reviewSubtitle(preview: AutomationPreview): string {
  const triggers = automationTriggers(preview.definition)
  const firstTrigger = triggers[0] ? triggerSummaryText(triggers[0]) : ""
  const extraTriggers = triggers.length > 1 ? ` (+${formatNumber(triggers.length - 1)})` : ""
  const triggerPart = firstTrigger ? `${firstTrigger}${extraTriggers}` : ""
  const graphPart = preview.definition.graph
    ? t("automation.graphRevision", { id: preview.definition.graph.id, revision: formatNumber(preview.definition.graph.revision) })
    : ""
  return [triggerPart, graphPart].filter(Boolean).join(" · ")
}

function scheduleSyncLabels(): Record<AutomationSchedule["sync"], string> {
  return {
    ready: t("automation.schedulerReady"),
    pending: t("automation.schedulerPending"),
    blocked: t("automation.schedulerBlocked"),
    not_migrated: t("automation.desiredNotMigrated"),
  }
}

function scheduleAdmissionLabels(): Record<AutomationSchedule["admission"], string> {
  return {
    accept: t("automation.admissionAccept"),
    fenced_disabled: t("automation.admissionDisabled"),
    fenced_retired: t("automation.admissionRetired"),
    fenced_stale: t("automation.admissionStale"),
    fenced_blocked: t("automation.admissionBlocked"),
    not_migrated: t("automation.admissionNotMigrated"),
  }
}

function scheduleMissedReason(reason: string | null | undefined): string {
  if (!reason) return ""
  return ({
    catchup_window: t("automation.missedCatchupWindow"),
    disabled: t("automation.missedDisabled"),
    authority_revoked: t("automation.missedAuthorityRevoked"),
    rate_limited: t("automation.missedRateLimited"),
    legacy_active: t("automation.missedLegacyActive"),
    context_requires_owner: t("automation.missedContext"),
  } as Record<string, string>)[reason] ?? ""
}

function AutomationIssuesCallout({ preview }: { preview: AutomationPreview }) {
  const { t } = useI18n()
  const schedule = preview.schedule
  const hasBlockers = preview.blockers.length > 0
  const hasSyncError = Boolean(preview.native?.last_error)
  const hasAdmissionBlock = Boolean(schedule && schedule.admission !== "accept")
  const hasRevokedAuthority = schedule?.authority === "revoked"
  const unmigrated = !preview.native
  if (!unmigrated && !hasBlockers && !hasSyncError && !hasAdmissionBlock && !hasRevokedAuthority) return null
  const admission = scheduleAdmissionLabels()
  const danger = hasBlockers || preview.native?.sync_state === "blocked" || hasRevokedAuthority
  const title = unmigrated
    ? t("automation.notMigrated")
    : danger
      ? t("automation.blocked")
      : t("automation.needsReview")
  return <div className="ns-callout" data-tone={danger ? "danger" : undefined} role="status">
    <p className="ns-callout-title">{title}</p>
    {unmigrated && <p>{t("automation.reviewMigration")}</p>}
    {preview.native?.last_error && <p>{automationNativeError(preview.native.last_error)}</p>}
    {schedule && schedule.admission !== "accept" && <p>{admission[schedule.admission]}</p>}
    {hasRevokedAuthority && <p>{t("automation.authorityRevoked")}</p>}
    {hasBlockers && <ul>{preview.blockers.map(code => <li key={code}>{automationBlocker(code, preview.definition.triggers)}</li>)}</ul>}
  </div>
}

function AutomationSummaryGrid({ preview, onClose }: { preview: AutomationPreview; onClose: () => void }) {
  const { t } = useI18n()
  const { schedule, definition } = preview
  const next = schedule?.next_fire ? schedule.occurrences.find(item => item.utc === schedule.next_fire) : undefined
  const last = schedule?.last_outcome
  const missed = schedule ? scheduleMissedReason(schedule.missed_reason) : ""
  const hasSkippedMetrics = Boolean(schedule && (schedule.missed_catchup > 0 || schedule.skipped_overlap > 0 || missed))
  const processLabel = definition.graph
    ? t("automation.graphRevision", { id: definition.graph.id, revision: formatNumber(definition.graph.revision) })
    : t("automation.graphRequiredBeforeActivation")
  const contextParts = [
    definition.session_id ? t("automation.fromSelectedChat") : automationEnvironmentLabel(definition.environment_id),
    !definition.session_id && definition.connection_ids.length
      ? t("automation.connectionsSelected", { count: definition.connection_ids.length })
      : "",
    !definition.session_id && (definition.repo_url || definition.github_repository_id)
      ? definition.repo_url || t("automation.repositoryId", { id: String(definition.github_repository_id) })
      : "",
  ].filter(Boolean)
  const overlapText = automationOverlapLabel(schedule?.overlap ?? definition.overlap, definition.session_id, definition.queue_events)
  return <dl className="ns-summary-grid">
    {schedule && <div className="ns-summary-item">
      <dt>{t("automation.nextRun")}</dt>
      <dd>
        {schedule.next_fire
          ? <>
            <span>{next ? wallClock(next.local) : utcClock(schedule.next_fire)}</span>
            {next && <small>{offsetText(next.offset_seconds)}</small>}
          </>
          : <span>{t("automation.nextFireNone")}</span>}
      </dd>
    </div>}
    {schedule && <div className="ns-summary-item">
      <dt>{t("automation.lastRun")}</dt>
      <dd>
        {last ? <>
          <ProductStatus value={{ tone: automationRunTone(last.status || last.outcome), label: automationRunStatus({ status: last.status, outcome: last.outcome }) }} />
          <small>{timeLabel(last.recorded_at)}{last.detail ? ` · ${automationOutcomeDetail(last.detail)}` : ""}</small>
          {last.session_id && <a className="ns-link" href={`#${encodeURIComponent(last.session_id)}`} onClick={onClose}>{t("automation.openSession")}</a>}
        </> : <span>{t("automation.lastOutcomeNone")}</span>}
      </dd>
    </div>}
    <div className="ns-summary-item">
      <dt>{t("automation.processAndEnv")}</dt>
      <dd>
        <span>{processLabel}</span>
        {contextParts.length > 0 && <small>{contextParts.join(" · ")}</small>}
      </dd>
    </div>
    <div className="ns-summary-item">
      <dt>{t("automation.runPolicy")}</dt>
      <dd>
        <span>{definition.max_runs_per_hour === null ? t("automation.noCap") : t("automation.runsPerHour", { count: definition.max_runs_per_hour })}</span>
        <small>{overlapText}</small>
        {hasSkippedMetrics && schedule && <small>
          {t("automation.missedOverlap", {
            catchup: formatNumber(schedule.missed_catchup),
            overlap: formatNumber(schedule.skipped_overlap),
          })}{missed ? ` · ${missed}` : ""}
        </small>}
      </dd>
    </div>
  </dl>
}

/** Next fires, DST handling, and schedule policy details. */
function AutomationScheduleDetails({ preview }: { preview: AutomationPreview }) {
  const { t } = useI18n()
  const schedule = preview.schedule
  if (!schedule) return null
  const dst: Record<AutomationSchedule["occurrences"][number]["dst"], string> = {
    normal: t("automation.dstNormal"), fold_first: t("automation.dstFoldFirst"), fold_second: t("automation.dstFoldSecond"),
  }
  const hasDstFold = schedule.occurrences.some(item => item.dst !== "normal")
  const triggerNumber = new Map(preview.definition.triggers.map((trigger, index) => [trigger.id, index + 1]))
  const manyTriggers = preview.definition.triggers.filter(trigger => trigger.schedule).length > 1
  return <div className="pa-section">
    {preview.definition.triggers.length > 1 && <>
      <h3>{t("automation.triggersTitle")}</h3>
      <ul className="pa-triggers">{automationTriggers(preview.definition).map(trigger => <li key={trigger.id}><TriggerSummary trigger={trigger} /></li>)}</ul>
    </>}
    <h3>{t("automation.occurrencesTitle")}</h3>
    {schedule.occurrences.length ? <TableRegion className="ns-table" aria-label={t("automation.occurrencesTitle")}>
      <Table><TableHeader><TableRow>
        {manyTriggers && <TableHead>{t("automation.triggerColumn")}</TableHead>}
        <TableHead>{t("automation.localTime")}</TableHead>
        <TableHead>{t("automation.utcTime")}</TableHead>
        {hasDstFold && <TableHead>{t("automation.dstColumn")}</TableHead>}
      </TableRow></TableHeader>
        <TableBody>{schedule.occurrences.map((item, index) => <TableRow key={`${item.trigger_id}:${item.utc}:${index}`}>
          {manyTriggers && <TableCell>{t("automation.triggerNumber", { number: formatNumber(triggerNumber.get(item.trigger_id) ?? 0) })}</TableCell>}
          <TableCell>{wallClock(item.local)}<small>{offsetText(item.offset_seconds)}</small></TableCell>
          <TableCell>{utcClock(item.utc)}</TableCell>
          {hasDstFold && <TableCell>{dst[item.dst]}</TableCell>}
        </TableRow>)}</TableBody></Table>
    </TableRegion> : <p className="ns-muted">{t("automation.noOccurrences")}</p>}
    {schedule.gaps.length > 0 && <ul className="pa-gaps">{schedule.gaps.map((gap, index) => <li key={`${gap.trigger_id}:${gap.local}:${index}`}>{t("automation.dstGap", { time: wallClock(gap.local) })}</li>)}</ul>}
    <dl className="ns-settings-summary">
      <div>
        <dt>{t("automation.ownerScope")}</dt>
        <dd>{schedule.owned ? t("automation.ownerSelf") : schedule.owner_id}</dd>
      </div>
      <div>
        <dt>{t("automation.schedulePolicy")}</dt>
        <dd>{t("automation.schedulePolicyValue", {
          minutes: formatNumber(schedule.catchup_seconds / 60),
          jitter: schedule.jitter_seconds === 0 ? t("automation.jitterNone") : t("automation.jitterSeconds", { count: schedule.jitter_seconds }),
          overlap: automationOverlapLabel(schedule.overlap, preview.definition.session_id, preview.definition.queue_events),
        })}</dd>
      </div>
    </dl>
  </div>
}

function AutomationSettingsPanel({ preview, busy, historyVersion, onSetup, onClose }: {
  preview: AutomationPreview
  busy: boolean
  historyVersion: number
  onSetup: (provider: string, secret: string, done: (result: AutomationWebhookResult) => void) => Promise<void>
  onClose: () => void
}) {
  const { t } = useI18n()
  const { definition, schedule, capabilities: caps } = preview
  const entries: ([string, React.ReactNode] | null)[] = [
    [t("automation.runIn"), definition.session_id
      ? <a className="ns-link" href={`#${encodeURIComponent(definition.session_id)}`} onClick={onClose}>{t("automation.continueExistingChat")}</a>
      : t("automation.newChatEachRun")],
    [t("automation.agentGraph"), definition.graph
      ? t("automation.graphRevision", { id: definition.graph.id, revision: formatNumber(definition.graph.revision) })
      : t("automation.graphRequiredBeforeActivation")],
    !definition.session_id && definition.connection_ids.length
      ? [t("settings.connections"), t("automation.connectionsSelected", { count: definition.connection_ids.length })]
      : null,
    !definition.session_id && (definition.repo_url || definition.github_repository_id)
      ? [t("automation.repository"), definition.repo_url || t("automation.repositoryId", { id: String(definition.github_repository_id) })]
      : null,
    !definition.session_id
      ? [t("automation.environment"), automationEnvironmentLabel(definition.environment_id)]
      : null,
    [t("automation.hourlyLimit"), definition.max_runs_per_hour === null ? t("automation.noCap") : t("automation.runsCount", { count: definition.max_runs_per_hour })],
    [t("automation.eventHandling"), automationOverlapLabel(schedule?.overlap ?? definition.overlap, definition.session_id, definition.queue_events)],
    definition.mode !== "modal" ? [t("automation.executionMode"), definition.mode] : null,
    definition.self_management.instructions || definition.self_management.schedule
      ? [t("automation.selfManagement"), t("automation.selfManagementEnabled")]
      : null,
    Object.keys(definition.metadata).length
      ? [t("automation.metadata"), Object.entries(definition.metadata).map(([key, value]) => `${key}: ${value}`).join("\n")]
      : null,
  ]
  const visibleEntries = entries.filter((entry): entry is [string, React.ReactNode] => Boolean(entry))

  return <>
    <section className="pa-section">
      <h3>{t("automation.workflowInstructions")}</h3>
      <pre>{definition.prompt}</pre>
    </section>
    {visibleEntries.length > 0 && <section className="pa-section">
      <h3>{t("automation.savedExecutionSettings")}</h3>
      <dl className="ns-settings-summary">{visibleEntries.map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>
    </section>}
    {definition.triggers.some(trigger => trigger.event) && (caps?.webhook || caps?.test_event) && (
      <EventTools preview={preview} busy={busy} version={historyVersion} onSetup={onSetup} />
    )}
  </>
}

function HistoryRows({ id }: { id: string }) {
  const { t } = useI18n()
  const heading = useRef<HTMLHeadingElement>(null)
  const [cursor, setCursor] = useState<string | null>(null), [saved, setSaved] = useState<AutomationHistoryPage["history"]>([])
  const { data, loading, reason, error, refresh } = useRead(`${base}/${encodeURIComponent(id)}/history?limit=20${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
    signal => listProductAutomationHistory({ path: { identity: id }, query: { limit: 20, ...cursor ? { cursor } : {} }, signal }).then(({ data }) => data))
  const denied = definitiveReadDenial(reason)
  useEffect(() => { if (denied) setSaved([]) }, [denied])
  const history = denied ? [] : data ? automationHistoryMerge(saved, data.history) : saved
  const rows = history.map(row => ({
    id: row.occurrence,
    at: <>{timeLabel(row.created_at)}{row.engine === "legacy" && <small>{t("automation.savedLegacyRun")}</small>}</>,
    status: { tone: automationRunTone(row.status || row.outcome), label: automationRunStatus(row) },
    detail: automationOutcomeDetail(row.detail) || undefined,
    href: historySessionHash(row),
  }))
  const loadMore = () => {
    if (data?.next_cursor) { setSaved(history); setCursor(data.next_cursor) }
    else if (denied && cursor) setCursor(null)
    else refresh()
  }
  return <section className="pa-history" aria-label={t("automation.runHistory")}><h3 ref={heading} tabIndex={-1} className="visually-hidden">{t("automation.runHistory")}</h3>
    <ProductListPages rows={rows} hasMore={Boolean(data?.next_cursor || error)} loadingMore={loading} onMore={loadMore}
      emptyFocus={heading} error={rows.length ? error : undefined} loadingLabel={t("automation.loadingHistory")}
      label={error ? t("automation.retryHistory") : t("automation.loadEarlierRuns")}>
      {actionRef => rows.length ? <ProductRunHistory label={t("automation.runHistory")} rows={rows} actionRef={actionRef} />
        : error ? <ProductListEmpty kind="unavailable" level={3} title={t("automation.historyUnavailable")} description={error} />
        : data && !data.next_cursor && <ProductListEmpty kind="records" level={3} title={t("automation.noExecutions")} />}
    </ProductListPages>
  </section>
}

export function EventTools({ preview, busy, version, onSetup }: {
  preview: AutomationPreview; busy: boolean; version: number
  onSetup: (provider: string, secret: string, done: (result: AutomationWebhookResult) => void) => Promise<void>
}) {
  const { t } = useI18n()
  const resource = useRead(`${base}/${encodeURIComponent(preview.id)}/webhook`,
    signal => getProductAutomationWebhook({ path: { identity: preview.id }, signal }).then(({ data }) => data), false, version)
  const [provider, setProvider] = useState(""), [secret, setSecret] = useState(""), [generated, setGenerated] = useState("")
  const [setupNotice, setSetupNotice] = useState<"" | "saved" | "unconfirmed">(""), [sampleIndex, setSampleIndex] = useState("0")
  const [payload, setPayload] = useState<string | null>(null), [eventHeader, setEventHeader] = useState<string | null>(null)
  const [testResult, setTestResult] = useState<{ matches: boolean; ids: string[]; provider: string } | null>(null), [testError, setTestError] = useState<unknown>(null), [testing, setTesting] = useState(false)
  const request = useRef<AbortController | null>(null)
  const id = useId()
  useEffect(() => () => request.current?.abort(), [])
  useEffect(() => {
    const clear = () => { setSecret(""); setGenerated(""); setPayload(null); setTestResult(null); resource.refresh(); request.current?.abort() }
    window.addEventListener("taskonaut:access-changed", clear)
    return () => window.removeEventListener("taskonaut:access-changed", clear)
  }, [resource.refresh])
  const receivers = resource.data?.providers.filter(row => row.url.trim()) ?? []
  const selected = receivers.find(row => row.provider === provider) ?? receivers[0]
  const providerTriggers = (name: string) => preview.definition.triggers.filter(trigger => trigger.event?.provider === name)
  const providerLabel = (name: string) => receiverName(preview.definition.triggers, name)
  const triggerLabel = (trigger: AutomationTrigger) => {
    const label = triggerSummaryText(trigger)
    const duplicate = preview.definition.triggers.some(other =>
      other.id !== trigger.id && other.event && triggerSummaryText(other) === label)
    return duplicate ? `${label} · ${trigger.id}` : label
  }
  const samples = resource.data?.providers.flatMap(row => row.examples.map(sample => {
    const trigger = providerTriggers(row.provider).find(item => item.id === sample.trigger_id)
    const label = trigger ? triggerLabel(trigger) : `${providerLabel(row.provider)} · ${sample.trigger_id}`
    return { ...sample, provider: row.provider, label }
  })) ?? []
  const sample = samples[Number(sampleIndex)] ?? samples[0]
  const currentPayload = payload ?? (sample ? JSON.stringify(sample.payload, null, 2) : "")
  const requiredSecret = selected?.secret_required ?? false
  return <section className="pa-event-tools"><h3>{t("automation.eventSources")}</h3>
    {resource.loading && <p className="ns-muted" role="status">{t("automation.loadingReceiver")}</p>}
    {resource.error && <p className="ns-error" role="alert">{resource.error}<Button variant="outline" onClick={resource.refresh}>{t("automation.retryEventSources")}</Button></p>}
    {receivers.length > 0 && <ul className="pa-triggers">{receivers.map(row => <li key={row.provider}>{providerLabel(row.provider)} · {row.ready ? t("automation.receiverReady") : t("automation.receiverSetupRequired")}</li>)}</ul>}
    {preview.capabilities?.webhook && selected && <details><summary>{t("automation.configureReceiver")}</summary>
      <form className="ns-fields pa-tool-form" onSubmit={event => {
        event.preventDefault(); setGenerated(""); setSetupNotice("")
        void onSetup(selected.provider, secret, result => {
          setSecret(""); setGenerated(result.secret || "")
          setSetupNotice(result.configured ? "saved" : "unconfirmed")
          resource.refresh()
        })
      }}>
        <div className="ns-field"><label htmlFor={`${id}-provider`}>{t("automation.provider")}</label><Choice id={`${id}-provider`} label={t("automation.webhookProvider")} value={selected.provider} disabled={busy} options={receivers.map(row => ({ value: row.provider, label: providerLabel(row.provider) }))} onChange={value => { setProvider(value); setSecret(""); setGenerated(""); setSetupNotice("") }} /></div>
        <div className="ns-field"><label htmlFor={`${id}-url`}>{t("automation.webhookUrl")}</label><Input id={`${id}-url`} readOnly value={selected.url} onFocus={event => event.currentTarget.select()} /></div>
        <p className="ns-field-hint">{automationSetupNote(selected.provider)}</p>
        <div className="ns-field"><label htmlFor={`${id}-secret`}>{requiredSecret ? t("automation.signingSecret") : t("automation.signingSecretOptional")}</label><Input id={`${id}-secret`} type="password" autoComplete="new-password" required={requiredSecret} minLength={16} maxLength={512} disabled={busy} value={secret} onChange={event => setSecret(event.target.value)} /></div>
        <p className="ns-field-hint">{t("automation.receiverSaveHelp")}</p>
        <Button type="submit" variant="outline" disabled={busy}>{busy ? t("settings.saving") : t("automation.saveReceiverSecret")}</Button>
        {setupNotice && <p className="ns-notice" role="status">{t(setupNotice === "saved" ? "automation.receiverSaved" : "automation.receiverUnconfirmed")}</p>}
        {generated && <IssuedSecret value={generated} fieldLabel={t("automation.generatedSecret")}
          label={t("automation.copyGeneratedSecret")} copiedLabel={t("automation.secretCopied")} />}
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
          setTestResult({ matches: result.matches, ids: result.context?.matched_trigger_ids ?? [], provider: sample.provider })
        } catch (reason) {
          if (!controller.signal.aborted && csrfToken() === requestAuth) {
            setTestError(reason)
          }
        } finally { if (request.current === controller && csrfToken() === requestAuth) setTesting(false) }
      }}>
        <p className="ns-field-hint">{t("automation.testFiltersHelp")}</p>
        <div className="ns-field">
          <label htmlFor={`${id}-sample`}>{t("automation.sample")}</label>
          <Choice id={`${id}-sample`} label={t("automation.sampleEvent")} value={String(samples.indexOf(sample))}
            disabled={busy || testing} options={samples.map(({ label }, index) => ({ value: String(index), label }))}
            onChange={value => { setSampleIndex(value); setPayload(null); setEventHeader(null); setTestResult(null); setTestError(null) }} />
        </div>
        {sample.event_header && <div className="ns-field"><label htmlFor={`${id}-header`}>{t("automation.eventHeader")}</label><Input id={`${id}-header`} value={eventHeader ?? sample.event_header} maxLength={80} disabled={busy || testing} onChange={event => { setEventHeader(event.target.value); setTestResult(null) }} /></div>}
        <div className="ns-field"><label htmlFor={`${id}-payload`}>{t("automation.sampleJson")}</label><Textarea id={`${id}-payload`} rows={9} required disabled={busy || testing} value={currentPayload} onChange={event => { setPayload(event.target.value); setTestResult(null) }} /></div>
        <Button type="submit" variant="outline" disabled={busy || testing}>{testing ? t("automation.testing") : t("automation.testFilters")}</Button>
        {testResult && <div className="ns-notice" role="status">
          <p>{testResult.matches ? t("automation.testMatched") : t("automation.testNoMatch")}</p>
          {testResult.matches && <ul>{providerTriggers(testResult.provider)
            .filter(trigger => testResult.ids.includes(trigger.id))
            .map(trigger => <li key={trigger.id}>{triggerLabel(trigger)}</li>)}</ul>}
        </div>}
        {Boolean(testError) && <p className="ns-error" role="alert">{t("automation.testFailed")}</p>}
      </form>
    </details>}
    {Boolean(resource.data?.deliveries.length) && <details><summary>{t("automation.recentDeliveries")}</summary><TableRegion className="ns-table" aria-label={t("automation.recentDeliveries")}><Table><TableHeader><TableRow><TableHead>{t("automation.received")}</TableHead><TableHead>{t("settings.status")}</TableHead><TableHead>{t("automation.detail")}</TableHead></TableRow></TableHeader><TableBody>
      {resource.data!.deliveries.map((row, index) => <TableRow key={`${row.received_at}:${index}`}><TableCell>{timeLabel(row.received_at)}</TableCell><TableCell>{automationRunStatus({ status: row.status, outcome: row.status })}</TableCell><TableCell>{automationOutcomeDetail(row.detail) || "—"}</TableCell></TableRow>)}
    </TableBody></Table></TableRegion></details>}
  </section>
}

type AutomationLaunchFieldsState = {
  requestKey: string; graphKey: string; data?: AutomationLaunchFields; loading: boolean; error: boolean
}

type MetadataRow = { id: string; key: string; value: string }
const metadataRows = (value: Record<string, string>): MetadataRow[] => Object.entries(value).map(([key, item]) => ({
  id: crypto.randomUUID(), key, value: item,
}))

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
  /** Replace the draft with one merged parameter map after an explicit rebase. */
  const replaceParameters = useCallback((parameters: AutomationDefinition["parameters"], targetGraphKey: string) => {
    setDraft({ graphKey: targetGraphKey, values: automationLaunchSeed(parameters) })
  }, [])
  // Only the exact current trigger/session/graph answer is interactive; older
  // fields stay out of view while a different preview is pending.
  const current = requestKey && state.graphKey === graphKey && state.requestKey === requestKey ? state : null
  const fields = current?.data?.fields ?? []
  const incompatible = current?.data?.incompatible ?? []
  const raw = draft.graphKey === graphKey ? draft.values : {}
  const parsed = parseLaunchParameters(fields, raw)
  return {
    graphKey, fields, incompatible, draft, raw, issues: parsed.issues, valid: parsed.valid,
    requestable: Boolean(requestKey), ready: Boolean(current && current.data && !current.loading && !current.error),
    loading: Boolean(requestKey && (state.requestKey !== requestKey || state.loading)),
    error: Boolean(current?.error),
    retry, replaceParameters,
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

type RebaseLabels = {
  graphs: GraphChoice[]
  chats: { value: string; label: string }[]
  environments: { value: string; label: string }[]
  connections: AutomationConnection[]
}

function rebaseText(draft: AutomationDefinition, field: string, labels: RebaseLabels): string {
  const missing = t("automation.rebaseMissing")
  const text = (value: unknown): string => {
    if (value == null) return missing
    if (value === "") return t("automation.rebaseEmpty")
    if (typeof value === "boolean") return t(value ? "settings.enabled" : "settings.disabled")
    if (typeof value === "object") return JSON.stringify(value)
    return String(value)
  }
  const entries = (map: Record<string, unknown>) => Object.entries(map).map(([key, value]) => `${key}: ${text(value)}`).join("\n")
  switch (field) {
    case "process": {
      const { graph, selection, parameters } = draft
      const name = labels.graphs.find(item => sameGraph(item.graph, graph))?.name
      return [
        graph ? t("automation.graphRevision", { id: name || graph.id, revision: graph.revision }) : missing,
        `${t("automation.rebaseModel")}: ${selection ? [selection.model, selection.effort].filter(Boolean).join(" · ") : t("automation.rebaseGraphModel")}`,
        parameters ? entries(parameters) || t("automation.rebaseEmpty") : `${t("parameters.title")}: ${missing}`,
      ].join("\n")
    }
    case "destination":
      return ["session_id", "repository", "environment_id", "connection_ids"]
        .map(key => `${automationRebaseFieldLabel(key)}: ${rebaseText(draft, key, labels)}`).join("\n")
    case "session_id": return draft.session_id
      ? labels.chats.find(option => option.value === draft.session_id)?.label ?? draft.session_id
      : t("automation.newChatEachRun")
    case "repository": return [draft.repo_url, draft.github_repository_id].filter(Boolean).join(" · ") || missing
    case "environment_id": return labels.environments.find(option => option.value === draft.environment_id)?.label ?? draft.environment_id
    case "connection_ids": return draft.connection_ids.map(id => labels.connections.find(item => item.id === id)?.name ?? `${t("automation.connectionUnavailable")} · ${id}`).join(", ") || missing
    case "metadata": return entries(draft.metadata) || missing
    case "self_management": return entries({
      [t("automation.mayReviseInstructions")]: draft.self_management.instructions,
      [t("automation.mayAdjustSchedules")]: draft.self_management.schedule,
    })
    case "triggers": return draft.triggers.map(({ schedule, event }) => {
      if (schedule) return automationTiming(schedule)
      if (!event) return t("automation.scheduleUnavailable")
      const { provider, event: name, ...filters } = event
      return [automationSourceLabel(provider), name, entries(filters)].filter(Boolean).join(" · ")
    }).join("\n")
    case "max_runs_per_hour": return draft.max_runs_per_hour == null ? t("automation.noCap") : formatNumber(draft.max_runs_per_hour)
    default: return text(draft[field as keyof AutomationDefinition])
  }
}

function automationChanges(rebase: AutomationRebase, labels: RebaseLabels) {
  return rebase.changes.map(change => ({
    ...change, label: automationRebaseFieldLabel(change.field),
    local: rebaseText(rebase.local, change.field, labels), saved: rebaseText(rebase.saved, change.field, labels),
  }))
}

function AutomationDialog({ id, mode, canCreate, eventChoices, onMode, onSaved, onClose, restoreFocus }: {
  id?: string; mode: "new" | "review" | "edit"; canCreate: boolean; onMode: (mode: "new" | "review" | "edit") => void
  eventChoices: Record<string, [string, string][]>
  onSaved: () => void; onClose: () => void; restoreFocus: () => void
}) {
  const { t } = useI18n()
  const preview = useRead(id ? `${base}/${encodeURIComponent(id)}/preview` : null,
    signal => getProductAutomationPreview({ path: { identity: id! }, signal }).then(({ data }) => data), mode === "edit")
  const models = useRead("/me", signal => getMe({ signal }).then(({ data }) => data))
  const environments = useRead(mode !== "review" ? "/product/environments" : null, signal => listProductEnvironments({ signal }).then(({ data }) => data))
  const connections = useRead<AutomationConnection[]>(mode !== "review" ? "/api/connections?shared=true" : null, signal => listConnections({ query: { shared: true }, signal }).then(({ data }) => data))
  const [busy, setBusy] = useState(false), [error, setError] = useState<unknown>(null), [historyVersion, setHistoryVersion] = useState(0)
  const [editConflict, setEditConflict] = useState(false)
  const editRevision = useRef<number | null>(null)
  const [confirm, setConfirm] = useState<"migrate" | "enable" | "pause" | "run" | "retire" | null>(null)
  const [runResult, setRunResult] = useState<AutomationRunResult | null>(null)
  const pending = useRef(false), alive = useRef(true), keys = useRef(new AutomationRequestKeys())
  const title = useRef<HTMLHeadingElement>(null)
  const confirmOpener = useRef<HTMLButtonElement | null>(null)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  useEffect(() => {
    const reason = preview.reason instanceof ApiError && [401, 403, 404].includes(preview.reason.status) ? preview.reason
      : models.reason instanceof ApiError && [401, 403, 404].includes(models.reason.status) ? models.reason : null
    if (!reason && !(mode === "edit" && preview.data && !preview.data.capabilities.update)) return
    onClose(); onSaved()
  }, [mode, preview.data, preview.reason, models.reason, onClose, onSaved])
  useEffect(() => { if (mode === "review") title.current?.focus() }, [mode])
  function beginConfirmation(action: NonNullable<typeof confirm>, trigger: HTMLButtonElement) {
    confirmOpener.current = trigger
    setError(null)
    setConfirm(action)
  }
  function cancelConfirmation() {
    setConfirm(null)
    setError(null)
    confirmOpener.current?.focus()
  }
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
      else { setConfirm(null); title.current?.focus(); preview.refresh(); setHistoryVersion(value => value + 1) }
    } catch (reason) {
      if (!alive.current || csrfToken() !== requestAuth) return
      if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) {
        onClose(); onSaved()
        return
      }
      if (mode === "edit" && automationRevisionConflict(reason)) {
        setEditConflict(true)
        preview.refresh()
      } else setError(reason)
    } finally { pending.current = false; if (alive.current && csrfToken() === requestAuth) setBusy(false) }
  }
  const ready = preview.data, actions = ready ? automationActions(ready) : null
  const caps = ready?.capabilities
  const retired = ready?.native?.state === "deleted"
  const syncLabel = scheduleSyncLabels()
  const primaryAction = caps?.migrate ? "migrate" : (ready?.native?.state === "paused" && caps?.enable) ? "enable" : "run"
  return <Dialog open onOpenChange={open => { if (!open && !pending.current) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog pa-dialog"
    onOpenAutoFocus={event => {
      if (mode === "review" && title.current) {
        event.preventDefault()
        title.current.focus()
      }
    }}
    onEscapeKeyDown={event => {
      if (pending.current || confirm) { event.preventDefault(); if (!pending.current) cancelConfirmation() }
      else keepSessionSearchOpen(event)
    }}
    onCloseAutoFocus={event => { event.preventDefault(); restoreFocus() }}>
    <DialogHeader>
      <div className="ns-dialog-title-row">
        <DialogTitle ref={title} tabIndex={-1}>{mode === "new" ? t("automation.create") : mode === "edit" ? t("automation.editAutomation") : ready?.definition.name || t("automation.reviewAutomation")}</DialogTitle>
        {mode === "review" && ready && <ProductStatus value={automationStatus(ready)} />}
        {mode === "review" && ready?.schedule && ready.schedule.sync !== "ready" && ready.schedule.desired !== "retired" && (
          <span className="ns-badge">{syncLabel[ready.schedule.sync]}</span>
        )}
      </div>
      <DialogDescription className="ns-dialog-subtitle">
        {mode === "review" ? (ready ? reviewSubtitle(ready) : t("automation.reviewDescription")) : t("automation.savePausedDescription")}
      </DialogDescription>
    </DialogHeader>
    {((preview.error && !editConflict) || models.error) && <p className="ns-error" role="alert">{models.error || preview.error}<Button variant="outline" onClick={() => { if (preview.error) preview.refresh(); if (models.error) models.refresh() }}>{t("automation.retry")}</Button></p>}
    {id && !ready && preview.loading && <p className="ns-muted" role="status">{t("automation.loadingDefinition")}</p>}
    {Boolean(error) && <><WorkflowErrors error={error} /><p className="ns-error">{automationRevisionConflict(error) ? t("automation.revisionConflictHelp") : t("automation.retryIdentityHelp")}</p></>}
    {mode === "review" && ready && <>
      <div className="ns-dialog-toolbar" role="group" aria-label={t("settings.actions")}>
        {caps?.migrate && <Button disabled={busy || preview.loading || !actions?.migrate} onClick={event => beginConfirmation("migrate", event.currentTarget)}>{retired ? t("automation.restorePaused") : ready.native ? t("automation.retryMigrationPaused") : t("automation.migratePaused")}</Button>}
        {ready.native?.state === "paused" && caps?.enable && <Button disabled={busy || preview.loading || !actions?.enable} onClick={event => beginConfirmation("enable", event.currentTarget)}><Play size={16} aria-hidden="true" />{t("automation.resume")}</Button>}
        {caps?.run && <Button variant={primaryAction === "run" ? "default" : "outline"} disabled={busy || preview.loading || !actions?.run} onClick={event => beginConfirmation("run", event.currentTarget)}><Play size={16} aria-hidden="true" />{t("automation.runNow")}</Button>}
        {actions?.pause && <Button variant="outline" disabled={busy || preview.loading} onClick={event => beginConfirmation("pause", event.currentTarget)}><Pause size={16} aria-hidden="true" />{t("automation.pause")}</Button>}
        {actions?.edit && <Button variant="outline" disabled={busy || preview.loading} onClick={() => { setError(null); editRevision.current = ready.revision; onMode("edit") }}><Pencil size={16} aria-hidden="true" />{t("automation.edit")}</Button>}
        <RefreshButton disabled={busy} loading={preview.loading} onClick={() => { setConfirm(null); setError(null); preview.refresh(); setHistoryVersion(value => value + 1) }}>{t("automation.refresh")}</RefreshButton>
        {actions?.retire && <Button variant="ghost" className="ns-danger-action" disabled={busy || preview.loading} onClick={event => beginConfirmation("retire", event.currentTarget)}><Trash2 size={16} aria-hidden="true" />{t("automation.retire")}</Button>}
      </div>
      {confirm && <div className="ns-inline-confirm" data-tone={confirm === "retire" ? "danger" : undefined} role="group" aria-label={t("automation.confirmChange")}>
        <h3>{{ migrate: t(retired ? "automation.confirmRestore" : "automation.confirmMigrate"), enable: t("automation.confirmEnable"), pause: t("automation.confirmPause"), run: t("automation.confirmRun"), retire: t("automation.confirmRetire") }[confirm]}</h3>
        <p>{confirm === "migrate" ? t(retired ? "automation.confirmRestoreHelp" : "automation.confirmMigrateHelp")
          : confirm === "enable" ? t("automation.confirmEnableHelp")
            : confirm === "run" ? t("automation.confirmRunHelp")
              : confirm === "retire" ? t("automation.confirmRetireHelp")
                : t("automation.confirmPauseHelp")}</p>
        <div className="ns-dialog-actions">
          <Button autoFocus variant="outline" disabled={busy} onClick={cancelConfirmation}>{t("settings.cancel")}</Button>
          <Button variant={confirm === "retire" ? "destructive" : "default"} disabled={busy || preview.loading || !actions?.[confirm]} onClick={() => {
            if (!actions?.[confirm]) return
            const path = { identity: id! }, intent = `${base}/${encodeURIComponent(id!)}/${confirm}`
            if (confirm === "run") void write(intent, { revision: ready.revision }, body => runProductAutomation({ path, body }), false, setRunResult)
            else if (confirm === "migrate") void write(intent, { revision: ready.revision, activate: false }, body => migrateProductAutomation({ path, body }), false)
            else void write(intent, { revision: ready.revision }, body => setProductAutomationState({ path: { ...path, action: confirm }, body }), false)
          }}>{busy ? t("settings.saving") : { migrate: t(retired ? "automation.restorePaused" : "automation.migrateKeepPaused"), enable: t("automation.enableAutomation"), pause: t("automation.pauseAutomation"), run: t("automation.runOnce"), retire: t("automation.retire") }[confirm]}</Button>
        </div>
      </div>}
      {runResult && <p className="ns-notice" role="status">{t("automation.runStatus", { status: automationRunStatus({ status: runResult.status, outcome: runResult.status }) })} {runResult.session_id && <a className="ns-link" href={`#${encodeURIComponent(runResult.session_id)}`} onClick={onClose}>{t("automation.openSession")}</a>}</p>}
      <AutomationIssuesCallout preview={ready} />
      <AutomationSummaryGrid preview={ready} onClose={onClose} />
      <Tabs className="ns-tabs" defaultValue="history">
        <TabsList aria-label={t("automation.detailsTabs")}>
          <TabsTrigger value="history">{t("automation.tabHistory")}</TabsTrigger>
          {ready.schedule && <TabsTrigger value="schedule">{t("automation.tabSchedule")}</TabsTrigger>}
          <TabsTrigger value="settings">{t("automation.tabSettings")}</TabsTrigger>
        </TabsList>
        <TabsContent value="history">
          <HistoryRows key={historyVersion} id={id!} />
        </TabsContent>
        {ready.schedule && <TabsContent value="schedule">
          <AutomationScheduleDetails preview={ready} />
        </TabsContent>}
        <TabsContent value="settings">
          <AutomationSettingsPanel preview={ready} busy={busy || preview.loading} historyVersion={historyVersion} onClose={onClose}
            onSetup={(provider, secret, done) => write(`${base}/${encodeURIComponent(id!)}/webhook`, { revision: ready.revision, provider, secret }, body => configureProductAutomationWebhook({ path: { identity: id! }, body }), false, done)} />
        </TabsContent>
      </Tabs>
    </>}
    {mode !== "review" && models.data && (mode === "new" ? canCreate : ready && caps?.update) && <DefinitionEditor
      key={mode === "new" ? "new" : ready!.id} existing={mode === "new" ? undefined : ready!.definition} identity={mode === "new" ? null : id ?? null} pinnedGraph={mode === "new" ? null : ready!.pinned_graph} authScope={`${models.data.user.id}:${models.data.user.role}:${csrfToken()}`} admin={models.data.user.role === "admin"} eventChoices={eventChoices}
      environments={environments.data ?? []} environmentError={environments.error} environmentLoading={environments.loading} onRefreshEnvironments={environments.refresh} busy={busy}
      connections={connections.data ?? []} connectionError={connections.error} connectionLoading={connections.loading} onRefreshConnections={connections.refresh}
      conflict={editConflict} conflictRemote={editConflict && !preview.loading && !preview.error ? ready : null}
      conflictLoading={preview.loading} onConflictRetry={preview.refresh}
      onReconciled={revision => { editRevision.current = revision; setEditConflict(false) }}
      onCancel={mode === "new" ? onClose : () => { setError(""); setEditConflict(false); onMode("review") }}
      onSave={definition => {
        if (!id) return write(base, { revision: 0, definition }, body => createProductAutomation({ body }), true)
        const revision = automationEditRevision(editRevision.current, editConflict)
        return revision === null ? Promise.resolve() : write(`${base}/${encodeURIComponent(id)}`, { revision, definition }, body => updateProductAutomation({ path: { identity: id }, body }), true)
      }} />}
    {mode !== "review" && !models.data && models.loading && <p role="status">{t("automation.loadingAccountAccess")}</p>}
  </DialogContent></Dialog>
}

export function DefinitionEditor({ existing, identity = null, pinnedGraph = null, authScope, admin = false, eventChoices = {}, environments = [], environmentError = "", environmentLoading = false, onRefreshEnvironments, connections = [], connectionError = "", connectionLoading = false, onRefreshConnections, busy, conflict = false, conflictRemote = null, conflictLoading = false, onConflictRetry, onReconciled, onCancel, onSave }: {
  existing?: AutomationDefinition; identity?: string | null; pinnedGraph?: AutomationPreview["pinned_graph"]; authScope: string; admin?: boolean; busy: boolean
  eventChoices?: Record<string, [string, string][]>
  environments?: AutomationEnvironment[]; environmentError?: string; environmentLoading?: boolean; onRefreshEnvironments?: () => void
  connections?: AutomationConnection[]; connectionError?: string; connectionLoading?: boolean; onRefreshConnections?: () => void
  conflict?: boolean; conflictRemote?: { definition: AutomationDefinition; revision: number } | null
  conflictLoading?: boolean
  onConflictRetry?: () => void; onReconciled?: (revision: number) => void
  onCancel: () => void; onSave: (definition: AutomationDefinition) => Promise<void>
}) {
  const { t } = useI18n()
  const [definition, setDefinition] = useState<AutomationDefinition>(() => existing ?? {
    name: "", prompt: "", session_id: null, model: "", graph: null, selection: null, mode: "modal", harness: "pydantic-v1", repo_url: "", github_repository_id: null,
    environment_id: "auto", connection_ids: [], metadata: {}, queue_events: false, overlap: "allow_all", max_runs_per_hour: 50,
    self_management: { instructions: false, schedule: false },
    triggers: [{ id: crypto.randomUUID(), schedule: { ...automationDefaultSchedule(), cron: "", run_at: null } }],
  })
  // Only an explicit transfer moves this base, never a preview refresh.
  const baseRef = useRef(definition)
  const [rebaseChoices, setRebaseChoices] = useState<Record<string, RebaseChoice>>({})
  const [rebaseHidden, setRebaseHidden] = useState(false)
  const [useGraphModel, setUseGraphModel] = useState(false)
  const savedGraph = automationGraphSeed(definition, useGraphModel)
  const graph = useAgentGraphSelection(authScope, undefined, true, savedGraph, undefined, pinnedGraph, true)
  const resetSavedModel = savedGraph?.selection && graph.override && !graph.catalog.loading && sameGraph(graph.reference, savedGraph.graph)
    ? () => { graph.consumeDraft(); setUseGraphModel(true) } : undefined
  const launch = useAutomationLaunchParameters({
    identity, authScope, graph, sessionId: definition.session_id, triggers: definition.triggers,
    seed: definition.parameters, seedGraphKey: definition.graph ? `${definition.graph.id}:${definition.graph.revision}` : "",
  })
  const [error, setError] = useState<unknown>(null), nameRef = useRef<HTMLInputElement>(null)
  const [metadata, setMetadata] = useState(() => metadataRows(existing?.metadata ?? {}))
  const capEdited = useRef(Boolean(existing))
  const id = useId()
  const pendingFocus = useRef<string | null>(null)
  const launchReady = graph.ready && launch.ready && !launch.incompatible.length && launch.valid
  function readDraft(): AutomationDefinition {
    const saved = { ...definition, model: "", ...graph.admission(), metadata: automationMetadata(metadata) }
    const parsed = automationLaunchParameters(saved, launch.fields, launch.raw)
    if (!parsed.valid) throw new InterfaceError("automation.launchParametersIncomplete")
    if (parsed.parameters === undefined) delete saved.parameters
    else saved.parameters = parsed.parameters
    return saved
  }
  let rebase: AutomationRebase | null = null, draftIssue = ""
  if (conflictRemote && !rebaseHidden) {
    if (!launchReady) draftIssue = t(launch.loading ? "automation.launchParametersLoading" : "automation.rebaseCheckLaunch")
    else {
      try { rebase = automationRebase(baseRef.current, readDraft(), conflictRemote.definition, rebaseChoices) }
      catch (reason) { draftIssue = errorLabel(reason) }
    }
  }
  useEffect(() => {
    setRebaseChoices(previous => Object.keys(previous).length ? {} : previous)
  }, [conflictRemote, rebaseHidden, definition, metadata, launch.draft, graph.reference?.id, graph.reference?.revision, graph.override?.model, graph.override?.effort])
  function applyRebase() {
    if (!rebase || !conflictRemote || busy || conflictLoading) return
    if (rebase.conflicts.some(item => !rebaseChoices[item.field])) return
    const merged = rebase.definition
    baseRef.current = conflictRemote.definition
    setDefinition(merged)
    setMetadata(metadataRows(merged.metadata))
    graph.consumeDraft()
    setUseGraphModel(false)
    launch.replaceParameters(merged.parameters, merged.graph ? `${merged.graph.id}:${merged.graph.revision}` : "")
    pendingFocus.current = `${id}-name`
    setError(null)
    onReconciled?.(conflictRemote.revision)
  }
  useEffect(() => { nameRef.current?.focus() }, [])
  useLayoutEffect(() => {
    if (!pendingFocus.current) return
    const target = document.getElementById(pendingFocus.current)
    pendingFocus.current = null
    target?.focus({ preventScroll: true })
    target?.scrollIntoView({ block: "center", inline: "nearest" })
  }, [definition.triggers, metadata])
  function focusRow(field: "source" | "key", rows: { id: string }[], index: number) {
    const target = rows[index] ?? rows.at(-1)
    pendingFocus.current = target ? `${id}-${field}-${target.id}` : `${id}-add-metadata`
  }
  const change = (patch: Partial<AutomationDefinition>) => setDefinition(previous => ({ ...previous, ...patch }))
  const changeTriggers = (triggers: AutomationTrigger[], focusIndex?: number) => {
    if (focusIndex !== undefined) focusRow("source", triggers, focusIndex)
    change({ triggers, ...(!capEdited.current ? { max_runs_per_hour: triggers.some(trigger => trigger.event?.provider === "slack" && trigger.event.event === "message.posted") ? 150 : 50 } : {}) })
  }
  const changeTrigger = (id: string, trigger: AutomationTrigger) => changeTriggers(definition.triggers.map(item => item.id === id ? trigger : item))
  const editMetadata = (rows: typeof metadata, index: number) => {
    focusRow("key", rows, index)
    setMetadata(rows)
  }
  const sourceOptions = [{ value: "schedule", label: t("automation.sourceSchedule") }, ...Object.keys(eventChoices).filter(provider => Object.hasOwn(automationEventFields, provider)).map(value => ({ value, label: automationSourceLabel(value) }))]
  const chats = useSessionChoices("automation_chats", definition.session_id ?? "",
    conflictRemote ? [baseRef.current.session_id, conflictRemote.definition.session_id] : [])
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
    if (conflict || busy || !launchReady) return
    try {
      const saved = readDraft()
      validateAutomation(saved, Date.now(), !existing)
      await onSave(saved)
    }
    catch (reason) { setError(reason) }
  }}>
    <p className="ns-help">{t("automation.editorSharedHelp")}</p>
    {conflict && <DraftRebaseReview choices={rebaseChoices} busy={busy} paused={rebaseHidden} onPause={setRebaseHidden}
      changes={rebase ? automationChanges(rebase, { graphs: graph.choices, chats: chats.labels, environments: environmentOptions, connections }) : undefined}
      loading={conflictLoading} unavailable={!conflictRemote} issue={draftIssue}
      onChoose={(field, choice) => setRebaseChoices(previous => ({ ...previous, [field]: choice }))}
      onApply={applyRebase} onRetry={() => onConflictRetry?.()} />}
    <div className="ns-fields">
      <div className="ns-field"><label htmlFor={`${id}-name`}>{t("automation.name")}</label><Input id={`${id}-name`} ref={nameRef} value={definition.name} required minLength={2} maxLength={100} disabled={busy} onChange={event => change({ name: event.target.value })} /></div>
      <div className="ns-field"><label htmlFor={`${id}-prompt`}>{t("settings.instructions")}</label><Textarea id={`${id}-prompt`} rows={6} required minLength={3} maxLength={500000} disabled={busy} value={definition.prompt} onChange={event => change({ prompt: event.target.value })} /></div>
      <SessionChoice sessions={chats} label={t("automation.runIn")} allowNew value={definition.session_id ?? ""}
        disabled={busy} onChange={value => change({ session_id: value || null })}
        emptyMessage={t("automation.noSharedChats")} help={t(definition.session_id ? "automation.existingChatHelp" : "automation.newChatHelp")} />
      <div className="ns-field"><AgentGraphSelectionNotice state={graph} admin={admin} /><AgentGraphSelectionControl state={graph} disabled={busy} onResetSavedModel={resetSavedModel} /><p className="ns-field-hint">{t("automation.graphRevisionHelp")}</p></div>
      <AutomationLaunchParameterFields launch={launch} disabled={busy} />
      {!definition.session_id && <><div className="ns-field">
        <label htmlFor={`${id}-repository`}>{t("automation.repository")}</label>
        <Input id={`${id}-repository`} type="url" maxLength={500} aria-describedby={`${id}-repository-help`}
          value={definition.repo_url} disabled={busy} onChange={event => setDefinition(previous => changeAutomationRepository(previous, event.target.value))} />
        <p id={`${id}-repository-help`} className="ns-field-hint">
          <code>https://github.com/<wbr />owner/repository</code><br />
          {t("automation.repositoryHelp")}
        </p>
      </div>
      <div className="ns-field">
        <label htmlFor={`${id}-environment`}>{t("automation.executionEnvironment")}</label>
        <Choice id={`${id}-environment`} describedBy={`${id}-environment-help`} label={t("automation.executionEnvironment")}
          value={definition.environment_id} options={environmentOptions} disabled={busy || environmentLoading} onChange={value => change({ environment_id: value })} />
        {environmentLoading && <p className="ns-field-hint" role="status">{t("automation.loadingEnvironments")}</p>}
        {environmentError && <p className="ns-error" role="alert">{environmentError}{onRefreshEnvironments && <Button type="button" variant="outline" onClick={onRefreshEnvironments}>{t("automation.retryEnvironments")}</Button>}</p>}
        <p id={`${id}-environment-help`} className="ns-field-hint">{t(definition.environment_id === "auto"
          ? "automation.environmentAutoHelp" : definition.environment_id === "none" ? "automation.environmentNoneHelp" : "automation.environmentHelp")}</p>
      </div></>}
    </div>
    <fieldset className="pa-trigger-editor"><legend>{t("automation.anyTriggerMatches")}</legend>
      {definition.triggers.map((trigger, index) => {
        const source = trigger.event?.provider || "schedule", known = sourceOptions.some(option => option.value === source)
        return <Card asChild inset key={trigger.id}><section className="pa-trigger-card">
          <header><h3>{t("automation.triggerNumber", { number: formatNumber(index + 1) })}</h3><Button type="button" size="icon-sm" variant="ghost" aria-label={t("automation.removeTrigger", { number: formatNumber(index + 1) })} disabled={busy || definition.triggers.length === 1} onClick={() => changeTriggers(definition.triggers.filter(item => item.id !== trigger.id), index)}><Trash2 size={16} /></Button></header>
          <div className="ns-field"><label htmlFor={`${id}-source-${trigger.id}`}>{t("automation.source")}</label><Choice id={`${id}-source-${trigger.id}`} label={t("automation.triggerSource", { number: formatNumber(index + 1) })} value={source} disabled={busy} options={known ? sourceOptions : [...sourceOptions, { value: source, label: t("automation.savedSource", { name: automationSourceLabel(source) }) }]} onChange={value => {
            changeTrigger(trigger.id, value === "schedule"
              ? { id: trigger.id, schedule: { ...automationDefaultSchedule(), cron: "", run_at: null } }
              : isAutomationProvider(value, eventChoices) ? { id: trigger.id, event: { provider: value, event: eventChoices[value]?.[0]?.[0] || "*" } } : trigger)
          }} /></div>
          {trigger.schedule ? <TimingFields label={t("automation.triggerNumber", { number: formatNumber(index + 1) })} disabled={busy} timing={trigger.schedule} onChange={schedule => changeTrigger(trigger.id, { ...trigger, schedule })} />
            : trigger.event && known ? <EventFields event={trigger.event} choices={eventChoices[source] || []} disabled={busy} onChange={event => changeTrigger(trigger.id, { ...trigger, event })} />
              : <><p className="pa-warning">{t("automation.savedSourceUnsupported")}</p><pre>{JSON.stringify(trigger.event, null, 2)}</pre></>}
        </section></Card>
      })}
      <Button type="button" variant="outline" disabled={busy || definition.triggers.length >= 16} onClick={() => changeTriggers([...definition.triggers, { id: crypto.randomUUID(), schedule: { ...automationDefaultSchedule(), cron: "", run_at: null } }], definition.triggers.length)}><Plus size={16} />{t("automation.addTrigger")}</Button>
    </fieldset>
    {!definition.session_id && <section className="pa-editor-section"><h3>{t("automation.connectionsTools")}</h3><p className="ns-field-hint">{t("automation.connectionsHelp")}</p>
      {connectionLoading && <p role="status" className="ns-muted">{t("automation.loadingApps")}</p>}
      {connectionError && <p className="ns-error" role="alert">{connectionError}{onRefreshConnections && <Button type="button" variant="outline" onClick={onRefreshConnections}>{t("connections.retry")}</Button>}</p>}
      {!connectionLoading && !connectionError && connections.length === 0 && <p className="ns-muted">{t("automation.noConnections")}</p>}
      {connections.map(connection => {
        const selected = definition.connection_ids.includes(connection.id)
        return <div className="pa-connection" key={connection.id}><CheckField label={`${connectionCaption(connection.name, connection.kind)} · ${connection.shared ? t("settings.shared") : t("connections.private")} · ${connection.read_only ? t("settings.readOnly") : t("connections.readWrite")}`}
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
        <Button type="button" variant="ghost" size="icon-sm" aria-label={t("automation.removeMetadata", { number: formatNumber(index + 1) })} disabled={busy} onClick={() => editMetadata(metadata.filter(row => row.id !== entry.id), index)}><Trash2 size={16} /></Button>
      </div>)}
      <Button type="button" id={`${id}-add-metadata`} variant="outline" disabled={busy} onClick={() => editMetadata([...metadata, { id: crypto.randomUUID(), key: "", value: "" }], metadata.length)}><Plus size={16} />{t("automation.addMetadata")}</Button>
    </section>
    <section className="pa-editor-section"><h3>{t("automation.limitsQueueing")}</h3>
      <div className="ns-field"><label htmlFor={`${id}-limit`}>{t("automation.maxRunsHourly")}</label><Input id={`${id}-limit`} type="number" min={1} step={1} disabled={busy} value={definition.max_runs_per_hour ?? ""} placeholder={t("automation.noHourlyCap")} onChange={event => { capEdited.current = true; change({ max_runs_per_hour: event.target.value === "" ? null : Number(event.target.value) }) }} /><p className="ns-field-hint">{t("automation.hourlyCapHelp")}</p></div>
      {!definition.session_id ? <div className="ns-field">
        <label htmlFor={`${id}-overlap`}>{t("automation.eventHandling")}</label>
        <Choice id={`${id}-overlap`} label={t("automation.eventHandling")} value={definition.overlap} disabled={busy}
          options={[
            { value: "allow_all", label: t("automation.overlapAllowAll") },
            { value: "skip", label: t("automation.overlapSkip") },
            { value: "queue", label: t("automation.overlapQueue") },
          ]}
          onChange={value => {
            if (value === "allow_all" || value === "skip" || value === "queue") {
              change({ overlap: value, queue_events: value === "queue" })
            }
          }} />
        <p className="ns-field-hint">{t("automation.queueHelp")}</p>
      </div> : <p className="ns-field-hint">{t("automation.waitForChat")}</p>}
    </section>
    {definition.mode !== "modal" && <p className="pa-warning">{t("automation.unsupportedExecutionMode", { mode: definition.mode })}</p>}
    {!existing?.graph && <p className="pa-warning">{t("automation.graphPinHelp")}</p>}
    <WorkflowErrors error={error} />
    <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={busy} onClick={onCancel}>{existing ? <><ChevronLeft size={16} />{t("automation.backToReview")}</> : t("settings.cancel")}</Button><Button type="submit" disabled={busy || conflict || !launchReady}>{busy ? t("settings.saving") : t("automation.savePaused")}</Button></div>
  </form>
}
