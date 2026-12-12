import React, { useLayoutEffect, useRef, useState } from "react"
import { Button } from "@/components/ui"
import { Download } from "lucide-react"
import { ApiError, send } from "./api"
import { getSpendReport, type BillingReport } from "./generated/api"
import { personalCsvMatches, personalExportAvailable, personalExportUrl } from "./analytics-access"
import { analyticsExportLabelKey, type AnalyticsExportKind } from "./analytics-url"
import type { AnalyticsRange } from "./analytics-dates"
import { downloadBlob } from "./file-links"
import { InterfaceError, useI18n } from "./i18n"

export type PersonalCsvContext = {
  source: BillingReport
  accountId: string
  range: AnalyticsRange
  model?: string
  onError: (error: InterfaceError | null) => void
  onAccessLost: (error: InterfaceError) => void
}

export function PersonalCsvButton({ kind, csv, secondary }: {
  kind: AnalyticsExportKind; csv?: PersonalCsvContext; secondary?: boolean
}) {
  const { t } = useI18n()
  const request = useRef<AbortController | null>(null)
  const [pending, setPending] = useState(false)
  useLayoutEffect(() => {
    setPending(false)
    return () => { request.current?.abort(); request.current = null }
  }, [csv?.source, kind])

  async function download() {
    if (!csv || request.current || !personalExportAvailable(kind, csv.source)) return
    const { source, range, model, accountId } = csv
    const controller = new AbortController()
    const { signal } = controller
    request.current = controller
    setPending(true)
    csv.onError(null)
    try {
      const response = await send(personalExportUrl(range, model, kind, accountId), { signal })
      if (response.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !== "text/csv") {
        throw new InterfaceError("usage.exportFailed")
      }
      const content = await response.blob()
      if (signal.aborted) return
      // CSV has no scope field. Check the same account and exact time interval before saving it.
      const { data } = await getSpendReport({ query: { ...range, model, user_id: accountId, limit: 1 }, signal })
      if (signal.aborted) return
      if (!personalCsvMatches(data, accountId, source)) {
        csv.onAccessLost(new InterfaceError("usage.exportChanged"))
        return
      }
      downloadBlob(content, `taskonaut-billing-${kind}.csv`)
    } catch (reason) {
      if (signal.aborted) return
      if (reason instanceof ApiError && [401, 403].includes(reason.status)) {
        csv.onAccessLost(new InterfaceError("usage.exportAccessLost"))
      } else csv.onError(new InterfaceError("usage.exportFailed"))
    } finally {
      if (request.current === controller) { request.current = null; setPending(false) }
    }
  }

  return <Button type="button" variant={secondary ? "ghost" : undefined} size={secondary ? "sm" : undefined}
    disabled={!csv || !personalExportAvailable(kind, csv.source)} aria-disabled={pending} aria-busy={pending}
    onClick={download}><Download size={secondary ? 14 : 16} />{t(pending ? "usage.exporting" : kind === "users" ? "usage.exportAccountCsv" : analyticsExportLabelKey(kind))}</Button>
}
