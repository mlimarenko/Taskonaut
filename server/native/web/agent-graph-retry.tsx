import React, { useState } from "react"
import { Notice } from "@/components/ui/alert"
import { focusUnclaimed } from "./disclosure"
import { useI18n } from "./i18n"
import { RefreshButton } from "./product-list"

export function useGraphRetry(failed: boolean, loading: boolean, refresh: () => void, target?: React.RefObject<HTMLElement | null>) {
  const { t } = useI18n()
  const [requested, setRequested] = useState(false)
  const button = React.useRef<HTMLButtonElement>(null)
  React.useEffect(() => {
    if (!requested || loading) return
    setRequested(false)
    if (failed && button.current === document.activeElement) {
      button.current?.closest('[role="alert"]')?.scrollIntoView({ block: "nearest" })
    }
    if (!failed && focusUnclaimed()) target?.current?.focus()
  }, [requested, loading, failed, target])
  if (!failed && !(requested && loading)) return null
  return <RefreshButton ref={button} variant="outline" size="sm" loading={loading} onClick={() => {
    setRequested(true)
    refresh()
  }}>{t("graphs.tryAgain")}</RefreshButton>
}

export function GraphLoadNotice({ error, loading, refresh, target }: {
  error: string; loading: boolean; refresh: () => void; target: React.RefObject<HTMLElement | null>
}) {
  const { t } = useI18n()
  const retry = useGraphRetry(Boolean(error), loading, refresh, target)
  if (!retry) return loading ? <p role="status">{t("nav.loading")}</p> : null
  return <Notice error={Boolean(error)} role="status">{error || t("nav.loading")}{retry}</Notice>
}
