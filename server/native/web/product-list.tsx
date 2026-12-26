import React, { useEffect, useId, useRef, useState } from "react"
import { AlertTriangle, Ban, CircleCheck, CircleHelp, LoaderCircle, OctagonAlert, RefreshCw, Search, X, type LucideIcon } from "lucide-react"
import { Button, Table, TableBody, TableCell, TableHead, TableHeader, TableRegion, TableRow, TextField } from "@/components/ui"
import { formatNumber, useI18n } from "./i18n"
import { useLoadMoreFocus } from "./use-load-more-focus"
import { remoteListSearchLimit, remoteListSearchTooLong } from "./product-list-search"
import type { ProductStatusTone, ProductStatusValue } from "./product-list-status"

export function RefreshButton({ loading, retry, onClick, children, ...props }: Pick<React.ComponentProps<typeof Button>,
  "ref" | "className" | "variant" | "size" | "disabled" | "aria-label" | "title" | "children"
> & { loading: boolean; retry?: boolean; onClick: () => void }) {
  const { t } = useI18n()
  return <Button type="button" variant="ghost" {...props} aria-disabled={props.disabled || loading} aria-busy={loading}
    aria-label={retry ? undefined : props["aria-label"]} onClick={loading ? undefined : onClick}>
    <RefreshCw size={16} aria-hidden="true" />{children && <span>{retry ? t("automation.retry") : children}</span>}
  </Button>
}

export type { ProductStatusTone, ProductStatusValue, ConnectionAccountInput, ConnectionStatusInput, ConnectionStatusKey } from "./product-list-status"
export { connectionAccountSegments, connectionStatus, credentialStatus, automationConditionTone, automationRunTone, automationStatusValue, settingsAutomationCondition } from "./product-list-status"
export type { AutomationCondition } from "./product-list-status"

const statusIcons: Record<ProductStatusTone, LucideIcon> = {
  success: CircleCheck,
  warning: AlertTriangle,
  danger: OctagonAlert,
  disabled: Ban,
  neutral: CircleHelp,
  progress: LoaderCircle,
}

/** One status presentation: semantic tone, icon and text, never colour alone. */
export function ProductStatus({ value }: { value: ProductStatusValue }) {
  const Icon = statusIcons[value.tone]
  return <span className="ns-badge ns-status" data-tone={value.tone}>
    <Icon className="ns-status-icon" aria-hidden="true" />{value.label}
  </span>
}

/** The shared row geometry for product lists. Variants stay data-driven, not per page. */
export function ProductList({ label, children }: { label: string; children: React.ReactNode }) {
  return <div className="ns-records" role="list" aria-label={label}>{children}</div>
}

export function ProductListRow({ icon: Icon, title, level = 2, href, status, tags, meta, actions, children }: {
  icon?: LucideIcon
  title: string
  level?: 2 | 3
  href?: string
  status?: ProductStatusValue
  tags?: React.ReactNode
  meta?: React.ReactNode
  actions?: React.ReactNode
  children?: React.ReactNode
}) {
  const Heading = level === 3 ? "h3" : "h2"
  return <article className="ns-record" role="listitem">
    {Icon && <Icon className="ns-record-icon" aria-hidden="true" />}
    <div className="ns-record-copy">
      <div className="ns-record-title">
        <Heading>{href ? <a className="ns-record-link" href={href}>{title}</a> : title}</Heading>
        {status && <ProductStatus value={status} />}
        {tags}
      </div>
      {meta && <p className="ns-record-meta">{meta}</p>}
      {children}
    </div>
    {actions && <div className="ns-row-actions">{actions}</div>}
  </article>
}

/** Why a product list has no rows: each reason keeps its own wording and at most one action. */
export type ProductEmptyKind = "records" | "filter" | "unavailable"

export function ProductListEmpty({ kind, title, description, action, level = 2 }: {
  kind: ProductEmptyKind
  title: string
  description?: React.ReactNode
  action?: React.ReactNode
  level?: 2 | 3
}) {
  const Heading = (level === 3 ? "h3" : "h2") as keyof React.JSX.IntrinsicElements
  return <div className="ns-empty" data-empty={kind} role={kind === "unavailable" ? "alert" : undefined}>
    <Heading>{title}</Heading>
    {description && <p>{description}</p>}
    {action}
  </div>
}

export function useListSearch(initialValue = "") {
  const [value, setValue] = useState(initialValue)
  const input = useRef<HTMLInputElement>(null)
  function clear() {
    setValue("")
    input.current?.focus()
  }
  return { value, setValue, input, clear }
}

type RemoteListSearchQuery = { kind: "ready"; term: string } | { kind: "pending" | "blocked" }
export type ListSearch = ReturnType<typeof useListSearch> & { query?: RemoteListSearchQuery }

export function useRemoteListSearch(initialValue = "") {
  const search = useListSearch(initialValue)
  const [settled, setSettled] = useState(() => {
    const term = initialValue.trim()
    return remoteListSearchTooLong(term) ? "" : term
  })
  const term = search.value.trim()
  const tooLong = remoteListSearchTooLong(term)
  useEffect(() => {
    if (tooLong || term === settled) return
    if (!term) { setSettled(""); return }
    const timer = setTimeout(() => setSettled(term), 200)
    return () => clearTimeout(timer)
  }, [term, settled, tooLong])
  // Returning to the previous word during debounce must restart its canceled request.
  const query: RemoteListSearchQuery = tooLong
    ? { kind: "blocked" }
    : term === settled
      ? { kind: "ready", term }
      : { kind: "pending" }
  return {
    ...search, query,
    clear() { search.clear(); setSettled("") },
    replace(value: string) {
      search.setValue(value)
      const next = value.trim()
      if (!remoteListSearchTooLong(next)) setSettled(next)
    },
  }
}

