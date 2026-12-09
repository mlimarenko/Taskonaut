import React, { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Archive, ChevronDown, FolderPlus, GitMerge, GitPullRequest, GitPullRequestClosed, GitPullRequestDraft, Inbox, Pencil, Pin, Trash2 } from "lucide-react"
import { Button, Popover, PopoverContent, PopoverTrigger } from "@piping-space/ui"
import { ActionItem, ActionMenu, SessionMenu, sessionHash, sessionIsReadOnly, sessionKey, useSessionActions } from "./session-actions"
import type { SessionFolder, SidebarSession } from "./session-actions"
import { currentDragSession, movableSession, SESSION_DRAG_TYPE, sessionCreatedByMe, sessionDrop, sessionPlacement } from "./sidebar-drag"
import type { SessionDrag, SessionDropTarget, SidebarDragContext } from "./sidebar-drag"
import { sessionTree } from "./session-tree"
import { useI18n, t as translate, formatNumber, formatAge } from "./i18n"
import slackLogo from "./assets/slack-logo.svg"
import "./sidebar-layout.css"
export type { SessionFolder, SidebarSession } from "./session-actions"
export type SessionListView = "active" | "archived" | "deleted"
export function sessionStatusLabel(status: string): string {
  switch (status) {
    case 'waiting': return translate('nav.needsInput')
    case 'failed': return translate('nav.failed')
    case 'queued': return translate('nav.queued')
    case 'running': return translate('nav.running')
    case 'saving': return translate('nav.saving')
    case 'idle': return translate('nav.idle')
    case 'starting': return translate('nav.starting')
    case 'stopping': return translate('nav.stopping')
    case 'stopped': return translate('nav.stopped')
    case 'completed': return translate('nav.completed')
    case 'cancelled': return translate('nav.cancelled')
    default: return status
  }
}
type PullRequestSummary = NonNullable<SidebarSession["pull_requests"]>[number]
type OpenPullRequest = (sessionId: string, url: string) => void

const pullRequestStates = {
  ready: { label: "nav.prReady", plural: "nav.readyPullRequests", Icon: GitPullRequest },
  draft: { label: "nav.prDraft", plural: "nav.draftPullRequests", Icon: GitPullRequestDraft },
  merged: { label: "nav.prMerged", plural: "nav.mergedPullRequests", Icon: GitMerge },
  closed: { label: "nav.prClosed", plural: "nav.closedPullRequests", Icon: GitPullRequestClosed },
} as const

function sharedTitlePrefixes(sessions: readonly SidebarSession[]) {
  const titles = [...new Set(sessions.map(session => session.title))].sort()
  const offsets = new Map<string, number>()
  for (let index = 1; index < titles.length; index += 1) {
    const previous = titles[index - 1], title = titles[index]
    let shared = 0
    while (shared < previous.length && previous[shared] === title[shared]) shared += 1
    if (shared < 32) continue
    // Keep the first distinguishing word, rather than a fixed suffix which
    // might be identical too. The full title remains the link's name.
    for (const value of [previous, title]) {
      if (shared >= value.length) continue
      const start = value.lastIndexOf(" ", shared) + 1
      const offset = start > shared - 16 ? start : shared
      offsets.set(value, Math.max(offsets.get(value) ?? 0, offset))
    }
  }
  return offsets
}

function pullRequestState(pr: PullRequestSummary) {
  if (!pr.accessible || !pr.url || pr.state === "unknown") return null
  if (pr.state === "open") return pr.draft === false ? "ready" : pr.draft === true ? "draft" : null
  return pr.state === "merged" || pr.state === "closed" ? pr.state : null
}

