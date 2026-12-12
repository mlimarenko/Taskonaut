import { useEffect, useEffectEvent, useRef, useState, type RefObject } from "react"
import { DocumentMarkdown } from "./document-markdown"
import { Download, ExternalLink, FileCode2, FileImage, FileText, Film, Globe, Music, Plus, RefreshCw, Search, X } from "lucide-react"
import { ActionGroup, Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, Input } from "@/components/ui"
import { Notice } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { ApiError } from "./api"
import { definitiveReadDenial } from "./conversation-read-state"
import { pollVisible } from "./polling"
import { attachSessionLink, getSessionDelivery, getWorkspace, removeSessionLink, type Deliverable, type SessionDelivery, type SessionWorkspace } from "./generated/api"
import { getSessionFilePreview, type SessionFilePreview } from "./generated/api"
import { AttachButton, uploadAttachment } from "./attachments"
import { attachmentError } from "./attachment-files"
import type { OutputResource } from "./workspace-types"
import { externalUrl, type OpenFile } from "./file-links"
import { OutputOriginBar } from "./output-origin"
import { useI18n, formatNumber, localizedError, InterfaceError } from "./i18n"
import "./output.css"

export type { OutputResource } from "./workspace-types"

function sizeLabel(size?: number) {
  if (size === undefined || !Number.isFinite(size) || size < 0) return ""
  return size < 1024 ? `${formatNumber(size)} B` : size < 1024 ** 2 ? `${formatNumber(size / 1024, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} KB` : `${formatNumber(size / 1024 ** 2, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} MB`
}
function ResourceIcon({ kind, media }: { kind: OutputResource["kind"]; media?: string }) {
  if (kind === "link") return <Globe size={18} />
  if (media?.startsWith("image/")) return <FileImage size={18} />
  if (media?.startsWith("video/")) return <Film size={18} />
  if (media?.startsWith("audio/")) return <Music size={18} />
  return <FileText size={18} />
}
type OutputPanelProps = { sessionId: string; resource: OutputResource; active?: boolean; onOpenFile?: OpenFile; onName?: (name: string) => void; onOpenStep?: (turnId: string, ordinal: number) => void }
export function OutputPanel({ sessionId, resource, active = true, onOpenFile, onName, onOpenStep }: OutputPanelProps) {
  return resource.kind === "link"
    ? <ExternalPreview key={`${sessionId}:${resource.url}`} resource={resource} active={active} />
    : <FilePreview key={`${sessionId}:${resource.kind}:${resource.id}`} sessionId={sessionId} resource={resource} active={active} onOpenFile={onOpenFile} onName={onName} onOpenStep={onOpenStep} />
}

function ExternalPreview({ resource, active }: { resource: OutputResource; active: boolean }) {
  const { t } = useI18n()
  const heading = useRef<HTMLHeadingElement>(null)
  const url = externalUrl(resource.url)
  useEffect(() => { if (active) heading.current?.focus() }, [])
  if (!active) return null
  return <section className="output-view" aria-label={t("workspace.outputPreview")}>
    <header className="output-header">
      <div className="output-title"><Globe size={18} aria-hidden="true" /><h1 ref={heading} tabIndex={-1}>{resource.name || t("workspace.externalLink")}</h1></div>
      <div className="output-bar">
        <div className="output-meta"><span>{t("workspace.externalLink")}</span></div>
      </div>
    </header>
    <div className="output-body">
      {!url ? <Notice error>{t("workspace.invalidExternalLink")}</Notice> : <div className="output-external">
        <h2 className="output-host">{new URL(url).hostname}</h2>
        <p className="output-muted">{t("workspace.noInlinePreview")}</p>
        <p className="output-url">{url}</p>
        <Button size="sm" variant="outline" asChild><a href={url} target="_blank" rel="noopener noreferrer"><ExternalLink size={15} />{t("workspace.openNewTab")}</a></Button>
      </div>}
    </div>
  </section>
}

