import React, { useEffect, useMemo, useRef, useState } from "react"
import parse, { Element } from "html-react-parser"
import { CalendarDays, Check, ChevronDown } from "lucide-react"
import { Button, Input, Popover, PopoverContent, PopoverTrigger, Table, TableBody, TableCell, TableHead, TableHeader, TableRegion, TableRow } from "@/components/ui"
import { analyticsChart, analyticsLegend } from "./analytics-render.js"
import type { ChartOptions, ChartRow, ChartSeries } from "./analytics-render.js"
import { analyticsPresets, customAnalyticsRange, presetAnalyticsRange, rangeDates, rangeLabel } from "./analytics-dates"
import type { AnalyticsRange } from "./analytics-dates"
import { finiteValue, spendCount } from "./analytics-format"
import { UsdAmount } from "./usd-amount"
import { availableOffset, pageBounds } from "./analytics-paging"
import { PageControls } from "./page-controls"
import { localizedError, t, useI18n } from "./i18n"
import "./analytics-shared.css"

export function AnalyticsDatePicker({ value, onChange, disabled = false }: {
  value: AnalyticsRange; onChange: (range: AnalyticsRange) => void; disabled?: boolean
}) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false), [custom, setCustom] = useState(value.preset === "custom")
  const [dates, setDates] = useState(() => rangeDates(value)), [error, setError] = useState<unknown>(null)
  const startInput = useRef<HTMLInputElement>(null)
  const hintId = React.useId(), errorId = React.useId()
  const dateProps = {
    "aria-describedby": error ? `${hintId} ${errorId}` : hintId,
    "aria-invalid": Boolean(error),
  }
  const label = rangeLabel(value)
  const commit = (range: AnalyticsRange) => { onChange(range); setOpen(false) }
  return <Popover open={open} onOpenChange={next => {
    if (next) { setDates(rangeDates(value)); setCustom(value.preset === "custom"); setError("") }
    setOpen(next)
  }}>
    <PopoverTrigger asChild><Button className="native-analytics-date-trigger" type="button" variant="outline" disabled={disabled} aria-label={t("billing.dateRange", { range: label })} title={t("billing.dateRangeUtc", { start: value.start, end: value.end })}><CalendarDays size={16} /><span>{label}</span><ChevronDown size={14} /></Button></PopoverTrigger>
    <PopoverContent className="native-analytics-range" align="end" collisionPadding={12} aria-label={t("billing.chooseReportDates")}>
      <div className="native-analytics-presets" role="group" aria-label={t("billing.datePresets")}>{analyticsPresets.map(item => <Button key={item.value} variant="ghost" type="button" aria-pressed={item.value === "custom" ? custom : !custom && value.preset === item.value} onClick={() => {
        if (item.value === "custom") { setCustom(true); requestAnimationFrame(() => startInput.current?.focus()); return }
        commit(presetAnalyticsRange(item.value))
      }}><span>{t(item.key)}</span>{(item.value === "custom" ? custom : !custom && value.preset === item.value) && <Check size={15} aria-hidden="true" />}</Button>)}</div>
      {custom && <form className="native-analytics-custom-dates" onChange={() => setError(null)} onSubmit={event => {
        event.preventDefault()
        try { commit(customAnalyticsRange(dates.start, dates.through)) }
        catch (error) { setError(error) }
      }}>
        <label>{t("billing.from")}<Input {...dateProps} ref={startInput} type="date" required value={dates.start} onChange={event => setDates(previous => ({ ...previous, start: event.target.value }))} /></label>
        <label>{t("billing.through")}<Input {...dateProps} type="date" required min={dates.start} value={dates.through} onChange={event => setDates(previous => ({ ...previous, through: event.target.value }))} /></label>
        <p id={hintId}>{t("billing.dateLimit")}</p>
        {error ? <p id={errorId} className="native-analytics-range-error" role="alert">{localizedError(error)}</p> : null}
        <Button type="submit">{t("billing.applyDates")}</Button>
      </form>}
      {!custom && <p className="native-analytics-date-note">{t("billing.presetDescription")}</p>}
    </PopoverContent>
  </Popover>
}

export function AnalyticsMetrics({ items }: { items: [string, React.ReactNode, string?][] }) {
  return <div className="analytics-metrics">{items.map(([label, value, note]) => <div key={label}><span>{label}</span><strong>{value}</strong>{note && <small>{note}</small>}</div>)}</div>
}

export function ReportPager({ label, offset, limit, total, shown, onOffset, loading }: {
  label: "usage.chargePage" | "usage.turnPage" | "usage.processPage"
  offset: number; limit: number; total: number; shown: number
  onOffset: (offset: number) => void; loading: boolean
}) {
  const { t } = useI18n()
  const page = pageBounds(offset, limit, total, shown)
  const available = availableOffset(offset, limit, total)
  useEffect(() => {
    if (!loading && available !== offset) onOffset(available)
  }, [loading, available, offset, onOffset])
  const pending = loading || available !== offset
  const status = pending ? t("usage.loading") : page.start
    ? t(label, { start: spendCount(page.start), end: spendCount(page.end), total: spendCount(total) })
    : t(label === "usage.turnPage" ? "usage.noTurns" : label === "usage.processPage" ? "usage.processNoRuns" : "usage.chargeNoRows")
  return <PageControls status={status} loading={pending} onChange={onOffset}
    previous={page.previous ? Math.max(0, offset - limit) : null} next={page.next ? offset + limit : null} />
}

