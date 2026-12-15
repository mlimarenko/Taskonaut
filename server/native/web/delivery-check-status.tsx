import React, { useEffect, useState } from "react"
import { Shield } from "lucide-react"
import { Button, DataTable, ErrorState, type DataTableColumn, type DataTableLabels } from "@/components/ui"
import { ProductStatus, type ProductStatusValue, RefreshButton } from "./product-list"
import { formatDate, t, useI18n } from "./i18n"
import { pollVisible } from "./polling"
import { ApiError } from "./api"
import { getSettingsDeliveryCheckStatus, type DeliveryCheckStatus } from "./generated/api"

type DeliveryCheckJobView = NonNullable<DeliveryCheckStatus["jobs"]>[number]

function jobStatus(state: DeliveryCheckJobView["state"]): ProductStatusValue {
  switch (state) {
    case "passed": return { tone: "success", label: t("deliveryCheck.statePassed") }
    case "running": return { tone: "progress", label: t("deliveryCheck.stateRunning") }
    case "queued": return { tone: "neutral", label: t("deliveryCheck.stateQueued") }
    case "failed": return { tone: "danger", label: t("deliveryCheck.stateFailed") }
    case "canceled": return { tone: "disabled", label: t("deliveryCheck.stateCanceled") }
    case "timeout": return { tone: "warning", label: t("deliveryCheck.stateTimeout") }
  }
}

export function DeliveryCheckStatusPage({ labels }: { labels: DataTableLabels }) {
  const { t } = useI18n()
  const dateTime = (value?: string | null) => value && Number.isFinite(Date.parse(value))
    ? formatDate(value, { dateStyle: "short", timeStyle: "medium" }) : t("automation.notRecorded")
  const [data, setData] = useState<DeliveryCheckStatus>()
  const [error, setError] = useState(false)
  const [revision, setRevision] = useState(0)
  const [loading, setLoading] = useState(true)
  const refresh = () => { setLoading(true); setRevision(value => value + 1) }
  useEffect(() => pollVisible(async signal => {
    const result = await getSettingsDeliveryCheckStatus({ signal, throwOnError: true })
    if (signal.aborted) return
    setData(result.data)
    setLoading(false)
    setError(false)
  }, () => 5000, reason => {
    setLoading(false)
    setError(true)
    if (reason instanceof ApiError && (reason.status === 401 || reason.status === 403)) return false
  }), [revision])
  const columns: DataTableColumn<DeliveryCheckJobView>[] = [
    { id: "session", header: t("deliveryCheck.session"), cell: row => row.can_open_session
      ? <a className="ns-link" title={row.session_id} href={`#${row.session_id}`}>{row.session_id.slice(0, 8)}</a>
      : <span title={row.session_id}>{row.session_id.slice(0, 8)}</span> },
    { id: "state", header: t("deliveryCheck.state"), cell: row => <ProductStatus value={jobStatus(row.state)} /> },
    { id: "project", header: t("deliveryCheck.project"), cell: row => <strong>{row.project_id}</strong> },
    { id: "sha", header: t("deliveryCheck.baseSha"), cell: row => <code title={row.base_sha}>{row.base_sha.slice(0, 8)}</code> },
    { id: "checks", header: t("deliveryCheck.checks"), cell: row => row.checks.length
      ? row.checks.map(check => <div key={check.name}><strong>{check.name}</strong>{" · "}<ProductStatus value={jobStatus(check.state)} /></div>)
      : <span className="ns-muted">{t("deliveryCheck.noChecks")}</span> },
    { id: "created", header: t("deliveryCheck.created"), cell: row => dateTime(row.created_at) },
  ]
  if (error) return <ErrorState title={t("deliveryCheck.unableToLoad")}
    icon={<Shield size={18} aria-hidden="true" />} message={null}
    actions={<Button type="button" variant="outline" disabled={loading} onClick={refresh}>
      {t("settings.tryAgain")}
    </Button>} />
  if (!data) return <p className="ns-muted" role="status">{t("settings.loading")}</p>
  const busy = data.jobs.filter(job => job.state === "running").length
  const queued = data.jobs.filter(job => job.state === "queued").length
  return <div className="ns-delivery-check">
    {!data.configured && <div className="ns-empty" role="status">
      <Shield size={24} aria-hidden="true" />
      <h2>{t("deliveryCheck.notConfigured")}</h2>
      <p>{t("deliveryCheck.notConfiguredDescription")}</p>
    </div>}
    {data.configured && <>
      <div className="ns-toolbar">
        <span role="status">{t("deliveryCheck.busyOfTotal", { busy, total: data.capacity, queued })}</span>
        <RefreshButton loading={loading} onClick={refresh} aria-label={t("settings.refreshSettings")}>{t("automation.refresh")}</RefreshButton>
      </div>
      {data.jobs.length ? <DataTable<DeliveryCheckJobView> className="ns-table ns-delivery-check-table" label={t("deliveryCheck.title")} labels={labels} rows={data.jobs} rowKey={row => `${row.session_id}:${row.base_sha}:${row.created_at}`} columns={columns} empty={null} />
        : <div className="ns-empty" role="status"><h2>{t("deliveryCheck.noJobs")}</h2><p>{t("deliveryCheck.noJobsDescription")}</p></div>}
    </>}
  </div>
}