export function ProductListSearch({ label, placeholder, search, inputProps }: {
  label: string
  placeholder: string
  search: ListSearch
  inputProps?: Pick<React.ComponentProps<"input">, "disabled" | "onKeyDown" | "autoComplete">
}) {
  const { t } = useI18n()
  const hint = useId()
  const limitHint = useId()
  const blocked = search.query?.kind === "blocked"
  return <div className="ns-search-field" data-invalid={blocked || undefined}>
    <span id={hint} className="ns-search-hint">{placeholder}</span>
    <div className="ns-search">
      <Search size={16} aria-hidden="true" />
      <TextField onKeyDown={event => {
        if (event.nativeEvent.isComposing) return
        if (event.key === "Enter" && event.currentTarget.form) event.preventDefault()
        if (event.key === "Escape" && search.value) {
          event.preventDefault()
          event.stopPropagation()
          search.clear()
        }
      }} {...inputProps} ref={search.input} label={label} type="search" placeholder={placeholder}
        aria-describedby={blocked ? `${hint} ${limitHint}` : hint} aria-invalid={blocked || undefined}
        value={search.value} onChange={event => search.setValue(event.target.value)} />
      {search.value && <Button type="button" variant="ghost" size="icon-sm" aria-label={t("settings.clearSearch")}
        disabled={inputProps?.disabled} onClick={search.clear}><X aria-hidden="true" /></Button>}
    </div>
    {blocked && <p id={limitHint} className="ns-search-limit" role="status">
      {t("settings.searchQueryTooLong", { limit: formatNumber(remoteListSearchLimit) })}
    </p>}
  </div>
}

/** Result count for a product list. Zero belongs to the empty state, never a second line. */
export function ProductListCount({ shown, note }: { shown: number; note?: string }) {
  const { t } = useI18n()
  if (!shown) return null
  return <p className="ns-result-count">{t("automation.shown", { value: formatNumber(shown) })}{note ? ` · ${note}` : ""}</p>
}

export type ListActionRef = (id: string) => React.RefCallback<HTMLElement> | undefined

export function ProductListPages({ rows, hasMore, loading, loadingMore, error, label, loadingLabel, note, onMore, emptyFocus, children }: {
  rows: readonly { id: string }[]
  hasMore: boolean
  loading?: boolean
  loadingMore: boolean
  error?: string
  label: string
  loadingLabel: string
  note?: string
  onMore: () => void
  emptyFocus?: React.RefObject<HTMLElement | null>
  children: (actionRef: ListActionRef) => React.ReactNode
}) {
  const action = useRef<HTMLElement>(null)
  const { before: offset, buttonProps } = useLoadMoreFocus({
    loading: loadingMore, disabled: loading, snapshot: () => rows.length, onMore,
    resolve: () => action.current ?? (hasMore ? null : emptyFocus?.current ?? null),
  })
  // Duplicates update in place. The first new row follows the previous visible count.
  const next = offset === null ? undefined : rows[offset] ?? (hasMore ? undefined : rows.at(-1))
  return <>
    {children(id => id === next?.id ? node => { action.current = node } : undefined)}
    {loadingMore && offset === null && !rows.length ? <p className="ns-muted" role="status">{loadingLabel}</p>
    : (hasMore || loadingMore) && <div className="ns-list-more">
      {note && <p className="ns-muted" role="status">{note}</p>}
      {error && <p className="ns-error" role="alert">{error}</p>}
      <Button type="button" variant="outline" {...buttonProps} aria-busy={loadingMore}>{loadingMore ? loadingLabel : label}</Button>
    </div>}
  </>
}

/** One keyboard-focusable table region for product records and run history. */
export function ProductRecordTable({ label, headings, children, className = "ns-table" }: { label: string; headings: string[]; children: React.ReactNode; className?: string }) {
  return <TableRegion className={className} aria-label={label}><Table>
    <TableHeader><TableRow>{headings.map(heading => <TableHead key={heading} scope="col">{heading}</TableHead>)}</TableRow></TableHeader>
    <TableBody>{children}</TableBody>
  </Table></TableRegion>
}

export interface ProductRunRow {
  id: string
  at: React.ReactNode
  status: ProductStatusValue
  detail?: React.ReactNode
  href?: string
}

/** One run-history table for settings and product automations: same columns, tone and session link. */
export function ProductRunHistory({ label, rows, actionRef }: { label: string; rows: ProductRunRow[]; actionRef?: ListActionRef }) {
  const { t } = useI18n()
  return <ProductRecordTable label={label} className="ns-table ns-run-history" headings={[t("automation.started"), t("automation.state"), t("settings.session")]}>
    {rows.map(row => <TableRow key={row.id} ref={row.href ? undefined : actionRef?.(row.id)} tabIndex={actionRef && !row.href ? -1 : undefined}>
      <TableCell>{row.at}</TableCell>
      <TableCell><ProductStatus value={row.status} />{row.detail && <small>{row.detail}</small>}</TableCell>
      <TableCell>{row.href ? <a ref={actionRef?.(row.id)} className="ns-link" href={row.href}>{t("automation.openSession")}</a> : t("automation.noSessionAdmitted")}</TableCell>
    </TableRow>)}
  </ProductRecordTable>
}
