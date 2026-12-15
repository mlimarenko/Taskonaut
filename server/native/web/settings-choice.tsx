import React, { useEffect, useId, useMemo, useState } from "react"
import { ActionGroup, Button } from "@/components/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { csrfToken } from "./api"
import { definitiveReadDenial } from "./conversation-read-state"
import { searchHistory, type HistorySessionList, type SearchHistoryData, type SourcedHistorySession } from "./generated/api"
import { historyPageNotice } from "./history-notice"
import { formatNumber, t, useI18n } from "./i18n"
import { ProductListSearch, useRemoteListSearch } from "./product-list"
import { errorText, useResource } from "./settings-state"
import { useLoadMoreFocus } from "./use-load-more-focus"

export type Option = { value: string; label: string }

export function Choice({ label, value, onChange, options, disabled, busy, id, describedBy, selectedLabel, open, onOpenChange, onListFocus }: {
  label: string; value: string; onChange: (value: string) => void; options: Option[]
  disabled?: boolean; busy?: boolean; id?: string; describedBy?: string; selectedLabel?: string; open?: boolean; onOpenChange?: (open: boolean) => void
  onListFocus?: React.FocusEventHandler<HTMLDivElement>
}) {
  return <Select value={value} onValueChange={busy ? undefined : onChange} disabled={disabled} open={busy ? false : open} onOpenChange={busy ? undefined : onOpenChange}>
    <SelectTrigger id={id} aria-label={label} aria-disabled={busy || undefined} aria-describedby={describedBy} title={selectedLabel ?? options.find(option => option.value === value)?.label}><SelectValue placeholder={label}>{selectedLabel}</SelectValue></SelectTrigger>
    <SelectContent className="native-settings-select" onFocus={onListFocus}>{options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent>
  </Select>
}

type Target = Exclude<NonNullable<SearchHistoryData["query"]>["target"], "all" | undefined>
type PageState = {
  target: Target | null
  auth: string
  query: string
  retained?: Option
  pages: HistorySessionList[]
  start: number
  count: number
  loading: boolean
  error: unknown
}

function sessionValue(row: SourcedHistorySession, target: Target | null) {
  if (row.deleted || row.deleting || row.archived) return
  if (target === "automation_chats") return row.source === "native" ? row.id : undefined
  if (row.parent_session_id) return
  if (row.source === "legacy" && /^[0-9a-f]{32}$/.test(row.id)) return row.id
  if (row.source === "native" && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(row.id)) return `native:${row.id}`
}

function sessionOptions(rows: SourcedHistorySession[], target: Target | null): Option[] {
  return rows.flatMap(row => {
    const value = sessionValue(row, target)
    if (!value) return []
    const label = target === "automation_chats" ? row.title || row.id
      : `${row.title} · ${row.source === "legacy" ? t("settings.savedHistory") : t("settings.currentSession")}`
    return [{ value, label }]
  })
}

function distinguish(options: Option[]) {
  const counts = new Map<string, number>()
  for (const { label } of options) counts.set(label, (counts.get(label) ?? 0) + 1)
  return options.map(option => counts.get(option.label) === 1 ? option : { ...option, label: `${option.label} · ${option.value.replace(/^native:/, "")}` })
}

export function useSessionChoices(target: Target | null, selectedId: string, compare: (string | null | undefined)[] = []) {
  const { locale } = useI18n()
  const auth = csrfToken()
  const search = useRemoteListSearch()
  const term = search.value.trim()
  const settled = search.query.kind === "ready" ? search.query.term : null
  const first: PageState = { auth, target, query: term, pages: [], start: 0, count: 1, loading: true, error: null }
  const [state, setState] = useState(first)
  const [denied, setDenied] = useState(false)
  const { pages, start, count, query, error } = state
  const changedScope = state.auth !== auth || state.target !== target
  const switching = changedScope || query !== term
  const choices = useMemo(() => {
    const rows = new Map(pages.flatMap(page => page.sessions.map(row => [row.key, row] as const)))
    return sessionOptions([...rows.values()], state.target)
  }, [pages, locale, state.target])
  const retained = changedScope ? undefined : choices.find(option => option.value === selectedId)
    ?? (state.retained?.value === selectedId ? state.retained : undefined)
  useEffect(() => {
    if (!target && search.value) search.replace("")
    if (switching) setState({ ...first, retained })
  }, [switching, term, auth, target, retained, search.value])
  useEffect(() => {
    if (!target || switching || query !== settled || !state.loading) return
    const controller = new AbortController()
    const current = () => !controller.signal.aborted && auth === csrfToken()
    const read = async () => {
      const next = pages.slice(0, start)
      while (next.length < count) {
        const cursor = next.at(-1)?.next_cursor ?? undefined
        const { data } = await searchHistory({
          query: { source: target === "automation_chats" ? "native" : "all", target, q: query, limit: 100, cursor },
          signal: controller.signal,
        })
        if (!current()) return
        next.push(data)
        if (!data.has_more || !data.next_cursor || data.next_cursor === cursor) break
      }
      const carried = state.retained
      const confirmed = carried && next.some(page => page.sessions.some(row => sessionValue(row, target) === carried.value))
      const complete = !query && !next.at(-1)?.has_more && !historyPageNotice(next).notice
      setDenied(false)
      setState({ ...state, pages: next, loading: false, error: null, retained: confirmed || complete ? undefined : carried })
    }
    void read().catch(reason => {
      if (!current()) return
      const refused = definitiveReadDenial(reason)
      if (refused) setDenied(true)
      setState({ ...(refused ? first : state), loading: false, error: reason })
    })
    return () => controller.abort()
  }, [state, switching, target, settled])

  const visible = switching ? [] : choices
  // A retained title cannot confirm that an automation can still use a chat outside this page.
  const missing = target === "automation_chats" && !denied && !switching && !state.loading && !error
    ? [...new Set([selectedId, ...compare])].filter((id): id is string => !!id && !visible.some(item => item.value === id))
    : []
  const lookup = useResource(missing.length ? JSON.stringify([auth, query, missing]) : null, async signal => {
    const results = await Promise.all(missing.map(session_id => searchHistory({
      query: { source: "native", target: "automation_chats", session_id, limit: 1 }, signal,
    })))
    return sessionOptions(results.flatMap(result => result.data.sessions), "automation_chats")
  })
  const loading = switching || state.loading || Boolean(missing.length && lookup.loading)
  const carried = retained && !visible.includes(retained) && target !== "automation_chats" ? [retained] : []
  // Disambiguate across both reads, without adding the saved chat to unrelated search results.
  const labels = distinguish([...visible, ...carried, ...(lookup.data ?? [])])
  const options = labels.slice(0, visible.length)
  const selected = labels.find(item => item.value === selectedId)
  const selectedLabel = target === "automation_chats" && selectedId && !selected
    ? !denied && (loading || error || lookup.error) ? t("automation.selectedChat") : t("automation.savedChatUnavailable")
    : undefined
  const { notice, retryFrom } = historyPageNotice(pages)
  const last = pages.at(-1)
  const hasMore = last?.has_more && last.next_cursor && last.next_cursor !== pages.at(-2)?.next_cursor
  return {
    search, selected, selectedLabel, denied, labels, options, notice,
    loaded: !switching && pages.length > 0, loading,
    error: !switching && error ? errorText(error) : lookup.error,
    more: hasMore && !error && !switching ? () => setState({ ...state, start: pages.length, count: pages.length + 1, loading: true }) : null,
    invalidate: () => setState(first),
    retry() {
      if (lookup.error) lookup.refresh()
      if (!lookup.error || error || notice?.retry) setState(error ? { ...state, loading: true } : {
        ...state, start: Math.max(0, retryFrom), count: Math.max(1, pages.length), loading: true,
      })
    },
  }
}

/** Radix handles dialog Escape in capture, before the search field can clear its query. */
export function keepSessionSearchOpen(event: KeyboardEvent) {
  if (event.isComposing || (event.target instanceof HTMLInputElement && event.target.type === "search" && event.target.value)) {
    event.preventDefault()
  }
}

export function SessionChoice({ sessions, label, name = label, value, selectedLabel, disabled, onChange, allowNew, help, emptyMessage }: {
  sessions: ReturnType<typeof useSessionChoices>; label: string; name?: string; value: string; selectedLabel?: string
  disabled: boolean; onChange: (value: string) => void; allowNew?: boolean; help?: string; emptyMessage: string
}) {
  const { t } = useI18n()
  const id = useId()
  const [open, setOpen] = useState(false)
  const focusMatch = React.useRef(false)
  const { search, options, loaded, loading, notice, error, more } = sessions
  const filtered = Boolean(search.value.trim())
  const empty = loaded && !error && !notice && !options.length && !more
  const canRetry = Boolean(error || notice?.retry || (empty && !filtered))
  const status = search.query.kind === "blocked" ? null : loading ? t("settings.loadingSessions") : error || notice?.text
    || (empty ? filtered ? t("chat.noMatchingConversations") : emptyMessage
      : filtered ? t("settings.sessionMatches", { value: formatNumber(options.length) + (more ? "+" : "") }) : help)
  const trigger = () => document.getElementById(id)
  const focus = () => options.length ? trigger() : document.getElementById(`${id}-status`)
  const retryFocus = useLoadMoreFocus({
    loading, disabled, snapshot: () => true, resolve: () => canRetry ? null : focus(), onMore: sessions.retry,
  })
  const moreFocus = useLoadMoreFocus({
    loading, disabled, snapshot: () => options.length,
    resolve: before => error ? retryFocus.buttonProps.ref.current : options.length > before || !more ? focus() : null,
    onMore: () => more?.(),
  })
  const create = { value: "__new__", label: t("automation.newChatEachRun") }
  const items = !allowNew ? options : filtered ? [...options, create] : [create, ...options]
  return <div className="ns-field">
    <label htmlFor={id}>{label}</label>
    <div className="ns-toolbar">
      <ProductListSearch search={search} label={t("settings.searchSessionTitle")} placeholder={t("settings.searchSessionTitle")}
        inputProps={{ disabled, autoComplete: "off", onKeyDown: event => {
          if (event.nativeEvent.isComposing) return
          if (event.key === "Escape" && search.value) { event.preventDefault(); search.clear(); return }
          if (!["Enter", "ArrowDown"].includes(event.key)) return
          event.preventDefault()
          if (!loading && options.length) {
            focusMatch.current = filtered
            setOpen(true)
          }
        } }} />
    </div>
    <Choice id={id} label={name} open={open} onOpenChange={setOpen} describedBy={status ? `${id}-status` : undefined}
      onListFocus={event => {
        if (!focusMatch.current) return
        focusMatch.current = false
        event.currentTarget.querySelector<HTMLElement>('[role="option"]')?.focus()
      }}
      value={value || (allowNew ? create.value : "")} selectedLabel={sessions.selected?.label ?? sessions.selectedLabel ?? selectedLabel}
      disabled={disabled || !items.length} options={items} onChange={next => {
        if (items.some(item => item.value === next)) onChange(next === create.value ? "" : next)
      }} />
    {status && <p id={`${id}-status`} tabIndex={-1} role={error && !loading ? "alert" : "status"} className={error && !loading ? "ns-error" : "ns-help"}>{status}</p>}
    {(canRetry || more) && <ActionGroup align="start">
      {canRetry && <Button type="button" variant="outline" {...retryFocus.buttonProps} aria-busy={loading}>
        {t(empty ? "settings.refreshSessions" : "settings.retrySessions")}
      </Button>}
      {more && <Button type="button" variant="outline" {...moreFocus.buttonProps}>{t("settings.loadMoreSessions")}</Button>}
    </ActionGroup>}
  </div>
}
