import React, { createContext, forwardRef, useCallback, useContext, useEffect, useRef, useState } from "react"
import Markdown from "react-markdown"
import remarkGfm from "remark-gfm"
import { ChevronRight, File, Flower2, GitMerge, GitPullRequest, GitPullRequestClosed, GitPullRequestDraft, Globe, Image, Orbit, PanelRightOpen, Plus, RefreshCw, Shapes, Sparkles, X } from "lucide-react"
import { ActionGroup } from "@piping-space/ui"
import { Button, Input, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@piping-space/ui"
import { ApiError } from "./api"
import { attachSessionLink, getSubagent, getWorkspace, removeSessionLink, type PullRequestStatus, type SessionWorkspace, type SubagentDetail, type WorkspaceLink, type WorkspaceSubagent } from "./generated/api"
import type { SidebarSession } from "./session-actions"
import type { OutputResource } from "./workspace-types"
import { previewFileLink, type OpenFile } from "./file-links"
import { pollVisible } from "./polling"
import { WorkspaceKey } from "./workspace-overlay"
import { useI18n, t, formatDate, formatNumber, localizedError, InterfaceError } from "./i18n"
import { closeDetailsOnEscape } from "./disclosure"
import "./workspace.css"
import { toolLabel } from "./tool-labels"

type AttachmentKind = "pull_request" | "output"
type Link = WorkspaceLink
export type Subagent = WorkspaceSubagent
type PanelAgent = Pick<Subagent, "id" | "name" | "status" | "avatar"> & Partial<Pick<Subagent, "can_inspect">>
type WorkspaceData = SessionWorkspace
type AgentDetail = SubagentDetail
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
const isAccessError = (error: unknown) => error instanceof ApiError && [401, 403, 404].includes(error.status)
const avatarIndex = (value: number) => Number.isFinite(value) ? Math.abs(Math.trunc(value)) % 4 : 0

export function AgentAvatar({ avatar }: { avatar: number }) {
  const index = avatarIndex(avatar), Icon = [Sparkles, Flower2, Orbit, Shapes][index]
  return <span className={`workspace-agent-avatar avatar-${index}`}><Icon size={18} aria-hidden="true" /></span>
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
function useWorkspaceResources(id: string, enabled = true, expanded = true) {
  const [value, setValue] = useState<{ id: string; data: WorkspaceData | null; error: unknown }>({ id, data: null, error: "" })
  const sequence = useRef(0), mounted = useRef(false)
  const read = useRef<AbortController | null>(null)
  const fail = useCallback((reason: unknown) => {
    setValue(previous => ({ id, data: previous.id === id && !isAccessError(reason) ? previous.data : null, error: reason }))
  }, [id])
  const refresh = useCallback(async (signal?: AbortSignal) => {
    const version = ++sequence.current, controller = new AbortController()
    const abort = () => controller.abort()
    if (signal?.aborted) return
    signal?.addEventListener("abort", abort, { once: true })
    read.current?.abort(); read.current = controller
    try {
      const { data: next } = await getWorkspace({ path: { session_id: id }, signal: controller.signal })
      if (mounted.current && !controller.signal.aborted && version === sequence.current) setValue({ id, data: next, error: "" })
    } catch (error) {
      if (mounted.current && !controller.signal.aborted && version === sequence.current) fail(error)
    } finally { signal?.removeEventListener("abort", abort) }
  }, [id, fail])
  useEffect(() => {
    mounted.current = enabled
    setValue(previous => previous.id !== id || (!enabled && (previous.data || previous.error))
      ? { id, data: null, error: "" } : previous)
    if (!enabled) return
    const stop = pollVisible(refresh, () => expanded ? 4000 : 15000, fail)
    return () => { mounted.current = false; ++sequence.current; stop(); read.current?.abort() }
  }, [id, enabled, expanded, refresh, fail])
  return { data: enabled && value.id === id ? value.data : null,
    error: enabled && value.id === id ? value.error : "", refresh, fail }
}

const WorkspaceResourceContext = createContext<ReturnType<typeof useWorkspaceResources> | null>(null)

/** Resource refreshes update the key/menu, not the conversation or its editor. */
export function WorkspaceResourceProvider({ id, visible, expanded, children }: {
  id: string; visible: boolean; expanded: boolean; children: React.ReactNode
}) {
  const resource = useWorkspaceResources(id, visible, expanded)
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

function WorkspaceContents({ id, pullRequests, onPullRequest, onSubagent, onSubagentSideChat, onOutput, onUpdated, resource }: OverviewProps & { resource: ReturnType<typeof useWorkspaceResources> }) {
  const { t } = useI18n()
  const { data, error, refresh, fail } = resource
  const [linkKind, setLinkKind] = useState<AttachmentKind | null>(null)
  const [url, setUrl] = useState(""), [title, setTitle] = useState("")
  const [formError, setFormError] = useState<unknown>(null), [busy, setBusy] = useState(false)
  const mounted = useRef(false), write = useRef<AbortController | null>(null)
  const opener = useRef<HTMLElement | null>(null), root = useRef<HTMLDivElement>(null)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; write.current?.abort() }
  }, [])
  useEffect(() => {
    if (error && !data) { setLinkKind(null); setUrl(""); setTitle("") }
  }, [error, data])
  function add(kind: AttachmentKind, trigger: HTMLElement) { opener.current = trigger; setUrl(""); setTitle(""); setFormError(""); setLinkKind(kind) }
  async function mutate(method: "POST" | "DELETE", send: (signal: AbortSignal) => Promise<unknown>) {
    if (write.current) return
    const controller = new AbortController()
    write.current = controller; setBusy(true)
    try {
      await send(controller.signal)
      if (!mounted.current || controller.signal.aborted) return
      await refresh()
      if (mounted.current && !controller.signal.aborted) {
        setLinkKind(null); setUrl(""); setTitle(""); setFormError("")
        onUpdated()
      }
    } catch (error) {
      if (mounted.current && !controller.signal.aborted) {
        if (isAccessError(error)) { fail(error); setLinkKind(null) }
        else if (method === "POST") setFormError(error)
        else fail(error)
      }
    } finally { if (write.current === controller) write.current = null; if (mounted.current) setBusy(false) }
  }
  function removeControl(link: Link) {
    return link.can_remove && link.id ? <Button type="button" className="workspace-remove" size="icon-sm" variant="ghost" aria-label={t("workspace.removeLink", { name: link.title })} title={t("workspace.removeLink", { name: link.title })} disabled={busy} onClick={() => void mutate("DELETE", signal => removeSessionLink({ path: { session_id: id, link_id: link.id! }, signal }))}><X size={14} /></Button> : null
  }
  function heading(label: string, count: number, kind?: AttachmentKind) {
    return <div className="workspace-picker-heading"><h3>{label}</h3><span>{formatNumber(count)}</span>{kind && <Button type="button" size="icon-sm" variant="ghost" aria-label={kind === "pull_request" ? t("workspace.attachPullRequest") : t("workspace.addOutputLink")} title={kind === "pull_request" ? t("workspace.attachPullRequest") : t("workspace.addOutputLink")} disabled={busy} onClick={event => add(kind, event.currentTarget)}><Plus size={16} /></Button>}</div>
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
    {Boolean(error) && <div className="workspace-picker-error" role="alert"><p>{localizedError(error)}</p><Button type="button" variant="outline" size="sm" onClick={() => void refresh()}><RefreshCw size={14} />{t("workspace.retry")}</Button></div>}
    {!data && !error && <p className="workspace-picker-empty" role="status">{t("workspace.loadingWorkspace")}</p>}
    {data && <>
      <section aria-label={t("workspace.pullRequests")}>{heading(t("workspace.pullRequests"), prs.length, "pull_request")}
        {prs.map(link => {
          const summary = pullRequests.find(pr => pr.url.toLowerCase() === link.url.toLowerCase())
          const state = summary?.accessible ? summary.state === "open" ? summary.draft === true ? "draft" : summary.draft === false ? "open" : "unknown" : summary.state : "unknown"
          const label = state === "merged" ? t("workspace.prMerged") : state === "closed" ? t("workspace.prClosed") : state === "draft" ? t("workspace.prDraft") : state === "open" ? t("workspace.prReady") : summary ? t("workspace.statusUnavailable") : link.origin === "mentioned" ? t("workspace.mentionedChat") : t("workspace.attachedSession")
          const Icon = state === "merged" ? GitMerge : state === "closed" ? GitPullRequestClosed : state === "draft" ? GitPullRequestDraft : GitPullRequest
          const name = summary?.title || link.title || link.url
          return <div className="workspace-picker-row" key={link.url}><Button type="button" data-panel-opener={`pr:${link.url.toLowerCase()}`} className="workspace-resource-action" variant="ghost" title={name} onClick={() => onPullRequest(link.url, name)}><Icon size={18} className={`workspace-pr-${state}`} aria-hidden="true" /><span><strong>{name}</strong><small>{label}</small></span><ChevronRight size={15} aria-hidden="true" /></Button>{removeControl(link)}</div>
        })}
        {!prs.length && <p className="workspace-picker-empty">{t("workspace.noPullRequests")}</p>}
      </section>
      <section aria-label={t("workspace.subagents")}>{heading(t("workspace.subagents"), data.subagents.length)}
         {data.subagents.map(agent => <div className="workspace-picker-row" key={agent.id}><Button type="button" data-panel-opener={agent.session_id ? undefined : `subagent:${agent.id}`} className="workspace-resource-action workspace-agent-action" variant="ghost" disabled={!agent.can_inspect} title={agent.can_inspect ? agent.name : t("workspace.requesterOnlyNamed", { name: agent.name })} onClick={() => onSubagent(agent)}>
          <AgentAvatar avatar={agent.avatar} /><span><strong>{agent.name}</strong><small className={agent.status === "failed" ? "workspace-status-failed" : agent.status === "waiting" ? "workspace-status-input" : undefined}>{statusText(agent.status)}{agent.depth > 0 ? ` · ${t("workspace.nestedSubagent")}` : ""}{!agent.can_inspect ? ` · ${t("workspace.requesterOnly")}` : ""}</small></span><ChevronRight size={15} aria-hidden="true" />
         </Button>{agent.can_inspect && agent.session_id && onSubagentSideChat && <Button type="button" data-panel-opener={`side-chat:${agent.session_id}`} size="icon-sm" variant="ghost" aria-label={t("workspace.openNamedSideChat", { name: agent.name })} title={t("workspace.openSideChat")} onClick={() => onSubagentSideChat(agent)}><PanelRightOpen size={16} /></Button>}</div>)}
        {!data.subagents.length && <p className="workspace-picker-empty">{t("workspace.noSubagents")}</p>}
        {data.subagents_limited && <p className="workspace-picker-empty">{t("workspace.recentSubagents")}</p>}
      </section>
      <section aria-label={t("workspace.outputs")}>{heading(t("workspace.outputs"), outputs.length + outputLinks.length, "output")}
        {outputs.map(output => <div className="workspace-picker-row" key={`${output.kind}:${output.id}`}><Button type="button" data-panel-opener={`output:${id}:${output.kind}:${output.id ?? output.url}`} className="workspace-resource-action" variant="ghost" title={output.name} onClick={() => onOutput(output)}>
          {output.media_type?.startsWith("image/") ? <Image size={18} aria-hidden="true" /> : <File size={18} aria-hidden="true" />}<span><strong>{output.name}</strong><small>{output.kind === "artifact" ? `${fileSize(output.size)} · ${t("workspace.savedFile")}` : `${output.size === undefined ? "" : `${fileSize(output.size)} · `}${t("workspace.uploadedFile")}`}</small></span><ChevronRight size={15} aria-hidden="true" />
        </Button></div>)}
        {outputLinks.map(link => <div className="workspace-picker-row" key={link.url}><Button type="button" data-panel-opener={`output:${id}:link:${link.id ?? link.url}`} className="workspace-resource-action" variant="ghost" title={link.title || link.url} onClick={() => onOutput({ kind: "link", id: link.id ?? undefined, name: link.title || link.url, url: link.url })}>
          <Globe size={18} aria-hidden="true" /><span><strong>{link.title || link.url}</strong><small>{t("workspace.attachedOutputLink")}</small></span><ChevronRight size={15} aria-hidden="true" />
        </Button>{removeControl(link)}</div>)}
        {!outputs.length && !outputLinks.length && <p className="workspace-picker-empty">{t("workspace.workspaceOutputsEmpty")}</p>}
      </section>
    </>}
    <Dialog open={linkKind !== null} onOpenChange={open => { if (!open && !busy) setLinkKind(null) }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="workspace-link-dialog" onEscapeKeyDown={event => event.stopPropagation()} onCloseAutoFocus={event => {
      event.preventDefault()
      if (opener.current?.isConnected) opener.current.focus({ preventScroll: true })
      else root.current?.focus({ preventScroll: true })
    }}><DialogHeader><DialogTitle>{linkKind === "pull_request" ? t("workspace.attachPullRequest") : t("workspace.addOutputLink")}</DialogTitle><DialogDescription>{t("workspace.linkVisibility")}</DialogDescription></DialogHeader>
      <form className="workspace-link-form" onSubmit={event => {
        event.preventDefault()
        if (write.current || !linkKind) return
        setFormError("")
        try { const validated = attachmentUrl(url, linkKind); void mutate("POST", signal => attachSessionLink({ path: { session_id: id }, body: { kind: linkKind, url: validated, title: title.trim() }, signal })) }
        catch (error) { setFormError(error) }
      }}>
        <label>URL<Input autoFocus required type="url" maxLength={2048} disabled={busy} value={url} onChange={event => setUrl(event.target.value)} placeholder={linkKind === "pull_request" ? "https://github.com/owner/repo/pull/123" : "https://…"} /></label>
        <label>{t("workspace.optionalLabel")}<Input value={title} disabled={busy} maxLength={200} onChange={event => setTitle(event.target.value)} /></label>
        {Boolean(formError) && <p className="workspace-picker-error" role="alert">{localizedError(formError)}</p>}
        <ActionGroup align="end">
          <Button type="button" variant="outline" disabled={busy} onClick={() => setLinkKind(null)}>{t("workspace.cancel")}</Button>
          <Button type="submit" disabled={busy || !url.trim()}>{busy ? t("workspace.adding") : t("workspace.addLink")}</Button>
        </ActionGroup>
      </form>
    </DialogContent></Dialog>
  </div>
}

export function SubagentPanel({ sessionId, agent, active = true, onOpenFile, onOpenStep }: { sessionId: string; agent: PanelAgent; active?: boolean; onOpenFile?: OpenFile; onOpenStep?: (turnId: string, ordinal: number) => void }) {
  return <SubagentContent key={`${sessionId}:${agent.id}:${agent.can_inspect !== false}`} sessionId={sessionId} agent={agent} active={active} onOpenFile={onOpenFile} onOpenStep={onOpenStep} />
}

function SubagentContent({ sessionId, agent, active, onOpenFile, onOpenStep }: { sessionId: string; agent: PanelAgent; active: boolean; onOpenFile?: OpenFile; onOpenStep?: (turnId: string, ordinal: number) => void }) {
  const { t } = useI18n()
  const [detail, setDetail] = useState<AgentDetail | null>(null)
  const [error, setError] = useState<unknown>(null), [loading, setLoading] = useState(false)
  const [revision, setRevision] = useState(0)
  const canInspect = agent.can_inspect !== false
  useEffect(() => {
    if (!active || !canInspect) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      let terminal = ["completed", "failed", "interrupted", "stopped"].includes(agent.status), denied = false
      setLoading(true)
      try {
        const { data: value } = await getSubagent({ path: { session_id: sessionId, run_id: agent.id }, signal: controller.signal })
        if (controller.signal.aborted) return
        setDetail(value); setError("")
        terminal = terminal || value.steps.some(step => ["run_completed", "run_failed"].includes(step.kind))
      } catch (error) {
        if (controller.signal.aborted) return
        setDetail(null); denied = isAccessError(error)
        setError(error)
      } finally { if (!controller.signal.aborted) setLoading(false) }
      if (!controller.signal.aborted && !terminal && !denied) timer = setTimeout(poll, 4000)
    }
    void poll()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [active, canInspect, agent.id, agent.status, sessionId, revision])
  const last = detail?.steps.filter(step => ["run_completed", "run_failed"].includes(step.kind)).at(-1)
  const status = last?.kind === "run_completed" ? "completed" : last?.kind === "run_failed" ? "failed" : agent.status
  return <section className="workspace-subagent-panel" aria-label={t("workspace.namedDetails", { name: agent.name })}>
    <header><AgentAvatar avatar={agent.avatar} /><div><h2>{detail?.name || agent.name}</h2><p aria-live="polite">{statusText(status)}</p></div>
      {canInspect && <Button type="button" size="icon-sm" variant="ghost" aria-label={t("workspace.refreshSubagent")} title={t("workspace.refreshSubagent")} disabled={!active || loading} onClick={() => setRevision(value => value + 1)}><RefreshCw size={16} /></Button>}</header>
    {!canInspect ? <p className="workspace-picker-empty">{t("workspace.subagentPrivate")}</p>
      : error ? <div className="workspace-picker-error" role="alert"><p>{localizedError(error)}</p><Button type="button" variant="outline" size="sm" disabled={!active || loading} onClick={() => setRevision(value => value + 1)}>{t("workspace.retry")}</Button></div>
        : !detail ? <p className="workspace-picker-empty" role="status">{active ? t("workspace.loadingSubagent") : t("workspace.detailsWhenSelected")}</p> : <>
          <div className="subagent-provenance">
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
          <div className="message-content subagent-result" onClickCapture={event => previewFileLink(event, sessionId, onOpenFile)}>{detail.output ? <Markdown remarkPlugins={[remarkGfm]}>{detail.output}</Markdown> : <p className="workspace-picker-empty">{t("workspace.noSavedResponse")}</p>}</div>
           <details onKeyDown={closeDetailsOnEscape}><summary>{t("workspace.recordedSteps", { number: formatNumber(detail.steps.length) })}</summary><ol className="subagent-steps">{detail.steps.map((step, index) => <li key={`${step.timestamp}:${index}`}><span>{step.kind === "run_completed" ? t("workspace.stepCompleted") : step.kind === "run_failed" ? t("workspace.stepFailed") : step.kind}{step.tool ? ` · ${toolLabel(step.tool)}` : ""}</span>{Number.isFinite(Date.parse(step.timestamp)) && <time dateTime={step.timestamp}>{formatDate(step.timestamp, { timeStyle: "medium" })}</time>}</li>)}</ol></details>
        </>}
  </section>
}