function FilePreview({ sessionId, resource, active, onOpenFile, onName, onOpenStep }: OutputPanelProps & { active: boolean }) {
  const { t } = useI18n()
  const [preview, setPreview] = useState<SessionFilePreview | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [mediaError, setMediaError] = useState(false)
  const [loading, setLoading] = useState(true)
  const [source, setSource] = useState(false)
  const [revision, setRevision] = useState(0)
  const heading = useRef<HTMLHeadingElement>(null)
  const nameCallback = useRef(onName)
  nameCallback.current = onName
  const path = resource.id
    ? `/sessions/${encodeURIComponent(sessionId)}/file-preview/${resource.kind}/${encodeURIComponent(resource.id)}`
    : null
  // Derive all file URLs from the scoped ID. Never load resource.url as media.
  const contentUrl = path ? `/api${path}/content` : undefined
  const downloadUrl = resource.id ? resource.kind === "artifact" ? `/api/files/${encodeURIComponent(resource.id)}` : `/api${path}/download` : undefined
  useEffect(() => { if (active) heading.current?.focus() }, [])
  useEffect(() => {
    if (!active) { setPreview(null); setError(""); setLoading(false); return }
    const { id, kind } = resource
    if (!path || !id || kind === "link") { setLoading(false); setError(new InterfaceError("workspace.missingFileId")); return }
    const controller = new AbortController()
    setLoading(true); setError(""); setMediaError(false)
    void getSessionFilePreview({ path: { session_id: sessionId, kind, resource_id: id }, signal: controller.signal }).then(({ data: value }) => {
      if (!controller.signal.aborted) { setPreview(value); setLoading(false); nameCallback.current?.(value.name) }
    }, reason => {
      if (controller.signal.aborted) return
      if (heading.current?.closest("header")?.contains(document.activeElement)) heading.current.focus()
      nameCallback.current?.(t("workspace.outputPreview"))
      setPreview(null); setError(reason); setLoading(false)
    })
    return () => controller.abort()
  }, [path, revision, active])
  if (!active) return null
  const name = preview?.name || t("workspace.outputPreview")
  const refresh = () => { if (path && !loading) setRevision(value => value + 1) }
  const text = preview?.text
  const size = sizeLabel(preview?.size)
  return <section className="output-view" aria-label={t("workspace.outputPreview")}>
    <header className="output-header">
      <div className="output-title"><ResourceIcon kind={resource.kind} media={preview?.media_type} /><h1 ref={heading} tabIndex={-1}>{name}</h1></div>
      {preview && <OutputOriginBar resource={resource} onOpenStep={onOpenStep} />}
      {preview && <div className="output-bar">
        <div className="output-meta">
          {size && <span>{size}</span>}
          {preview.media_type && <span>{preview.media_type}</span>}
          {preview.language && <span className="output-language"><FileCode2 size={12} aria-hidden="true" />{preview.language}</span>}
        </div>
        <ActionGroup className="output-actions" align="end">
          {downloadUrl && <Button size="sm" variant="ghost" asChild><a href={downloadUrl} download={name} aria-label={t("workspace.downloadOriginal")} title={t("workspace.downloadOriginal")}><Download size={15} />{t("workspace.downloadOriginal")}</a></Button>}
          {path && <Button size="sm" variant="ghost" aria-label={t("workspace.refresh")} title={t("workspace.refresh")} aria-disabled={loading} onClick={refresh}><RefreshCw size={15} />{t("workspace.refresh")}</Button>}
        </ActionGroup>
      </div>}
    </header>
    <div className="output-body">
      {loading && <p className="output-muted" role="status">{t("workspace.loadingPreview")}</p>}
      {Boolean(error) && <Notice error returnFocus={heading}>{localizedError(error)}{path && <Button size="sm" variant="outline" onClick={refresh}>{t("workspace.retry")}</Button>}</Notice>}
      {preview && !loading && <>
        {preview.notice && <Notice>{preview.notice}</Notice>}
        {preview.truncated && <Notice>{t("workspace.partialPreview", { size: formatNumber(Math.round(preview.text_byte_limit / 1024)), lines: formatNumber(preview.text_line_limit) })}</Notice>}
        {preview.preview_kind === "markdown" && <div className="output-switch" role="group" aria-label={t("workspace.markdownDisplay")}>
          <Button variant="ghost" size="xs" aria-pressed={!source} onClick={() => setSource(false)}>{t("workspace.preview")}</Button>
          <Button variant="ghost" size="xs" aria-pressed={source} onClick={() => setSource(true)}>{t("workspace.source")}</Button>
        </div>}
        {text !== null && text !== undefined && (text.length === 0 ? <p className="output-muted">{t("workspace.fileEmpty")}</p>
          : preview.preview_kind === "markdown" && !source ? <DocumentMarkdown text={text} scope={{ sessionId, onOpenFile }} />
            : <pre className="output-source" tabIndex={0} aria-label={t("workspace.fileSource")}><code>{text}</code></pre>)}
        {preview.preview_kind === "image" && <img className="output-image" src={contentUrl} alt={name} onError={() => setMediaError(true)} />}
        {preview.preview_kind === "video" && <MediaPreview kind="video" url={contentUrl} name={name} onError={() => setMediaError(true)} />}
        {preview.preview_kind === "audio" && <MediaPreview kind="audio" url={contentUrl} name={name} onError={() => setMediaError(true)} />}
        {mediaError && <Notice error>{t("workspace.mediaError")}</Notice>}
        {["pdf", "unsupported"].includes(preview.preview_kind) && <div className="output-unavailable"><FileText size={32} aria-hidden="true" /><p className="output-muted">{t("workspace.downloadAvailable")}</p></div>}
      </>}
    </div>
  </section>
}

