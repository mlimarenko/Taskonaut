import React, { createContext, forwardRef, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from "react"
import { ChevronRight, File, Flower2, GitMerge, GitPullRequest, GitPullRequestClosed, GitPullRequestDraft, Globe, Image, ListTree, Orbit, PanelRightOpen, Plus, Shapes, Sparkles, X } from "lucide-react"
import { ActionGroup, Button, TextField, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui"
import { useFieldErrorFocus } from "@/components/ui/field"
import { Card } from "@/components/ui/card"
import { Notice } from "@/components/ui/alert"
import { RefreshButton } from "./product-list"
import { ApiError } from "./api"
import { definitiveReadDenial } from "./conversation-read-state"
import { useBackgroundRead } from "./background-read-state"
import { attachSessionLink, getSubagent, getWorkspace, removeSessionLink, type GetSubagentData, type PullRequestStatus, type SessionWorkspace, type SubagentDetail, type SubagentStep, type WorkspaceLink, type WorkspaceSubagent } from "./generated/api"
import type { SidebarSession } from "./session-actions"
import type { OutputResource } from "./workspace-types"
import type { OpenFile } from "./file-links"
import { DocumentMarkdown } from "./document-markdown"
import { PageControls, PagedText } from "./page-controls"
import { pollVisible } from "./polling"
import { WorkspaceKey } from "./workspace-overlay"
import { UtilityAction } from "./utility-action"
import { useI18n, t, formatDate, formatNumber, localizedError, InterfaceError } from "./i18n"
import { closeDetailsOnEscape, useEditorEscape } from "./disclosure"
import "./workspace.css"
import { toolLabel } from "./tool-labels"

type AttachmentKind = "pull_request" | "output"
type Link = WorkspaceLink
export type Subagent = WorkspaceSubagent
type PanelAgent = Pick<Subagent, "id" | "name" | "status" | "avatar"> & Partial<Pick<Subagent, "can_inspect">>
type WorkspaceData = SessionWorkspace
type SubagentQuery = NonNullable<GetSubagentData["query"]>
type OverviewProps = {
  id: string; pullRequests: PullRequestStatus[]; onUpdated: () => void
  onPullRequest: (url: string, title: string) => void
  onSubagent: (agent: Subagent) => void; onOutput: (output: OutputResource) => void
  onSubagentSideChat?: (agent: Subagent) => void
}
function statusText(status: string) {
  const labels: Record<string, string> = { completed: t("workspace.statusCompleted"), idle: t("workspace.statusIdle"), running: t("workspace.statusWorking"), failed: t("workspace.statusFailed"), waiting: t("workspace.statusWaiting"), interrupted: t("workspace.statusInterrupted"), stopped: t("workspace.statusStopped"), starting: t("workspace.statusStarting"), queued: t("workspace.statusQueued") }
  return labels[status] ?? status
}
const avatarIndex = (value: number) => Number.isFinite(value) ? Math.abs(Math.trunc(value)) % 4 : 0

export function AgentAvatar({ avatar }: { avatar: number }) {
  const index = avatarIndex(avatar), Icon = [Sparkles, Flower2, Orbit, Shapes][index]
  return <span className={`workspace-agent-avatar avatar-${index}`}><Icon size={18} aria-hidden="true" /></span>
}

export function AgentPanelAction({ agent, opener, onOpen }: {
  agent: Pick<Subagent, "name" | "session_id">; opener?: string; onOpen: () => void
}) {
  const { t } = useI18n()
  const Icon = agent.session_id ? PanelRightOpen : ListTree
  return <UtilityAction type="button" data-panel-opener={opener} onClick={onOpen}
    label={t(agent.session_id ? "workspace.openNamedSideChat" : "workspace.openAgentDetails", { name: agent.name })}
    tooltip={agent.session_id ? t("workspace.openSideChat") : undefined}>
    <Icon aria-hidden="true" />
  </UtilityAction>
}

function fileSize(size?: number) {
  if (typeof size !== "number" || !Number.isFinite(size) || size < 0) return t("workspace.sizeUnavailable")
  if (size < 1024) return t("workspace.bytes", { count: size })
  const units = ["KiB", "MiB", "GiB", "TiB"]
  let value = size / 1024, unit = 0
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++ }
  return `${formatNumber(value, { maximumFractionDigits: 1 })} ${units[unit]}`
}

function attachmentUrl(value: string, kind: AttachmentKind) {
  const text = value.trim()
  if (new TextEncoder().encode(text).length > 2048 || /[\u0000-\u001f]/.test(text)) throw new InterfaceError("workspace.urlLength")
  let parsed: URL
  try { parsed = new URL(text) } catch { throw new InterfaceError("workspace.urlComplete") }
  if (!["https:", "http:"].includes(parsed.protocol) || !parsed.hostname || parsed.username || parsed.password) throw new InterfaceError("workspace.urlNoCredentials")
  if (kind === "pull_request" && (parsed.protocol !== "https:" || parsed.hostname !== "github.com" || (parsed.port && parsed.port !== "443") || !/^\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/[1-9][0-9]*\/?$/.test(parsed.pathname))) throw new InterfaceError("workspace.urlPullRequest")
  return text
}

/** One scoped read supplies both the closed key's attention dot and the open menu. */
function useWorkspaceResources(id: string, enabled = true, expanded = true, onDenied?: (error: unknown) => void) {
  const [value, setValue] = useState<{ id: string; data: WorkspaceData | null; error: unknown }>({ id, data: null, error: "" })
  const [retry, setRetry] = useState(0)
  const sequence = useRef(0), mounted = useRef(false)
  const read = useRef<AbortController | null>(null)
  const loaded = useRef<{ id: string; data: WorkspaceData | null }>({ id, data: null })
  const [loading, setLoading] = useState(false)
  const recovery = useBackgroundRead(`workspace:${id}`, () => setRetry(value => value + 1))
  const fail = useCallback((reason: unknown) => {
    const preserve = recovery.fail(reason, loaded.current.id === id && loaded.current.data !== null)
    if (definitiveReadDenial(reason)) {
      loaded.current = { id, data: null }
      setValue({ id, data: null, error: reason })
      return
    }
    if (preserve) setValue(previous => previous.id === id ? { ...previous, error: "" } : previous)
    else setValue(previous => ({ id, data: previous.id === id && !definitiveReadDenial(reason) ? previous.data : null, error: reason }))
  }, [id, recovery])
  const refresh = useCallback(async (signal?: AbortSignal) => {
    if (signal && (signal.aborted || (read.current && !read.current.signal.aborted))) return
    const version = ++sequence.current, controller = new AbortController()
    const abort = () => controller.abort()
    setLoading(true)
    signal?.addEventListener("abort", abort, { once: true })
    read.current?.abort(); read.current = controller
    try {
      const { data: next } = await getWorkspace({ path: { session_id: id }, signal: controller.signal })
      if (mounted.current && !controller.signal.aborted && version === sequence.current) {
        loaded.current = { id, data: next }
        recovery.success()
        setValue({ id, data: next, error: "" })
      }
    } catch (error) {
      if (mounted.current && !controller.signal.aborted && version === sequence.current) {
        fail(error)
        if (definitiveReadDenial(error)) onDenied?.(error)
      }
    } finally {
      signal?.removeEventListener("abort", abort)
      if (read.current === controller) {
        read.current = null
        if (mounted.current) setLoading(false)
      }
    }
  }, [id, fail, onDenied, recovery])
  useEffect(() => {
    mounted.current = enabled
    setValue(previous => previous.id !== id || (!enabled && (previous.data || previous.error))
      ? { id, data: null, error: "" } : previous)
    if (!enabled) {
      loaded.current = { id, data: null }
      recovery.success()
      return
    }
    const stop = pollVisible(refresh, () => recovery.delay(expanded ? 4000 : 15000), fail)
    return () => { mounted.current = false; ++sequence.current; stop(); read.current?.abort() }
  }, [id, enabled, expanded, refresh, fail, recovery, retry])
  function removed(linkId: string) {
    setValue(previous => previous.id === id && previous.data ? {
      ...previous, data: { ...previous.data, links: previous.data.links.filter(link => link.id !== linkId) },
    } : previous)
  }
  return { data: enabled && value.id === id ? value.data : null,
    error: enabled && value.id === id ? value.error : "", loading, refresh, fail, removed }
}

const WorkspaceResourceContext = createContext<ReturnType<typeof useWorkspaceResources> | null>(null)

/** Resource refreshes update the key/menu, not the conversation or its editor. */
export function WorkspaceResourceProvider({ id, visible, expanded, children, onDenied }: {
  id: string; visible: boolean; expanded: boolean; children: React.ReactNode; onDenied: (error: unknown) => void
}) {
  const resource = useWorkspaceResources(id, visible, expanded, onDenied)
  return <WorkspaceResourceContext.Provider value={resource}>{children}</WorkspaceResourceContext.Provider>
}

export const WorkspaceMenuKey = forwardRef<HTMLButtonElement, React.ComponentProps<typeof WorkspaceKey> & { sessionFailed: boolean }>(
  function WorkspaceMenuKey({ sessionFailed, ...props }, ref) {
    const resource = useContext(WorkspaceResourceContext)
    return <WorkspaceKey {...props} ref={ref} alert={sessionFailed || resource?.data?.subagents.some(agent => agent.status === "failed")} />
  },
)

export function WorkspaceOverview(props: OverviewProps) {
  // A session switch must never paint the previous session's resources or editor.
  const resource = useContext(WorkspaceResourceContext)
  return resource ? <WorkspaceContents key={props.id} {...props} resource={resource} />
    : <WorkspaceLoader key={props.id} {...props} />
}

function WorkspaceLoader(props: OverviewProps) {
  const resource = useWorkspaceResources(props.id)
  return <WorkspaceContents {...props} resource={resource} />
}

function focusAfterRemoval(button: HTMLButtonElement | null) {
  if (!button) return
  return () => {
    if (document.activeElement === button) {
      button.closest("section")?.querySelector<HTMLButtonElement>(".workspace-picker-heading button")?.focus()
    }
  }
}

function WorkspaceContents({ id, pullRequests, onPullRequest, onSubagent, onSubagentSideChat, onOutput, onUpdated, resource }: OverviewProps & { resource: ReturnType<typeof useWorkspaceResources> }) {
  const { t } = useI18n()
  const { data, error, loading, refresh, fail } = resource
  const [linkKind, setLinkKind] = useState<AttachmentKind | null>(null)
  const [url, setUrl] = useState(""), [title, setTitle] = useState("")
  const [formError, setFormError] = useState<unknown>(null), [busy, setBusy] = useState(false)
  const urlField = useRef<HTMLInputElement>(null)
  const urlError = formError instanceof InterfaceError ? formError : null
  useFieldErrorFocus(urlField, urlError)
  const mounted = useRef(false), write = useRef<AbortController | null>(null)
  const closeLink = useCallback(() => { if (!write.current) setLinkKind(null) }, [])
  useEditorEscape(linkKind !== null, closeLink)
  const opener = useRef<HTMLElement | null>(null), root = useRef<HTMLDivElement>(null)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; write.current?.abort() }
  }, [])
  useEffect(() => {
    if (error && !data) { setLinkKind(null); setUrl(""); setTitle("") }
  }, [error, data])
  function add(kind: AttachmentKind, trigger: HTMLElement) { opener.current = trigger; setUrl(""); setTitle(""); setFormError(""); setLinkKind(kind) }
  const [removal, setRemoval] = useState<{ id: string; error?: unknown } | null>(null)
  const removalErrorId = React.useId()
  useLayoutEffect(() => {
    const button = document.activeElement
    if (removal?.error && button?.getAttribute("aria-describedby") === removalErrorId) {
      button.closest(".workspace-picker-row")?.scrollIntoView({ block: "start" })
    }
  }, [removal, removalErrorId])
  async function mutate(send: (signal: AbortSignal) => Promise<unknown>, linkId?: string) {
    if (write.current) return
    setRemoval(linkId ? { id: linkId } : null)
    const controller = new AbortController()
    write.current = controller; setBusy(true)
    try {
      await send(controller.signal)
      if (!mounted.current || controller.signal.aborted) return
      if (linkId) resource.removed(linkId)
      await refresh()
      if (mounted.current && !controller.signal.aborted) {
        setLinkKind(null); setUrl(""); setTitle(""); setFormError("")
        onUpdated()
      }
    } catch (error) {
      if (mounted.current && !controller.signal.aborted) {
        if (definitiveReadDenial(error)) { fail(error); setLinkKind(null) }
        else if (linkId) setRemoval({ id: linkId, error })
        else setFormError(error)
      }
    } finally { if (write.current === controller) write.current = null; if (mounted.current) setBusy(false) }
  }
  function linkRow(link: Link, name: string, action: React.ReactNode) {
    const linkId = link.id
    const label = t("workspace.removeLink", { name })
    const current = removal?.id === linkId
    const failed = current && Boolean(removal.error)
    return <React.Fragment key={link.url}>
      <div className="workspace-picker-row">{action}
        {link.can_remove && linkId && <Button ref={focusAfterRemoval} type="button" className="workspace-remove" size="icon-sm" variant="ghost"
          aria-label={label} title={label} aria-disabled={busy} aria-busy={busy && current}
          aria-describedby={failed ? removalErrorId : undefined}
          onClick={busy ? undefined : () => void mutate(signal => removeSessionLink({ path: { session_id: id, link_id: linkId }, signal }), linkId)}>
          <X size={14} />
        </Button>}
      </div>
      {failed && <Notice error><span id={removalErrorId}>{localizedError(removal.error)}</span></Notice>}
    </React.Fragment>
  }
  function heading(label: string, count: number, kind?: AttachmentKind) {
    return <div className="workspace-picker-heading"><h3>{label}</h3><span>{formatNumber(count)}</span>{kind && <Button type="button" size="icon-sm" variant="ghost" aria-label={kind === "pull_request" ? t("workspace.attachPullRequest") : t("workspace.addOutputLink")} title={kind === "pull_request" ? t("workspace.attachPullRequest") : t("workspace.addOutputLink")} aria-disabled={busy} onClick={busy ? undefined : event => add(kind, event.currentTarget)}><Plus size={16} /></Button>}</div>
  }
  const prs = data?.links.filter(link => link.kind === "pull_request") ?? []
  for (const summary of pullRequests) {
    if (!prs.some(link => link.url.toLowerCase() === summary.url.toLowerCase())) prs.push({ id: null, kind: "pull_request", url: summary.url, title: summary.title, origin: "mentioned", can_remove: false })
  }
  const outputLinks = data?.links.filter(link => link.kind === "output") ?? []
  const outputs: OutputResource[] = data ? [
    ...data.files.map(file => ({ ...file, kind: "artifact" as const })),
    ...data.sources.map(file => ({ ...file, kind: "upload" as const })),
  ] : []
  return <div className="workspace-overview workspace-picker" ref={root} tabIndex={-1}>
    {Boolean(error) && <Notice error returnFocus={root}>{localizedError(error)}
      <RefreshButton variant="outline" size="sm" loading={loading} onClick={() => void refresh()}>{t("workspace.retry")}</RefreshButton>
    </Notice>}
    {!data && !error && <p className="workspace-picker-empty" role="status">{t("workspace.loadingWorkspace")}</p>}
    {data && <>
      <section aria-label={t("workspace.pullRequests")}>{heading(t("workspace.pullRequests"), prs.length, "pull_request")}
        {prs.map(link => {
          const summary = pullRequests.find(pr => pr.url.toLowerCase() === link.url.toLowerCase())
          const state = summary?.accessible ? summary.state === "open" ? summary.draft === true ? "draft" : summary.draft === false ? "open" : "unknown" : summary.state : "unknown"
          const label = state === "merged" ? t("workspace.prMerged") : state === "closed" ? t("workspace.prClosed") : state === "draft" ? t("workspace.prDraft") : state === "open" ? t("workspace.prReady") : summary ? t("workspace.statusUnavailable") : link.origin === "mentioned" ? t("workspace.mentionedChat") : t("workspace.attachedSession")
          const Icon = state === "merged" ? GitMerge : state === "closed" ? GitPullRequestClosed : state === "draft" ? GitPullRequestDraft : GitPullRequest
          const name = summary?.title || link.title || link.url
          return linkRow(link, name, <Button type="button" data-panel-opener={`pr:${link.url.toLowerCase()}`} className="workspace-resource-action" variant="ghost" title={name} onClick={() => onPullRequest(link.url, name)}><Icon size={18} className={`workspace-pr-${state}`} aria-hidden="true" /><span><strong>{name}</strong><small>{label}</small></span><ChevronRight size={15} aria-hidden="true" /></Button>)
        })}
        {!prs.length && <p className="workspace-picker-empty">{t("workspace.noPullRequests")}</p>}
      </section>
      <section aria-label={t("workspace.subagents")}>{heading(t("workspace.subagents"), data.subagents.length)}
         {data.subagents.map(agent => <div className="workspace-picker-row" key={agent.id}><Button type="button" data-panel-opener={agent.session_id ? undefined : `subagent:${agent.id}`} className="workspace-resource-action workspace-agent-action" variant="ghost" disabled={!agent.can_inspect} title={agent.can_inspect ? agent.name : t("workspace.requesterOnlyNamed", { name: agent.name })} onClick={() => onSubagent(agent)}>
          <AgentAvatar avatar={agent.avatar} /><span><strong>{agent.name}</strong><small className={agent.status === "failed" ? "workspace-status-failed" : agent.status === "waiting" ? "workspace-status-input" : undefined}>{statusText(agent.status)}{agent.depth > 0 ? ` · ${t("workspace.nestedSubagent")}` : ""}{!agent.can_inspect ? ` · ${t("workspace.requesterOnly")}` : ""}</small></span><ChevronRight size={15} aria-hidden="true" />
         </Button>{agent.can_inspect && agent.session_id && onSubagentSideChat &&
           <AgentPanelAction agent={agent} opener={`side-chat:${agent.session_id}`} onOpen={() => onSubagentSideChat(agent)} />}</div>)}
        {!data.subagents.length && <p className="workspace-picker-empty">{t("workspace.noSubagents")}</p>}
        {data.subagents_limited && <p className="workspace-picker-empty">{t("workspace.recentSubagents")}</p>}
      </section>
      <section aria-label={t("workspace.outputs")}>{heading(t("workspace.outputs"), outputs.length + outputLinks.length, "output")}
        {outputs.map(output => <div className="workspace-picker-row" key={`${output.kind}:${output.id}`}><Button type="button" data-panel-opener={`output:${id}:${output.kind}:${output.id ?? output.url}`} className="workspace-resource-action" variant="ghost" title={output.name} onClick={() => onOutput(output)}>
          {output.media_type?.startsWith("image/") ? <Image size={18} aria-hidden="true" /> : <File size={18} aria-hidden="true" />}<span><strong>{output.name}</strong><small>{output.kind === "artifact" ? `${fileSize(output.size)} · ${t("workspace.savedFile")}` : `${output.size === undefined ? "" : `${fileSize(output.size)} · `}${t("workspace.uploadedFile")}`}</small></span><ChevronRight size={15} aria-hidden="true" />
        </Button></div>)}
        {outputLinks.map(link => linkRow(link, link.title || link.url, <Button type="button" data-panel-opener={`output:${id}:link:${link.id ?? link.url}`} className="workspace-resource-action" variant="ghost" title={link.title || link.url} onClick={() => onOutput({ kind: "link", id: link.id ?? undefined, name: link.title || link.url, url: link.url })}>
          <Globe size={18} aria-hidden="true" /><span><strong>{link.title || link.url}</strong><small>{t("workspace.attachedOutputLink")}</small></span><ChevronRight size={15} aria-hidden="true" />
        </Button>))}
        {!outputs.length && !outputLinks.length && <p className="workspace-picker-empty">{t("workspace.workspaceOutputsEmpty")}</p>}
      </section>
    </>}
    <Dialog open={linkKind !== null} onOpenChange={open => { if (!open) closeLink() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="workspace-link-dialog" onCloseAutoFocus={event => {
      event.preventDefault()
      if (opener.current?.isConnected) opener.current.focus({ preventScroll: true })
      else root.current?.focus({ preventScroll: true })
    }}><DialogHeader><DialogTitle>{linkKind === "pull_request" ? t("workspace.attachPullRequest") : t("workspace.addOutputLink")}</DialogTitle><DialogDescription>{t("workspace.linkVisibility")}</DialogDescription></DialogHeader>
      <form className="workspace-link-form" onSubmit={event => {
        event.preventDefault()
        if (write.current || !linkKind) return
        setFormError("")
        try { const validated = attachmentUrl(url, linkKind); void mutate(signal => attachSessionLink({ path: { session_id: id }, body: { kind: linkKind, url: validated, title: title.trim() }, signal })) }
        catch (error) { setFormError(error) }
      }}>
        <TextField ref={urlField} label="URL" required type="url" maxLength={2048} readOnly={busy} value={url}
          error={urlError && localizedError(urlError)}
          onInvalid={event => { event.preventDefault(); setFormError(new InterfaceError("workspace.urlComplete")) }}
          onChange={event => { setUrl(event.target.value); setFormError(null) }}
          placeholder={linkKind === "pull_request" ? "https://github.com/owner/repo/pull/123" : "https://…"} />
        <TextField label={t("workspace.optionalLabel")} value={title} readOnly={busy} maxLength={200}
          onChange={event => { setTitle(event.target.value); if (!urlError) setFormError(null) }} />
        {Boolean(formError) && !urlError && <Notice error>{localizedError(formError)}</Notice>}
        <ActionGroup align="end">
          <Button type="button" variant="outline" disabled={busy} onClick={closeLink}>{t("workspace.cancel")}</Button>
          <Button type="submit" disabled={!url.trim()} aria-disabled={busy} aria-busy={busy}>{busy ? t("workspace.adding") : t("workspace.addLink")}</Button>
        </ActionGroup>
      </form>
    </DialogContent></Dialog>
  </div>
}

export function SubagentPanel({ sessionId, agent, active = true, onOpenFile, onOpenStep }: { sessionId: string; agent: PanelAgent; active?: boolean; onOpenFile?: OpenFile; onOpenStep?: (turnId: string, ordinal: number) => void }) {
  return <SubagentContent key={`${sessionId}:${agent.id}:${agent.can_inspect !== false}`} sessionId={sessionId} agent={agent} active={active} onOpenFile={onOpenFile} onOpenStep={onOpenStep} />
}

const subagentEventKeys = {
  run_started: "workspace.eventRunStarted",
  run_completed: "workspace.eventRunCompleted",
  run_failed: "workspace.eventRunFailed",
  model_request_started: "workspace.eventModelRequestStarted",
  model_request_completed: "workspace.eventModelRequestCompleted",
  model_request_failed: "workspace.eventModelRequestFailed",
  tool_call_started: "workspace.eventToolCallStarted",
  tool_call_completed: "workspace.eventToolCallCompleted",
  tool_call_failed: "workspace.eventToolCallFailed",
} as const satisfies Record<SubagentStep["kind"], string>

export function stepPage(total: number, offset: number, limit: number) {
  const start = total === 0 ? 0 : Math.min(offset + 1, total)
  return {
    start, end: Math.min(offset + limit, total),
    previous: offset > 0 ? Math.max(0, offset - limit) : null,
    next: offset + limit < total ? offset + limit : null,
  }
}

export function SubagentBody({ detail, loading, onChange, onOpenFile, onOpenStep }: {
  detail: SubagentDetail; loading: boolean; onChange: (query: SubagentQuery) => void
  onOpenFile?: OpenFile; onOpenStep?: (turnId: string, ordinal: number) => void
}) {
  const { t } = useI18n()
  const text = useRef<HTMLDivElement>(null)
  const paging = detail.output_paging
  const { total, offset, limit } = detail.steps_paging
  const page = stepPage(total, offset, limit)
  useLayoutEffect(() => {
    if (text.current) text.current.scrollTop = 0
  }, [paging?.part, detail.output])
  return <>
    <div className="output-origin">
      {detail.source_turn_id && detail.source_step_ordinal !== null && detail.source_step_ordinal !== undefined
        ? <>
          <span>{detail.source_node_name
            ? t("graphRun.spawnedByStep", { number: formatNumber(detail.source_step_ordinal), node: detail.source_node_name })
            : t("graphRun.spawnedByStepShort", { number: formatNumber(detail.source_step_ordinal) })}</span>
          {onOpenStep && <Button type="button" variant="outline" size="xs"
            onClick={() => onOpenStep(detail.source_turn_id!, detail.source_step_ordinal!)}>
            {t("graphRun.openSpawningStep", { number: formatNumber(detail.source_step_ordinal) })}
          </Button>}
        </>
        : <span className="muted">{t("graphRun.stepNotRecorded")}</span>}
    </div>
    {detail.output ? <Card className="grid gap-3 p-3">
      {paging ? <PagedText ref={text} label={t("workspace.subagentResponse")} part={paging.part} parts={paging.parts}
        loading={loading} pendingLabel={t("workspace.loadingResponse")}
        onChange={part => onChange({ part, revision: paging.revision, step_offset: offset })}>{detail.output}</PagedText>
        : <DocumentMarkdown text={detail.output} scope={{ sessionId: detail.session_id, onOpenFile }} />}
    </Card> : <p className="workspace-picker-empty">{t("workspace.noSavedResponse")}</p>}
    <details open onKeyDown={closeDetailsOnEscape}>
      <summary>{t("workspace.recordedSteps", { number: formatNumber(total) })}</summary>
      {total > limit && <PageControls previous={page.previous} next={page.next} loading={loading}
        status={loading ? t("workspace.loadingSteps") : t("workspace.stepsPage", {
          start: formatNumber(page.start), end: formatNumber(page.end), total: formatNumber(total),
        })}
        onChange={step_offset => onChange({ part: paging?.part, revision: paging?.revision, step_offset })} />}
      {detail.steps.length ? <ol className="subagent-steps" start={page.start}>
        {detail.steps.map(step => <li key={step.ordinal}>
          <span>{t(subagentEventKeys[step.kind])}{step.tool ? ` · ${toolLabel(step.tool)}` : ""}</span>
          <time dateTime={step.timestamp}>{formatDate(step.timestamp, { timeStyle: "medium" })}</time>
        </li>)}
      </ol> : <p className="workspace-picker-empty">{t("workspace.noRecordedSteps")}</p>}
    </details>
  </>
}

function matchesPage(data: SubagentDetail, sessionId: string, runId: string, query: SubagentQuery) {
  if (!data || data.session_id !== sessionId || data.id !== runId || typeof data.output !== "string") return false
  const output = data.output_paging, page = data.steps_paging
  if (output !== null && (!output || !/^[a-f0-9]{64}$/.test(output.revision) || !data.output ||
      !Number.isSafeInteger(output.parts) || output.parts < Math.max(output.part, 2))) return false
  if ((output?.part ?? 1) !== (query.part ?? 1) || (query.revision && query.revision !== output?.revision)) return false
  return page?.offset === (query.step_offset ?? 0) && Number.isSafeInteger(page.total) && page.total >= 0 &&
    Number.isSafeInteger(page.limit) && page.limit > 0 && Array.isArray(data.steps) &&
    data.steps.length === Math.min(page.limit, page.total - page.offset) &&
    data.steps.every((step, index) => step.ordinal === page.offset + index + 1 &&
      Object.hasOwn(subagentEventKeys, step.kind) && Number.isFinite(Date.parse(step.timestamp)))
}

function SubagentContent({ sessionId, agent, active, onOpenFile, onOpenStep }: { sessionId: string; agent: PanelAgent; active: boolean; onOpenFile?: OpenFile; onOpenStep?: (turnId: string, ordinal: number) => void }) {
  const { t } = useI18n()
  const [query, setQuery] = useState<SubagentQuery>({})
  const [detail, setDetail] = useState<SubagentDetail | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [loading, setLoading] = useState(false), [changed, setChanged] = useState(false)
  const [retry, setRetry] = useState(0)
  const detailNow = useRef<SubagentDetail | null>(null)
  const recovery = useBackgroundRead(`subagent:${sessionId}:${agent.id}`, () => setRetry(value => value + 1))
  const refresh = useRef<HTMLButtonElement>(null)
  const panel = useRef<HTMLElement>(null)
  const canInspect = agent.can_inspect !== false
  useLayoutEffect(() => {
    if (!active || !canInspect) {
      detailNow.current = null
      setDetail(null)
      setError(null)
      recovery.success()
      return
    }
    let working = false
    setError(null)
    return pollVisible(async signal => {
      setLoading(true)
      const { data } = await getSubagent({ path: { session_id: sessionId, run_id: agent.id }, query, signal })
      if (signal.aborted) return
      if (!matchesPage(data, sessionId, agent.id, query)) throw new ApiError("", 0, "response")
      working = data.status === "running" || data.status === "waiting"
      detailNow.current = data
      setDetail(data)
      setLoading(false)
      setChanged(false)
      recovery.success()
    }, () => recovery.delay(working ? 4000 : 30_000), reason => {
      const preserve = Boolean(detailNow.current) && recovery.fail(reason, true)
      if (preserve) {
        setLoading(false)
        setChanged(false)
        setError(null)
        return
      }
      if (!detailNow.current) recovery.fail(reason, false)
      if (panel.current?.contains(document.activeElement)) refresh.current?.focus()
      detailNow.current = null
      setDetail(null)
      if (reason instanceof ApiError && ((reason.status === 409 && query.revision) ||
          (reason.status === 422 && query.step_offset))) {
        setChanged(true)
        setQuery({})
      } else {
        setLoading(false)
        setChanged(false)
        setError(reason)
      }
      return false
    })
  }, [active, canInspect, sessionId, agent.id, query, retry, recovery])
  function reload() {
    setQuery(definitiveReadDenial(error) || (error instanceof ApiError && error.kind === "response") ? {} : { ...query })
  }
  return <section className="workspace-subagent-panel" ref={panel} aria-label={t("workspace.namedDetails", { name: agent.name })}>
    <header><AgentAvatar avatar={agent.avatar} /><div><h2>{detail?.name || agent.name}</h2><p aria-live="polite">{statusText(detail?.status ?? agent.status)}</p></div>
      {canInspect && <RefreshButton ref={refresh} size={error ? "sm" : "icon-sm"} disabled={!active} loading={loading}
        aria-label={error ? undefined : t("workspace.refreshSubagent")} title={error ? undefined : t("workspace.refreshSubagent")}
        onClick={reload}>{Boolean(error) && t("workspace.retry")}</RefreshButton>}</header>
    {!canInspect ? <p className="workspace-picker-empty">{t("workspace.subagentPrivate")}</p>
      : error ? <Notice error>{error instanceof ApiError ? localizedError(error) : t("common.errorResponse")}</Notice>
        : !detail ? <p className="workspace-picker-empty" role="status">{!active ? t("workspace.detailsWhenSelected")
          : changed ? t("workspace.subagentChanged") : t("workspace.loadingSubagent")}</p>
          : <SubagentBody detail={detail} loading={loading} onChange={setQuery} onOpenFile={onOpenFile} onOpenStep={onOpenStep} />}
  </section>
}
