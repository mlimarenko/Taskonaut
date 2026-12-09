import React, { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { ArrowDown, ArrowUp, ArrowUpDown, Download, RefreshCw, Search } from "lucide-react"
import { ActionGroup, Button, Input, Table, TableBody, TableCell, TableHead, TableHeader, TableRegion, TableRow, Tabs, TabsContent, TabsList, TabsTrigger } from "@piping-space/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { ApiError } from "./api"
import { getBillingReport, getSettingsPerformance, getSettingsUsage } from "./generated/api"
import type { BillingReport } from "./generated/api"
import { AnalyticsChart, AnalyticsDatePicker, AnalyticsLegend, AnalyticsMetrics, ReportTable } from "./analytics-shared"
import { StartupPerformance } from "./performance"
import { ProcessExplorer } from "./process-explorer"
import { timingReason, timingSource } from "./performance-labels"
import { presetAnalyticsRange } from "./analytics-dates"
import type { AnalyticsRange } from "./analytics-dates"
import {
  ALL_ANALYTICS_FILTERS, ANALYTICS_STATUSES, analyticsExportLabelKey, analyticsHashFor,
  analyticsStatesEqual, parseAnalyticsUrlState,
  type AnalyticsExportKind, type AnalyticsFilters, type AnalyticsReportKind, type AnalyticsReportView, type AnalyticsUrlState,
} from "./analytics-url"
import { parseRouteHash } from "./route-hash"
import { dollars, elapsed, finiteValue, spendCount } from "./analytics-format"
import { combinedUserRows, modelHistory, partialCost, prStates, reportedCostPerMerge, sortUserRows, validPRDistribution } from "./analytics-data"
import type { AnalyticsReport, ReportSummary, ReportUser, UserSort, UserSortKey } from "./analytics-data"
import "./analytics.css"
import { t, useI18n, formatDate, localizedError, InterfaceError } from "./i18n"

type ReportKind = AnalyticsReportKind
type ReportView = AnalyticsReportView
type Filters = AnalyticsFilters
type ReportOptions = { scope?: BillingReport["scope"]; models: string[]; users: ReportUser[] }
type ReportState = { path: string; revision: number; data?: AnalyticsReport; billing?: BillingReport; options?: ReportOptions; error?: unknown; denied?: boolean; loading: boolean }
const allFilters: Filters = ALL_ANALYTICS_FILTERS
const views = [{ id: "overall", get label() { return t("usage.overall") } }, { id: "users", get label() { return t("usage.users") } }, { id: "history", get label() { return t("usage.history") } }] as const
const statuses = ANALYTICS_STATUSES
const localDate = (value: string) => Number.isFinite(Date.parse(value)) ? formatDate(value, { dateStyle: "medium", timeStyle: "medium" }) : t("usage.notRecorded")
const stateLabels = {
  queued: "usage.queued", starting: "usage.starting", running: "usage.running", waiting: "usage.waiting", saving: "usage.saving",
  steering: "usage.steering", signal_sent: "usage.signal_sent", accepted: "usage.accepted", included: "usage.included", unconfirmed: "usage.unconfirmed",
  resumed: "usage.resumed", completed: "usage.completed", failed: "usage.failed", stopped: "usage.stopped", complete: "usage.complete", partial: "usage.partial",
  priced: "usage.priced", unpriced: "usage.unpriced", unknown: "usage.unknown", ready: "usage.ready", pending: "usage.pending", not_required: "usage.not_required",
  cold: "usage.cold", restore: "usage.restore", reuse: "usage.reuse",
} as const
const stateLabel = (value?: string | null) => value && Object.hasOwn(stateLabels, value) ? t(stateLabels[value as keyof typeof stateLabels]) : value ? `${t("usage.unknown")} (${value})` : t("usage.notRecorded")

function queryFor(range: AnalyticsRange, filters: Filters) {
  const params = new URLSearchParams(range)
  for (const [key, value] of Object.entries(filters)) if (value !== "all") params.set(key, value)
  return params
}

/** `path` keys the request; `load` performs it. */
function useReport(path: string, revision: number, load: (signal: AbortSignal) => Promise<{ activity: AnalyticsReport; billing?: BillingReport; scope?: BillingReport["scope"] }>, clearView: () => void): ReportState {
  const [state, setState] = useState<ReportState>({ path, revision, loading: true })
  const [accessRevision, setAccessRevision] = useState(0)
  const scope = useRef<BillingReport["scope"] | undefined | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    const clear = () => { controller.abort(); scope.current = null; setState({ path, revision, loading: true }); clearView() }
    const accessChanged = () => { clear(); setAccessRevision(value => value + 1) }
    window.addEventListener("taskonaut:access-changed", accessChanged)
    window.addEventListener("taskonaut:signed-out", clear)
    setState(previous => ({ path, revision, data: previous.path === path ? previous.data : undefined, options: previous.options, loading: true }))
    void load(controller.signal).then(report => {
      if (controller.signal.aborted) return
      if (scope.current !== null && scope.current !== report.scope) clearView()
      scope.current = report.scope
      setState(previous => ({
        path, revision, data: report.activity, billing: report.billing, loading: false,
        options: {
          scope: report.scope,
          models: [...new Set([...(previous.options && previous.options.scope === report.scope ? previous.options.models : []), ...report.activity.models])].sort(),
          users: report.activity.users,
        },
      }))
    }).catch(error => {
      if (!controller.signal.aborted) {
        const denied = error instanceof ApiError && [401, 403].includes(error.status)
        if (denied) { scope.current = null; clearView() }
        setState({ path, revision, loading: false, denied, error })
      }
    })
    return () => { controller.abort(); window.removeEventListener("taskonaut:access-changed", accessChanged); window.removeEventListener("taskonaut:signed-out", clear) }
  }, [path, revision, accessRevision, clearView])
  return state.path === path && state.revision === revision ? state : { path, revision, options: state.options, loading: true }
}