function MediaPreview({ kind, url, name, onError }: { kind: "video" | "audio"; url?: string; name: string; onError: () => void }) {
  const media = useRef<HTMLMediaElement | null>(null)
  useEffect(() => {
    const element = media.current
    return () => {
      // Hidden/unmounted tabs must not keep playing or buffering in the background.
      element?.pause()
      element?.removeAttribute("src")
      element?.load()
    }
  }, [url, kind])
  return kind === "video"
    ? <video ref={node => { media.current = node }} className="output-video" src={url} controls playsInline preload="metadata" aria-label={name} onError={onError} />
    : <audio ref={node => { media.current = node }} className="output-audio" src={url} controls preload="metadata" aria-label={name} onError={onError} />
}

type FilesProps = {
  sessionId: string; onOpen: (resource: OutputResource) => void; active: boolean
  denial: unknown; onAccess: (error?: unknown) => void; heading: RefObject<HTMLHeadingElement | null>
}
type FilesRead = { data?: SessionWorkspace; delivery?: SessionDelivery; error?: unknown; deliveryError?: unknown }
export function FilesPanel(props: FilesProps) {
  return <Files key={props.sessionId} {...props} />
}
function Files({ sessionId, onOpen, active, denial, onAccess, heading }: FilesProps) {
  const { t } = useI18n()
  const [read, setRead] = useState<FilesRead>({})
  const denied = Boolean(denial)
  const { data, delivery, error, deliveryError } = active && !denied ? read : {}
  const accessBlocked = useEffectEvent(() => denied)
  const [loading, setLoading] = useState(true)
  const [search, setSearch] = useState("")
  const [revision, setRevision] = useState(0)
  const [retrying, setRetrying] = useState(false)
  const paused = denied && !retrying
  const reportAccess = useEffectEvent((reason?: unknown) => {
    if (paused) return
    setRetrying(false)
    onAccess(reason)
  })
  const [sourceOpen, setSourceOpen] = useState(false)
  const [actionError, setActionError] = useState<unknown>(null)
  const [notice, setNotice] = useState<"workspace.sourceRemoved" | "workspace.sourceAdded" | null>(null)
  const [fileStatus, setFileStatus] = useState<"uploading" | "saved" | null>(null)
  const [fileError, setFileError] = useState<ApiError | InterfaceError | null>(null)
  const [removing, setRemoving] = useState(false)
  const pendingRemoval = useRef(false)
  const access = useRef(0)
  const mounted = useRef(true)
  const searchInput = useRef<HTMLInputElement>(null)
  const addButton = useRef<HTMLButtonElement>(null)
  const upload = useRef<AbortController | null>(null)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; upload.current?.abort() }
  }, [])
  useEffect(() => {
    if (!denial) return
    ++access.current
    setSearch(""); setActionError(null); setNotice(null)
    setFileError(null); setFileStatus(upload.current ? "uploading" : null)
  }, [denial])
  useEffect(() => {
    if (!active || paused) {
      setRead({}); setLoading(false); setSourceOpen(false); setRetrying(false)
      return
    }
    return pollVisible(async signal => {
      setLoading(true)
      const path = { session_id: sessionId }
      const { data } = await getWorkspace({ path, signal })
      if (signal.aborted) return
      // Only a complete pair can restore access after either read was denied.
      if (!accessBlocked()) setRead(previous => previous.data || previous.error ? previous : { data })
      try {
        const { data: delivery } = await getSessionDelivery({ path, signal })
        if (signal.aborted) return
        if (accessBlocked()) reportAccess()
        setRead({ data, delivery })
      } catch (deliveryError) {
        if (signal.aborted) return
        if (accessBlocked() || definitiveReadDenial(deliveryError)) throw deliveryError
        setRead({ data, deliveryError })
      }
      setLoading(false)
    }, () => 8000, error => {
      setLoading(false)
      if (!accessBlocked() && !definitiveReadDenial(error)) {
        setRead(previous => ({ data: previous.data, delivery: previous.delivery, error }))
        return
      }
      reportAccess(error)
      return false
    })
  }, [sessionId, revision, active, paused])
  const refresh = () => {
    if (loading) return
    if (denied) setRetrying(true)
    else setRevision(value => value + 1)
  }
  const outputs: OutputResource[] = data ? [
    ...data.files.map(file => ({ ...file, kind: "artifact" as const, origin: { kind: "unknown" as const } })),
    ...data.links.filter(link => link.kind === "output").map(link => ({
      kind: "link" as const, id: link.id ?? undefined, name: link.title || link.url, url: link.url,
    })),
  ] : []
  const sources: OutputResource[] = data ? [
    ...data.sources.map(file => ({ ...file, kind: "upload" as const, origin: { kind: "user-attachment" as const } })),
    ...data.links.filter(link => link.kind === "source").map(link => ({
      kind: "link" as const, id: link.id ?? undefined, name: link.title || link.url, url: link.url,
    })),
  ] : []
  const matching = (items: OutputResource[]) => items.filter(item => `${item.name} ${item.kind === "link" ? item.url : ""}`.toLocaleLowerCase().includes(search.toLocaleLowerCase()))
  const filteredOutputs = matching(outputs), filteredSources = matching(sources)
  async function saveFile([file]: File[]) {
    if (!file || !active || !data?.can_upload || upload.current) return
    setFileError(null); setFileStatus(null)
    const invalid = attachmentError([file], 0)
    if (invalid) { setFileError(invalid); return }
    const controller = new AbortController()
    upload.current = controller
    const version = access.current
    setFileStatus("uploading")
    try {
      await uploadAttachment(file, controller.signal, sessionId)
      if (controller.signal.aborted || version !== access.current) return
      setSearch(""); setFileStatus("saved"); setRevision(value => value + 1)
    } catch (reason) {
      if (controller.signal.aborted || version !== access.current) return
      setFileStatus(null)
      if (reason instanceof ApiError && reason.kind === "http" && reason.status < 500) {
        setFileError(reason)
        if (definitiveReadDenial(reason)) setRevision(value => value + 1)
      } else {
        setSearch("")
        setFileError(new InterfaceError("workspace.fileSaveUnconfirmed"))
        setRevision(value => value + 1)
      }
    } finally {
      upload.current = null
      if (mounted.current && version !== access.current) setFileStatus(null)
    }
  }
  async function removeSource(resource: OutputResource, trigger: HTMLButtonElement) {
    if (!active || pendingRemoval.current || !resource.id) return
    pendingRemoval.current = true
    const version = access.current
    // The trigger is disabled during deletion and may disappear on refresh.
    if (trigger.ownerDocument.activeElement === trigger) searchInput.current?.focus()
    setRemoving(true); setActionError(""); setNotice(null)
    try {
      await removeSessionLink({ path: { session_id: sessionId, link_id: resource.id } })
      if (mounted.current && version === access.current) { setRevision(value => value + 1); setNotice("workspace.sourceRemoved") }
    } catch (reason) {
      if (mounted.current && version === access.current) setActionError(reason)
    } finally {
      pendingRemoval.current = false
      if (mounted.current) setRemoving(false)
    }
  }
  function items(resources: OutputResource[], sourceGroup = false) {
    return <div className="files-list">{resources.map(resource => {
      const removable = sourceGroup && resource.kind === "link" && resource.id
        && data?.links.some(link => link.id === resource.id && link.kind === "source" && link.can_remove)
      return <div className="files-resource-row" key={`${resource.kind}:${resource.id ?? resource.url}`}>
        <Button type="button" variant="ghost" className="files-item" onClick={() => onOpen(resource)}>
          <ResourceIcon kind={resource.kind} media={resource.media_type} />
          <span><strong>{resource.name}</strong><small>{resource.kind === "link" ? sourceGroup ? t("workspace.sourceLink") : t("workspace.externalLink") : resource.kind === "upload" ? t("workspace.attachedFile") : t("workspace.savedFile")}{resource.size !== undefined ? ` · ${sizeLabel(resource.size)}` : ""}</small></span>
        </Button>
        {removable && <Button type="button" size="icon-sm" variant="ghost" disabled={removing} aria-label={t("workspace.removeSource", { name: resource.name })} onClick={event => void removeSource(resource, event.currentTarget)}><X size={14} /></Button>}
      </div>
    })}</div>
  }
  return <section className="files-view" aria-label={t("workspace.filesSources")}>
    <header className="files-header">
      <h2 ref={heading} tabIndex={-1}>{t("workspace.filesSources")}</h2>
      {active && !denied && <Button size="icon-sm" variant="ghost" aria-label={t("workspace.refreshFiles")} aria-disabled={loading} onClick={refresh}><RefreshCw size={16} /></Button>}
    </header>
    {active && !denied && <div className="files-search"><Search size={16} aria-hidden="true" /><Input ref={searchInput} type="search" aria-label={t("workspace.findFile")} placeholder={t("workspace.findFilePlaceholder")} value={search} onChange={event => setSearch(event.target.value)} /></div>}
    {active && Boolean(denial || error || deliveryError) && <Notice error returnFocus={heading}>
      {deliveryError ? `${t("delivery.title")}: ${localizedError(deliveryError)}` : localizedError(denial || error)}
      {Boolean(error && data) && <span>{t("graphRun.panelStale")}</span>}
      <Button size="sm" variant="outline" aria-disabled={loading} onClick={refresh}>{t("workspace.retry")}</Button>
    </Notice>}
    {active && !data && loading && <p className="output-muted" role="status">{t("workspace.loadingFiles")}</p>}
    {active && !data && fileStatus === "uploading" && <p className="output-muted" role="status">{t("chat.uploading")}</p>}
    {data && <>
      {Boolean(actionError) && <Notice error returnFocus={addButton}>{localizedError(actionError)}<Button size="sm" variant="ghost" onClick={() => setActionError("")}>{t("workspace.dismiss")}</Button></Notice>}
      {notice && <p className="output-muted" role="status">{t(notice)}</p>}
      {search && !filteredOutputs.length && !filteredSources.length && <div className="files-empty"><p className="output-muted">{t("workspace.noMatchingFiles")}</p><Button size="sm" variant="ghost" onClick={() => { setSearch(""); searchInput.current?.focus() }}>{t("workspace.clearSearch")}</Button></div>}
      {delivery && <DeliverySection delivery={delivery} />}
      <section className="files-group" aria-label={t("workspace.outputs")}>
        <div className="files-group-heading"><h3>{t("workspace.outputs")}</h3><span>{formatNumber(filteredOutputs.length)}</span></div>
        {items(filteredOutputs)}
        {!outputs.length && <p className="output-muted">{t("workspace.outputsEmpty")}</p>}
      </section>
      <section className="files-group" aria-label={t("workspace.sources")}>
        <div className="files-group-heading"><h3>{t("workspace.sources")}</h3><span>{formatNumber(filteredSources.length)}</span></div>
        <ActionGroup className="files-source-actions">
          {data.can_upload && <AttachButton label={t("workspace.addSourceFile")} multiple={false} busy={fileStatus === "uploading"} add={saveFile} />}
          <Button ref={addButton} type="button" size="sm" variant="ghost" disabled={removing} onClick={() => { if (!pendingRemoval.current) setSourceOpen(true) }}><Plus size={15} />{t("workspace.addSourceLink")}</Button>
        </ActionGroup>
        {fileStatus && <p className="output-muted" role="status">{t(fileStatus === "uploading" ? "chat.uploading" : "workspace.fileAdded")}</p>}
        {fileError && <Notice error>{localizedError(fileError)}</Notice>}
        {items(filteredSources, true)}
        {!sources.length && !fileStatus && !fileError && <p className="output-muted">{data.can_upload ? t("workspace.sourcesEmptyUpload") : t("workspace.sourcesEmpty")}</p>}
      </section>
    </>}
    {!denied && <SourceLinkDialog sessionId={sessionId} active={active} open={sourceOpen} onOpenChange={setSourceOpen}
      onFailure={setActionError} returnFocus={() => { if (active) (addButton.current ?? heading.current)?.focus() }}
      onSaved={() => { setSearch(""); setActionError(""); setNotice("workspace.sourceAdded"); setRevision(value => value + 1) }} />}
  </section>
}

