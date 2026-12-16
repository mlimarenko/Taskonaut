import React, { useState } from "react"
import { Notice } from "@/components/ui/alert"
import { focusUnclaimed } from "./disclosure"
import { useI18n } from "./i18n"
import { RefreshButton } from "./product-list"
import { listAgentGraphMcpTools, type ConnectionView } from "./generated/api"
import { readResource } from "./settings-state"

export function useMcpCatalogs(grants: readonly ConnectionView[]) {
  const sources = grants.filter(grant => grant.enabled && grant.mcp_operation)
  const key = JSON.stringify(sources.map(({ id, revision }) => [id, revision]))
  const [catalogs, setCatalogs] = useState(() => ({ key, data: new Map<string, string[] | null>() }))
  const retry = React.useRef<(id: string) => void>(null)
  React.useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    const pending = new Set<string>()
    const load = async (id: string) => {
      if (signal.aborted || pending.has(id)) return
      pending.add(id)
      setCatalogs(previous => {
        if (previous.key !== key || !previous.data.has(id)) return previous
        const data = new Map(previous.data)
        data.delete(id)
        return { key, data }
      })
      const names = await readResource(signal, async () => {
        const { data } = await listAgentGraphMcpTools({ path: { grant_id: id }, signal })
        return Array.isArray(data) ? data : null
      }).catch(() => null)
      pending.delete(id)
      if (!signal.aborted) setCatalogs(previous => ({ key, data: new Map(previous.data).set(id, names) }))
    }
    setCatalogs({ key, data: new Map() })
    for (const { id } of sources) void load(id)
    retry.current = load
    return () => controller.abort()
  }, [key])
  return { data: catalogs.key === key ? catalogs.data : undefined, refresh: (id: string) => retry.current?.(id) }
}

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
