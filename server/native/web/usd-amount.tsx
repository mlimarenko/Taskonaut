import React from "react"
import { dollars, usdTitle } from "./analytics-format"
import { useI18n } from "./i18n"

export function UsdAmount({ value, exact, suffix, hint }: {
  value: unknown; exact?: string | null; suffix?: string; hint?: string
}) {
  useI18n()
  const numeric = typeof value === "string" && value.trim() ? Number(value) : value
  const title = usdTitle(exact) ?? (typeof value === "string" ? usdTitle(value) : undefined)
  return <span title={[title, hint].filter(Boolean).join(" · ") || undefined}>{dollars(numeric)}{suffix}</span>
}