function DeliverySection({ delivery }: { delivery: SessionDelivery }) {
  const { t } = useI18n()
  const translate = t as unknown as (key: string) => string
  const label = (prefix: "delivery.code" | "delivery.next", code: string) => {
    const key = `${prefix}.${code}`
    const text = translate(key)
    return text === key ? code : text
  }
  return <section className="files-group delivery-group" aria-label={t("delivery.title")}>
    <div className="files-group-heading"><h3>{t("delivery.title")}</h3><span>{formatNumber(delivery.deliverables.length)}</span></div>
    <p className="output-muted">{t("delivery.description")}</p>
    {delivery.limited && <p className="output-muted" role="status">{t("delivery.limited")}</p>}
    {!delivery.deliverables.length && <p className="output-muted">{t("delivery.empty")}</p>}
    {delivery.deliverables.map(item => <DeliveryItem key={item.artifact_id} item={item} label={label} />)}
    {delivery.missing.length > 0 && <div className="delivery-missing">
      <h4>{t("delivery.missing")}</h4><p>{t("delivery.missingDescription")}</p>
      <ul>{delivery.missing.map((item, index) => <li key={`${item.name}:${index}`}>
        <strong>{item.name}</strong>
        {item.requested_path && <code>{item.requested_path}</code>}
        <small>{label("delivery.code", item.code)} · {label("delivery.next", item.next_action)} · {item.retryable ? t("delivery.retryable") : t("delivery.notRetryable")}</small>
      </li>)}</ul>
    </div>}
  </section>
}

