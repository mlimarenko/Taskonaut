import { formatNumber, t } from "./i18n"

/** Scoped dependencies for the shared analytics renderer. */
export function esc(value: unknown): string {
  return String(value ?? "").replace(/[&<>"']/g, character => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[character]!)
}

export function finiteValue(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
}

export function dollars(value: unknown): string {
  if (finiteValue(value) && value > 0 && value < .000001) return t("billing.lessThan", { amount: formatNumber(.000001, { style: "currency", currency: "USD", minimumFractionDigits: 6, maximumFractionDigits: 6 }) })
  return finiteValue(value) ? formatNumber(value, {
    style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 6,
  }) : t("billing.unavailable")
}

export function spendCount(value: unknown): string {
  return finiteValue(value) ? formatNumber(value) : t("billing.unavailable")
}

export function elapsed(value: unknown): string {
  if (!finiteValue(value)) return t("billing.unavailable")
  return value < 1000 ? t("billing.milliseconds", { value: formatNumber(Math.round(value)) }) : value < 60000 ? t("billing.seconds", { value: formatNumber(value / 1000, { minimumFractionDigits: 1, maximumFractionDigits: 1 }) }) : t("billing.minutes", { value: formatNumber(value / 60000, { minimumFractionDigits: 1, maximumFractionDigits: 1 }) })
}