function StandingBudget({ budget }: { budget: NonNullable<BillingReport["standing_budget"]> }) {
  const { t } = useI18n()
  const reason = budget.block_reason === "incomplete_coverage" ? t("budget.reasonIncomplete")
    : budget.block_reason === "exhausted" ? t("budget.reasonExhausted")
    : budget.block_reason === "no_fitting_reservation" ? t("budget.reasonNoFit")
    : null
  const since = budget.since && Number.isFinite(Date.parse(budget.since)) ? new Date(budget.since).toISOString() : null
  return <section className="analytics-section analytics-budget" aria-labelledby="standing-budget-heading">
    <h2 id="standing-budget-heading">{t("budget.title")}</h2>
    <p>{t("budget.projection")}</p>
    {budget.since !== null && <p>{t("budget.windowNotice")}</p>}
    <dl className="analytics-budget-values">
      <div><dt>{t("budget.ceiling")}</dt><dd>USD {budget.ceiling_usd}</dd></div>
      <div><dt>{t("budget.actual")}{budget.coverage === "incomplete" ? t("budget.knownSubtotal") : ""}</dt><dd>USD {budget.settled_usd}</dd></div>
      <div><dt>{t("budget.reservations")}</dt><dd>USD {budget.open_reservations_usd}</dd></div>
      <div><dt>{t("budget.committed")}{budget.coverage === "incomplete" ? t("budget.knownSubtotal") : ""}</dt><dd>USD {budget.committed_usd}</dd></div>
      <div><dt>{t("budget.remaining")}</dt><dd>{budget.coverage === "incomplete" || budget.remaining_usd === null ? t("usage.unavailable") : `USD ${budget.remaining_usd}`}</dd></div>
    </dl>
    <p>{t(budget.coverage === "incomplete" ? "budget.incomplete" : "budget.complete")}</p>
    {budget.coverage === "complete" && budget.remaining_usd === null && <p>{t("budget.remainingMissing")}</p>}
    <p>{t("budget.unknownRequests", { count: budget.unknown_dispatched_count })}</p>
    <p>{t("budget.subscriptionRequests", { count: budget.excluded_subscription_requests })}</p>
    <p>{t(budget.admission_blocked ? "budget.admissionBlocked" : "budget.admissionNotBlocked")} {reason}</p>
    <p>{t(budget.exhausted ? "budget.exhausted" : "budget.notExhausted")}</p>
    <p>{t("budget.permissionNotice")}</p>
    <p>{t("budget.accountingNotice")}</p>
    <p>{t("budget.since")}: {budget.since === null ? t("budget.allHistory") : since ? <time dateTime={since} title={since}>{formatDate(since, { dateStyle: "medium", timeStyle: "long", timeZone: "UTC" })}</time> : t("budget.invalidTimestamp")}</p>
    <p>{t("budget.digest")}: <code>{budget.budget_digest}</code></p>
  </section>
}

