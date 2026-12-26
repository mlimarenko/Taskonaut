import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react"
import { useMessageHighlight } from "./message-highlight"
import { DocumentMarkdown } from "./document-markdown"
import { ArrowRight, Copy, Download, FileText, History, LockKeyhole, MessageSquare, Plus, RefreshCw } from "lucide-react"
import { Button, Checkbox, Dialog, DialogContent, DialogDescription, DialogTitle, Textarea } from "@/components/ui"
import { Badge } from "@/components/ui/badge"
import { Notice } from "@/components/ui/alert"
import { Label } from "@/components/ui/label"
import { ApiError, csrfToken } from "./api"
import { useI18n, t, formatDate, formatNumber, localizedError, InterfaceError, type catalogs } from "./i18n"
import { closeDetailsOnEscape, focusUnclaimed } from "./disclosure"
import { useBackgroundRead } from "./background-read-state"
import { RefreshButton } from "./product-list"
import { PageControls, PagedText } from "./page-controls"
import { appBrand, useDocumentTitle } from "./brand"
import { AgentGraphSelectionControl, AgentGraphSelectionNotice, useAgentGraphSelection } from "./agent-graph-selection"
import {
  continueProductSession, getHistoryMessagePart, getHistorySession, getMe, listConnections,
  getProductSessionFileContent, listHistoryMessages, listHistorySessionChildren,
  listProductContinuationFiles, listProductSessionFiles, markHistorySessionRead,
  previewProductContinuation,
  type ContinuationBlocker, type ContinuationRecoveryFile, type HistoryAttachment, type HistoryMessage,
  type MessagePaging, type ProductContinuationPreview, type ProductContinuationResult, type ProductFile,
} from "./generated/api"
import "./product-history.css"
import slackLogo from "./assets/slack-logo.svg"
import { SlackMessage } from "./slack-content"

export type HistorySessionRef = Pick<ProductContinuationResult, "id" | "url"> & { source: "native" | "legacy"; source_session_id?: string }
export type ProductHistoryProps = {
  sessionId: string
  onOpenSession?: (session: HistorySessionRef) => void
  /** Open a fresh native composer. Do not copy history, files, credentials or execution state. */
  onStartNewNative?: () => void | Promise<void>
  active?: boolean
  /** Include user ID and authority/connection version; changes discard all loaded private data. */
  scopeKey?: string
  /** Render the immutable earlier transcript within an already continued native chat. */
  historicalOnly?: boolean
  /** Optional target message ID from search results to scroll to and highlight. */
  targetMessageId?: string
}
/** A listed file: an attachment, a saved output, or a recovered workspace package. */
type Resource = Pick<HistoryAttachment | ProductFile | ContinuationRecoveryFile, "id" | "name" | "kind" | "size" | "media_type" | "url" | "download_url">
  & Partial<Pick<ProductFile, "preview_url" | "preview_supported">>
type Load<T> = { key: string; data?: T; loading: boolean; error?: Error }

/** `path` identifies the request (null disables it); `load` performs it. */
function useJson<T>(path: string | null, enabled: boolean, revision: number, load: (signal: AbortSignal) => Promise<T>,
  revalidate = 0): Load<T> & { recovery: ReturnType<typeof useBackgroundRead> } {
  const key = `${path ?? ""}:${revision}`
  const [result, setResult] = useState<Load<T>>({ key: "", loading: false })
  const [retry, setRetry] = useState(0)
  const recovery = useBackgroundRead(path ?? "", () => setRetry(value => value + 1))
  const loadNow = useEffectEvent(load)
  const resultNow = useRef(result)
  resultNow.current = result
  useEffect(() => {
    if (!enabled || !path) { recovery.success(); setResult({ key, loading: false }); return }
    const controller = new AbortController()
    // Keep the reader mounted during a periodic check, never across a change of request.
    setResult(last => last.key === key && last.data ? last : { key, loading: true })
    void loadNow(controller.signal).then(data => {
      if (!controller.signal.aborted) {
        recovery.success()
        setResult({ key, data, loading: false })
      }
    }, reason => {
      if (controller.signal.aborted) return
      const failure = reason instanceof Error ? reason : new InterfaceError("workspace.historyLoadError")
      const previous = resultNow.current
      const preserve = previous.key === key && Boolean(previous.data) && recovery.fail(failure, true)
      if (preserve) {
        setResult(previousResult => previousResult.key === key ? { ...previousResult, loading: false, error: undefined } : previousResult)
      } else {
        if (!(previous.key === key && Boolean(previous.data))) recovery.fail(failure, false)
        setResult({ key, loading: false, error: failure })
      }
    })
    return () => controller.abort()
  }, [path, enabled, key, revalidate, retry, recovery])
  return enabled && result.key === key ? { ...result, recovery } : { key, loading: Boolean(enabled && path), recovery }
}