function PullRequestIndicator({ session, state, requests, onOpen }: {
  session: SidebarSession; state: keyof typeof pullRequestStates; requests: PullRequestSummary[]; onOpen?: OpenPullRequest
}) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const { label, plural: pluralKey, Icon } = pullRequestStates[state]
  const plural = t(pluralKey)
  const description = `${plural}: ${formatNumber(requests.length)}. ${requests.map(pr => `${pr.repository}#${pr.number}: ${pr.title}`).join("; ")}`
  const content = <><Icon size={13} aria-hidden="true" /><span>{requests.length > 1 && state === "ready" ? t('nav.prsReady') : requests.length > 1 && state === "merged" ? t('nav.prsMerged') : t(label)}</span></>
  const className = `session-pr-indicator session-pr-${state}`
  if (!onOpen) return <span className={className} title={description}><span className="visually-hidden">{description}</span><span className="session-pr-content" aria-hidden="true">{content}</span></span>
  if (requests.length === 1) return <Button type="button" variant="ghost" size="xs" className={className} title={description} aria-label={description} onClick={() => onOpen(session.id, requests[0].url)}>{content}</Button>
  return <Popover open={open} onOpenChange={setOpen}>
    <PopoverTrigger asChild><Button type="button" variant="ghost" size="xs" className={className} title={description} aria-label={description}>{content}</Button></PopoverTrigger>
    <PopoverContent className="native-session-menu sidebar-pr-menu" align="start" side="bottom" collisionPadding={12} aria-label={t('nav.requestsForSession', { requests: plural, name: session.title })}>
      <p>{plural}</p>
      {requests.map(pr => <Button key={pr.url} type="button" variant="ghost" onClick={() => { setOpen(false); onOpen(session.id, pr.url) }}>
        <Icon size={15} aria-hidden="true" /><span>{pr.title || `${pr.repository}#${pr.number}`}<small>{pr.repository}#{pr.number}</small></span>
      </Button>)}
    </PopoverContent>
  </Popover>
}

function PullRequestIndicators({ session, onOpen }: { session: SidebarSession; onOpen?: OpenPullRequest }) {
  const groups = new Map<keyof typeof pullRequestStates, PullRequestSummary[]>()
  const seen = new Set<string>()
  for (const pr of session.pull_requests ?? []) {
    const state = pullRequestState(pr)
    if (!state || seen.has(pr.url)) continue
    seen.add(pr.url)
    groups.set(state, [...(groups.get(state) ?? []), pr])
  }
  return [...groups].map(([state, requests], index) => <React.Fragment key={state}>
    {index > 0 && <span className="session-meta-separator" aria-hidden="true">·</span>}
    <PullRequestIndicator session={session} state={state} requests={requests} onOpen={onOpen} />
  </React.Fragment>)
}

function readExpansion(key: string, version: number, fallback: string[]): string[] {
  try {
    const raw = localStorage.getItem(key)
    const value: unknown = raw === null ? null : JSON.parse(raw)
    if (value && typeof value === "object" && "version" in value && value.version === version
      && "expanded" in value && Array.isArray(value.expanded)) {
      return [...new Set(value.expanded.filter((item): item is string => typeof item === "string"))]
    }
  } catch {}
  return fallback
}

