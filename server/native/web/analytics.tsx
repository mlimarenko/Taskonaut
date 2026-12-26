import React, { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { ArrowDown, ArrowUp, ArrowUpDown, Download } from "lucide-react"
import { ProductListEmpty, ProductListSearch, RefreshButton, useListSearch, type ListSearch } from "./product-list"
import { ActionGroup, Button, Table, TableBody, TableCell, TableHead, TableHeader, TableRegion, TableRow, Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { ApiError } from "./api"
import { getBillingReport, getSettingsPerformance, getSettingsUsage, getSpendReport } from "./generated/api"
import type { BillingInfrastructure, BillingReport, BillingRequestDetail } from "./generated/api"
import { AnalyticsChart, AnalyticsDatePicker, AnalyticsLegend, AnalyticsMetrics, ReportPager, ReportTable } from "./analytics-shared"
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
import { expectedBillingScope, personalCsvAccountId, reportStateDecision } from "./analytics-access"
import { PersonalCsvButton, type PersonalCsvContext } from "./personal-csv-button"
import { dollars, elapsed, finiteValue, spendCount } from "./analytics-format"
import { UsdAmount } from "./usd-amount"
import { combinedUserRows, modelHistory, partialCost, prStates, reportedCostPerMerge, sortUserRows, validPRDistribution } from "./analytics-data"
import type { AnalyticsReport, ReportSummary, ReportUser, UserSort, UserSortKey } from "./analytics-data"
import "./analytics.css"
import { t, useI18n, formatDate, localizedError, InterfaceError } from "./i18n"

type ReportKind = AnalyticsReportKind
type ReportView = AnalyticsReportView
type Filters = AnalyticsFilters
type ReportOptions = { scope?: BillingReport["scope"]; models: string[]; users: ReportUser[] }
type ReportRequest = { path: string; revision: number; offset: number }
type ReportState = ReportRequest & { data?: AnalyticsReport; billing?: BillingReport; options?: ReportOptions; error?: unknown; loading: boolean }
const allFilters: Filters = ALL_ANALYTICS_FILTERS
const statuses = ANALYTICS_STATUSES
const localDate = (value: string, timeZone?: string) => Number.isFinite(Date.parse(value)) ? formatDate(value, { dateStyle: "medium", timeStyle: "medium", timeZone }) : t("usage.notRecorded")
const amountText = (value: string | null | undefined) => value == null || value === "" ? t("usage.unavailable") : <UsdAmount value={value} />
const costStateKey = {
  final: "usage.chargeFinal", estimated: "usage.chargeEstimated", pending: "usage.chargePending", missing: "usage.chargeMissing",
} as const
const costStateLabel = (value: string | null | undefined) => value && Object.hasOwn(costStateKey, value) ? t(costStateKey[value as keyof typeof costStateKey]) : value ? `${t("usage.unknown")} (${value})` : t("usage.notRecorded")
const infrastructureReasonKey = (reason: string) => reason === "requires_utc_calendar_days" ? "usage.infrastructureUnavailableRequiresDays"
  : reason === "not_configured" ? "usage.infrastructureUnavailableNotConfigured"
  : reason === "not_attributed_to_selected_filter" ? "usage.infrastructureUnavailableFiltered"
  : "usage.infrastructureUnavailable"

const reportViews = [
  { id: "overall", label: "usage.overall" },
  { id: "users", label: "usage.users" },
  { id: "history", label: "usage.history" },
  { id: "charges", label: "usage.charges" },
] as const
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

function useReport(
  request: ReportRequest,
  expectedScope: BillingReport["scope"] | undefined,
  load: (signal: AbortSignal) => Promise<{ activity?: AnalyticsReport; billing?: BillingReport }>,
  clearView: () => void,
) {
  const { path, revision, offset } = request
  const [state, setState] = useState<ReportState>({ ...request, loading: true })
  const [accessRevision, setAccessRevision] = useState(0)
  const [denied, setDenied] = useState<{ revision: number; error: unknown }>()
  const blocked = denied?.revision === revision
  const discard = (error: unknown) => {
    setState({ ...request, error, loading: false })
    setDenied({ revision, error })
    clearView()
  }
  // Keep the displayed page mounted only while paging within the same report.
  const pending = (previous: ReportState): ReportState => {
    const { keep, sameScope } = reportStateDecision(previous, path, revision, expectedScope)
    const current = keep && sameScope ? previous : undefined
    return { ...request, data: current?.data, billing: current?.billing, options: sameScope ? previous.options : undefined, loading: true }
  }
  useEffect(() => {
    const controller = new AbortController()
    const clear = () => { controller.abort(); setState({ ...request, loading: true }); setDenied(undefined); clearView() }
    const accessChanged = () => { clear(); setAccessRevision(value => value + 1) }
    window.addEventListener("taskonaut:access-changed", accessChanged)
    window.addEventListener("taskonaut:signed-out", clear)
    const cleanup = () => { controller.abort(); window.removeEventListener("taskonaut:access-changed", accessChanged); window.removeEventListener("taskonaut:signed-out", clear) }
    if (blocked) return cleanup
    setState(pending)
    void load(controller.signal).then(report => {
      if (controller.signal.aborted) return
      const reportScope = report.billing?.scope
      if (reportScope !== expectedScope) {
        discard(new InterfaceError("usage.reportUnavailable"))
        return
      }
      const models = report.activity?.models ?? (report.billing?.models ?? []).flatMap(row => row.model ? [row.model] : [])
      setState(previous => ({
        ...request, data: report.activity, billing: report.billing, loading: false,
        options: {
          scope: reportScope,
          models: [...new Set([...(previous.options && previous.options.scope === reportScope ? previous.options.models : []), ...models])].sort(),
          users: report.activity?.users ?? [],
        },
      }))
    }).catch(error => {
      if (!controller.signal.aborted) {
        if (error instanceof ApiError && [401, 403].includes(error.status)) discard(error)
        else setState({ ...request, loading: false, error })
      }
    })
    return cleanup
  }, [path, revision, offset, accessRevision, expectedScope, clearView, blocked])
  const decision = reportStateDecision(state, path, revision, expectedScope)
  const current: ReportState = blocked ? { ...request, loading: false, error: denied.error }
    : decision.keep && state.offset === offset ? state : pending(state)
  return { ...current, discard }
}

function standingAmount(value: string): string {
  const numeric = Number(value)
  return Number.isFinite(numeric) ? dollars(numeric) : `USD ${value}`
}

function StandingBudget({ budget }: { budget: NonNullable<BillingReport["standing_budget"]> }) {
  const { t } = useI18n()
  const reason = budget.block_reason === "incomplete_coverage" ? t("budget.reasonIncomplete")
    : budget.block_reason === "exhausted" ? t("budget.reasonExhausted")
    : budget.block_reason === "no_fitting_reservation" ? t("budget.reasonNoFit")
    : null
  const since = budget.since && Number.isFinite(Date.parse(budget.since)) ? new Date(budget.since).toISOString() : null
  const hasAlert = budget.coverage === "incomplete" || budget.admission_blocked || budget.exhausted || budget.unknown_dispatched_count > 0 || (budget.coverage === "complete" && budget.remaining_usd === null)
  return <section className="analytics-section analytics-budget" aria-labelledby="standing-budget-heading">
    <h2 id="standing-budget-heading">{t("budget.title")}</h2>
    <p className="analytics-muted">{t("budget.projection")}</p>
    <dl className="analytics-budget-values">
      <div><dt>{t("budget.ceiling")}</dt><dd title={`USD ${budget.ceiling_usd}`}>{standingAmount(budget.ceiling_usd)}</dd></div>
      <div><dt>{t("budget.actual")}{budget.coverage === "incomplete" ? t("budget.knownSubtotal") : ""}</dt><dd title={`USD ${budget.settled_usd}`}>{standingAmount(budget.settled_usd)}</dd></div>
      <div><dt>{t("budget.reservations")}</dt><dd title={`USD ${budget.open_reservations_usd}`}>{standingAmount(budget.open_reservations_usd)}</dd></div>
      <div><dt>{t("budget.committed")}{budget.coverage === "incomplete" ? t("budget.knownSubtotal") : ""}</dt><dd title={`USD ${budget.committed_usd}`}>{standingAmount(budget.committed_usd)}</dd></div>
      <div><dt>{t("budget.remaining")}</dt><dd title={budget.remaining_usd === null ? undefined : `USD ${budget.remaining_usd}`}>{budget.coverage === "incomplete" || budget.remaining_usd === null ? t("usage.unavailable") : standingAmount(budget.remaining_usd)}</dd></div>
    </dl>
    {hasAlert && <div className="analytics-budget-alerts">
      {budget.coverage === "incomplete" && <p className="analytics-warning" role="status">{t("budget.incomplete")}</p>}
      {budget.coverage === "complete" && budget.remaining_usd === null && <p className="analytics-warning">{t("budget.remainingMissing")}</p>}
      {budget.unknown_dispatched_count > 0 && <p className="analytics-warning">{t("budget.unknownRequests", { count: budget.unknown_dispatched_count })}</p>}
      {budget.admission_blocked && <p className="analytics-warning" role="status">{t("budget.admissionBlocked")} {reason}</p>}
      {budget.exhausted && <p className="analytics-warning" role="status">{t("budget.exhausted")}</p>}
    </div>}
    <details className="analytics-budget-details">
      <summary>{t("budget.details")}</summary>
      {budget.since !== null && <p>{t("budget.windowNotice")}</p>}
      {budget.coverage !== "incomplete" && <p>{t("budget.complete")}</p>}
      {budget.unknown_dispatched_count === 0 && <p>{t("budget.unknownRequests", { count: budget.unknown_dispatched_count })}</p>}
      <p>{t("budget.subscriptionRequests", { count: budget.excluded_subscription_requests })}</p>
      {!budget.admission_blocked && <p>{t("budget.admissionNotBlocked")} {reason}</p>}
      {!budget.exhausted && <p>{t("budget.notExhausted")}</p>}
      <p>{t("budget.permissionNotice")}</p>
      <p>{t("budget.accountingNotice")}</p>
      <p>{t("budget.since")}: {budget.since === null ? t("budget.allHistory") : since ? <time dateTime={since} title={since}>{formatDate(since, { dateStyle: "medium", timeStyle: "long", timeZone: "UTC" })}</time> : t("budget.invalidTimestamp")}</p>
      <p>{t("budget.digest")}: <code>{budget.budget_digest}</code></p>
    </details>
  </section>
}

function ReportSelect({ label, value, onChange, options }: { label: string; value: string; onChange: (value: string) => void; options: { value: string; label: string }[] }) {
  return <Select value={value} onValueChange={onChange}><SelectTrigger aria-label={label} title={options.find(item => item.value === value)?.label}><SelectValue /></SelectTrigger><SelectContent className="native-settings-select">{options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent></Select>
}

function Cost({ row, compact = false }: { row: { cost_usd?: number | null; cost_usd_exact?: string | null; pricing_status?: string; unpriced_requests?: number; unpriced_turns?: number; unknown_request_turns?: number; capture_gap_turns?: number; cost_coverage?: number | null }; compact?: boolean }) {
  const { t } = useI18n()
  return <><UsdAmount value={row.cost_usd} exact={row.cost_usd_exact} />{finiteValue(row.cost_usd) && partialCost(row) && <small className="analytics-warning" title={t("usage.partialHint")}>{t(compact ? "usage.partial" : "usage.incomplete")}</small>}</>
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

function BillingNotices({ billing }: { billing: BillingReport }) {
  const { t } = useI18n()
  const { total, coverage } = billing
  return <>
    {total.estimated != null && <p className="analytics-status">{t("usage.estimatedModelCost")}: {amountText(total.estimated)}</p>}
    {(!coverage.complete || partialCost(total)) && <p className="analytics-status analytics-warning" role="status">{t("usage.spendIncomplete")}</p>}
    {finiteValue(total.token_coverage) && total.token_coverage < 1 && <p className="analytics-status analytics-warning">{t("usage.tokenCoverageIncomplete")}</p>}
  </>
}

function PersonalOverview({ billing, csv }: { billing: BillingReport; csv?: PersonalCsvContext }) {
  const { t } = useI18n()
  const total = billing.total
  const tokenCoverageIncomplete = finiteValue(total.token_coverage) && total.token_coverage < 1
  return <>
    <section className="analytics-section">
      <p className="analytics-status">{t("usage.personalScope")}</p>
      <AnalyticsMetrics items={[
        [t("usage.modelSpend"), amountText(total.cost_usd_exact ?? total.spend)],
        [t("usage.requests"), spendCount(total.requests)],
        [t("usage.tokens"), spendCount(total.total_tokens), tokenCoverageIncomplete ? t("usage.incomplete") : undefined],
      ]} />
      <BillingNotices billing={billing} />
      {csv && <ActionGroup align="start">
        <PersonalCsvButton kind="users" csv={csv} secondary />
        {billing.sessions.length > 0 && <PersonalCsvButton kind="sessions" csv={csv} secondary />}
      </ActionGroup>}
    </section>
    <section className="analytics-section">
      <h2>{t("usage.dailyBreakdown")}</h2>
      {billing.daily.length
        ? <ReportTable label={t("usage.dailyBreakdown")} columns={[t("usage.dateUtc"), t("usage.requests"), t("usage.tokens"), t("usage.reportedCost"), t("usage.cumulativeSubtotal")]}>
          {billing.daily.map(day => <TableRow key={day.date}>
            <TableCell>{formatDate(day.date, { timeZone: "UTC", dateStyle: "medium" })}</TableCell>
            <TableCell>{spendCount(day.requests)}</TableCell>
            <TableCell>{spendCount(day.total_tokens)}</TableCell>
            <TableCell>{amountText(day.cost_usd_exact)}{day.pricing_status === "partial" && <small className="analytics-warning">{t("usage.partial")}</small>}</TableCell>
            <TableCell>{amountText(day.cumulative_spend)}{day.cumulative_pricing_status === "partial" && <small className="analytics-warning">{t("usage.partial")}</small>}</TableCell>
          </TableRow>)}
        </ReportTable>
        : <p className="analytics-status">{t("usage.noModels")}</p>}
    </section>
    <section className="analytics-section">
      <div className="analytics-section-heading"><h2>{t("usage.models")}</h2><PersonalCsvButton kind="models" csv={csv} secondary /></div>
      {billing.models.length
        ? <ReportTable label={t("usage.modelUsageSpend")} columns={[t("usage.inferenceModel"), t("usage.requests"), t("usage.tokens"), t("usage.reportedSpend"), t("usage.coverage")]}>
          {billing.models.map(row => <TableRow key={row.model ?? "unattributed"}>
            <TableCell>{row.model ?? t("usage.unavailable")}</TableCell>
            <TableCell>{spendCount(row.requests)}</TableCell>
            <TableCell>{spendCount(row.total_tokens)}{finiteValue(row.token_coverage) && row.token_coverage < 1 && <small className="analytics-warning">{t("usage.partial")}</small>}<small>{t("usage.inOut", { input: spendCount(row.input_tokens), output: spendCount(row.output_tokens) })}</small></TableCell>
            <TableCell>{amountText(row.cost_usd_exact)}{row.pricing_status === "partial" && <small className="analytics-warning">{t("usage.partial")}</small>}</TableCell>
            <TableCell>{t("usage.pricedCount", { count: row.priced_requests })}<small>{t("usage.unpricedCount", { count: row.unpriced_requests })}</small></TableCell>
          </TableRow>)}
        </ReportTable>
        : <p className="analytics-status">{t("usage.noModels")}</p>}
    </section>
  </>
}

function ChargeCost({ row }: { row: BillingRequestDetail }) {
  const { t } = useI18n()
  if (row.cost != null) return <>{amountText(row.cost)}</>
  if (row.estimated_cost != null) return <>{amountText(row.estimated_cost)}<small className="analytics-warning">{t("usage.chargeEstimated")}</small></>
  return <span className="analytics-muted">{t("usage.unavailable")}</span>
}

function InfrastructureReport({ infrastructure }: { infrastructure: BillingInfrastructure }) {
  const { t } = useI18n()
  if (infrastructure.coverage_reason) {
    return <section className="analytics-section" aria-labelledby="infrastructure-heading">
      <h2 id="infrastructure-heading">{t("usage.infrastructure")}</h2>
      <p className="analytics-status">{t(infrastructureReasonKey(infrastructure.coverage_reason))}</p>
    </section>
  }
  return <section className="analytics-section" aria-labelledby="infrastructure-heading">
    <h2 id="infrastructure-heading">{t("usage.infrastructure")}</h2>
    <AnalyticsMetrics items={[
      [t("usage.infrastructureSpend"), amountText(infrastructure.spend)],
      [t("usage.infrastructureEstimated"), amountText(infrastructure.estimated)],
      [t("usage.infrastructureCoverage"), t(infrastructure.incomplete ? "usage.incomplete" : "usage.complete")],
    ]} />
    {infrastructure.incomplete && <p className="analytics-status analytics-warning" role="status">{t("usage.infrastructureIncomplete")}</p>}
    {infrastructure.pending && <p className="analytics-status analytics-warning">{t("usage.infrastructurePending")}</p>}
    {infrastructure.providers.length > 0 && <>
      <h3>{t("usage.infrastructureProviders")}</h3>
      <ReportTable label={t("usage.infrastructureProviders")} columns={[
        t("usage.infrastructureProvider"), t("usage.infrastructureSpend"), t("usage.infrastructureEstimated"),
        t("usage.infrastructureCoveredDays"), t("usage.infrastructureMissingDays"), t("usage.infrastructureLastSynced"),
      ]}>
        {infrastructure.providers.map(row => <TableRow key={row.provider ?? row.name ?? "provider"}>
          <TableCell>{row.name || row.provider || t("usage.unavailable")}</TableCell>
          <TableCell>{amountText(row.spend)}</TableCell>
          <TableCell>{amountText(row.estimated)}</TableCell>
          <TableCell>{spendCount(row.covered_days)}</TableCell>
          <TableCell>{spendCount(row.missing_days)}</TableCell>
          <TableCell>{row.last_synced_at ? localDate(row.last_synced_at) : t("usage.notRecorded")}</TableCell>
        </TableRow>)}
      </ReportTable>
    </>}
    <h3>{t("usage.infrastructureBills")}</h3>
    {infrastructure.bills.length
      ? <ReportTable label={t("usage.infrastructureBills")} columns={[
        t("usage.infrastructureProvider"), t("usage.infrastructureMonth"), t("usage.infrastructureAmount"),
        t("usage.infrastructureKind"), t("usage.infrastructureRevision"), t("usage.infrastructureUpdated"),
      ]}>
        {infrastructure.bills.map((row, index) => <TableRow key={`${row.provider ?? "provider"}:${row.month ?? "month"}:${row.kind ?? "kind"}:${index}`}>
          <TableCell>{row.provider || t("usage.unavailable")}</TableCell>
          <TableCell className="analytics-fixed-value">{row.month || t("usage.unavailable")}</TableCell>
          <TableCell>{amountText(row.amount)}</TableCell>
          <TableCell>{row.kind === "invoice" ? t("usage.infrastructureInvoice") : row.kind === "estimate" ? t("usage.infrastructureEstimate") : row.kind ?? t("usage.unavailable")}</TableCell>
          <TableCell>{row.revision === null ? t("usage.unavailable") : String(row.revision)}</TableCell>
          <TableCell>{row.updated_at ? localDate(row.updated_at) : t("usage.notRecorded")}</TableCell>
        </TableRow>)}
      </ReportTable>
      : <p className="analytics-status">{t("usage.infrastructureNoBills")}</p>}
  </section>
}

function ChargesReport({ billing, admin, onOffset, loading }: {
  billing: BillingReport; admin: boolean; onOffset: (offset: number) => void; loading: boolean
}) {
  const { t } = useI18n()
  const users = new Map(billing.users.map(user => [user.id, user.name || user.id]))
  const rows = billing.request_details
  const hidden = billing.coverage.private_details_omitted
  const total = billing.request_total
  return <>
    <section className="analytics-section">
      <h2>{t("usage.chargeRegistry")}</h2>
      <AnalyticsMetrics items={[
        [t("usage.modelSpend"), amountText(billing.total.cost_usd_exact ?? billing.total.spend)],
        [t("usage.chargeCount"), `${spendCount(rows.length)} / ${spendCount(total)}`],
      ]} />
      <BillingNotices billing={billing} />
      {hidden > 0 && <p className="analytics-status analytics-warning">{t("usage.chargeOmitted", { count: hidden })}</p>}
      {rows.length
        ? <ReportTable label={t("usage.chargeRegistry")} columns={[
          t("usage.chargeWhen"), ...(admin ? [t("usage.user")] : []), t("usage.model"), t("usage.requests"), t("usage.tokens"),
          t("usage.chargeCost"), t("usage.chargeCostStatus"),
        ]}>
          {rows.map(row => <TableRow key={row.id}>
            <TableCell>{row.created_at ? localDate(row.created_at, "UTC") : t("usage.notRecorded")}</TableCell>
            {admin && <TableCell>{row.user_id ? users.get(row.user_id) ?? row.user_id : t("common.unidentifiedUser")}</TableCell>}
            <TableCell className="analytics-fixed-value">{row.model ?? t("usage.unavailable")}</TableCell>
            <TableCell>{spendCount(row.requests)}</TableCell>
            <TableCell className="analytics-fixed-value">{spendCount(row.total_tokens)}<small>{t("usage.inOut", { input: spendCount(row.input_tokens), output: spendCount(row.output_tokens) })}</small></TableCell>
            <TableCell><ChargeCost row={row} /></TableCell>
            <TableCell>{costStateLabel(row.cost_status)}{row.coverage_issues.length > 0 && <small className="analytics-warning">{t("usage.chargeIssues")}</small>}</TableCell>
          </TableRow>)}
        </ReportTable>
        : <p className="analytics-status">{t("usage.chargeNoRows")}</p>}
      {(total > billing.limit || billing.offset > 0) && <ReportPager label="usage.chargePage" offset={billing.offset} limit={billing.limit}
        total={total} shown={rows.length} onOffset={onOffset} loading={loading} />}
    </section>
    {admin && billing.infrastructure && <InfrastructureReport infrastructure={billing.infrastructure} />}
  </>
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
      [t("usage.modelSpend"), <UsdAmount value={data.summary.cost_usd} exact={data.summary.cost_usd_exact} />],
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

export function UsersReport({ data, search, sort, onSort }: {
  data: AnalyticsReport; search: ListSearch; sort: UserSort; onSort: (value: UserSort) => void
}) {
  const { t, locale } = useI18n()
  const allRows = useMemo(() => combinedUserRows(data.by_user ?? [], data.users), [data.by_user, data.users, locale])
  const prAvailable = data.capabilities?.pr_analytics === true
  const query = search.value.trim().toLocaleLowerCase()
  const rows = useMemo(() => sortUserRows(allRows.filter(row =>
    row.search.includes(query)), sort, prAvailable), [allRows, query, sort, prAvailable])
  function changeSort(key: UserSortKey) {
    onSort({ key, direction: sort.key === key ? sort.direction === "asc" ? "desc" : "asc" : key === "user" ? "asc" : "desc" })
  }
  return <>
    <section className="analytics-section analytics-users">
      <div className="analytics-section-heading"><h2>{t("usage.users")}</h2>
        <ProductListSearch label={t("usage.searchUsers")} placeholder={t("usage.searchUsersPlaceholder")} search={search} />
      </div>
      {!data.by_user ? <p className="analytics-status">{t("usage.usersUnavailable")}</p>
        : !rows.length ? <p className="analytics-status" role="status">{t(query ? "usage.noMatchingUsers" : "usage.noUserActivity")}</p>
          : <TableRegion className="analytics-table-frame analytics-users-table" aria-label={t("usage.byUser")}>
            <Table><TableHeader><TableRow>{userColumns().map(column => <TableHead key={column.key ?? "pr-statuses"} scope="col"
              aria-sort={column.key ? sort.key === column.key ? sort.direction === "asc" ? "ascending" : "descending" : "none" : undefined}>
              {column.key ? <Button variant="ghost" size="sm" className="analytics-user-sort" aria-label={t("usage.sortBy", { name: column.label })}
                onFocus={event => {
                  if (event.currentTarget.matches(":focus-visible")) event.currentTarget.scrollIntoView({ block: "nearest", inline: "nearest" })
                }}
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
                <TableCell><UsdAmount value={prAvailable ? reportedCostPerMerge(row) : null} />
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
    <section className="analytics-section">
      <h2>{t("usage.modelSpend")}</h2>
      <strong className="analytics-total"><UsdAmount value={data.summary.cost_usd} exact={data.summary.cost_usd_exact} /></strong>
      {data.by_model ? <>
        <AnalyticsLegend series={history.series} cumulative={history.cumulative} />
        <AnalyticsChart rows={history.rows} series={history.series} title={t("usage.spendChart")} money cumulative={history.cumulative} cumulativeKey="cumulative_cost_usd" />
        {!history.cumulative && history.rows.some(row => finiteValue(row.cumulative_cost_usd)) && <p className="analytics-warning analytics-footnote">{t("usage.cumulativeUnavailable")}</p>}
      </> : <p className="analytics-status">{t("usage.modelHistoryUnavailable")}</p>}
      <CostCoverage data={data} />
    </section>
    <section className="analytics-section"><div className="analytics-section-heading"><h2>{t("usage.models")}</h2>{data.capabilities?.reported_costs && <Button asChild variant="ghost" size="sm"><a href={exportUrl("models")} download><Download size={14} />{t("usage.exportModelsCsv")}</a></Button>}</div>
      {history.models.length ? <ReportTable label={t("usage.modelUsageSpend")} columns={[t("usage.inferenceModel"), t("usage.requests"), t("usage.tokens"), t("usage.reportedSpend"), t("usage.coverage")]}>{history.models.map(row => <TableRow key={row.model}><TableCell>{row.model}</TableCell><TableCell>{spendCount(row.requests)}</TableCell><TableCell>{spendCount(row.total_tokens)}<small>{t("usage.inOut", { input: spendCount(row.input_tokens), output: spendCount(row.output_tokens) })}</small></TableCell><TableCell><Cost row={row} /></TableCell><TableCell>{t("usage.pricedCount", { count: row.priced_requests })}<small>{t("usage.unpricedCount", { count: row.unpriced_requests })} · {stateLabel(row.pricing_status)}</small></TableCell></TableRow>)}</ReportTable>
        : <p className="analytics-status">{t("usage.noModels")}</p>}
    </section>
    <details className="analytics-breakdown"><summary>{t("usage.dailyBreakdown")}</summary><ReportTable label={t("usage.dailyBreakdown")} columns={[t("usage.dateUtc"), t("usage.requests"), t("usage.tokens"), t("usage.unpricedRequests"), t("usage.reportedCost"), t("usage.cumulativeSubtotal")]}>
      {data.series.map(day => <TableRow key={day.date}><TableCell>{formatDate(day.date, { timeZone: "UTC", dateStyle: "medium" })}</TableCell><TableCell>{spendCount(day.requests)}</TableCell><TableCell>{spendCount(day.total_tokens)}</TableCell><TableCell>{spendCount(day.unpriced_requests)}</TableCell><TableCell><Cost row={day} /></TableCell><TableCell><UsdAmount value={day.cumulative_cost_usd} />{day.cumulative_pricing_status === "partial" && <small className="analytics-warning">{t("usage.partial")}</small>}</TableCell></TableRow>)}
    </ReportTable></details>
  </>
}

function TurnTable({ data, performance, onOffset, loading }: { data: AnalyticsReport; performance: boolean; onOffset: (offset: number) => void; loading: boolean }) {
  const { t } = useI18n()
  const hidden = Boolean(data.coverage?.private_activity_details_omitted)
  if (!data.rows.length && !data.offset) {
    return <p className="analytics-status" role="status">{t(hidden ? "usage.privateActivity" : "usage.noTurnsMatch")}</p>
  }
  return <>
    {hidden && <p className="analytics-status">{t("usage.privateActivity")}</p>}
    <ReportTable label={t(performance ? "usage.turnPerformance" : "usage.turnUsage")} columns={[t("usage.turn"), t("usage.user"), t("usage.modelStatus"), ...(performance ? [t("usage.startup"), t("usage.startupBreakdown"), t("usage.computerReady"), t("usage.duration")] : [t("usage.requests"), t("usage.tokens"), t("usage.reportedCost")])]}>
      {data.rows.map(row => <TableRow key={row.id}>
        <TableCell><details><summary>{row.id.slice(0, 8)}</summary><code>{row.id}</code><small>{t("usage.toolCalls", { value: spendCount(row.tool_calls) })}</small><small>{t("usage.cacheTokens", { read: spendCount(row.cache_read_tokens), write: spendCount(row.cache_write_tokens) })}</small>{row.usage_role === "steering_input" && <small>{t("usage.steeringCost")}</small>}{Boolean(row.cost_models?.length) && <small>{t("usage.inferenceModels", { models: row.cost_models!.join(", ") })}</small>}</details><small>{localDate(row.created_at)}</small></TableCell>
        <TableCell>{data.users.find(user => user.id === row.user_id)?.display_name || data.users.find(user => user.id === row.user_id)?.username || row.user_id}</TableCell><TableCell>{row.model}<small>{stateLabel(row.status)}</small></TableCell>
        {performance ? <>
          <TableCell>{elapsed(row.api_to_dispatch_ms)}<small>{timingReason(row.startup_timing_status)}</small>{(row.api_received_at || row.first_dispatch_at) && <details><summary>{t("usage.timingEvidence")}</summary><small>{t("usage.start")}: {timingSource(row.timing_start_source)}{row.timing_surface ? ` · ${row.timing_surface}` : ""}</small><small>{t("usage.receipt")}: {row.api_received_at ? localDate(row.api_received_at) : t("usage.unavailable")}</small><small>{t("usage.worker")}: {row.worker_picked_up_at ? localDate(row.worker_picked_up_at) : t("usage.unavailable")}</small><small>{t("usage.broker")}: {row.broker_received_at ? localDate(row.broker_received_at) : t("usage.unavailable")}</small><small>{t("usage.dispatch")}: {row.first_dispatch_at ? localDate(row.first_dispatch_at) : t("usage.unavailable")}</small><small>{t("usage.route")}: {row.dispatch_route || t("usage.unavailable")}</small><code>{row.dispatch_attempt_id}</code></details>}</TableCell>
          <TableCell><small>{t("usage.receiptWorker")}: {elapsed(row.queue_pickup_ms ?? row.api_to_worker_ms)}</small>{row.queue_timing_status !== "measured" && <small>{timingReason(row.queue_timing_status)}</small>}<small>{t("usage.workerBroker")}: {elapsed(row.worker_to_broker_ms)}</small><small>{t("usage.brokerDispatch")}: {elapsed(row.broker_preparation_ms ?? row.broker_to_dispatch_ms)}</small>{row.broker_timing_status !== "measured" && <small>{timingReason(row.broker_timing_status)}</small>}</TableCell>
          <TableCell>{elapsed(row.computer_ready_ms)}<small>{stateLabel(row.computer_mode)}{row.computer_status ? ` · ${stateLabel(row.computer_status)}` : ""}</small><small>{timingReason(row.computer_timing_status)}</small></TableCell>
          <TableCell>{elapsed(row.total_ms)}<small>{t("usage.acceptedFinished")}: {elapsed(row.latency_ms)}</small></TableCell>
        </> : <><TableCell>{spendCount(row.requests)}</TableCell><TableCell>{spendCount(row.total_tokens)}</TableCell><TableCell><UsdAmount value={row.cost_usd} /><small>{stateLabel(row.pricing_status)}</small></TableCell></>}
      </TableRow>)}
    </ReportTable>
    <ReportPager label="usage.turnPage" offset={data.offset} limit={data.limit}
      total={data.total} shown={data.rows.length} onOffset={onOffset} loading={loading} />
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

export function AnalyticsPage({ kind, productMode, role, headingRef }: { kind: ReportKind; productMode?: "standalone" | "existing"; role: string; headingRef?: React.Ref<HTMLHeadingElement> }) {
  const { t } = useI18n()
  const admin = role === "admin"
  const bill = kind === "usage" && productMode === "existing"
  const expectedScope = expectedBillingScope(role, productMode, kind)
  const availableViews = useMemo(() => reportViews.filter(({ id }) =>
    id === "charges" ? bill : id === "overall" || admin), [admin, bill])
  const availableViewIds = useMemo(() => availableViews.map(item => item.id), [availableViews])
  const sanitizeFilters = (value: Filters): Filters => admin ? value : { ...value, user_id: "all", status: "all" }
  const initialState = useMemo(() => {
    const parsed = parseRouteHash(location.hash)
    if (parsed.route === `settings/${kind}`) {
      const parsedState = parseAnalyticsUrlState(parsed.params, kind)
      return {
        view: (availableViewIds.includes(parsedState.view) ? parsedState.view : "overall") as ReportView,
        range: parsedState.range,
        filters: sanitizeFilters(parsedState.filters),
      }
    }
    return { view: "overall" as ReportView, range: presetAnalyticsRange(), filters: allFilters }
  }, [kind, availableViewIds, admin])
  const [range, setRange] = useState<AnalyticsRange>(() => initialState.range)
  const [filters, setFilters] = useState<Filters>(() => initialState.filters)
  const [view, setView] = useState<ReportView>(() => initialState.view)
  const activeView: ReportView = availableViewIds.includes(view) ? view : "overall"
  const [offset, setOffset] = useState(0), [revision, setRevision] = useState(0)
  const search = useListSearch()
  const { setValue: setSearch } = search
  const [chargeOffset, setChargeOffset] = useState(0)
  const [csvError, setCsvError] = useState<unknown>(null)
  const pageOffset = activeView === "charges" ? chargeOffset : offset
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
      const nextFilters = sanitizeFilters(next.filters)
      const current = urlStateRef.current
      if (analyticsStatesEqual(current, { ...next, view: availableViewIds.includes(next.view) ? next.view : "overall", filters: nextFilters })) return
      const queryChanged = current.range.preset !== next.range.preset
        || (next.range.preset === "custom" && (current.range.start !== next.range.start || current.range.end !== next.range.end))
        || current.filters.model !== nextFilters.model
        || current.filters.user_id !== nextFilters.user_id
        || current.filters.status !== nextFilters.status
      setView(availableViewIds.includes(next.view) ? next.view : "overall")
      setRange(next.range)
      setFilters(nextFilters)
      if (queryChanged) { setOffset(0); setChargeOffset(0) }
    }
    window.addEventListener("popstate", onUrlChange)
    window.addEventListener("hashchange", onUrlChange)
    return () => {
      window.removeEventListener("popstate", onUrlChange)
      window.removeEventListener("hashchange", onUrlChange)
    }
  }, [kind, availableViewIds, admin])
  useEffect(() => {
    const allowed = availableViewIds.includes(view)
    if (allowed) return
    setView("overall")
    syncHash({ view: "overall", range, filters }, true)
  }, [availableViewIds, view, range, filters, syncHash])
  useEffect(() => {
    if (admin || (filters.user_id === "all" && filters.status === "all")) return
    const next = { ...filters, user_id: "all", status: "all" }
    setFilters(next)
    syncHash({ view: activeView, range, filters: next }, true)
  }, [admin, filters, range, activeView, syncHash])
  const clearView = useCallback(() => {
    const nextView = availableViewIds.includes(urlStateRef.current.view) ? urlStateRef.current.view : "overall"
    setFilters(allFilters); setOffset(0); setChargeOffset(0); setSearch(""); setCsvError(null)
    if (nextView !== urlStateRef.current.view) setView(nextView)
    syncHash({ view: nextView, range: urlStateRef.current.range, filters: allFilters }, true)
  }, [syncHash, availableViewIds, setSearch])
  const resetFilters = useCallback(() => {
    setFilters(allFilters)
    setOffset(0)
    setChargeOffset(0)
    setCsvError(null)
    syncHash({ view: activeView, range: urlStateRef.current.range, filters: allFilters })
    requestAnimationFrame(() => filtersRef.current?.querySelector<HTMLElement>('[data-slot="select-trigger"]')?.focus())
  }, [syncHash, activeView])
  const filtersActive = (admin ? Object.values(filters) : [filters.model]).some(value => value !== "all")
  const params = queryFor(range, filters)
  if (!admin) { params.delete("user_id"); params.delete("status") }
  if (bill && admin) {
    if (params.has("model")) { params.set("root_model", params.get("model")!); params.delete("model") }
    if (params.has("status")) { params.set("turn_status", params.get("status")!); params.delete("status") }
    params.set("include_activity", "true")
  }
  const endpoint = bill ? (admin ? "/settings/billing" : "/spend") : `/settings/${kind}`
  const path = `${endpoint}?${params}&limit=50`
  const filter = (value: string) => value === "all" ? undefined : value
  const resource = useReport({ path, revision, offset: pageOffset }, expectedScope, signal => bill
    ? admin
      ? getBillingReport({
        query: { ...range, root_model: filter(filters.model), turn_status: filter(filters.status), user_id: filter(filters.user_id), include_activity: true, limit: 50, offset: pageOffset }, signal,
      }).then(({ data }) => {
        if (!data.activity) throw new InterfaceError("usage.reportUnavailable")
        return { activity: data.activity, billing: data }
      })
      : getSpendReport({
        query: { ...range, model: filter(filters.model), limit: 50, offset: pageOffset }, signal,
      }).then(({ data }) => ({ billing: data }))
    : (kind === "usage" ? getSettingsUsage : getSettingsPerformance)({
      query: { ...range, model: filter(filters.model), status: filter(filters.status), user_id: filter(filters.user_id), limit: 50, offset: pageOffset }, signal,
    }).then(({ data }) => ({ activity: data })), clearView)
  const acceptedActivity = admin ? resource.data : undefined
  const acceptedBilling = resource.billing?.scope === expectedScope ? resource.billing : undefined
  const accountId = !resource.loading && !resource.error && personalCsvAccountId(acceptedBilling)
  const personalCsv: PersonalCsvContext | undefined = acceptedBilling && accountId ? {
    source: acceptedBilling, accountId, range, model: filter(filters.model),
    onError: setCsvError, onAccessLost: resource.discard,
  } : undefined
  const emptyReport = kind === "performance" && acceptedActivity ? performanceIsEmpty(acceptedActivity) : false
  const modelOptions = resource.options?.models ?? [], userOptions = resource.options?.users ?? []
  const selectableModels = filters.model !== "all" && !modelOptions.includes(filters.model)
    ? [filters.model, ...modelOptions]
    : modelOptions
  const filterableUsers = userOptions.filter(row => row.filterable !== false)
  const selectableUsers = filters.user_id !== "all" && !filterableUsers.some(row => row.id === filters.user_id)
    ? [{ value: filters.user_id, label: filters.user_id }, ...filterableUsers.map(row => ({ value: row.id, label: row.display_name || row.username }))]
    : filterableUsers.map(row => ({ value: row.id, label: row.display_name || row.username }))
  const refresh = () => { setCsvError(null); if (range.preset !== "custom") setRange(presetAnalyticsRange(range.preset)); setRevision(value => value + 1) }
  const updateFilter = (key: keyof Filters, value: string) => {
    const nextFilters = { ...filters, [key]: value }
    setFilters(nextFilters)
    setOffset(0)
    setChargeOffset(0)
    setCsvError(null)
    syncHash({ view: activeView, range, filters: nextFilters })
  }
  const updateRange = (value: AnalyticsRange) => {
    setRange(value)
    setOffset(0)
    setChargeOffset(0)
    setCsvError(null)
    syncHash({ view: activeView, range: value, filters })
  }
  const updateView = (nextView: ReportView) => {
    setView(nextView)
    setCsvError(null)
    syncHash({ view: nextView, range, filters })
  }
  const aggregateExports = acceptedActivity?.capabilities?.reported_costs === true
  const exportKind: AnalyticsExportKind = activeView === "charges" ? "requests"
    : kind === "performance" || (admin && !aggregateExports) ? "turns"
    : activeView === "users" ? "users" : "daily"
  const exportLabel = t(analyticsExportLabelKey(exportKind))
  const csvAvailable = Boolean(acceptedActivity) && !resource.loading && !resource.error
    && (exportKind !== "turns" || Boolean(acceptedActivity?.total))
    && (exportKind !== "requests" || Boolean(acceptedBilling?.request_total))
  const exportUrl = (format: string) => `/api${endpoint}?${params}&format=csv&export=${encodeURIComponent(format)}`
  const retry = Boolean(resource.error)
  const report = <>
      {resource.error ? <ProductListEmpty kind="unavailable" title={t("usage.loadFailed")} description={localizedError(resource.error)} />
        : !acceptedActivity && !acceptedBilling ? <p className="analytics-status" role="status">{t("usage.loading")}</p> : <>
          {admin && acceptedBilling?.standing_budget && <StandingBudget budget={acceptedBilling.standing_budget} />}
          {kind === "performance" ? <>
            <PerformanceReport data={acceptedActivity!} empty={emptyReport} filtered={filtersActive} />
            <ProcessExplorer key={JSON.stringify({ range, filters })} range={range} filters={filters} revision={revision} />
          </> : activeView === "overall"
            ? admin ? <OverallReport data={acceptedActivity!} /> : <PersonalOverview billing={acceptedBilling!} csv={personalCsv} />
            : activeView === "users" ? <UsersReport data={acceptedActivity!} search={search} sort={userSort} onSort={setUserSort} />
            : activeView === "history" ? <UsageHistory data={acceptedActivity!} exportUrl={exportUrl} />
            : <ChargesReport billing={acceptedBilling!} admin={admin} onOffset={setChargeOffset} loading={resource.loading} />}
          {kind === "performance" ? !emptyReport && <section className="analytics-section"><h2>{t("usage.turns")}</h2><TurnTable data={acceptedActivity!} performance onOffset={setOffset} loading={resource.loading} /></section>
            : activeView === "history" && acceptedActivity && <details className="analytics-breakdown">
              <summary>{t(acceptedActivity.capabilities?.unified_billing ? "usage.turnDetails" : "usage.turns")}</summary>
              {acceptedActivity.total > 0 && exportKind !== "turns" && <Button asChild variant="ghost" size="sm"><a href={exportUrl("turns")} download><Download size={14} />{t("usage.exportTurnsCsv")}</a></Button>}
              <TurnTable data={acceptedActivity} performance={false} onOffset={setOffset} loading={resource.loading} />
            </details>}
          {(kind !== "usage" || activeView !== "users") && <details className="analytics-methodology"><summary>{t("usage.aboutData")}</summary>
            <p>{t("usage.missingMethod")}</p>
            {kind === "usage" ? <><p>{t("usage.spendMethod")}</p>
              {bill && !admin && <p>{t("usage.personalScope")}</p>}
              {bill && admin && <p>{t("usage.chargeRegistryNote")}</p>}
              {acceptedActivity?.capabilities?.unified_billing && <p>{t("usage.billingHistoryMethod")}</p>}</>
              : <p>{t("usage.startupMethod")}</p>}
          </details>}
        </>}
  </>
  const content = <>
    <header className="ns-page-heading analytics-report-heading">
      <h1 ref={headingRef} tabIndex={-1}>{t(kind === "performance" ? "usage.performance" : bill && !admin ? "usage.personalSpend" : "usage.spendUsage")}</h1>
      <ActionGroup className="analytics-actions" align="end">
        <AnalyticsDatePicker value={range} onChange={updateRange} />
        <RefreshButton className={retry ? undefined : "analytics-refresh"} loading={resource.loading} retry={retry}
          onClick={refresh} aria-label={t("usage.refresh")} title={retry ? undefined : t("usage.refresh")}>{t("usage.refresh")}</RefreshButton>
        {!retry && (bill && !admin
          ? <PersonalCsvButton kind={exportKind} csv={personalCsv} />
          : csvAvailable
            ? <Button asChild><a href={exportUrl(exportKind)} download><Download size={16} />{exportLabel}</a></Button>
            : <Button disabled><Download size={16} />{exportLabel}</Button>)}
      </ActionGroup>
    </header>
    <div className="analytics-filters" ref={filtersRef}>
      <ReportSelect label={t("usage.model")} value={filters.model} onChange={value => updateFilter("model", value)} options={[{ value: "all", label: t("usage.allModels") }, ...selectableModels.map(value => ({ value, label: value }))]} />
      {admin && <ReportSelect label={t("usage.user")} value={filters.user_id} onChange={value => updateFilter("user_id", value)} options={[{ value: "all", label: t("usage.allUsers") }, ...selectableUsers]} />}
      {admin && <ReportSelect label={t("usage.status")} value={filters.status} onChange={value => updateFilter("status", value)} options={[{ value: "all", label: t("usage.allStatuses") }, ...statuses.map(value => ({ value, label: stateLabel(value) }))]} />}
      {filtersActive && <Button variant="ghost" onClick={resetFilters}>{t("usage.clearFilters")}</Button>}
    </div>
    {csvError ? <p className="analytics-status analytics-warning" role="alert">{localizedError(csvError)}</p> : null}
    {kind === "usage" ? <>
      <TabsList aria-label={t("usage.view")}>
        {availableViews.map(item => <TabsTrigger key={item.id} value={item.id}>{t(item.label)}</TabsTrigger>)}
      </TabsList>
      {availableViews.map(item => <TabsContent key={item.id} value={item.id} aria-busy={activeView === item.id && resource.loading}>
        {activeView === item.id ? report : null}
      </TabsContent>)}
    </> : <div aria-busy={resource.loading}>{report}</div>}
  </>
  if (kind === "performance") return <div className="native-analytics">{content}</div>
  return <Tabs className="native-analytics" value={activeView} onValueChange={value => {
    const selected = availableViews.find(item => item.id === value)
    if (selected) updateView(selected.id)
  }}>{content}</Tabs>
}
