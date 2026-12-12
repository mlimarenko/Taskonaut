import { useLayoutEffect, useRef, type ReactNode, type Ref } from "react"
import { ActionGroup, Button } from "@/components/ui"
import { formatNumber, useI18n } from "./i18n"
import "./page-controls.css"

export function PagedText({ label, part, parts, loading, pendingLabel, onChange, children, ref, error }: {
  label: string; part: number; parts: number; loading: boolean; pendingLabel: string
  onChange: (part: number) => void; children: ReactNode; ref?: Ref<HTMLDivElement>; error?: ReactNode
}) {
  const { t } = useI18n()
  return <>
    {error ?? <div className="paged-text" ref={ref} role="region" aria-label={label} aria-busy={loading}
      tabIndex={0}>{children}</div>}
    <nav aria-label={label}>
      <PageControls previous={part > 1 ? part - 1 : null} next={part < parts ? part + 1 : null}
        onChange={onChange} loading={loading} status={loading ? pendingLabel
          : t("common.partCount", { page: formatNumber(part), total: formatNumber(parts) })} />
    </nav>
  </>
}

export function PageControls({ status, previous, next, onChange, loading = false }: {
  status: string
  previous: number | null
  next: number | null
  onChange: (offset: number) => void
  loading?: boolean
}) {
  const { t } = useI18n()
  const pager = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const controls = pager.current
    if (loading || !controls?.contains(document.activeElement)) return
    if (document.activeElement?.ariaDisabled === "true") {
      const target = controls.querySelector<HTMLElement>('button[aria-disabled="false"]')
        ?? controls.querySelector<HTMLElement>('[role="status"]')
      target?.focus({ preventScroll: true })
    }
    controls.scrollIntoView({ block: "nearest" })
  }, [loading, previous, next, status])
  const button = (label: string, offset: number | null) =>
    <Button type="button" variant="outline" aria-disabled={loading || offset === null} tabIndex={offset === null ? -1 : undefined}
      onClick={() => { if (!loading && offset !== null) onChange(offset) }}>{label}</Button>
  return <div className="page-controls" ref={pager}>
    <p role="status" tabIndex={-1}>{status}</p>
    <ActionGroup align="start">
      {button(t("common.previous"), previous)}
      {button(t("common.next"), next)}
    </ActionGroup>
  </div>
}
