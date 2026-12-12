import { customAnalyticsRange, presetAnalyticsRange, type AnalyticsPreset, type AnalyticsRange } from "./analytics-dates"
import { formatHashWithParams } from "./route-hash"

export type AnalyticsReportKind = "usage" | "performance"
export type AnalyticsReportView = "overall" | "users" | "history" | "charges"
export type AnalyticsFilters = { model: string; status: string; user_id: string }
export type AnalyticsExportKind = "daily" | "users" | "models" | "sessions" | "requests" | "turns"

export interface AnalyticsUrlState {
  view: AnalyticsReportView
  range: AnalyticsRange
  filters: AnalyticsFilters
}

export const ALL_ANALYTICS_FILTERS: AnalyticsFilters = { model: "all", status: "all", user_id: "all" }

export const ANALYTICS_STATUSES = [
  "queued", "starting", "running", "waiting", "saving", "steering", "signal_sent",
  "accepted", "included", "unconfirmed", "resumed", "completed", "failed", "stopped",
] as const

const VALID_VIEWS = new Set<string>(["overall", "users", "history", "charges"])
const VALID_PRESETS = new Set<string>(["24h", "7d", "30d", "custom"])
const VALID_STATUSES = new Set<string>(ANALYTICS_STATUSES)
const MAX_RANGE_MS = 366 * 86400000

function parseRangeFromParams(params: URLSearchParams, now: Date): AnalyticsRange {
  const rawPreset = params.get("preset")
  const preset: AnalyticsPreset = rawPreset && VALID_PRESETS.has(rawPreset) ? rawPreset as AnalyticsPreset : "7d"
  if (preset !== "custom") {
    return presetAnalyticsRange(preset, now)
  }
  const rawStart = params.get("start")?.trim() ?? ""
  const rawEnd = params.get("end")?.trim() ?? ""
  if (/^\d{4}-\d{2}-\d{2}$/.test(rawStart) && /^\d{4}-\d{2}-\d{2}$/.test(rawEnd)) {
    try {
      return customAnalyticsRange(rawStart, rawEnd)
    } catch {
      return presetAnalyticsRange("7d", now)
    }
  }
  const startMs = Date.parse(rawStart)
  const endMs = Date.parse(rawEnd)
  if (Number.isFinite(startMs) && Number.isFinite(endMs) && endMs > startMs && endMs - startMs <= MAX_RANGE_MS) {
    return { preset: "custom", start: new Date(startMs).toISOString(), end: new Date(endMs).toISOString() }
  }
  return presetAnalyticsRange("7d", now)
}

export function parseAnalyticsUrlState(
  params: URLSearchParams,
  kind: AnalyticsReportKind,
  now = new Date(),
): AnalyticsUrlState {
  const rawView = params.get("view") ?? params.get("tab") ?? ""
  const normalizedView = rawView === "overview" ? "overall" : rawView
  const view: AnalyticsReportView = kind === "usage" && VALID_VIEWS.has(normalizedView)
    ? normalizedView as AnalyticsReportView
    : "overall"

  const rawModel = (params.get("model") ?? params.get("root_model") ?? "").trim()
  const rawUser = (params.get("user_id") ?? "").trim()
  const rawStatus = (params.get("status") ?? params.get("turn_status") ?? "").trim()

  return {
    view,
    range: parseRangeFromParams(params, now),
    filters: {
      model: rawModel && rawModel !== "all" ? rawModel : "all",
      user_id: rawUser && rawUser !== "all" ? rawUser : "all",
      status: rawStatus && VALID_STATUSES.has(rawStatus) ? rawStatus : "all",
    },
  }
}

export function serializeAnalyticsUrlParams(
  state: AnalyticsUrlState,
  kind: AnalyticsReportKind,
): URLSearchParams {
  const params = new URLSearchParams()
  if (kind === "usage" && state.view !== "overall") {
    params.set("view", state.view)
  }
  if (state.range.preset !== "7d") {
    params.set("preset", state.range.preset)
  }
  if (state.range.preset === "custom") {
    params.set("start", state.range.start)
    params.set("end", state.range.end)
  }
  if (state.filters.model !== "all") {
    params.set("model", state.filters.model)
  }
  if (state.filters.user_id !== "all") {
    params.set("user_id", state.filters.user_id)
  }
  if (state.filters.status !== "all") {
    params.set("status", state.filters.status)
  }
  return params
}

export function analyticsHashFor(kind: AnalyticsReportKind, state: AnalyticsUrlState): string {
  return formatHashWithParams(`settings/${kind}`, serializeAnalyticsUrlParams(state, kind))
}

export function analyticsStatesEqual(a: AnalyticsUrlState, b: AnalyticsUrlState): boolean {
  return a.view === b.view
    && a.range.preset === b.range.preset
    && (a.range.preset !== "custom" || (a.range.start === b.range.start && a.range.end === b.range.end))
    && a.filters.model === b.filters.model
    && a.filters.user_id === b.filters.user_id
    && a.filters.status === b.filters.status
}

export function analyticsExportLabelKey(exportKind: AnalyticsExportKind) {
  switch (exportKind) {
    case "daily":
      return "usage.exportDailyCsv" as const
    case "users":
      return "usage.exportUsersCsv" as const
    case "models":
      return "usage.exportModelsCsv" as const
    case "sessions":
      return "usage.exportSessionsCsv" as const
    case "requests":
      return "usage.exportChargesCsv" as const
    case "turns":
      return "usage.exportTurnsCsv" as const
  }
}