function denied(error?: Error) {
  return error instanceof ApiError && [401, 403, 404].includes(error.status)
}
function timestamp(value?: string) {
  if (!value) return ""
  const date = new Date(value)
  return Number.isNaN(date.valueOf()) ? value : formatDate(date, { dateStyle: "medium", timeStyle: "short" })
}
function bytes(value: number) {
  return value < 1024 ? `${formatNumber(value)} B` : value < 1024 ** 2 ? `${formatNumber(value / 1024, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} KB` : `${formatNumber(value / 1024 ** 2, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} MB`
}
function historyStatus(value: string) {
  const labels: Record<string, string> = { completed: t("workspace.statusCompleted"), done: t("workspace.statusCompleted"), failed: t("workspace.statusFailed"), running: t("workspace.statusWorking"), starting: t("workspace.statusStarting"), queued: t("workspace.statusQueued"), waiting: t("workspace.statusWaiting"), stopped: t("workspace.statusStopped"), interrupted: t("workspace.statusInterrupted"), idle: t("workspace.statusIdle"), saving: t("workspace.progressSaving"), stopping: t("workspace.progressStopping") }
  return labels[value] ?? value
}

const fileKinds = ["attachment", "published", "capture", "archive"] as const
/** Read a validated preview URL's query back into the typed file content request. */
function fileContentQuery(value: string) {
  const params = new URL(value, window.location.origin).searchParams
  const kind = fileKinds.find(item => item === params.get("kind"))
  if (!kind) throw new InterfaceError("workspace.historyNoFilePreview")
  return {
    kind, id: params.get("id") ?? undefined, path: params.get("path") ?? undefined,
    revision: params.get("revision") ?? undefined, preview: params.get("preview") === "true",
  }
}

/** Accept only the adapter's same-origin, session-scoped read endpoints. */
export function productFileUrl(value: string | undefined, sessionId: string): string | undefined {
  if (!value || !/^[a-f0-9]{32}$/.test(sessionId) || !value.startsWith("/") || /[\\\u0000-\u0020\u007f]/.test(value)) return
  try {
    const url = new URL(value, window.location.origin)
    if (url.origin !== window.location.origin || url.username || url.password || value.startsWith("//")) return
    const recovery = new RegExp(`^/api/product/sessions/${sessionId}/continuation/archive/[a-f0-9]{32}$`).test(url.pathname)
    if (!recovery && ![ `/api/product/sessions/${sessionId}/files/content`, `/api/runs/${sessionId}/artifact` ].includes(url.pathname)) return
    return url.pathname + url.search
  } catch { return }
}

type MessageProps = {
  message: HistoryMessage
  sessionId: string
  onDenied: (error: Error) => void
}

export function MessageContent(props: MessageProps) {
  const { message } = props
  const paging = message.content_paging
  if (paging) return <PagedMessage key={paging.revision} {...props} paging={paging} />
  return message.role === "assistant" ? <DocumentMarkdown scope="history" text={message.content} />
    : <div className="ph-user-text">{messageText(message, message.content)}</div>
}

function messageText(message: HistoryMessage, content: string) {
  return message.source === "slack" ? <SlackMessage content={content} mentions={message.slack_mentions} /> : content
}

function PagedMessage({ message, sessionId, onDenied, paging }: MessageProps & { paging: MessagePaging }) {
  const { t } = useI18n()
  const [part, setPart] = useState<number | null>(null)
  const [attempt, setAttempt] = useState(0)
  const region = useRef<HTMLDivElement>(null)
  const retry = useRef<HTMLButtonElement>(null)
  const retryFocus = useRef(false)
  const current = part ?? 1
  const result = useJson(part === null ? null : `${sessionId}:${message.id}:${paging.revision}:${part}`,
    part !== null, attempt, async signal => {
      const { data } = await getHistoryMessagePart({
        path: { run_id: sessionId, message_id: message.id },
        query: { source: "legacy", revision: paging.revision, part: current }, signal,
      })
      if (!data || data.session_id !== sessionId || data.message_id !== message.id || data.part !== current ||
          data.revision !== paging.revision || typeof data.content !== "string" || !data.content) {
        throw new InterfaceError("workspace.messageChanged")
      }
      return data.content
    })
  useLayoutEffect(() => {
    const error = result.error
    if (error && denied(error)) onDenied(error)
    else if ((error instanceof ApiError && error.status === 409) || error instanceof InterfaceError) {
      onDenied(new InterfaceError("workspace.messageChanged"))
    }
    const text = region.current
    if (text) text.scrollTop = 0
    const article = text?.closest("article")
    const reader = article?.closest(".product-history")
    if (result.data && article && reader && article.contains(document.activeElement) &&
        article.clientHeight <= reader.clientHeight) article.scrollIntoView({ block: "nearest" })
    if (retryFocus.current && !result.loading) {
      if (document.activeElement === document.body) (retry.current ?? region.current)?.focus()
      retryFocus.current = false
    }
  }, [result.key, result.loading, result.error, result.data, onDenied])
  // Later parts can begin in the middle of a link or code block.
  const content = part === null ? message.content : result.data
  return <PagedText ref={region} label={t("workspace.messageText")} part={current} parts={paging.parts}
    onChange={setPart} loading={result.loading} pendingLabel={t("workspace.historyLoadingMessages")}
    error={result.error ? <Notice error>
      {localizedError(result.error)}
      <Button ref={retry} variant="outline" onClick={() => { retryFocus.current = true; setAttempt(n => n + 1) }}>{t("workspace.retry")}</Button>
    </Notice> : null}>
    {current === 1 && content ? messageText(message, content) : content}
  </PagedText>
}

