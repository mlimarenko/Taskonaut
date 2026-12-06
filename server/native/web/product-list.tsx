import React from "react"
import { AlertTriangle, Ban, CircleCheck, CircleHelp, LoaderCircle, OctagonAlert, type LucideIcon } from "lucide-react"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRegion, TableRow } from "@piping-space/ui"
import { formatNumber, useI18n } from "./i18n"
import type { ProductStatusTone, ProductStatusValue } from "./product-list-status"
import "./product-list.css"

export type { ProductStatusTone, ProductStatusValue, ConnectionStatusInput, ConnectionStatusKey } from "./product-list-status"
export { connectionStatus, credentialStatus, automationConditionTone, automationRunTone, automationStatusValue, settingsAutomationCondition } from "./product-list-status"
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

export function ProductListRow({ icon: Icon, title, href, status, tags, meta, actions, children }: {
  icon?: LucideIcon
  title: string
  href?: string
  status?: ProductStatusValue
  tags?: React.ReactNode
  meta?: React.ReactNode
  actions?: React.ReactNode
  children?: React.ReactNode
}) {
  return <article className="ns-record" role="listitem">
    {Icon && <Icon className="ns-record-icon" aria-hidden="true" />}
    <div className="ns-record-copy">
      <div className="ns-record-title">
        <h2>{href ? <a className="ns-record-link" href={href}>{title}</a> : title}</h2>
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

/** Result count for a product list. Zero belongs to the empty state, never a second line. */
export function ProductListCount({ shown, note }: { shown: number; note?: string }) {
  const { t } = useI18n()
  if (!shown) return null
  return <p className="ns-result-count">{t("automation.shown", { value: formatNumber(shown) })}{note ? ` · ${note}` : ""}</p>
}

/** One keyboard-focusable table region for product records and run history. */
export function ProductRecordTable({ label, headings, children, className = "ns-table" }: { label: string; headings: string[]; children: React.ReactNode; className?: string }) {
  return <TableRegion className={className} aria-label={label}><Table>
    <TableHeader><TableRow>{headings.map(heading => <TableHead key={heading} scope="col">{heading}</TableHead>)}</TableRow></TableHeader>
    <TableBody>{children}</TableBody>
  </Table></TableRegion>
}

export interface ProductRunRow {
  key: string
  at: React.ReactNode
  status: ProductStatusValue
  detail?: React.ReactNode
  href?: string
}

/** One run-history table for settings and product automations: same columns, tone and session link. */
export function ProductRunHistory({ label, rows }: { label: string; rows: ProductRunRow[] }) {
  const { t } = useI18n()
  return <ProductRecordTable label={label} className="ns-table ns-run-history" headings={[t("automation.started"), t("automation.state"), t("settings.session")]}>
    {rows.map(row => <TableRow key={row.key}>
      <TableCell>{row.at}</TableCell>
      <TableCell><ProductStatus value={row.status} />{row.detail && <small>{row.detail}</small>}</TableCell>
      <TableCell>{row.href ? <a className="ns-link" href={row.href}>{t("automation.openSession")}</a> : t("automation.noSessionAdmitted")}</TableCell>
    </TableRow>)}
  </ProductRecordTable>
}
