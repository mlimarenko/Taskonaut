import type { BillingReport, BillingUserTotals, Me } from "./generated/api"
import type { AnalyticsRange } from "./analytics-dates"
import type { AnalyticsExportKind, AnalyticsReportKind } from "./analytics-url"

export function expectedBillingScope(role: string, productMode: Me["product_mode"] | undefined, kind: AnalyticsReportKind) {
  if (kind !== "usage" || productMode !== "existing") return undefined
  return role === "admin" ? "organization" : "personal"
}

type PersonalAccount = Pick<BillingReport, "scope"> & { users: Pick<BillingUserTotals, "id">[] }
type Period = Pick<BillingReport, "preset" | "start_at" | "end_before">

export function personalCsvAccountId(report: PersonalAccount | undefined) {
  if (report?.scope !== "personal" || report.users.length !== 1) return undefined
  return report.users[0].id || undefined
}

export function personalCsvMatches(fresh: PersonalAccount & Period, accountId: string, source: Period) {
  return personalCsvAccountId(fresh) === accountId && fresh.preset === source.preset
    && fresh.start_at === source.start_at && fresh.end_before === source.end_before
}

export function personalExportAvailable(kind: AnalyticsExportKind, report: Pick<BillingReport, "request_total"> & {
  daily: Pick<BillingReport["daily"][number], "observations">[]
  models: Pick<BillingReport["models"][number], "observations">[]
  sessions: Pick<BillingReport["sessions"][number], "session_id">[]
  users: PersonalAccount["users"]
}) {
  switch (kind) {
    case "daily": return report.daily.some(day => day.observations > 0)
    case "models": return report.models.some(row => row.observations > 0)
    case "sessions": return report.sessions.length > 0
    case "users": return report.users.length > 0
    case "requests": return report.request_total > 0
    case "turns": return false
  }
}

// Only the confirmed personal report supplies user_id. Never forward URL filters for organization activity.
export function personalExportUrl(range: AnalyticsRange, model: string | undefined, kind: AnalyticsExportKind, accountId: string) {
  const { preset, start, end } = range
  const params = new URLSearchParams({ preset, start, end, user_id: accountId, format: "csv", export: kind })
  if (model) params.set("model", model)
  return `/api/spend?${params}`
}

export function reportStateDecision(
  state: { path: string; revision: number; error?: unknown; options?: { scope?: BillingReport["scope"] } },
  path: string, revision: number, expectedScope: BillingReport["scope"] | undefined,
) {
  const matches = state.path === path && state.revision === revision
  const sameScope = state.options?.scope === expectedScope
  return { keep: matches && (state.error !== undefined || sameScope), sameScope }
}