function ReportSelect({ label, value, onChange, options }: { label: string; value: string; onChange: (value: string) => void; options: { value: string; label: string }[] }) {
  return <Select value={value} onValueChange={onChange}><SelectTrigger aria-label={label} title={options.find(item => item.value === value)?.label}><SelectValue /></SelectTrigger><SelectContent className="native-settings-select">{options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent></Select>
}

function Cost({ row, compact = false }: { row: { cost_usd?: number | null; cost_usd_exact?: string | null; pricing_status?: string; unpriced_requests?: number; unpriced_turns?: number; unknown_request_turns?: number; capture_gap_turns?: number; cost_coverage?: number | null }; compact?: boolean }) {
  const { t } = useI18n()
  return <><span title={row.cost_usd_exact ? t("usage.exactUsd", { value: row.cost_usd_exact }) : undefined}>{dollars(row.cost_usd)}</span>{finiteValue(row.cost_usd) && partialCost(row) && <small className="analytics-warning" title={t("usage.partialHint")}>{t(compact ? "usage.partial" : "usage.incomplete")}</small>}</>
}

function CostCoverage({ data }: { data: AnalyticsReport }) {
  const { t } = useI18n()
  const coverage = data.coverage
  const incomplete = partialCost(data.summary) || coverage?.unknown_requests || coverage?.unknown_request_turns
    || coverage?.capture_gap_turns || coverage?.activity_unknown_request_turns || coverage?.activity_capture_gap_turns
  return incomplete ? <p className="analytics-status analytics-warning" role="status">{t("usage.spendIncomplete")}</p> : null
}

function PRDistribution({ row }: { row: Partial<ReportSummary> }) {
  const { t } = useI18n()
  if (!validPRDistribution(row.pr_status_counts, row.prs_created)) return <span className="analytics-muted">{t("usage.unavailable")}</span>
  if (!row.prs_created) return <span className="analytics-muted">{t("usage.noCreations")}</span>
  return <div className="analytics-pr-distribution" role="group" aria-label={t("usage.prStatusesRange")}>
    <div className="analytics-pr-status-bar" aria-hidden="true">{prStates.map(state => <i key={state.key} className={`pr-distribution-${state.key}`} style={{ width: `${row.pr_status_counts![state.key] / row.prs_created! * 100}%` }} />)}</div>
    <div className="analytics-pr-status-counts">{prStates.filter(state => row.pr_status_counts![state.key] > 0).map(state => <span key={state.key}>{state.label} {spendCount(row.pr_status_counts![state.key])}</span>)}</div>
  </div>
}

function PRNotice({ data }: { data: AnalyticsReport }) {
  const { t } = useI18n()
  const coverage = data.coverage
  const incomplete = coverage?.pr_status_unknown || coverage?.pr_merge_date_unknown || coverage?.unclassified_confirmed_create_calls
  return incomplete ? <p className="analytics-status analytics-warning">{t("usage.prIncomplete")}</p> : null
}

function OverallReport({ data }: { data: AnalyticsReport }) {
  const { t } = useI18n()
  const activeKey = data.series.some(day => day.sessions_active !== undefined) ? "sessions_active" : "sessions"
  const sessionSeries = [{ key: activeKey, label: t("usage.activeSessions") }]
  const sessionLine = { key: "sessions_created", label: t("usage.createdSessions"), line: true }
  const prSeries = [{ key: "prs_created", label: t("usage.created") }]
  const prLine = { key: "prs_merged", label: t("usage.mergedRange"), line: true }
  return <>
    <AnalyticsMetrics items={[
      [t("usage.modelSpend"), dollars(data.summary.cost_usd)],
      [t("usage.requests"), spendCount(data.summary.requests), data.summary.unknown_requests || data.summary.unknown_request_turns ? t("usage.incomplete") : undefined],
      [t("usage.tokens"), spendCount(data.summary.total_tokens), finiteValue(data.summary.token_coverage) && data.summary.token_coverage < 1 ? t("usage.incomplete") : undefined],
    ]} /><CostCoverage data={data} />
    <section className="analytics-section"><h2>{t("usage.sessions")}</h2><AnalyticsMetrics items={[
      [t("usage.created"), spendCount(data.summary.sessions_created)], [t("usage.active"), spendCount(data.summary.sessions_active ?? data.summary.sessions)],
    ]} /><div className="analytics-chart-heading"><h3>{t("usage.sessionsTime")}</h3><span>{t("usage.dailyUtc")}</span></div><AnalyticsLegend series={[...sessionSeries, sessionLine]} />
      <AnalyticsChart rows={data.series.map(day => ({ date: day.date, sessions: day.sessions, sessions_active: day.sessions_active, sessions_created: day.sessions_created }))} series={sessionSeries} line={sessionLine} title={t("usage.sessionsTime")} />
    </section>
    <section className="analytics-section"><h2>{t("usage.pullRequests")}</h2>{data.capabilities?.pr_analytics ? <>
      <AnalyticsMetrics items={[
        [t("usage.created"), spendCount(data.summary.prs_created)],
        [t("usage.merged"), spendCount(data.summary.prs_merged)],
        [t("usage.unknownStatus"), spendCount(data.summary.pr_status_counts?.unknown ?? data.summary.prs_unknown)],
      ]} /><AnalyticsLegend series={[...prSeries, prLine]} /><AnalyticsChart rows={data.series.map(day => ({ date: day.date, prs_created: day.prs_created, prs_merged: day.prs_merged }))} series={prSeries} line={prLine} title={t("usage.prEvents")} /><PRNotice data={data} />
    </> : <p className="analytics-status">{t("usage.prUnavailable")}</p>}</section>
    <section className="analytics-section"><h2>{t("usage.modelUsage")}</h2><div className="analytics-chart-heading"><h3>{t("usage.modelRequestsTime")}</h3><span>{t("usage.dailyUtc")}</span></div>
      <AnalyticsChart rows={data.series.map(day => ({ date: day.date, requests: day.requests }))} series={[{ key: "requests", label: t("usage.modelRequests") }]} title={t("usage.modelRequestsTime")} area />
    </section>
  </>
}

const userColumns = (): { key?: UserSortKey; label: string; note?: string }[] => [
  { key: "user", label: t("usage.user") }, { key: "sessions", label: t("usage.sessions") }, { key: "turns", label: t("usage.turns") },
  { key: "requests", label: t("usage.requests") }, { key: "tokens", label: t("usage.tokens") },
  { key: "spend", label: t("usage.reportedSpend") }, { key: "prs_created", label: t("usage.prCreated") },
  { label: t("usage.prStatuses"), note: t("usage.createdRange") }, { key: "prs_merged", label: t("usage.prMerged"), note: t("usage.mergedRange") },
  { key: "cost_per_merge", label: t("usage.costPerPr") },
]

export function UsersReport({ data, search, onSearch, sort, onSort }: {
  data: AnalyticsReport; search: string; onSearch: (value: string) => void; sort: UserSort; onSort: (value: UserSort) => void
}) {
  const { t, locale } = useI18n()
  const allRows = useMemo(() => combinedUserRows(data.by_user ?? [], data.users), [data.by_user, data.users, locale])
  const prAvailable = data.capabilities?.pr_analytics === true
  const rows = useMemo(() => sortUserRows(allRows.filter(row =>
    row.search.includes(search.trim().toLocaleLowerCase())), sort, prAvailable), [allRows, search, sort, prAvailable])
  function changeSort(key: UserSortKey) {
    onSort({ key, direction: sort.key === key ? sort.direction === "asc" ? "desc" : "asc" : key === "user" ? "asc" : "desc" })
  }
  return <>
    <section className="analytics-section analytics-users">
      <div className="analytics-section-heading"><h2>{t("usage.users")}</h2>
        <div className="analytics-user-search"><Search size={16} /><Input type="search" aria-label={t("usage.searchUsers")} placeholder={t("usage.searchUsersPlaceholder")} value={search} onChange={event => onSearch(event.target.value)} />
          {search && <Button variant="ghost" size="sm" onClick={() => onSearch("")}>{t("usage.clear")}</Button>}
        </div>
      </div>
      {!data.by_user ? <p className="analytics-status">{t("usage.usersUnavailable")}</p>
        : !rows.length ? <p className="analytics-status" role="status">{t(search ? "usage.noMatchingUsers" : "usage.noUserActivity")}</p>
          : <TableRegion className="analytics-table-frame analytics-users-table" aria-label={t("usage.byUser")}>
            <Table><TableHeader><TableRow>{userColumns().map(column => <TableHead key={column.key ?? "pr-statuses"} scope="col"
              aria-sort={column.key ? sort.key === column.key ? sort.direction === "asc" ? "ascending" : "descending" : "none" : undefined}>
              {column.key ? <Button variant="ghost" size="sm" className="analytics-user-sort" aria-label={t("usage.sortBy", { name: column.label })}
                onClick={() => changeSort(column.key!)}>
                <span>{column.label}</span>{sort.key !== column.key ? <ArrowUpDown size={12} /> : sort.direction === "asc" ? <ArrowUp size={12} /> : <ArrowDown size={12} />}
              </Button> : column.label}{column.note && <small>{column.note}</small>}
            </TableHead>)}</TableRow></TableHeader><TableBody>
              {rows.map(({ user_id, label, secondary, metrics: row }) => <TableRow key={user_id}>
                <TableCell><strong>{label}</strong>{secondary && <small>{secondary}</small>}</TableCell>
                <TableCell>{spendCount(row.sessions_active ?? row.sessions)}</TableCell>
                <TableCell>{spendCount(row.turns)}</TableCell>
                <TableCell>{spendCount(row.requests)}{Boolean(row.unknown_request_turns) && <small title={t("usage.unknownRequestsHint")}>{t("usage.unknownTurns", { count: row.unknown_request_turns! })}</small>}</TableCell>
                <TableCell>{spendCount(row.total_tokens)}
                  {finiteValue(row.total_tokens) && finiteValue(row.token_coverage) && row.token_coverage < 1 && <small className="analytics-warning">{t("usage.partial")}</small>}
                </TableCell>
                <TableCell><Cost row={row} compact /></TableCell>
                <TableCell>{spendCount(prAvailable ? row.prs_created : null)}</TableCell>
                <TableCell>{prAvailable ? <PRDistribution row={row} /> : <span className="analytics-muted">{t("usage.unavailable")}</span>}</TableCell>
                <TableCell>{spendCount(prAvailable ? row.prs_merged : null)}</TableCell>
                <TableCell>{dollars(prAvailable ? reportedCostPerMerge(row) : null)}
                  {prAvailable && reportedCostPerMerge(row) === null && <small>{t(row.prs_merged === 0 ? "usage.noMerges" : finiteValue(row.prs_merged) ? "usage.coverageIncomplete" : "usage.prDataUnavailable")}</small>}
                </TableCell>
              </TableRow>)}
            </TableBody></Table>
          </TableRegion>}
      {data.by_user && <p className="analytics-users-note analytics-muted">{t("usage.userCount", { shown: rows.length, total: allRows.length })}</p>}
      <details className="analytics-methodology analytics-users-methodology"><summary>{t("usage.coverageCalculations")}</summary>
        <CostCoverage data={data} />{prAvailable && <PRNotice data={data} />}
        <p>{t("usage.costPerPrMethod")}</p>
        <p>{t("usage.prDatesMethod")}</p>
        {data.capabilities?.unified_billing && <p>{t("usage.billingHistoryMethod")}</p>}
      </details>
    </section>
  </>
}

function UsageHistory({ data, exportUrl }: { data: AnalyticsReport; exportUrl: (format: string) => string }) {
  const { t, locale } = useI18n()
  const history = useMemo(() => modelHistory(data), [data, locale])
  return <>
    <section className="analytics-section"><h2>{t("usage.history")}</h2><div className="analytics-history-card"><span>{t("usage.modelSpend")}</span><strong className="analytics-total">{dollars(data.summary.cost_usd)}</strong>
      {data.by_model ? <>
        <AnalyticsLegend series={history.series} cumulative={history.cumulative} />
        <AnalyticsChart rows={history.rows} series={history.series} title={t("usage.spendChart")} money cumulative={history.cumulative} cumulativeKey="cumulative_cost_usd" />
        {!history.cumulative && history.rows.some(row => finiteValue(row.cumulative_cost_usd)) && <p className="analytics-warning analytics-footnote">{t("usage.cumulativeUnavailable")}</p>}
      </> : <p className="analytics-status">{t("usage.modelHistoryUnavailable")}</p>}
    </div><CostCoverage data={data} /></section>
    <section className="analytics-section"><div className="analytics-section-heading"><h2>{t("usage.models")}</h2>{data.capabilities?.reported_costs && <Button asChild variant="ghost" size="sm"><a href={exportUrl("models")} download><Download size={14} />{t("usage.exportModelsCsv")}</a></Button>}</div>
      {history.models.length ? <ReportTable label={t("usage.modelUsageSpend")} columns={[t("usage.inferenceModel"), t("usage.requests"), t("usage.tokens"), t("usage.reportedSpend"), t("usage.coverage")]}>{history.models.map(row => <TableRow key={row.model}><TableCell>{row.model}</TableCell><TableCell>{spendCount(row.requests)}</TableCell><TableCell>{spendCount(row.total_tokens)}<small>{t("usage.inOut", { input: spendCount(row.input_tokens), output: spendCount(row.output_tokens) })}</small></TableCell><TableCell><Cost row={row} /></TableCell><TableCell>{t("usage.pricedCount", { count: row.priced_requests })}<small>{t("usage.unpricedCount", { count: row.unpriced_requests })} · {stateLabel(row.pricing_status)}</small></TableCell></TableRow>)}</ReportTable>
        : <p className="analytics-status">{t("usage.noModels")}</p>}
    </section>
    <details className="analytics-breakdown"><summary>{t("usage.dailyBreakdown")}</summary><ReportTable label={t("usage.dailyBreakdown")} columns={[t("usage.dateUtc"), t("usage.requests"), t("usage.tokens"), t("usage.unpricedRequests"), t("usage.reportedCost"), t("usage.cumulativeSubtotal")]}>
      {data.series.map(day => <TableRow key={day.date}><TableCell>{formatDate(day.date, { timeZone: "UTC", dateStyle: "medium" })}</TableCell><TableCell>{spendCount(day.requests)}</TableCell><TableCell>{spendCount(day.total_tokens)}</TableCell><TableCell>{spendCount(day.unpriced_requests)}</TableCell><TableCell><Cost row={day} /></TableCell><TableCell>{dollars(day.cumulative_cost_usd)}{day.cumulative_pricing_status === "partial" && <small className="analytics-warning">{t("usage.partial")}</small>}</TableCell></TableRow>)}
    </ReportTable></details>
  </>
}

function TurnTable({ data, performance, offset, onOffset, loading }: { data: AnalyticsReport; performance: boolean; offset: number; onOffset: (offset: number) => void; loading: boolean }) {
  const { t } = useI18n()
  return <>
    <ReportTable label={t(performance ? "usage.turnPerformance" : "usage.turnUsage")} columns={[t("usage.turn"), t("usage.user"), t("usage.modelStatus"), ...(performance ? [t("usage.startup"), t("usage.startupBreakdown"), t("usage.computerReady"), t("usage.duration")] : [t("usage.requests"), t("usage.tokens"), t("usage.reportedCost")])]}>
      {data.rows.map(row => <TableRow key={row.id}>
        <TableCell><details><summary>{row.id.slice(0, 8)}</summary><code>{row.id}</code><small>{t("usage.toolCalls", { value: spendCount(row.tool_calls) })}</small><small>{t("usage.cacheTokens", { read: spendCount(row.cache_read_tokens), write: spendCount(row.cache_write_tokens) })}</small>{row.usage_role === "steering_input" && <small>{t("usage.steeringCost")}</small>}{Boolean(row.cost_models?.length) && <small>{t("usage.inferenceModels", { models: row.cost_models!.join(", ") })}</small>}</details><small>{localDate(row.created_at)}</small></TableCell>
        <TableCell>{data.users.find(user => user.id === row.user_id)?.display_name || data.users.find(user => user.id === row.user_id)?.username || row.user_id}</TableCell><TableCell>{row.model}<small>{stateLabel(row.status)}</small></TableCell>
        {performance ? <>
          <TableCell>{elapsed(row.api_to_dispatch_ms)}<small>{timingReason(row.startup_timing_status)}</small>{(row.api_received_at || row.first_dispatch_at) && <details><summary>{t("usage.timingEvidence")}</summary><small>{t("usage.start")}: {timingSource(row.timing_start_source)}{row.timing_surface ? ` · ${row.timing_surface}` : ""}</small><small>{t("usage.receipt")}: {row.api_received_at ? localDate(row.api_received_at) : t("usage.unavailable")}</small><small>{t("usage.worker")}: {row.worker_picked_up_at ? localDate(row.worker_picked_up_at) : t("usage.unavailable")}</small><small>{t("usage.broker")}: {row.broker_received_at ? localDate(row.broker_received_at) : t("usage.unavailable")}</small><small>{t("usage.dispatch")}: {row.first_dispatch_at ? localDate(row.first_dispatch_at) : t("usage.unavailable")}</small><small>{t("usage.route")}: {row.dispatch_route || t("usage.unavailable")}</small><code>{row.dispatch_attempt_id}</code></details>}</TableCell>
          <TableCell><small>{t("usage.receiptWorker")}: {elapsed(row.queue_pickup_ms ?? row.api_to_worker_ms)}</small>{row.queue_timing_status !== "measured" && <small>{timingReason(row.queue_timing_status)}</small>}<small>{t("usage.workerBroker")}: {elapsed(row.worker_to_broker_ms)}</small><small>{t("usage.brokerDispatch")}: {elapsed(row.broker_preparation_ms ?? row.broker_to_dispatch_ms)}</small>{row.broker_timing_status !== "measured" && <small>{timingReason(row.broker_timing_status)}</small>}</TableCell>
          <TableCell>{elapsed(row.computer_ready_ms)}<small>{stateLabel(row.computer_mode)}{row.computer_status ? ` · ${stateLabel(row.computer_status)}` : ""}</small><small>{timingReason(row.computer_timing_status)}</small></TableCell>
          <TableCell>{elapsed(row.total_ms)}<small>{t("usage.acceptedFinished")}: {elapsed(row.latency_ms)}</small></TableCell>
        </> : <><TableCell>{spendCount(row.requests)}</TableCell><TableCell>{spendCount(row.total_tokens)}</TableCell><TableCell>{dollars(row.cost_usd)}<small>{stateLabel(row.pricing_status)}</small></TableCell></>}
      </TableRow>)}
    </ReportTable>
    {!data.rows.length && <p className="analytics-status">{t(data.coverage?.private_activity_details_omitted ? "usage.privateActivity" : "usage.noTurnsMatch")}</p>}
    <div className="analytics-pagination"><p role="status">{data.total ? t("usage.turnPage", { start: spendCount(data.offset + 1), end: spendCount(Math.min(data.offset + data.rows.length, data.total)), total: spendCount(data.total) }) : t("usage.noTurns")}</p><div><Button variant="outline" disabled={loading || offset === 0} onClick={() => onOffset(Math.max(0, data.offset - data.limit))}>{t("usage.previous")}</Button><Button variant="outline" disabled={loading || data.offset + data.limit >= data.total} onClick={() => onOffset(data.offset + data.limit)}>{t("usage.next")}</Button></div></div>
  </>
}

/** A 200 response with no turns and no timing samples is empty, not partial. */
function performanceIsEmpty(data: AnalyticsReport): boolean {
  const performance = data.performance
  if (!performance || data.total > 0 || data.rows.length > 0) return false
  const intervalCards = performance.trend.flatMap(interval => [interval.startup, interval.queue, interval.broker, interval.computer])
  return performance.dispatch.samples === 0
    && [...Object.values(performance.cards), ...intervalCards].every(card => card.samples === 0)
}

function PerformanceEmpty({ filtered }: { filtered: boolean }) {
  const { t } = useI18n()
  return <div className="ns-empty" role="status">
    <h2>{t("usage.performanceEmptyTitle")}</h2>
    <p>{t(filtered ? "usage.performanceEmptyFiltered" : "usage.performanceEmptyRange")}</p>
  </div>
}

function PerformanceReport({ data, empty, filtered }: { data: AnalyticsReport; empty: boolean; filtered: boolean }) {
  const { t } = useI18n()
  if (empty) return <PerformanceEmpty filtered={filtered} />
  const series = [{ key: "mean_latency_ms", label: t("usage.meanLatencyMs") }], line = { key: "p95_latency_ms", label: t("usage.p95LatencyMs"), line: true }
  return <>
    <StartupPerformance data={data.performance} />
    <details className="analytics-breakdown">
    <summary>{t("usage.turnDuration")}</summary>
    <p className="analytics-status">{t("usage.durationMethod")}</p>
    <AnalyticsMetrics items={[
      [t("usage.meanTurnLatency"), elapsed(data.summary.mean_latency_ms)], [t("usage.medianP50"), elapsed(data.summary.p50_latency_ms)],
      ["p95", elapsed(data.summary.p95_latency_ms)], [t("usage.measuredTurns"), `${spendCount(data.summary.latency_samples)} / ${spendCount(data.summary.turns)}`, t("usage.missingTimingsExcluded")],
    ]} /><section className="analytics-section"><div className="analytics-chart-heading"><h2>{t("usage.turnLatencyTime")}</h2><span>{t("usage.millisecondsUtc")}</span></div><AnalyticsLegend series={[...series, line]} />
      <AnalyticsChart rows={data.series.map(day => ({ date: day.date, mean_latency_ms: day.mean_latency_ms, p95_latency_ms: day.p95_latency_ms }))} series={series} line={line} title={t("usage.turnLatencyMs")} area />
    </section>
    </details>
  </>
}

export function AnalyticsPage({ kind, productMode, headingRef }: { kind: ReportKind; productMode?: "standalone" | "existing"; headingRef?: React.Ref<HTMLHeadingElement> }) {
  const { t } = useI18n()
  const initialState = useMemo(() => {
    const parsed = parseRouteHash(location.hash)
    return parsed.route === `settings/${kind}`
      ? parseAnalyticsUrlState(parsed.params, kind)
      : { view: "overall" as ReportView, range: presetAnalyticsRange(), filters: allFilters }
  }, [kind])
  const [range, setRange] = useState<AnalyticsRange>(() => initialState.range)
  const [filters, setFilters] = useState<Filters>(() => initialState.filters)
  const [view, setView] = useState<ReportView>(() => initialState.view)
  const [offset, setOffset] = useState(0), [revision, setRevision] = useState(0), [search, setSearch] = useState("")
  const [userSort, setUserSort] = useState<UserSort>({ key: "spend", direction: "desc" })
  const filtersRef = useRef<HTMLDivElement>(null)
  const urlStateRef = useRef<AnalyticsUrlState>({ view, range, filters })
  urlStateRef.current = { view, range, filters }
  const syncHash = useCallback((next: AnalyticsUrlState, replace = false) => {
    const nextHash = `#${analyticsHashFor(kind, next)}`
    if (location.hash === nextHash) return
    if (replace) history.replaceState(history.state, "", nextHash)
    else history.pushState(null, "", nextHash)
  }, [kind])
  useEffect(() => {
    const onUrlChange = () => {
      const parsed = parseRouteHash(location.hash)
      if (parsed.route !== `settings/${kind}`) return
      const next = parseAnalyticsUrlState(parsed.params, kind)
      const current = urlStateRef.current
      if (analyticsStatesEqual(current, next)) return
      const queryChanged = current.range.preset !== next.range.preset
        || (next.range.preset === "custom" && (current.range.start !== next.range.start || current.range.end !== next.range.end))
        || current.filters.model !== next.filters.model
        || current.filters.user_id !== next.filters.user_id
        || current.filters.status !== next.filters.status
      setView(next.view)
      setRange(next.range)
      setFilters(next.filters)
      if (queryChanged) setOffset(0)
    }
    window.addEventListener("popstate", onUrlChange)
    window.addEventListener("hashchange", onUrlChange)
    return () => {
      window.removeEventListener("popstate", onUrlChange)
      window.removeEventListener("hashchange", onUrlChange)
    }
  }, [kind])
  const clearView = useCallback(() => {
    setFilters(allFilters); setOffset(0); setSearch("")
    syncHash({ view: urlStateRef.current.view, range: urlStateRef.current.range, filters: allFilters }, true)
  }, [syncHash])
  const resetFilters = useCallback(() => {
    setFilters(allFilters)
    setOffset(0)
    syncHash({ view: urlStateRef.current.view, range: urlStateRef.current.range, filters: allFilters })
    requestAnimationFrame(() => filtersRef.current?.querySelector<HTMLElement>('[data-slot="select-trigger"]')?.focus())
  }, [syncHash])
  const filtersActive = Object.values(filters).some(value => value !== "all")
  const params = queryFor(range, filters)
  const billing = kind === "usage" && productMode === "existing"
  if (billing) {
    if (params.has("model")) { params.set("root_model", params.get("model")!); params.delete("model") }
    if (params.has("status")) { params.set("turn_status", params.get("status")!); params.delete("status") }
    params.set("include_activity", "true")
  }
  const endpoint = billing ? "/settings/billing" : `/settings/${kind}`
  const path = `${endpoint}?${params}&limit=50&offset=${offset}`
  const filter = (value: string) => value === "all" ? undefined : value
  const resource = useReport(path, revision, signal => billing
    ? getBillingReport({
      query: { ...range, root_model: filter(filters.model), turn_status: filter(filters.status), user_id: filter(filters.user_id), include_activity: true, limit: 50, offset }, signal,
    }).then(({ data }) => {
      if (!data.activity) throw new InterfaceError("usage.reportUnavailable")
      return { activity: data.activity, billing: data.scope === "organization" ? data : undefined, scope: data.scope }
    })
    : (kind === "usage" ? getSettingsUsage : getSettingsPerformance)({
      query: { ...range, model: filter(filters.model), status: filter(filters.status), user_id: filter(filters.user_id), limit: 50, offset }, signal,
    }).then(({ data }) => ({ activity: data })), clearView)
  const emptyReport = kind === "performance" && resource.data ? performanceIsEmpty(resource.data) : false
  const modelOptions = resource.options?.models ?? [], userOptions = resource.options?.users ?? []
  const selectableModels = filters.model !== "all" && !modelOptions.includes(filters.model)
    ? [filters.model, ...modelOptions]
    : modelOptions
  const filterableUsers = userOptions.filter(row => row.filterable !== false)
  const selectableUsers = filters.user_id !== "all" && !filterableUsers.some(row => row.id === filters.user_id)
    ? [{ value: filters.user_id, label: filters.user_id }, ...filterableUsers.map(row => ({ value: row.id, label: row.display_name || row.username }))]
    : filterableUsers.map(row => ({ value: row.id, label: row.display_name || row.username }))
  const refresh = () => { if (range.preset !== "custom") setRange(presetAnalyticsRange(range.preset)); setRevision(value => value + 1) }
  const updateFilter = (key: keyof Filters, value: string) => {
    const nextFilters = { ...filters, [key]: value }
    setFilters(nextFilters)
    setOffset(0)
    syncHash({ view, range, filters: nextFilters })
  }
  const updateRange = (value: AnalyticsRange) => {
    setRange(value)
    setOffset(0)
    syncHash({ view, range: value, filters })
  }
  const updateView = (nextView: ReportView) => {
    setView(nextView)
    syncHash({ view: nextView, range, filters })
  }
  const aggregateExports = resource.data?.capabilities?.reported_costs === true
  const exportKind: AnalyticsExportKind = kind === "performance" || !aggregateExports ? "turns" : view === "users" ? "users" : "daily"
  const exportLabel = t(analyticsExportLabelKey(exportKind))
  const exportUrl = (format: string) => `/api${endpoint}?${params}&format=csv&export=${encodeURIComponent(format)}`
  const report = <>
      {resource.error ? <div className="ns-empty" role="alert"><h2>{t("usage.loadFailed")}</h2><p>{localizedError(resource.error)}</p><Button variant="outline" onClick={refresh}>{t("usage.retry")}</Button></div>
        : !resource.data ? <p className="analytics-status" role="status">{t("usage.loading")}</p> : <>
          {resource.billing?.scope === "organization" && resource.billing.standing_budget && <StandingBudget budget={resource.billing.standing_budget} />}
          {kind === "performance" ? <>
            <PerformanceReport data={resource.data} empty={emptyReport} filtered={filtersActive} />
            {!emptyReport && <ProcessExplorer range={range} filters={filters} revision={revision} />}
          </> : view === "overall" ? <OverallReport data={resource.data} /> : view === "users" ? <UsersReport data={resource.data} search={search} onSearch={setSearch} sort={userSort} onSort={setUserSort} /> : <UsageHistory data={resource.data} exportUrl={exportUrl} />}
          {kind === "performance" ? !emptyReport && <section className="analytics-section"><h2>{t("usage.turns")}</h2><TurnTable data={resource.data} performance offset={offset} onOffset={setOffset} loading={resource.loading} /></section>
            : view === "history" && <details className="analytics-breakdown"><summary>{t(resource.data.capabilities?.unified_billing ? "usage.turnDetails" : "usage.turns")}</summary><Button asChild variant="ghost" size="sm"><a href={exportUrl("turns")} download><Download size={14} />{t("usage.exportTurnsCsv")}</a></Button><TurnTable data={resource.data} performance={false} offset={offset} onOffset={setOffset} loading={resource.loading} /></details>}
          {(kind !== "usage" || view !== "users") && <details className="analytics-methodology"><summary>{t("usage.aboutData")}</summary>
            <p>{t("usage.missingMethod")}</p>
            {kind === "usage" ? <><p>{t("usage.spendMethod")}</p>
              {resource.data.capabilities?.unified_billing && <p>{t("usage.billingHistoryMethod")}</p>}</>
              : <p>{t("usage.startupMethod")}</p>}
          </details>}
        </>}
  </>
  const content = <>
    <header className="ns-page-heading analytics-report-heading">
      <h1 ref={headingRef} tabIndex={-1}>{t(kind === "performance" ? "usage.performance" : "usage.spendUsage")}</h1>
      <ActionGroup className="analytics-actions" align="end">
        <AnalyticsDatePicker value={range} onChange={updateRange} />
        <Button className="analytics-refresh" variant="outline" disabled={resource.loading} onClick={refresh} aria-label={t("usage.refresh")} title={t("usage.refresh")}><RefreshCw size={16} /><span>{t("usage.refresh")}</span></Button>
        {resource.data && !resource.loading && !resource.error
          ? <Button asChild><a href={exportUrl(exportKind)} download><Download size={16} />{exportLabel}</a></Button>
          : <Button disabled><Download size={16} />{exportLabel}</Button>}
      </ActionGroup>
    </header>
    <div className="analytics-filters" ref={filtersRef}>
      <ReportSelect label={t("usage.model")} value={filters.model} onChange={value => updateFilter("model", value)} options={[{ value: "all", label: t("usage.allModels") }, ...selectableModels.map(value => ({ value, label: value }))]} />
      <ReportSelect label={t("usage.user")} value={filters.user_id} onChange={value => updateFilter("user_id", value)} options={[{ value: "all", label: t("usage.allUsers") }, ...selectableUsers]} />
      <ReportSelect label={t("usage.status")} value={filters.status} onChange={value => updateFilter("status", value)} options={[{ value: "all", label: t("usage.allStatuses") }, ...statuses.map(value => ({ value, label: stateLabel(value) }))]} />
      {filtersActive && <Button variant="ghost" onClick={resetFilters}>{t("usage.clearFilters")}</Button>}
    </div>
    {kind === "usage" ? <>
      <TabsList aria-label={t("usage.view")}>
        {views.map(item => <TabsTrigger key={item.id} value={item.id}>{item.label}</TabsTrigger>)}
      </TabsList>
      {views.map(item => <TabsContent key={item.id} value={item.id} aria-busy={view === item.id && resource.loading}>
        {view === item.id ? report : null}
      </TabsContent>)}
    </> : <div aria-busy={resource.loading}>{report}</div>}
  </>
  if (kind === "performance") return <div className="native-analytics">{content}</div>
  return <Tabs className="native-analytics" value={view} onValueChange={value => {
    const selected = views.find(item => item.id === value)
    if (selected) updateView(selected.id)
  }}>{content}</Tabs>
}
