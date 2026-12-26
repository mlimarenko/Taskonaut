import { FilePicker } from "./file-picker"
import React, { useId, useState } from "react"
import { Download } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Button, Checkbox, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger, Input } from "@/components/ui"
import {
  importAgentGraphBundle,
  previewAgentGraphImport,
  type GraphBundleExportRequest,
  type GraphBundleImportReceipt,
  type GraphBundleImportRequest,
  type GraphBundlePreview,
  type GraphDraft,
} from "./generated/api"

type GraphExportSource = NonNullable<GraphBundleExportRequest["source"]>
type GraphImportMode = NonNullable<GraphBundleImportRequest["mode"]>
import { InterfaceError, formatNumber, useI18n } from "./i18n"
import { bundleImportBody, parseImportDocument } from "./agent-graph-editor-state"
import { downloadGraphBundle } from "./agent-graph-portable-data"
import { useMutation } from "./settings-state"
import { WorkflowErrors } from "./workflow-errors"

const MAX_IMPORT_BYTES = 16_000_000

export type GraphExportOption = {
  id: string
  name: string
  publishedRevision: number | null
  internal: boolean
  retired: boolean
  editable: boolean
}

export function GraphExportDialog({ rows, admin = false, trigger }: {
  rows: readonly GraphExportOption[]
  admin?: boolean
  trigger?: React.ReactNode
}) {
  const { t } = useI18n()
  const searchId = useId()
  const [open, setOpen] = useState(false)
  const [scope, setScope] = useState<"all" | "selected">("all")
  const [source, setSource] = useState<GraphExportSource>("published")
  const [includeDependencies, setIncludeDependencies] = useState(true)
  const [includeInternal, setIncludeInternal] = useState(false)
  const [includeArchived, setIncludeArchived] = useState(false)
  const [query, setQuery] = useState("")
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [summary, setSummary] = useState<{ exported: number; skipped: number } | null>(null)
  const mutation = useMutation()
  const busy = mutation.busy

  const exportable = rows.filter(row => row.editable
    && (admin && includeInternal ? true : !row.internal)
    && (admin && includeArchived ? true : !row.retired))
  const filtered = exportable.filter(row => {
    const q = query.trim().toLocaleLowerCase()
    return !q || `${row.name} ${row.id}`.toLocaleLowerCase().includes(q)
  })
  const chosenSet = new Set(selectedIds)
  const activeRows = scope === "all" ? exportable : exportable.filter(row => chosenSet.has(row.id))
  const draftOnlyCount = source === "published" ? activeRows.filter(row => row.publishedRevision == null).length : 0
  const canExport = !busy && activeRows.length > 0 && (source !== "published" || activeRows.length > draftOnlyCount)

  const dismiss = () => { setOpen(false); setSummary(null); mutation.reset() }
  const toggleRow = (id: string, checked: boolean) => {
    setSelectedIds(prev => checked ? (prev.includes(id) ? prev : [...prev, id]) : prev.filter(item => item !== id))
    setSummary(null)
  }
  const runExport = () => {
    if (!canExport) return
    setSummary(null)
    let result: { exported: number; skipped: number }
    void mutation.run(async () => {
      result = await downloadGraphBundle({
        graph_ids: scope === "selected" ? activeRows.map(row => row.id) : [],
        source,
        include_dependencies: includeDependencies,
        include_internal: admin && includeInternal,
        include_archived: admin && includeArchived,
      })
    }, () => {
      if (result.skipped > 0) setSummary(result)
      else dismiss()
    })
  }

  return <Dialog open={open} onOpenChange={next => { if (busy) return; if (next) { setOpen(true); setSummary(null); mutation.reset() } else dismiss() }}>
    <DialogTrigger asChild>{trigger ?? <Button variant="outline"><Download />{t("graphs.exportShort")}</Button>}</DialogTrigger>
    <DialogContent className="native-settings-dialog agent-graph-bundle-dialog" data-slot="dialog-content"
      aria-busy={busy} closeLabel={t("common.close")}>
      <DialogHeader data-slot="dialog-header">
        <DialogTitle>{t("graphs.exportTitle")}</DialogTitle>
        <DialogDescription>{t("graphs.exportDescription")}</DialogDescription>
      </DialogHeader>
      <div className="agent-graph-bundle-body">
      <div className="agent-graph-bundle-options">
        <div className="ns-field">
          <label htmlFor={`${searchId}-scope`}>{t("graphs.exportScope")}</label>
          <Select value={scope} disabled={busy} onValueChange={value => { setScope(value as "all" | "selected"); setSummary(null) }}>
            <SelectTrigger id={`${searchId}-scope`}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="all">{t("graphs.exportScopeAll", { count: exportable.length })}</SelectItem>
              <SelectItem value="selected">{t("graphs.exportScopeSelected", { count: activeRows.length })}</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="ns-field">
          <label htmlFor={`${searchId}-source`}>{t("graphs.exportSource")}</label>
          <Select value={source} disabled={busy} onValueChange={value => { setSource(value as GraphExportSource); setSummary(null) }}>
            <SelectTrigger id={`${searchId}-source`}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="published">{t("graphs.exportSourcePublished")}</SelectItem>
              <SelectItem value="latest">{t("graphs.exportSourceLatest")}</SelectItem>
              <SelectItem value="draft">{t("graphs.exportSourceDraft")}</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>
      <div className="agent-graph-bundle-checks">
        <label className="agent-graph-bundle-check">
          <Checkbox checked={includeDependencies} disabled={busy} onChange={event => setIncludeDependencies(event.target.checked)} />
          <span>{t("graphs.exportIncludeDependencies")}</span>
        </label>
        {admin && <>
          <label className="agent-graph-bundle-check">
            <Checkbox checked={includeInternal} disabled={busy} onChange={event => setIncludeInternal(event.target.checked)} />
            <span>{t("graphs.exportIncludeInternal")}</span>
          </label>
          <label className="agent-graph-bundle-check">
            <Checkbox checked={includeArchived} disabled={busy} onChange={event => setIncludeArchived(event.target.checked)} />
            <span>{t("graphs.exportIncludeArchived")}</span>
          </label>
        </>}
      </div>
      {scope === "selected" && <div className="agent-graph-bundle-picker">
        <div className="agent-graph-bundle-picker-bar">
          <Input id={searchId} value={query} disabled={busy} placeholder={t("graphs.searchPlaceholder")}
            aria-label={t("graphs.searchGraphs")} onChange={event => setQuery(event.target.value)} />
          <Button type="button" variant="ghost" size="sm" disabled={busy}
            onClick={() => setSelectedIds(filtered.map(row => row.id))}>{t("graphs.selectAll")}</Button>
          <Button type="button" variant="ghost" size="sm" disabled={busy}
            onClick={() => setSelectedIds([])}>{t("graphs.clearSelection")}</Button>
        </div>
        <div className="agent-graph-bundle-list" role="region" aria-label={t("shell.processes")} tabIndex={0}>
          {filtered.length ? filtered.map(row => <label key={row.id} className="agent-graph-bundle-row">
            <Checkbox checked={chosenSet.has(row.id)} disabled={busy} onChange={event => toggleRow(row.id, event.target.checked)} />
            <span className="agent-graph-bundle-row-name">
              <span>{row.name}</span>
              <small>{row.id}</small>
            </span>
            <Badge variant="outline">{row.publishedRevision != null ? `r${formatNumber(row.publishedRevision)}` : t("graphs.statusDraft")}</Badge>
          </label>) : <p className="ns-muted">{t("graphs.noMatches")}</p>}
        </div>
      </div>}
      {draftOnlyCount > 0 && <p className="ns-muted" role="status">
        {t("graphs.exportDraftsSkipped", { count: draftOnlyCount })}
      </p>}
      {summary && <p className="agent-graph-bundle-summary" role="status">
        {t("graphs.exportSummary", { exported: formatNumber(summary.exported), skipped: formatNumber(summary.skipped) })}
      </p>}
      <WorkflowErrors error={mutation.reason} />
      </div>
      <DialogFooter>
        <Button variant="outline" disabled={busy} onClick={dismiss}>{summary ? t("common.close") : t("editor.cancel")}</Button>
        <Button disabled={!canExport} onClick={runExport}>
          <Download />{t("graphs.exportDownload", { count: activeRows.length - draftOnlyCount })}
        </Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
}

