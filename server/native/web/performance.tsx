import { Card } from "@/components/ui/card"
import { TableCell, TableRow } from "@piping-space/ui"
import type { NativePerformance, TimingCard } from "./analytics-data"
import { elapsed, finiteValue, spendCount } from "./analytics-format"
import { ReportTable } from "./analytics-shared"
import { PerformanceTrend, timingSeries } from "./performance-trend"
import { timingReason } from "./performance-labels"
import { useI18n } from "./i18n"

function PerformanceCard({ title, description, metric, id }: {
  title: string; description: string; metric: TimingCard; id: string
}) {
  const { t } = useI18n()
  const duration = (value: unknown) => finiteValue(value) ? elapsed(value) : t("usage.notMeasuredValue")
  return <Card className="performance-card">
    <h2 id={id} title={description}>{title}</h2>
    <p className="performance-average" title={finiteValue(metric.mean_ms) ? undefined : t("usage.notMeasured")}>{finiteValue(metric.mean_ms) ? <>{elapsed(metric.mean_ms)}<span>{t("usage.average")}</span></> : t("usage.notMeasuredValue")}</p>
    <dl className="performance-percentiles">
      <div><dt>{t("usage.median")}</dt><dd title={finiteValue(metric.p50_ms) ? undefined : t("usage.notMeasured")}>{duration(metric.p50_ms)}</dd></div>
      <div><dt>p95</dt><dd title={finiteValue(metric.p95_ms) ? undefined : t("usage.notMeasured")}>{duration(metric.p95_ms)}</dd></div>
      <div><dt>{t("usage.slowest")}</dt><dd title={finiteValue(metric.max_ms) ? undefined : t("usage.notMeasured")}>{duration(metric.max_ms)}</dd></div>
    </dl>
    <p className="performance-coverage">{t("usage.measuredCount", { count: metric.samples })}{metric.pending > 0 && <> · {t("usage.waitingCount", { count: metric.pending })}</>}</p>
    {(metric.missing > 0 || Boolean(metric.excluded)) && <p className="performance-coverage">{t("usage.unavailableCount", { count: metric.missing })}{Boolean(metric.excluded) && <> · {t("usage.excludedCount", { count: metric.excluded })}</>}</p>}
    {metric.reasons && <details className="performance-coverage"><summary>{t("usage.coverageTurns", { count: metric.total })}</summary>
      <ul>{Object.entries(metric.reasons).filter(([, count]) => count > 0).map(([reason, count]) =>
        <li key={reason}>{spendCount(count)} · {timingReason(reason)}</li>)}</ul>
    </details>}
  </Card>
}

export function StartupPerformance({ data }: { data?: NativePerformance }) {
  const { t } = useI18n()
  if (!data) return <p className="analytics-status" role="status">{t("usage.performanceUnavailable")}</p>
  const { dispatch, breakdown, computer } = data
  return <>
    {data.cards ? <div className="performance-metrics">
      {timingSeries.map(item => <PerformanceCard key={item.key} title={item.title} description={item.description} metric={data.cards![item.key]} id={`performance-${item.key}`} />)}
    </div> : <p className="analytics-status">{t("usage.startupUnavailable")}</p>}
    {!dispatch.samples && <p className="analytics-status" role="status">{t("usage.noStartup")}</p>}
    <PerformanceTrend rows={data.trend} />
    <details className="analytics-breakdown">
      <summary>{t("usage.startupBreakdown")}</summary>
      <p className="analytics-status">{t("usage.completeSamples", { count: breakdown.samples })}</p>
      <ReportTable label={t("usage.startupBreakdown")} columns={[t("usage.stage"), t("usage.average")]}>
        <TableRow><TableCell>{t("usage.queueWait")}</TableCell><TableCell>{elapsed(breakdown.api_to_worker_ms.mean_ms)}</TableCell></TableRow>
        <TableRow><TableCell>{t("usage.contextSetup")}</TableCell><TableCell>{elapsed(breakdown.worker_to_broker_ms.mean_ms)}</TableCell></TableRow>
        <TableRow><TableCell>{t("usage.modelSetup")}</TableCell><TableCell>{elapsed(breakdown.broker_to_dispatch_ms.mean_ms)}</TableCell></TableRow>
        <TableRow><TableCell><strong>{t("usage.total")}</strong></TableCell><TableCell><strong>{elapsed(breakdown.api_to_dispatch_ms.mean_ms)}</strong></TableCell></TableRow>
      </ReportTable>
    </details>
    <details className="analytics-breakdown">
      <summary>{t("usage.computerStartup")}</summary>
      <ReportTable label={t("usage.readinessMode")} columns={[t("usage.acquisition"), t("usage.readySamples"), t("usage.average"), "p50", "p95"]}>
        {([["cold", t("usage.cold")], ["restore", t("usage.restore")], ["reuse", t("usage.reuse")]] as const).map(([mode, label]) => {
          const item = computer[mode]
          return <TableRow key={mode}><TableCell>{label}</TableCell><TableCell>{spendCount(item.samples)}</TableCell><TableCell>{elapsed(item.mean_ms)}</TableCell><TableCell>{elapsed(item.p50_ms)}</TableCell><TableCell>{elapsed(item.p95_ms)}</TableCell></TableRow>
        })}
      </ReportTable>
      <p className="analytics-status">{t("usage.computerAttempts", { requested: computer.requested, failed: computer.failed, pending: computer.pending })}</p>
    </details>
  </>
}