export function ProductHistory(props: ProductHistoryProps) {
  return <HistoryView key={`${props.scopeKey ?? ""}:${props.sessionId}`} {...props} />
}

function HistoryView({ sessionId, onOpenSession, onStartNewNative, active = true, historicalOnly = false, targetMessageId }: ProductHistoryProps) {
  const { t } = useI18n()
  const authorName = (name?: string | null) => name === "Shared password sign-in"
    ? t('chat.sharedPasswordUser')
    : name === "Local preview" ? t('chat.localPreviewUser') : name
  const [visible, setVisible] = useState(!document.hidden)
  const [revision, setRevision] = useState(0), [authorityRevision, setAuthorityRevision] = useState(0)
  const [messageOffset, setMessageOffset] = useState(0), [childOffset, setChildOffset] = useState(0), [fileOffset, setFileOffset] = useState(0)
  const [selectedFile, setSelectedFile] = useState<Resource | null>(null)
  const [securityError, setSecurityError] = useState<Error | null>(null)
  const [actionError, setActionError] = useState<unknown>(null), [copyState, setCopyState] = useState<"copied" | "failed" | "">("")
  const [starting, setStarting] = useState(false)
  const heading = useRef<HTMLHeadingElement>(null), focused = useRef(false), startPending = useRef(false)
  const recoveryButton = useRef<HTMLButtonElement>(null)
  const messagesSection = useRef<HTMLElement>(null)
  const targetHandled = useRef(""), targetPagesChecked = useRef(0)
  const markedRead = useRef("")
  const [highlightedMessageId, setHighlightedMessageId] = useMessageHighlight()
  const [targetStatus, setTargetStatus] = useState<"jumped" | "missing" | null>(null)
  const fileOpener = useRef<HTMLButtonElement>(null)
  const mounted = useRef(true)
  const enabled = active && visible && !securityError
  const interactive = useRef(enabled)
  interactive.current = enabled
  const root = `/product/sessions/${encodeURIComponent(sessionId)}`
  const path = { run_id: sessionId }
  const detail = useJson(`/history/sessions/${encodeURIComponent(sessionId)}?source=legacy`, enabled, revision,
    async signal => (await getHistorySession({ path, query: { source: "legacy" }, signal })).data, authorityRevision)
  const messages = useJson(`${root}/messages?source=legacy&limit=40&offset=${messageOffset}`, enabled, revision,
    async signal => (await listHistoryMessages({
      path, query: { source: "legacy", limit: 40, offset: messageOffset }, signal,
    })).data)
  const children = useJson(`${root}/children?source=legacy&limit=20&offset=${childOffset}`, enabled, revision,
    async signal => (await listHistorySessionChildren({
      path, query: { source: "legacy", limit: 20, offset: childOffset }, signal,
    })).data)
  const files = useJson(`${root}/files?limit=20&offset=${fileOffset}`, enabled, revision,
    async signal => (await listProductSessionFiles({ path, query: { limit: 20, offset: fileOffset }, signal })).data)
  const recovery = useJson(`${root}/continuation/files`, enabled && historicalOnly, revision,
    async signal => (await listProductContinuationFiles({ path, signal })).data)
  const reads = [detail, messages, children, files, recovery]
  const fatal = securityError || reads.find(read => denied(read.error))?.error
  const loading = !fatal && reads.some(read => read.loading)
  const retry = Boolean(fatal || reads.some(read => read.error))
  const session = fatal ? undefined : detail.data?.session
  const canContinue = Boolean(!historicalOnly && detail.data?.continuation_supported && session && !session.parent_session_id && onOpenSession)
  useDocumentTitle(historicalOnly || !active ? null : session?.title || t("workspace.historyExistingSession"))
  const openedContinuation = useRef("")

  useEffect(() => {
    const continued = detail.data?.continuation
    if (!historicalOnly && enabled && !fatal && continued && onOpenSession && openedContinuation.current !== continued.id) {
      openedContinuation.current = continued.id
      onOpenSession(continued)
    }
  }, [detail.data?.continuation, enabled, fatal, historicalOnly, onOpenSession])

  useEffect(() => {
    mounted.current = true
    const changed = () => setVisible(!document.hidden)
    document.addEventListener("visibilitychange", changed)
    return () => { mounted.current = false; document.removeEventListener("visibilitychange", changed) }
  }, [])
  useEffect(() => {
    if (!active || !visible) { setSelectedFile(null); return }
    const timer = window.setTimeout(() => setAuthorityRevision(value => value + 1), detail.recovery.delay(30_000))
    return () => window.clearTimeout(timer)
  }, [active, visible, authorityRevision, detail.recovery])
  useLayoutEffect(() => {
    if (!fatal) return
    setSecurityError(fatal)
    setSelectedFile(null)
    if (focusUnclaimed() || heading.current?.closest(".product-history")?.contains(document.activeElement)) {
      recoveryButton.current?.focus()
    }
  }, [fatal])
  useEffect(() => {
    if (!session || !enabled) return
    // An opened earlier-work disclosure mounts this view; focus its heading so the
    // pane is announced and the next Tab starts inside it instead of skipping it.
    if (!focused.current && (!targetMessageId || targetHandled.current)) {
      heading.current?.focus({ preventScroll: historicalOnly })
      focused.current = true
    }
    if (session.unread && markedRead.current !== session.id) {
      markedRead.current = session.id
      void markHistorySessionRead({
        path: { run_id: session.id }, query: { source: "legacy" },
      }).catch(() => {
        if (markedRead.current === session.id) markedRead.current = ""
      })
    }
  }, [session, enabled, historicalOnly, targetMessageId])
  useEffect(() => {
    targetHandled.current = ""
    targetPagesChecked.current = 0
    setHighlightedMessageId(null)
    setTargetStatus(null)
    if (targetMessageId) setMessageOffset(0)
  }, [sessionId, targetMessageId])
  useEffect(() => {
    if (!targetMessageId || !enabled || messages.loading || messages.error || !messages.data) return
    const key = `${sessionId}:${targetMessageId}`
    if (targetHandled.current === key) return
    const escaped = typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(targetMessageId) : targetMessageId.replace(/["\\]/g, "\\$&")
    const node = messagesSection.current?.querySelector<HTMLElement>(`[data-message-id="${escaped}"]`)
    if (node) {
      focused.current = true
      targetHandled.current = key
      const reduced = typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches
      node.scrollIntoView({ block: "center", behavior: reduced ? "auto" : "smooth" })
      node.focus({ preventScroll: true })
      setHighlightedMessageId(targetMessageId)
      setTargetStatus("jumped")
      return
    }
    if (messages.data.next_offset != null && messages.data.next_offset > messageOffset && targetPagesChecked.current < 10) {
      targetPagesChecked.current += 1
      setMessageOffset(messages.data.next_offset)
      return
    }
    targetHandled.current = key
    setTargetStatus("missing")
  }, [sessionId, targetMessageId, enabled, messages.loading, messages.error, messages.data, messageOffset])

  function refresh() {
    focused.current = true
    setSecurityError(null); setSelectedFile(null); setActionError("")
    setRevision(value => value + 1)
  }
  async function startNew() {
    if (!onStartNewNative || startPending.current || !active || !session || fatal) return
    startPending.current = true; setStarting(true); setActionError("")
    try {
      // Reauthorize the displayed history; the callback only opens a fresh composer.
      await getHistorySession({ path: { run_id: sessionId }, query: { source: "legacy" } })
      if (mounted.current && interactive.current) await onStartNewNative()
    } catch (reason) {
      if (mounted.current) {
        if (reason instanceof Error && denied(reason)) setSecurityError(reason)
        else setActionError(reason instanceof Error ? reason : new InterfaceError("workspace.historyOpenError"))
      }
    } finally {
      startPending.current = false
      if (mounted.current) setStarting(false)
    }
  }
  async function copyLink() {
    try {
      await navigator.clipboard.writeText(new URL(`/#run=${encodeURIComponent(sessionId)}`, window.location.origin).href)
      if (mounted.current) setCopyState("copied")
    } catch { if (mounted.current) setCopyState("failed") }
  }
  function openSession(id: string) {
    onOpenSession?.({ source: "legacy", id, url: `/#run=${id}` })
  }
  const resourceRows = (resources: Resource[]) => resources.map(resource => {
    const download = productFileUrl(resource.download_url ?? resource.url, sessionId)
    return <div className="ph-file" key={`${resource.kind}:${resource.id}`}>
      <Button variant="ghost" className="ph-file-name" onClick={event => {
        fileOpener.current = event.currentTarget
        setSelectedFile(resource)
      }} disabled={!enabled}>
        <FileText size={16} /><span><strong>{resource.name}</strong><small>{bytes(resource.size)} · {resource.media_type}</small></span>
      </Button>
      {download && <Button asChild variant="ghost" size="icon" aria-label={t("workspace.historyDownloadNamed", { name: resource.name })}>
        <a href={download} download><Download size={16} /></a>
      </Button>}
    </div>
  })
  if (!active) return null
  const Heading = historicalOnly ? "h2" : "h1"
  return <section className="product-history" aria-label={t("workspace.historyExistingHistory")}>
    <header className="ph-header">
      <div className="ph-heading"><History size={19} /><Heading ref={heading} tabIndex={-1}>{session?.title || t("workspace.historyExistingSession")}</Heading></div>
      <div className="ph-meta"><Badge variant="outline">{t("workspace.historyReadOnly")}</Badge>
        {session && <>
          <span>{session.visibility === "private" && <LockKeyhole size={13} />}{session.visibility === "private" ? t("workspace.historyPrivate") : t("workspace.historyShared")}</span>
          <span>{historyStatus(session.status)}</span><span>{timestamp(session.updated_at)}</span>
          {session.archived && <Badge variant="secondary">{t("workspace.historyArchived")}</Badge>}
          {session.folder && <span>{session.folder}</span>}
        </>}
      </div>
      <div className="ph-actions">
        <RefreshButton ref={recoveryButton} size="sm" loading={loading} disabled={!visible} onClick={refresh}>
          {t(retry ? "workspace.retry" : "workspace.refresh")}
        </RefreshButton>
        {session && <Button variant="ghost" size="sm" onClick={() => void copyLink()}><Copy size={15} />{t("workspace.historyCopyLink")}</Button>}
        {onStartNewNative && session && <Button variant={canContinue ? "ghost" : "outline"} size="sm" onClick={() => void startNew()} disabled={starting || !enabled}>
          <Plus size={15} />{starting ? t("workspace.historyOpening") : t("workspace.historyStartChat")}
        </Button>}
        <span className="ph-muted" role="status">{copyState === "copied" ? t("workspace.historyLinkCopied") : copyState === "failed" ? t("workspace.historyCopyFailed") : ""}</span>
      </div>
    </header>
    <div className="ph-body">
      {fatal || detail.error ? <Notice error>{localizedError(fatal || detail.error)}</Notice>
        : !session ? <p className="ph-muted" role="status">{visible ? t("workspace.historyLoading") : t("workspace.historyRefreshOnReturn")}</p>
        : <>
          <p className="ph-explanation">{historicalOnly ? t("workspace.historyEarlierExplanation") : t("workspace.historyLegacyExplanation")}
            {detail.data?.continuation_supported && !historicalOnly
              ? ` ${t("workspace.historyContinueExplanation")}`
              : onStartNewNative && ` ${t("workspace.historyNewExplanation")}`}</p>
           {canContinue && onOpenSession &&
            <ContinuationComposer sessionId={sessionId} active={enabled} revision={revision}
              onContinued={onOpenSession} onDenied={setSecurityError} />}
          {Boolean(actionError) && <Notice error>{localizedError(actionError)}</Notice>}
           {session.parent_session_id && <Button variant="link" size="sm" asChild>
             <a href={`/#run=${session.parent_session_id}`} onClick={event => {
               if (onOpenSession) { event.preventDefault(); openSession(session.parent_session_id!) }
             }}>{t("workspace.historyParent")}</a>
           </Button>}
          <section className="ph-section" ref={messagesSection} aria-label={t("workspace.historyMessages")}>
            <h2>{t("workspace.historyConversation")}</h2>
            {targetStatus === "jumped" && <p className="visually-hidden" role="status" aria-live="polite">{t("chat.jumpedToMessage")}</p>}
            {targetStatus === "missing" && <Notice>{t("chat.targetMessageUnavailable")}</Notice>}
            {messages.loading ? <p className="ph-muted" role="status">{t("workspace.historyLoadingMessages")}</p>
              : messages.error ? <Notice error>{localizedError(messages.error)}</Notice>
              : messages.data?.messages.length ? messages.data.messages.map(message => <article className={`ph-message ph-${message.role}${highlightedMessageId === String(message.id) ? " message-target" : ""}`} data-message-id={String(message.id)} tabIndex={-1} key={message.id}>
                <div className="ph-message-meta">{message.source === "slack" && <img src={slackLogo} width={14} height={14} alt="Slack" />}<strong>{message.role === "assistant" ? appBrand.name : message.is_self ? `${authorName(message.author_name) || ""}${message.author_name ? " · " : ""}${t("workspace.historyYou")}` : authorName(message.author_name) || t("workspace.historyUnknownSender")}</strong>
                  <time dateTime={message.created_at}>{timestamp(message.created_at)}</time>
                  {message.status && !["completed", "done"].includes(message.status) && <span>{historyStatus(message.status)}</span>}
                </div>
                <MessageContent message={message} sessionId={sessionId} onDenied={setSecurityError} />
                {!!message.attachments?.length && <div className="ph-files">{resourceRows(message.attachments)}</div>}
              </article>) : <p className="ph-muted">{t("workspace.historyNoMessages")}</p>}
             <Pager offset={messageOffset} step={40} next={messages.data?.next_offset} loading={messages.loading} label={t("workspace.historyMessages")} change={setMessageOffset} />
           </section>
           <details className="ph-history-context" onKeyDown={closeDetailsOnEscape}>
             <summary>{t("workspace.runContext")}</summary>
             <dl><div><dt>{t("workspace.sessionId")}</dt><dd><a href={`/#run=${sessionId}`}><code>{sessionId}</code></a></dd></div>
               <div><dt>{t("workspace.historyEarlierAuthor")}</dt><dd>{session.owner?.name || session.owner?.id || t("workspace.notRecorded")}</dd></div>
               <div><dt>{t("workspace.model")}</dt><dd>{session.model || t("workspace.notRecorded")}</dd></div></dl>
           </details>
          {historicalOnly && <section className="ph-section" aria-label={t("workspace.historyRecoveredFiles")}>
            <h2>{t("workspace.historyRecoveredFiles")}</h2>
            {recovery.loading ? <p className="ph-muted" role="status">{t("workspace.historyLoadingRecovered")}</p>
              : recovery.error ? <Notice error>{localizedError(recovery.error)}</Notice>
              : recovery.data?.files.length ? <><p className="ph-muted">{t("workspace.historyRecoveryDescription")}</p>
                <div className="ph-files">{resourceRows(recovery.data.files)}</div></>
              : <p className="ph-muted">{t("workspace.historyNoRecovery")}</p>}
          </section>}
          <section className="ph-section" aria-label={t("workspace.historyChildConversations")}>
            <h2>{t("workspace.historyRelated")}</h2>
            {children.error ? <Notice error>{localizedError(children.error)}</Notice>
              : children.loading ? <p className="ph-muted" role="status">{t("workspace.historyLoadingConversations")}</p>
              : children.data?.sessions.length ? children.data.sessions.map(child => <Button className="ph-child" variant="ghost" key={child.id} asChild>
                <a href={`/#run=${child.id}`} onClick={event => { if (onOpenSession) { event.preventDefault(); openSession(child.id) } }}>
                  <MessageSquare size={16} /><span><strong>{child.title}</strong><small>{historyStatus(child.status)}</small></span><ArrowRight size={14} />
                </a>
              </Button>) : <p className="ph-muted">{t("workspace.historyNoChildren")}</p>}
            <Pager offset={childOffset} step={20} next={children.data?.next_offset} loading={children.loading} label={t("workspace.historyRelated")} change={setChildOffset} />
          </section>
          <section className="ph-section" aria-label={t("workspace.historySavedFiles")}>
            <h2>{t("workspace.files")}</h2>
            {files.error ? <Notice error>{localizedError(files.error)}</Notice>
              : files.loading ? <p className="ph-muted" role="status">{t("workspace.loadingFiles")}</p>
              : files.data ? <>
                {!files.data.files.length && !files.data.sources.length && <p className="ph-muted">{t("workspace.historyNoFiles")}</p>}
                {!!files.data.files.length && <div className="ph-files"><h3>{t("workspace.outputs")}</h3>{resourceRows(files.data.files)}</div>}
                {!!files.data.sources.length && <div className="ph-files"><h3>{t("workspace.historyAttachments")}</h3>{resourceRows(files.data.sources)}</div>}
                {files.data.capture_inventory_truncated && <Notice>{t("workspace.historyInventoryLimited")}</Notice>}
                 {!!files.data.limitations?.length && <details onKeyDown={closeDetailsOnEscape}><summary>{t("workspace.historyFileCompatibility")}</summary><ul>{files.data.limitations.map(note => <li key={note}>{note}</li>)}</ul></details>}
              </> : null}
            <Pager offset={fileOffset} step={20} next={files.data?.next_offset} loading={files.loading} label={t("workspace.files")} change={setFileOffset} />
          </section>
        </>}
    </div>
    <Dialog open={Boolean(selectedFile && !fatal)} onOpenChange={open => { if (!open) setSelectedFile(null) }}>
      {selectedFile && !fatal && <FilePreview key={`${sessionId}:${selectedFile.id}`} sessionId={sessionId} resource={selectedFile}
         active={enabled} onDenied={setSecurityError} onDismiss={() => {
           (fileOpener.current?.isConnected ? fileOpener.current : heading.current)?.focus({ preventScroll: true })
         }} />}
    </Dialog>
  </section>
}

type MessageKey = keyof typeof catalogs.en
const historyBlockerKeys = new Map<string, { message: MessageKey; action: MessageKey }>([
  ["protected_child", { message: "workspace.historyBlocker.protected_child.message", action: "workspace.historyBlocker.protected_child.action" }],
  ["family_deleting", { message: "workspace.historyBlocker.family_deleting.message", action: "workspace.historyBlocker.family_deleting.action" }],
  ["active_work", { message: "workspace.historyBlocker.active_work.message", action: "workspace.historyBlocker.active_work.action" }],
  ["live_owner", { message: "workspace.historyBlocker.live_owner.message", action: "workspace.historyBlocker.live_owner.action" }],
  ["unsettled_journal", { message: "workspace.historyBlocker.unsettled_journal.message", action: "workspace.historyBlocker.unsettled_journal.action" }],
  ["unsettled_computer", { message: "workspace.historyBlocker.unsettled_computer.message", action: "workspace.historyBlocker.unsettled_computer.action" }],
  ["uncertain_operations", { message: "workspace.historyBlocker.uncertain_operations.message", action: "workspace.historyBlocker.uncertain_operations.action" }],
  ["uncertain_tools", { message: "workspace.historyBlocker.uncertain_tools.message", action: "workspace.historyBlocker.uncertain_tools.action" }],
  ["pending_approval", { message: "workspace.historyBlocker.pending_approval.message", action: "workspace.historyBlocker.pending_approval.action" }],
  ["active_mission", { message: "workspace.historyBlocker.active_mission.message", action: "workspace.historyBlocker.active_mission.action" }],
  ["open_goal", { message: "workspace.historyBlocker.open_goal.message", action: "workspace.historyBlocker.open_goal.action" }],
  ["unknown_machine", { message: "workspace.historyBlocker.unknown_machine.message", action: "workspace.historyBlocker.unknown_machine.action" }],
  ["provider_export", { message: "workspace.historyBlocker.provider_export.message", action: "workspace.historyBlocker.provider_export.action" }],
  ["unverified_workspace", { message: "workspace.historyBlocker.unverified_workspace.message", action: "workspace.historyBlocker.unverified_workspace.action" }],
])
const unknownBlockerKeys = { message: "workspace.historyBlocker.unknown.message", action: "workspace.historyBlocker.unknown.action" } as const satisfies { message: MessageKey; action: MessageKey }

export function ContinuationBlockers({ blockers }: { blockers: ContinuationBlocker[] }) {
  const { t } = useI18n()
  return <Notice>{blockers.map((blocker, index) => {
    const copy = historyBlockerKeys.get(blocker.code) ?? unknownBlockerKeys
    return <p key={`${blocker.code}:${index}`}>{t(copy.message)} {t(copy.action)}</p>
  })}</Notice>
}

export function ContinuationSummary({ data }: {
  data: Pick<ProductContinuationPreview, "imported_count" | "history_count" | "file_notice">
}) {
  const { t } = useI18n()
  return <p className="ph-muted">{t("workspace.historyImported", { imported: data.imported_count == null ? "—" : formatNumber(data.imported_count), total: data.history_count == null ? "—" : formatNumber(data.history_count) })}
    {" "}{t("workspace.historyNoReplay")} {t("workspace.historyFileNotice")}</p>
}

function ContinuationComposer({ sessionId, active, revision, onContinued, onDenied }: {
  sessionId: string; active: boolean; revision: number
  onContinued: (session: HistorySessionRef) => void; onDenied: (error: Error) => void
}) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false), [attempt, setAttempt] = useState(0)
  const [prompt, setPrompt] = useState("")
  const graph = useAgentGraphSelection(`${sessionId}:${revision}:${csrfToken()}`, undefined, active && open)
  const [selected, setSelected] = useState<string[]>([])
  const [recent, setRecent] = useState(false), [omissions, setOmissions] = useState(false), [drain, setDrain] = useState(false)
  const [busy, setBusy] = useState(false), [error, setError] = useState<unknown>(null)
  const pending = useRef(false), mounted = useRef(true), requestKey = useRef(crypto.randomUUID())
  const endpoint = `/product/sessions/${encodeURIComponent(sessionId)}/continuation`
  const review = useJson(endpoint, active && open, revision + attempt,
    async signal => (await previewProductContinuation({ path: { run_id: sessionId }, signal })).data)
  const me = useJson("/me", active && open, revision, async signal => (await getMe({ signal })).data)
  const shared = review.data?.visibility === "shared"
  const connectionsPath = review.data ? `/connections?shared=${shared}` : null
  const connections = useJson(connectionsPath, active && open, revision + attempt,
    async signal => (await listConnections({ query: { shared }, signal })).data)
  const data = review.data
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  useEffect(() => {
    setRecent(false); setOmissions(false); setDrain(false)
  }, [data?.source_fingerprint])
  useEffect(() => {
    if (review.error && denied(review.error)) onDenied(review.error)
  }, [review.error, onDenied])

  async function submit(event: React.FormEvent) {
    event.preventDefault()
    if (!active || pending.current || !data || data.state !== "ready" || !prompt.trim()) return
    pending.current = true; setBusy(true); setError("")
    try {
      const { data: result } = await continueProductSession({ path: { run_id: sessionId }, body: {
        prompt, ...graph.admission(), connections: selected, request_key: requestKey.current,
        expected_source_fingerprint: data.source_fingerprint, accept_recent_history: recent,
        accept_workspace_omissions: omissions, drain_idle_workspace: drain,
      } })
      if (mounted.current) onContinued(result)
    } catch (reason) {
      if (mounted.current) {
        if (reason instanceof Error && denied(reason)) onDenied(reason)
        else setError(reason instanceof Error ? reason : new InterfaceError("workspace.historyContinuationError"))
      }
    } finally {
      pending.current = false
      if (mounted.current) setBusy(false)
    }
  }
  if (!open) return <Button variant="outline" disabled={!active} onClick={() => setOpen(true)}>
    <ArrowRight size={16} />{t("workspace.historyContinue")}
  </Button>
  return <section className="ph-continuation" aria-label={t("workspace.historyContinueEarlier")}>
    <h2>{t("workspace.historyContinue")}</h2>
    {review.loading ? <p role="status" className="ph-muted">{t("workspace.historyCheckingWork")}</p>
      : review.error ? <Notice error>{localizedError(review.error)}</Notice>
      : data?.state === "continued" && data.continuation ? <Button onClick={() => onContinued(data.continuation!)}>{t("workspace.historyOpenContinued")}</Button>
      : data?.state === "blocked" ? <ContinuationBlockers blockers={data.blockers} />
      : data && <form onSubmit={event => void submit(event)} className="ph-continuation-form">
        <ContinuationSummary data={data} />
        {data.requires_recent_history && <Label className="ph-check"><Checkbox checked={recent} disabled={busy}
          onChange={event => setRecent(event.target.checked)} />{t("workspace.historyAcceptRecent")}</Label>}
        {data.requires_workspace_ack && <Label className="ph-check"><Checkbox checked={omissions} disabled={busy}
          onChange={event => setOmissions(event.target.checked)} />{t("workspace.historyAcceptOmissions")}</Label>}
        {data.requires_workspace_drain && <Label className="ph-check"><Checkbox checked={drain} disabled={busy}
          onChange={event => setDrain(event.target.checked)} />{t("workspace.historyAcceptDrain")}</Label>}
         <AgentGraphSelectionNotice state={graph} admin={me.data?.user.role === "admin"} />
         <AgentGraphSelectionControl state={graph} disabled={busy || !active} />
        {connections.error && <Notice error>{localizedError(connections.error)}</Notice>}
        {!!connections.data?.length && <details><summary>{t("workspace.historyConnections")}</summary>
          {connections.data.filter(item => item.enabled).map(item => <Label className="ph-check" key={item.id}>
            <Checkbox checked={selected.includes(item.id)} disabled={busy || !active}
              onChange={event => { const checked = event.target.checked; setSelected(rows => checked ? [...rows, item.id] : rows.filter(id => id !== item.id)) }} />
            {item.name}
          </Label>)}
        </details>}
        <Label htmlFor={`continuation-prompt-${sessionId}`}>{t("workspace.historyNewMessage")}</Label>
        <Textarea id={`continuation-prompt-${sessionId}`} value={prompt} onChange={event => setPrompt(event.target.value)}
          placeholder={t("workspace.historyPromptPlaceholder")} maxLength={500000} disabled={busy || !active} rows={4} />
        {Boolean(error) && <Notice error>{localizedError(error)}</Notice>}
        <Button type="submit" disabled={busy || !active || !graph.ready || !prompt.trim() || !me.data ||
          (data.requires_recent_history && !recent) || (data.requires_workspace_ack && !omissions) ||
          (data.requires_workspace_drain && !drain)}>
          {busy ? t("workspace.historyContinuing") : t("workspace.historyContinueSend")}<ArrowRight size={16} />
        </Button>
      </form>}
    <Button variant="ghost" size="sm" disabled={busy || review.loading || !active} onClick={() => {
      setAttempt(value => value + 1); setError("")
    }}><RefreshCw size={15} />{t("workspace.historyRecheck")}</Button>
  </section>
}