export function GraphImportDialog({ drafts: _drafts, onImported, trigger }: {
  drafts: GraphDraft[]
  onImported: (draft: GraphDraft | null, asCopy: boolean) => void
  trigger?: React.ReactNode
}) {
  const { t } = useI18n()
  const id = useId()
  const [open, setOpen] = useState(false)
  const [raw, setRaw] = useState<string | null>(null)
  const [filename, setFilename] = useState("")
  const [mode, setMode] = useState<GraphImportMode>("upsert")
  const [publish, setPublish] = useState(false)
  const [preview, setPreview] = useState<GraphBundlePreview | null>(null)
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [receipt, setReceipt] = useState<GraphBundleImportReceipt | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [reading, setReading] = useState(false)
  const mutation = useMutation()
  const busy = mutation.busy || reading

  const resetState = () => {
    setRaw(null); setFilename(""); setMode("upsert"); setPublish(false)
    setPreview(null); setSelectedIds([]); setReceipt(null); setError(null)
    mutation.reset()
  }
  const dismiss = () => { setOpen(false); resetState() }

  const runPreview = (content: string, nextMode: GraphImportMode, keepSelection?: readonly string[]) => {
    setPreview(null); setReceipt(null); setError(null)
    const options = { mode: nextMode, publish: false, selected_graph_ids: [], expected_versions: {} }
    let nextPreview: GraphBundlePreview
    void mutation.run(async () => {
      nextPreview = (await previewAgentGraphImport({
        body: { document: parseImportDocument(content), ...options },
        bodySerializer: () => bundleImportBody(content, options),
      })).data
    }, () => {
      setPreview(nextPreview)
      const actionable = nextPreview.items.filter(item => item.action !== "skip" && item.action !== "error").map(item => item.graph_id)
      if (keepSelection) {
        const available = new Set(nextPreview.items.map(item => item.graph_id))
        setSelectedIds(keepSelection.filter(gid => available.has(gid)))
      } else {
        setSelectedIds(actionable)
      }
    })
  }

  const chosenSet = new Set(selectedIds)
  const actionableSelected = preview
    ? preview.items.filter(item => chosenSet.has(item.graph_id) && item.action !== "skip" && item.action !== "error")
    : []

  const applyImport = () => {
    if (!raw || !preview || !actionableSelected.length || busy) return
    const expected_versions: Record<string, number> = {}
    for (const item of actionableSelected) {
      expected_versions[item.graph_id] = item.existing_version ?? 0
    }
    const options = {
      mode,
      publish,
      selected_graph_ids: actionableSelected.map(item => item.graph_id),
      expected_versions,
    }
    let result: GraphBundleImportReceipt
    void mutation.run(async () => {
      result = (await importAgentGraphBundle({
        body: { document: parseImportDocument(raw), ...options },
        bodySerializer: () => bundleImportBody(raw, options),
      })).data
    }, () => {
      setReceipt(result)
      onImported(null, mode === "copy")
    })
  }

  const actionLabel = (action: string) => ({
    create: t("graphs.importActionCreate"),
    update: t("graphs.importActionUpdate"),
    copy: t("graphs.importActionCopy"),
    skip: t("graphs.importActionSkip"),
    error: t("graphs.importActionError"),
    created: t("graphs.importStatusCreated"),
    updated: t("graphs.importStatusUpdated"),
    copied: t("graphs.importStatusCopied"),
    skipped: t("graphs.importActionSkip"),
    failed: t("graphs.importActionError"),
  } as Record<string, string>)[action] ?? action

  return <Dialog open={open} onOpenChange={next => { if (busy) return; if (next) setOpen(true); else dismiss() }}>
    <DialogTrigger asChild>{trigger ?? <Button variant="outline">{t("editor.import")}</Button>}</DialogTrigger>
    <DialogContent className="native-settings-dialog agent-graph-bundle-dialog" data-slot="dialog-content"
      aria-busy={busy} closeLabel={t("common.close")}>
      <DialogHeader data-slot="dialog-header">
        <DialogTitle>{t("editor.import")}</DialogTitle>
        <DialogDescription>{t("graphs.importDescription")}</DialogDescription>
      </DialogHeader>
      <div className="agent-graph-bundle-body">
      <div className="ns-field">
        <FilePicker id={id} label={t("graphs.importFile")} accept=".json,application/json" disabled={busy} onChange={event => {
          const selected = event.target.files?.[0]
          if (!selected) return
          setRaw(null); setPreview(null); setReceipt(null); setError(null); setSelectedIds([]); mutation.reset()
          if (selected.size > MAX_IMPORT_BYTES) { setError(new InterfaceError("graphs.bundleTooLarge")); return }
          setReading(true); setFilename(selected.name)
          void selected.arrayBuffer().then(bytes => {
            const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes)
            parseImportDocument(text)
            setRaw(text)
            runPreview(text, mode)
          }).catch(reason => setError(reason instanceof InterfaceError ? reason : new InterfaceError("editor.invalidFile")))
            .finally(() => setReading(false))
        }} />
      </div>
      {raw && <div className="agent-graph-bundle-options">
        <div className="ns-field">
          <label htmlFor={`${id}-mode`}>{t("graphs.importMode")}</label>
          <Select value={mode} disabled={busy} onValueChange={value => {
            const nextMode = value as GraphImportMode
            setMode(nextMode)
            runPreview(raw, nextMode)
          }}>
            <SelectTrigger id={`${id}-mode`}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="upsert">{t("graphs.importModeUpsert")}</SelectItem>
              <SelectItem value="create">{t("graphs.importModeCreate")}</SelectItem>
              <SelectItem value="update">{t("graphs.importModeUpdate")}</SelectItem>
              <SelectItem value="copy">{t("graphs.importModeCopy")}</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <label className="agent-graph-bundle-check agent-graph-bundle-check-aligned">
          <Checkbox checked={publish} disabled={busy} onChange={event => setPublish(event.target.checked)} />
          <span>{t("graphs.importPublish")}</span>
        </label>
      </div>}
      {preview && !receipt && <div className="agent-graph-bundle-picker">
        <p className="agent-graph-bundle-summary" role="status">
          {t("graphs.importPreviewSummary", {
            file: filename || t("graphs.importFormatBundle"),
            selected: formatNumber(actionableSelected.length),
            create: formatNumber(preview.create_count),
            update: formatNumber(preview.update_count),
            copy: formatNumber(preview.copy_count),
            skip: formatNumber(preview.skip_count),
            error: formatNumber(preview.error_count),
          })}
        </p>
        <div className="agent-graph-bundle-list" role="region" aria-label={t("graphs.importPreviewTitle")} tabIndex={0}>
          {preview.items.map(item => {
            const disabledItem = busy || item.action === "skip" || item.action === "error"
            return <label key={item.graph_id} className="agent-graph-bundle-row">
              <Checkbox checked={chosenSet.has(item.graph_id) && item.action !== "skip" && item.action !== "error"}
                disabled={disabledItem}
                onChange={event => setSelectedIds(prev => event.target.checked
                  ? (prev.includes(item.graph_id) ? prev : [...prev, item.graph_id])
                  : prev.filter(gid => gid !== item.graph_id))} />
              <span className="agent-graph-bundle-row-name">
                <span>{item.name}</span>
                <small>{item.graph_id}{item.revision != null ? ` · r${formatNumber(item.revision)}` : ""}{item.dependency ? ` · ${t("graphs.importDependency")}` : ""}</small>
                {item.error && <small className="error">{item.error}</small>}
              </span>
              <Badge variant={item.action === "error" ? "destructive" : "outline"}>{actionLabel(item.action)}</Badge>
            </label>
          })}
        </div>
      </div>}
      {receipt && <div className="agent-graph-bundle-picker">
        <p className="agent-graph-bundle-summary" role="status">
          {t("graphs.importReceiptSummary", {
            created: formatNumber(receipt.created_count),
            updated: formatNumber(receipt.updated_count),
            copied: formatNumber(receipt.copied_count),
            published: formatNumber(receipt.published_count),
            skipped: formatNumber(receipt.skipped_count),
            failed: formatNumber(receipt.failed_count),
          })}
        </p>
        <div className="agent-graph-bundle-list" role="region" aria-label={t("graphs.importReceiptTitle")} tabIndex={0}>
          {receipt.items.map(item => <div key={`${item.graph_id}:${item.target_graph_id}`} className="agent-graph-bundle-row">
            <span className="agent-graph-bundle-row-name">
              <span>{item.name}</span>
              <small>{item.target_graph_id}{item.version != null ? ` · v${formatNumber(item.version)}` : ""}{item.published_revision != null ? ` · r${formatNumber(item.published_revision)}` : ""}</small>
              {item.error && <small className="error">{item.error}</small>}
            </span>
            <Badge variant={item.status === "failed" ? "destructive" : "outline"}>{actionLabel(item.status)}</Badge>
          </div>)}
        </div>
      </div>}
      <WorkflowErrors error={error || mutation.reason} />
      </div>
      <DialogFooter>
        <Button variant="outline" disabled={busy} onClick={dismiss}>{receipt ? t("common.close") : t("editor.cancel")}</Button>
        {!receipt && raw && <Button variant="outline" disabled={busy} onClick={() => runPreview(raw, mode, selectedIds)}>
          {t("graphs.importRefreshPreview")}
        </Button>}
        {!receipt && <Button disabled={!raw || !actionableSelected.length || busy} onClick={applyImport}>
          {t("graphs.importApply", { count: actionableSelected.length })}
        </Button>}
      </DialogFooter>
    </DialogContent>
  </Dialog>
}