export function ReportTable({ label, columns, children }: { label: string; columns: React.ReactNode[]; children: React.ReactNode }) {
  return <TableRegion className="analytics-table-frame" aria-label={label}><Table>
    <TableHeader><TableRow>{columns.map((column, index) => <TableHead scope="col" key={index}>{column}</TableHead>)}</TableRow></TableHeader><TableBody>{children}</TableBody>
  </Table></TableRegion>
}

export function AnalyticsLegend({ series, cumulative = false }: { series: ChartSeries[]; cumulative?: boolean }) {
  useI18n()
  return <>{parse(analyticsLegend(series, cumulative))}</>
}

function segments(points: string[], known: boolean[]): string[][] {
  const result: string[][] = []
  let current: string[] = []
  points.forEach((point, index) => {
    if (known[index]) current.push(point)
    else if (current.length) { result.push(current); current = [] }
  })
  if (current.length) result.push(current)
  return result
}

/**
 * Retain the established SVG renderer, but remove its zero placeholders for
 * unavailable observations. Gaps split lines instead of implying free usage.
 */
export function renderAnalyticsChart(rows: ChartRow[], series: ChartSeries[], options: ChartOptions): React.ReactNode {
  const known = rows.map(row => series.map(item => finiteValue(row[item.key])))
  const anyKnown = known.map((row, index) => row.some(Boolean) || Boolean(options.line && finiteValue(rows[index][options.line.key])))
  if (!series.length || !anyKnown.some(Boolean)) return <p className="analytics-empty-chart">{t("billing.emptyChart")}</p>
  const normalized = rows.map(row => {
    const next = { ...row }
    for (const item of [...series, ...(options.line ? [options.line] : [])]) next[item.key] = finiteValue(row[item.key]) ? row[item.key] : 0
    return next
  })
  let bar = 0, point = 0
  const markup = parse(analyticsChart(normalized, series, options), {
    replace(node) {
      if (!(node instanceof Element)) return
      const classes = node.attribs.class ?? ""
      if (node.name === "rect" && /(?:^|\s)analytics-color-\d/.test(classes)) {
        const row = Math.floor(bar / series.length), column = bar++ % series.length
        if (!known[row]?.[column]) return <></>
      }
      if (node.name === "circle" && classes === "analytics-point" && !known[point++]?.[0]) return <></>
      if (node.name === "polygon" && classes === "analytics-area") {
        const points = node.attribs.points.trim().split(/\s+/), baseline = points[0].split(",")[1]
        return <g>{segments(points.slice(1, -1), known.map(row => row[0])).map((part, index) => <polygon key={index} className={classes} points={`${part[0].split(",")[0]},${baseline} ${part.join(" ")} ${part.at(-1)!.split(",")[0]},${baseline}`} />)}</g>
      }
      if (node.name === "polyline" && ["analytics-trend", "analytics-average", "analytics-cumulative"].includes(classes)) {
        const available = classes === "analytics-average" && options.line
          ? rows.map(row => finiteValue(row[options.line!.key]))
          : classes === "analytics-cumulative" ? known.map(row => row.some(Boolean)) : known.map(row => row[0])
        const parts = segments(node.attribs.points.trim().split(/\s+/), available)
        const partial = classes === "analytics-cumulative" && rows.some(row => row.partial)
        return <g>{parts.map((part, index) => part.length > 1
          ? <polyline key={index} className={`${classes}${partial ? " analytics-cumulative-partial" : ""}`} points={part.join(" ")} />
          : classes === "analytics-trend" ? null : <circle key={index} className={classes === "analytics-average" ? "analytics-average-point" : "analytics-cumulative-point"} cx={Number(part[0].split(",")[0])} cy={Number(part[0].split(",")[1])} r={3} />)}</g>
      }
    },
  })
  const missing = known.some((row, index) => row.includes(false) || (options.line && !finiteValue(rows[index][options.line.key])))
  return <>{markup}{missing && <p className="analytics-footnote">{t("billing.omittedObservations")}</p>}</>
}

export function AnalyticsChart({ rows, series, title, money = false, area = false, cumulative = false, line, cumulativeKey }: ChartOptions & {
  rows: ChartRow[]; series: ChartSeries[]; cumulativeKey?: string
}) {
  const { t, locale } = useI18n()
  const markup = useMemo(() => renderAnalyticsChart(rows, series, { title, money, area, cumulative, line }), [rows, series, title, money, area, cumulative, line, locale])
  const cells = [...series, ...(line ? [line] : [])]
  const format = (value: unknown) => money ? <UsdAmount value={value} /> : spendCount(value)
  return <div className="native-analytics-chart">
    {markup}
    {money && cumulative && <p className="analytics-footnote">{t("billing.cumulativeHelp")}</p>}
    <details className="analytics-breakdown"><summary>{t("billing.viewDailyValues")}</summary><TableRegion className="analytics-table-frame" aria-label={t("billing.dailyValuesFor", { title })}><Table>
      <TableHeader><TableRow><TableHead scope="col">{t("billing.dateUtc")}</TableHead>{cells.map(item => <TableHead scope="col" key={item.key}>{item.label}</TableHead>)}{cumulativeKey && <TableHead scope="col">{t("billing.cumulativeCost")}</TableHead>}</TableRow></TableHeader>
      <TableBody>{rows.map((row, index) => <TableRow key={`${row.date}:${index}`}><TableCell>{row.date}</TableCell>{cells.map(item => <TableCell key={item.key}>{format(row[item.key])}</TableCell>)}{cumulativeKey && <TableCell><UsdAmount value={row[cumulativeKey]} /></TableCell>}</TableRow>)}</TableBody>
    </Table></TableRegion></details>
  </div>
}