/** Use in a collapsed section above new native turns; never invent old native Turns. */
export function ProductHistoryPrefix(props: Omit<ProductHistoryProps, "historicalOnly">) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  return <details className="product-history-prefix" onKeyDown={closeDetailsOnEscape} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{t("workspace.historyEarlierAndFiles")}</summary>
    {open && <ProductHistory {...props} historicalOnly />}
  </details>
}

function Pager({ offset, step, next, loading, label, change }: {
  offset: number; step: number; next?: number | null; loading: boolean; label: string; change: (offset: number) => void
}) {
  const { t } = useI18n()
  const [paging, setPaging] = useState(false)
  useEffect(() => { if (!loading) setPaging(false) }, [loading])
  if (offset === 0 && next == null && !(paging && loading)) return null
  return <nav aria-label={t("workspace.historyPages", { label })}>
    <PageControls loading={loading} onChange={value => { setPaging(true); change(value) }}
      previous={offset > 0 ? Math.max(0, offset - step) : null} next={next ?? null}
      status={loading ? t("workspace.historyLoading") : t("workspace.historyPage", { number: formatNumber(Math.floor(offset / step) + 1) })} />
  </nav>
}

function FilePreview({ sessionId, resource, active, onDenied, onDismiss }: {
  sessionId: string; resource: Resource; active: boolean; onDenied: (error: Error) => void; onDismiss: () => void
}) {
  const { t } = useI18n()
  const [revision, setRevision] = useState(0)
  const previewUrl = resource.preview_supported === false ? undefined : productFileUrl(resource.preview_url, sessionId)
  const downloadUrl = productFileUrl(resource.download_url ?? resource.url, sessionId)
  const preview = useJson(previewUrl ?? null, active, revision,
    async signal => (await getProductSessionFileContent({ path: { run_id: sessionId }, query: fileContentQuery(previewUrl ?? ""), signal })).data)
  useEffect(() => {
    if (preview.error instanceof ApiError && [401, 403].includes(preview.error.status)) onDenied(preview.error)
  }, [preview.error, onDenied])
  return <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="product-history product-history-file-dialog"
    onCloseAutoFocus={event => { event.preventDefault(); onDismiss() }}>
    <DialogTitle>{resource.name}</DialogTitle>
    <DialogDescription>{bytes(resource.size)} · {resource.media_type}</DialogDescription>
    <div className="ph-actions">
      {downloadUrl && <Button variant="outline" size="sm" asChild><a href={downloadUrl} download><Download size={15} />{t("workspace.downloadOriginal")}</a></Button>}
      {previewUrl && <RefreshButton size="sm" loading={preview.loading} disabled={!active} onClick={() => setRevision(value => value + 1)}>
        {t(preview.error ? "workspace.retry" : "workspace.refresh")}
      </RefreshButton>}
    </div>
    {preview.loading ? <p className="ph-muted" role="status">{t("workspace.loadingPreview")}</p>
      : preview.error ? <Notice error>{localizedError(preview.error)}</Notice>
      : preview.data ? <>
        {preview.data.truncated && <Notice>{t("workspace.historyPartialPreview")}</Notice>}
        {preview.data.text != null ? preview.data.preview_kind === "markdown" ? <DocumentMarkdown scope="history" text={preview.data.text} />
          : <pre className="ph-source" tabIndex={0}><code>{preview.data.text}</code></pre>
          : <p className="ph-muted">{t("workspace.historyDownloadFile")}</p>}
      </> : <p className="ph-muted">{t("workspace.historyDownloadToView")}</p>}
  </DialogContent>
}