export function SessionSidebar({ sessions, folders, selected, userId, view, onViewChange, onOpenPullRequest, onOpenSideChat, hasMore, loading, loaded, failed, notice, onLoadMore }: {
  sessions: SidebarSession[]; folders: SessionFolder[]; selected: string; userId: string
  view: SessionListView; onViewChange: (view: SessionListView) => void
  onOpenPullRequest?: OpenPullRequest
  onOpenSideChat?: (session: SidebarSession) => void
  hasMore?: boolean; loading?: boolean; loaded: boolean; failed: boolean; notice?: string; onLoadMore?: () => void
}) {
  const { t } = useI18n()
  const { openEditor, edit, busy, userId: actionsUserId } = useSessionActions()
  const titleOffsets = useMemo(() => sharedTitlePrefixes(sessions), [sessions])
  const activeDrag = useRef<SessionDrag | null>(null)
  const current = useRef<SidebarDragContext>({ userId, actionsUserId, view, busy, sessions, folders })
  current.current = { userId, actionsUserId, view, busy, sessions, folders }
  const [dragging, setDragging] = useState<string | null>(null)
  const [dropTarget, setDropTarget] = useState<string | null>(null)
  const [dropNotice, setDropNotice] = useState<string | (() => string)>("")
  const clearDrag = useCallback(() => {
    activeDrag.current = null; setDragging(null); setDropTarget(null)
  }, [])
  useEffect(() => {
    const cancel = () => clearDrag()
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape") clearDrag() }
    const hidden = () => { if (document.hidden) clearDrag() }
    window.addEventListener("dragend", cancel)
    window.addEventListener("drop", cancel)
    window.addEventListener("blur", cancel)
    window.addEventListener("keydown", escape)
    window.addEventListener("taskonaut:access-changed", cancel)
    window.addEventListener("taskonaut:signed-out", cancel)
    document.addEventListener("visibilitychange", hidden)
    return () => {
      activeDrag.current = null
      window.removeEventListener("dragend", cancel)
      window.removeEventListener("drop", cancel)
      window.removeEventListener("blur", cancel)
      window.removeEventListener("keydown", escape)
      window.removeEventListener("taskonaut:access-changed", cancel)
      window.removeEventListener("taskonaut:signed-out", cancel)
      document.removeEventListener("visibilitychange", hidden)
    }
  }, [clearDrag])
  useEffect(clearDrag, [userId, actionsUserId, view, busy, clearDrag])
  useEffect(() => {
    if (activeDrag.current && !currentDragSession(activeDrag.current, current.current)) clearDrag()
  }, [sessions, clearDrag])
  useEffect(() => {
    if (dropTarget?.startsWith("folder:") && !folders.some(folder => `folder:${folder.id}` === dropTarget)) setDropTarget(null)
  }, [folders, dropTarget])
  const [expandedGroups, setExpandedGroups] = useState(() =>
    readExpansion(`taskonaut-native-folders:${userId}`, 4, ["recent", "participated", "shared"]))
  const toggle = (key: string) => setExpandedGroups(previous => {
    const next = previous.includes(key) ? previous.filter(item => item !== key) : [...previous, key]
    try { localStorage.setItem(`taskonaut-native-folders:${userId}`, JSON.stringify({ version: 4, expanded: next })) } catch {}
    return next
  })
  const tree = useMemo(() => sessionTree(sessions), [sessions])
  const list = useRef<HTMLElement>(null)
  const revealedSelection = useRef(false)
  // Returning from the empty archive focuses the list immediately. Rows may
  // arrive later; move to the first one only while focus is still on the list,
  // so a user who already reached the composer keeps it.
  const returnToList = useRef(false)
  useEffect(() => {
    if (!returnToList.current) return
    const target = list.current
    if (view !== "active" || !target || document.activeElement !== target) { returnToList.current = false; return }
    const row = target.querySelector<HTMLElement>(".session-row a")
    if (row) { returnToList.current = false; row.focus() }
    else if (loaded && !loading) returnToList.current = false
  }, [view, sessions, loaded, loading])
  const [expandedAgents, setExpandedAgents] = useState(() =>
    readExpansion(`taskonaut-subagents:${userId}`, 1, []))
  const saveExpandedAgents = (next: string[]) => {
    try { localStorage.setItem(`taskonaut-subagents:${userId}`, JSON.stringify({ version: 1, expanded: next })) } catch {}
    return next
  }
  // A selected child must be reachable even when its parent was collapsed:
  // open the exact ancestor chain before the scroll effect looks for the row.
  useEffect(() => {
    if (!selected) return
    const selectedRow = sessions.find(row => row.id === selected || sessionHash(row) === selected
      || (row.source === "legacy" && selected === `run=${row.id}`))
    if (!selectedRow) return
    const ancestors: SidebarSession[] = []
    let parent = tree.parents.get(sessionKey(selectedRow))
    while (parent) {
      const key = sessionKey(parent)
      if (ancestors.some(row => sessionKey(row) === key)) break
      ancestors.push(parent)
      parent = tree.parents.get(key)
    }
    if (!ancestors.length) return
    setExpandedAgents(previous => {
      const missing = ancestors.map(sessionKey).filter(key => !previous.includes(key))
      return missing.length ? saveExpandedAgents([...previous, ...missing]) : previous
    })
  }, [selected, sessions, tree])
  // Reopening the rail (or a phone drawer) resumes at the current conversation
  // instead of the top of the list; later navigation never moves the user's scroll.
  useEffect(() => {
    if (revealedSelection.current || !selected || !sessions.length) return
    const row = list.current?.querySelector<HTMLElement>(".session-row.selected")
    if (!row || row.offsetParent === null) return
    revealedSelection.current = true
    row.scrollIntoView({ block: "nearest", inline: "nearest" })
  }, [selected, sessions, expandedAgents])
  const hiddenOrphanKeys = new Set(tree.orphans.map(sessionKey))
  const deletedRoots = sessions.filter(row => !row.parent_session_id)
  const displaySessions = view === "deleted" ? deletedRoots : sessions.filter(row => !hiddenOrphanKeys.has(sessionKey(row)))
  const roots = view === "deleted" ? deletedRoots : tree.roots
  const nativeRows = roots.filter(row => !sessionIsReadOnly(row))
  const placements = new Map(nativeRows.map(row => [row, sessionPlacement(row, folders, userId)]))
  const unfiled = roots.filter(row => sessionIsReadOnly(row)
    ? !row.pinned && !row.folder : ["recent", "participated", "shared"].includes(placements.get(row)!.kind))
  const pinned = roots.filter(row => sessionIsReadOnly(row) ? row.pinned : placements.get(row)!.kind === "pinned")
  const legacyFolders = [...new Map(roots.filter(row => sessionIsReadOnly(row) && row.folder).map(row =>
    [`${row.source ?? "native"}:${row.folder_id ?? row.folder}`, { key: `${row.source ?? "native"}:${row.folder_id ?? row.folder}`, name: row.folder! }],
  )).values()]
  const participated = unfiled.filter(row => row.participated && !sessionCreatedByMe(row, userId))
  const recent = unfiled.filter(row => sessionCreatedByMe(row, userId))
  // Readable shared conversations are not "mine" and need no participation;
  // they still belong in the rail instead of disappearing behind the palette.
  const shared = unfiled.filter(row => !sessionIsReadOnly(row) && placements.get(row)?.kind === "shared")
  function startDrag(event: React.DragEvent<HTMLDivElement>, row: SidebarSession) {
    if (busy || view === "deleted" || userId !== actionsUserId || !movableSession(row) ||
      (event.target instanceof Element && event.target.closest("button, input, textarea, select, [role='menuitem']"))) {
      event.preventDefault(); return
    }
    const drag: SessionDrag = { version: 1, userId, sessionId: row.id, nonce: crypto.randomUUID() }
    event.dataTransfer.clearData()
    event.dataTransfer.setData(SESSION_DRAG_TYPE, JSON.stringify(drag))
    event.dataTransfer.effectAllowed = "move"
    activeDrag.current = drag
    setDragging(row.id); setDropTarget(null); setDropNotice("")
  }
  function accepts(event: React.DragEvent, target: SessionDropTarget): boolean {
    return event.dataTransfer.types.includes(SESSION_DRAG_TYPE) &&
      Boolean(currentDragSession(activeDrag.current, current.current)) &&
      (target.kind !== "folder" || current.current.folders.some(folder => folder.id === target.folderId))
  }
  function dragOver(event: React.DragEvent, target: SessionDropTarget, key: string) {
    // Payload data is protected until drop; the in-memory source and MIME type
    // must both belong to this mounted sidebar before showing a drop affordance.
    if (!accepts(event, target)) return
    event.preventDefault(); event.stopPropagation()
    event.dataTransfer.dropEffect = "move"
    setDropTarget(key)
  }
  function leaveDrop(event: React.DragEvent<HTMLElement>, key: string) {
    if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return
    setDropTarget(previous => previous === key ? null : previous)
  }
  function drop(event: React.DragEvent, target: SessionDropTarget) {
    if (!accepts(event, target)) return
    event.preventDefault(); event.stopPropagation()
    const raw = event.dataTransfer.getData(SESSION_DRAG_TYPE), drag = activeDrag.current, context = current.current
    const move = sessionDrop(raw, drag, context, target)
    clearDrag()
    if (!move) { setDropNotice(() => () => translate('nav.moveChanged')); return }
    setExpandedGroups(previous => {
      const next = previous.includes(move.expand) ? previous : [...previous, move.expand]
      try { localStorage.setItem(`taskonaut-native-folders:${userId}`, JSON.stringify({ version: 3, expanded: next })) } catch {}
      return next
    })
    const message = () => sessionDrop(raw, drag, context, target)?.message ?? ""
    if (!move.changed) { setDropNotice(() => message); return }
    setDropNotice("")
    // SessionActions applies the move immediately and rolls it back if saving fails.
    void edit(move.row, move.body, message)
  }
  function onListBackground(event: React.DragEvent<HTMLElement>): boolean {
    return !(event.target instanceof Element && event.target.closest(".session-group, button"))
  }
  function rows(items: SidebarSession[], depth = 0): React.ReactNode {
    return items.map(row => {
      const readOnly = sessionIsReadOnly(row)
      const statusLabel = readOnly ? t('nav.readOnlyHistory') : row.unread ? t('nav.unread') : sessionStatusLabel(row.status)
      const active = row.source === "legacy" ? selected === `run=${row.id}` || selected === sessionHash(row) : selected === row.id
      const key = sessionKey(row), descendants = view === "deleted" ? [] : tree.children.get(key) ?? []
      const expanded = expandedAgents.includes(key)
      const metaStatus = row.deleted ? t('nav.deleted') : readOnly ? t('nav.readOnlyHistory')
        : row.status === "waiting" ? t('nav.needsInput') : row.status === "failed" ? t('nav.failed')
          : row.status === 'queued' ? t('nav.queued') : row.status === 'running' ? t('nav.running') : row.status === 'saving' ? t('nav.saving') : ""
      const metaStatusClass = `session-meta-status ${!readOnly && !row.deleted && row.status === "waiting" ? "needs-input" : !readOnly && !row.deleted && row.status === "failed" ? "failed" : ""}`
      const hasVisiblePullRequests = (row.pull_requests ?? []).some(pr => pullRequestState(pr) !== null)
      const indicatorState = !readOnly && ["running", "queued", "saving"].includes(row.status) ? "working"
        : !readOnly && row.status === "waiting" ? "waiting" : !readOnly && row.status === "failed" ? "failed" : ""
      const metaItems: React.ReactNode[] = []
      if (!readOnly && row.pinned && placements.get(row)?.kind === "folder") metaItems.push(<Pin size={12} aria-label={t('nav.pinnedSession')} />)
      if (metaStatus) metaItems.push(<span className={metaStatusClass}>{metaStatus}</span>)
      else if (hasVisiblePullRequests) metaItems.push(<PullRequestIndicators session={row} onOpen={row.deleted ? undefined : onOpenPullRequest} />)
      else if (!depth) {
        const updated = formatAge(row.updated_at)
        if (updated) metaItems.push(<span>{updated}</span>)
      }
      if (row.surface === "slack") metaItems.push(<img className="session-slack-logo" src={slackLogo} width={14} height={14} alt={t('nav.slackConversation')} title={t('nav.slackConversation')} />)
      const openAside = !readOnly && !row.deleted && row.parent_session_id && onOpenSideChat
        ? () => onOpenSideChat(row) : undefined
      const offset = titleOffsets.get(row.title)
      const dotState = !readOnly && !row.deleted ? indicatorState || (row.unread ? "unread" : "") : ""
      return <div key={key} className={`session-branch ${depth ? "session-branch-step" : ""}`}>
      <div data-session-key={key} draggable={!busy && view !== "deleted" && userId === actionsUserId && movableSession(row)}
        onDragStart={event => startDrag(event, row)} onDragEnd={clearDrag}
        className={`session-row ${depth ? "session-child" : ""} ${descendants.length ? "session-parent" : ""} ${active ? "selected" : ""} ${row.unread ? "unread" : ""} ${dragging === row.id ? "session-dragging" : ""}`}>
      <span className="session-lead">
        {descendants.length > 0 ? <Button type="button" variant="ghost" size="icon-xs" className="session-children-toggle"
          aria-label={t(expanded ? 'nav.collapseAgents' : 'nav.expandAgents', { name: row.title })} aria-expanded={expanded}
          aria-controls={`subagents-${encodeURIComponent(key)}`}
          onClick={() => setExpandedAgents(previous => saveExpandedAgents(expanded ? previous.filter(value => value !== key) : [...previous, key]))}>
          <ChevronDown className={expanded ? "" : "closed"} size={12} />
        </Button> : depth ? <span className="session-step-marker" aria-hidden="true" /> : null}
      </span>
      <a draggable={false} href={row.deleted || row.deleting ? undefined : `#${sessionHash(row)}`} title={row.title} aria-label={`${row.title} — ${statusLabel}`} aria-current={active && !row.deleted && !row.deleting ? "page" : undefined}>
         {offset === undefined ? <span className="session-title">{row.title}</span> :
           <span className="session-title session-title-distinct" aria-hidden="true">
             <span>{row.title.slice(0, offset).trimEnd()}…</span>
             <span>… {row.title.slice(offset).trimStart()}</span>
           </span>}
         {(dotState || metaItems.length > 0) && <span className="session-row-meta">
           {dotState && <span className={`session-indicator ${dotState}`} aria-hidden="true" />}
           {metaItems.map((item, index) => <span className="session-meta-item" key={index}>
             {index > 0 && <span className="session-meta-separator" aria-hidden="true">·</span>}{item}
           </span>)}
         </span>}
      </a>
      <div className="session-row-actions">
        <SessionMenu session={row} onOpenSideChat={openAside} />
      </div>
    </div>
    {descendants.length > 0 && <div id={`subagents-${encodeURIComponent(key)}`} className="session-children" role="group" aria-label={t('nav.subagentsOf', { name: row.title })} hidden={!expanded}>{rows(descendants, depth + 1)}</div>}
    </div>})
  }
  function section(key: string, label: string, items: SidebarSession[], folder?: SessionFolder) {
    const expanded = expandedGroups.includes(key)
    const target: SessionDropTarget | null = folder ? { kind: "folder", folderId: folder.id }
      : ["recent", "participated", "shared"].includes(key) ? { kind: "unfiled" } : null
    const dropKey = folder ? `folder:${folder.id}` : key
    return <section key={key} className={`session-group ${dropTarget === dropKey ? "session-drop-target" : ""}`}
      onDragOver={event => { if (target) dragOver(event, target, dropKey) }}
      onDragLeave={event => leaveDrop(event, dropKey)}
      onDrop={event => { if (target) drop(event, target) }}>
      <div className="session-group-heading"><Button variant="ghost" className="session-group-toggle" aria-expanded={expanded} aria-controls={`sessions-${encodeURIComponent(key)}`} onClick={() => toggle(key)}><ChevronDown className={expanded ? "" : "closed"} size={12} /><span className="session-group-label">{label}</span><small className="session-group-count">{formatNumber(items.length)}</small></Button>
        {folder && <ActionMenu label={t('nav.folderActions', { name: folder.name })}>{close => <>
          <ActionItem disabled={busy} onClick={() => { close(); openEditor({ action: "folder-rename", folder }) }}><Pencil />{t('nav.renameFolder')}</ActionItem>
          <ActionItem disabled={busy} onClick={() => { close(); openEditor({ action: "folder-remove", folder }) }}><Trash2 />{t('nav.removeFolder')}</ActionItem>
        </>}</ActionMenu>}
      </div>
      <div id={`sessions-${encodeURIComponent(key)}`} hidden={!expanded}>{rows(items)}{!items.length && <p className="folder-empty">{loading && !sessions.length ? t('nav.loadingSessions') : folder ? t('nav.folderEmpty') : t('nav.sectionEmpty')}</p>}</div>
    </section>
  }
  function showActive() {
    returnToList.current = true
    onViewChange("active")
    list.current?.focus()
  }
  function archivedEmpty() {
    if (loading) return <p className="empty-rail muted" role="status">{t('nav.loadingSessions')}</p>
    if (failed) return <p className="empty-rail muted" role="alert">{t('nav.searchFailed')}</p>
    if (!loaded) return <p className="empty-rail muted" role="status">{t('nav.loadingSessions')}</p>
    return <div className="session-empty">
      <p role="status">{t('nav.archiveEmpty')}</p>
      <Button type="button" variant="outline" size="sm" onClick={showActive}>{t('nav.showActive')}</Button>
    </div>
  }
  return <>
    <div className="rail-caption">
      <span className="rail-caption-title">{view === "archived" ? t('nav.archived') : view === "deleted" ? t('nav.deleted') : t('nav.sessions')}</span>
      <small className="rail-caption-count">{formatNumber(displaySessions.length)}{hasMore ? "+" : ""}</small>
      <div className="rail-caption-actions">
        <ActionMenu label={t('nav.sessions')} header>{close => <>
          <ActionItem disabled={busy} onClick={() => { close(); openEditor({ action: "folder-create" }) }}><FolderPlus />{t('nav.newFolder')}</ActionItem>
          <ActionItem onClick={() => { close(); onViewChange(view === "archived" ? "active" : "archived") }}>
            {view === "archived" ? <Inbox /> : <Archive />}{view === "archived" ? t('nav.sessions') : t('nav.archived')}
          </ActionItem>
          <ActionItem onClick={() => { close(); onViewChange(view === "deleted" ? "active" : "deleted") }}>
            {view === "deleted" ? <Inbox /> : <Trash2 />}{view === "deleted" ? t('nav.sessions') : t('nav.deleted')}
          </ActionItem>
        </>}</ActionMenu>
      </div>
    </div>
    {dropNotice && <p className="sidebar-drop-notice" role="status">{typeof dropNotice === 'function' ? dropNotice() : dropNotice}</p>}
    <nav ref={list} tabIndex={-1} aria-label={t('nav.conversations')} className={`session-list ${dropTarget === "unfiled" ? "session-drop-target" : ""}`}
      onDragOver={event => { if (onListBackground(event)) dragOver(event, { kind: "unfiled" }, "unfiled") }}
      onDragLeave={event => leaveDrop(event, "unfiled")}
      onDrop={event => { if (onListBackground(event)) drop(event, { kind: "unfiled" }) }}>
      {view === "archived" && !sessions.length
        ? archivedEmpty()
        : view === "deleted" ? <>{rows(displaySessions)}{!displaySessions.length && <p className="empty-rail muted">{t('nav.noDeleted')}</p>}</> : <>
        {pinned.length > 0 && section("pinned", t('nav.pinned'), pinned)}
        {folders.map(folder => section(folder.id, folder.name, nativeRows.filter(row =>
          placements.get(row)?.key === folder.id).sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))), folder))}
        {legacyFolders.map(folder => section(`history-folder:${folder.key}`, folder.name, sessions.filter(row =>
          sessionIsReadOnly(row) && !row.pinned && `${row.source ?? "native"}:${row.folder_id ?? row.folder}` === folder.key)))}
        {participated.length > 0 && section("participated", t('nav.participated'), participated)}
        {recent.length > 0 && section("recent", t('nav.recent'), recent)}
        {shared.length > 0 && section("shared", t('nav.sharedSessions'), shared)}
        {/* An empty group repeats one message per heading; the list states the
            empty workspace once instead. Folders keep their own hint because
            they are a drop target with a real action behind the prose. */}
        {!pinned.length && !folders.length && !legacyFolders.length && !participated.length && !recent.length && !shared.length &&
          <p className="empty-rail muted">{loading && !sessions.length ? t('nav.loadingSessions') : t('nav.sectionEmpty')}</p>}
      </>}
      {notice && <p className="empty-rail muted" role="status">{notice}</p>}
      {hasMore && onLoadMore && <Button className="sidebar-load-more" variant="ghost" disabled={loading} onClick={onLoadMore}>{loading ? t('nav.loading') : t('nav.showMore')}</Button>}
    </nav>
  </>
}