function DeliveryItem({ item, label }: {
  item: Deliverable; label: (prefix: "delivery.code" | "delivery.next", code: string) => string
}) {
  const { t } = useI18n()
  const download = item.stages.find(stage => stage.name === "download" && stage.state === "complete" && stage.next_action === "download")
  return <article className="delivery-item">
    <div className="delivery-heading"><strong>{item.name}</strong><Badge variant="outline">{item.media_type}</Badge><span className="output-muted">{sizeLabel(item.size)}</span></div>
    <dl className="delivery-facts">
      <dt>{t("delivery.revision")}</dt><dd><code>{item.content_revision.slice(0, 16)}</code></dd>
      <dt>{t("delivery.turn")}</dt><dd><code>{item.turn_id}</code></dd>
      <dt>{t("delivery.step")}</dt><dd>{item.step ? <code>{item.step.tool_call_id}</code> : t("delivery.noStep")}</dd>
      {item.requested_path && <><dt>{t("delivery.requested")}</dt><dd><code>{item.requested_path}</code></dd></>}
    </dl>
    <ul className="delivery-stages" aria-label={t("delivery.stagesLabel", { name: item.name })}>
      {item.stages.map(stage => <li key={stage.name} data-state={stage.state}>
        <span>{t(`delivery.stage.${stage.name}`)}</span>
        <Badge variant={stage.state === "complete" ? "secondary" : stage.state === "failed" || stage.state === "unavailable" ? "destructive" : "outline"}>{t(`delivery.state.${stage.state}`)}</Badge>
        <small>{label("delivery.code", stage.code)} · {stage.retryable ? t("delivery.retryable") : t("delivery.notRetryable")}</small>
      </li>)}
    </ul>
    {download
      ? <Button asChild size="sm" variant="outline"><a href={item.download_url}><Download size={15} />{t("delivery.download", { name: item.name })}</a></Button>
      : <p className="output-muted">{t("delivery.downloadUnavailable")}</p>}
  </article>
}

function SourceLinkDialog({ sessionId, active, open, onOpenChange, onSaved, onFailure, returnFocus }: {
  sessionId: string; active: boolean; open: boolean; onOpenChange: (open: boolean) => void
  onSaved: () => void; onFailure: (message: unknown) => void; returnFocus: () => void
}) {
  const { t } = useI18n()
  const [url, setUrl] = useState("")
  const [title, setTitle] = useState("")
  const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const pending = useRef(false)
  const mounted = useRef(true)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  return <Dialog open={open && active} onOpenChange={value => { if (!pending.current) onOpenChange(value) }}>
    <DialogContent className="files-source-dialog" data-slot="dialog-content" closeLabel={busy ? undefined : t("common.close")} onCloseAutoFocus={event => { event.preventDefault(); returnFocus() }}>
      <DialogHeader><DialogTitle>{t("workspace.addSourceLink")}</DialogTitle><DialogDescription>{t("workspace.linkVisibility")}</DialogDescription></DialogHeader>
      <form className="files-source-form" onSubmit={async event => {
        event.preventDefault()
        if (!active || pending.current) return
        const value = url.trim()
        if (!externalUrl(value) || new TextEncoder().encode(value).length > 2048) {
          setError(new InterfaceError("workspace.invalidSourceUrl"))
          return
        }
        pending.current = true; setBusy(true); setError(""); onFailure("")
        try {
          // Once submitted, let this idempotent native write settle even if the
          // panel is hidden. Abort only reads; hiding must not imply an undo.
          await attachSessionLink({ path: { session_id: sessionId }, body: { kind: "source", url: value, title: title.trim() } })
          if (mounted.current) { setUrl(""); setTitle(""); onOpenChange(false); onSaved() }
        } catch (reason) {
          if (mounted.current) { setError(reason); onFailure(reason) }
        } finally {
          pending.current = false
          if (mounted.current) setBusy(false)
        }
      }}>
        <label>{t("workspace.sourceUrl")}<Input type="url" required maxLength={2048} placeholder="https://…" value={url} disabled={busy} onChange={event => setUrl(event.target.value)} /></label>
        <label>{t("workspace.optionalLabel")}<Input value={title} maxLength={200} disabled={busy} onChange={event => setTitle(event.target.value)} /></label>
        {Boolean(error) && <Notice error>{localizedError(error)}</Notice>}
        <ActionGroup align="end">
          <Button type="button" variant="outline" disabled={busy} onClick={() => onOpenChange(false)}>{t("workspace.cancel")}</Button>
          <Button type="submit" disabled={busy || !url.trim()}>{busy ? t("workspace.adding") : t("workspace.addSource")}</Button>
        </ActionGroup>
      </form>
    </DialogContent>
  </Dialog>
}
