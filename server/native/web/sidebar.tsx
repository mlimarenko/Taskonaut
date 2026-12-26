import React, { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { ChevronDown, GitMerge, GitPullRequest, GitPullRequestClosed, GitPullRequestDraft, MessageSquarePlus, Pencil, Pin, Trash2 } from "lucide-react"
import { Button, Popover, PopoverContent, PopoverTrigger } from "@/components/ui"
import { ActionItem, ActionMenu, SessionMenu, sessionHash, sessionIsReadOnly, sessionKey, useSessionActions } from "./session-actions"
import type { SessionFolder, SidebarSession } from "./session-actions"
import { currentDragSession, movableSession, SESSION_DRAG_TYPE, sessionCreatedByMe, sessionDrop, sessionPlacement } from "./sidebar-drag"
import type { SessionDrag, SessionDropTarget, SidebarDragContext } from "./sidebar-drag"
import { sessionTree } from "./session-tree"
import { SidebarView } from "./sidebar-view"
import { sessionListPreferences, sessionListPreferencesUpdate, moveSession, sessionGroups, type Preferences } from "./session-order"
import type { SessionListPreferencesInput, SessionListPreferencesOutput } from "./generated/api"
import { Bot, GripVertical, MessageSquare } from "lucide-react"
import { useLoadMoreFocus } from "./use-load-more-focus"
import { historyNoticeView, type HistorySourceStates } from "./history-notice"
import { useI18n, t as translate, formatNumber, formatAge } from "./i18n"
import { sessionTitleText } from "./session-title-text"
import slackLogo from "./assets/slack-logo.svg"
import "./sidebar-layout.css"
export type { SessionFolder, SidebarSession } from "./session-actions"
export type SessionListView = "active" | "archived" | "deleted"

// Folders and ancestors can put new sessions anywhere in the rendered tree.
function nextSessionAction(list: HTMLElement, previous: Set<string>, pageKeys: ReadonlySet<string>, hasMore: boolean) {
  let last: HTMLElement | null = null
  for (const row of list.querySelectorAll<HTMLElement>("[data-session-key]")) {
    if (!row.getClientRects().length) continue
    const action = row.querySelector<HTMLElement>("a[href], .session-menu-trigger")
    if (!action) continue
    const key = row.dataset.sessionKey!
    if (pageKeys.has(key) && !previous.has(key)) return action
    last = action
  }
  if (hasMore) return null
  return last ?? list.querySelector<HTMLElement>(".session-group-toggle") ?? list
}

function navigateSessions(event: React.KeyboardEvent<HTMLElement>) {
  const link = event.target
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
      !(link instanceof HTMLAnchorElement) || !link.matches(".session-row > a[href]")) return
  const row = link.parentElement!
  const toggle = row.querySelector<HTMLButtonElement>(".session-children-toggle")
  const expanded = toggle?.getAttribute("aria-expanded") === "true"
  let destination: HTMLElement | null | undefined
  switch (event.key) {
    case "ArrowLeft":
      if (expanded) toggle?.click()
      else destination = row.closest(".session-children")?.previousElementSibling?.querySelector("a[href]")
        ?? row.closest(".session-group")?.querySelector(".session-group-toggle")
      break
    case "ArrowRight":
      if (!toggle) return
      if (!expanded) toggle.click()
      else destination = row.nextElementSibling?.querySelector("a[href]")
      break
    case "ArrowUp":
    case "ArrowDown": {
      const links = Array.from(event.currentTarget.querySelectorAll<HTMLAnchorElement>(".session-row > a[href]"))
        .filter(item => item.getClientRects().length)
      destination = links[links.indexOf(link) + (event.key === "ArrowUp" ? -1 : 1)]
      break
    }
    default: return
  }
  event.preventDefault()
  destination?.focus()
}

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

function shortAge(value: string) {
  const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(value)) / 60000))
  const [amount, unit] = minutes < 60 ? [minutes, "minute"] as const : minutes < 1440
    ? [Math.floor(minutes / 60), "hour"] as const : [Math.floor(minutes / 1440), "day"] as const
  return new Intl.NumberFormat(document.documentElement.lang || "en", { style: "unit", unit, unitDisplay: "narrow" }).format(amount)
}

function sharedTitlePrefixes(sessions: readonly SidebarSession[], newChatLabel: string) {
  const titles = [...new Set(sessions.map(session => sessionTitleText(session.title, newChatLabel)))].sort()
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
    <PopoverContent className="native-session-menu sidebar-pr-menu" align="start" side="bottom" collisionPadding={12} aria-label={t('nav.requestsForSession', { requests: plural, name: sessionTitleText(session.title, t('nav.newSession')) })}>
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
  return [...groups].map(([state, requests]) =>
    <PullRequestIndicator key={state} session={session} state={state} requests={requests} onOpen={onOpen} />)
}

const touchHoldMilliseconds = 480
const touchSlopPixels = 10
type TouchGesture = { id: number; x: number; y: number; timer: number; frame: number; moved: boolean }

function dropTargetAt(x: number, y: number, list: HTMLElement | null): { key: string; target: SessionDropTarget } | null {
  const element = document.elementFromPoint(x, y)
  if (!element || !list?.contains(element)) return null
  const group = element.closest<HTMLElement>(".session-group")
  const key = group ? group.dataset.dropKey : element.closest("button") ? null : "unfiled"
  if (!key) return null
  return { key, target: key.startsWith("folder:") ? { kind: "folder", folderId: key.slice(7) } : { kind: "unfiled" } }
}

const groupExpansionVersion = 4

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

export function FolderActionItems({ busy, individual, close, onCreateChat, onRename, onRemove }: {
  busy: boolean; individual: boolean; close: () => void
  onCreateChat: () => void; onRename: () => void; onRemove: () => void
}) {
  const { t } = useI18n()
  return <>
    {individual && <ActionItem disabled={busy} onClick={() => { close(); onCreateChat() }}><MessageSquarePlus />{t('nav.newSession')}</ActionItem>}
    <ActionItem disabled={busy} onClick={() => { close(); onRename() }}><Pencil />{t('nav.renameFolder')}</ActionItem>
    <ActionItem className="menu-danger" disabled={busy} onClick={() => { close(); onRemove() }}><Trash2 />{t('nav.removeFolder')}</ActionItem>
  </>
}

export function SessionSidebar({ sessions, folders, selected, userId, individual, view, sessionList, saveSessionList, onViewChange, onOpenPullRequest, onOpenSideChat, pageKeys, hasMore, loading, loaded, failed, notice, partial, sources, onLoadMore, onRetry }: {
  sessions: SidebarSession[]; folders: SessionFolder[]; selected: string; userId: string; individual: boolean
  view: SessionListView; sessionList: SessionListPreferencesOutput
  saveSessionList: (preferences: SessionListPreferencesInput) => Promise<SessionListPreferencesOutput>
  onViewChange: (view: SessionListView) => void
  onOpenPullRequest?: OpenPullRequest
  onOpenSideChat?: (session: SidebarSession) => void
  pageKeys: ReadonlySet<string>; hasMore: boolean; loading: boolean; loaded: boolean; failed: boolean; notice: string
  partial: boolean; sources: HistorySourceStates; onLoadMore: () => void; onRetry: () => void
}) {
  const { t } = useI18n()
  const { openEditor, edit, createFolderChat, busy, userId: actionsUserId } = useSessionActions()
  const newChatLabel = t('nav.newSession')
  const [prefs, setPrefs] = useState(() => sessionListPreferences(sessionList))
  const prefsNow = useRef(prefs)
  const confirmedPrefs = useRef(prefs)
  const pendingPrefs = useRef<Preferences | null>(null)
  const savingPrefs = useRef(false)
  const [saveFailed, setSaveFailed] = useState(false)
  const mode = view === "active" ? prefs.mode : "folders"
  const unreadOnly = view === "active" && prefs.unreadOnly
  const manual = view === "active" && prefs.sort === "manual"
  useEffect(() => {
    const confirmed = sessionListPreferences(sessionList)
    confirmedPrefs.current = confirmed
    if (!savingPrefs.current && pendingPrefs.current === null) {
      prefsNow.current = confirmed
      setPrefs(confirmed)
    }
  }, [sessionList])
  async function persistPrefs() {
    if (savingPrefs.current) return
    savingPrefs.current = true
    try {
      while (pendingPrefs.current) {
        const candidate = pendingPrefs.current
        pendingPrefs.current = null
        setSaveFailed(false)
        const confirmed = sessionListPreferences(await saveSessionList(sessionListPreferencesUpdate(candidate)))
        confirmedPrefs.current = confirmed
        if (pendingPrefs.current === null) {
          prefsNow.current = confirmed
          setPrefs(confirmed)
        }
      }
    } catch {
      pendingPrefs.current = null
      prefsNow.current = confirmedPrefs.current
      setPrefs(confirmedPrefs.current)
      setSaveFailed(true)
    } finally {
      savingPrefs.current = false
      if (pendingPrefs.current) void persistPrefs()
    }
  }
  const changeView = (patch: Partial<Preferences>) => {
    const next = { ...prefsNow.current, ...patch }
    prefsNow.current = next
    pendingPrefs.current = next
    setPrefs(next)
    if (!savingPrefs.current) void persistPrefs()
  }
  const titleOffsets = useMemo(() => sharedTitlePrefixes(sessions, newChatLabel), [sessions, newChatLabel])
  const activeDrag = useRef<SessionDrag | null>(null)
  const current = useRef<SidebarDragContext>({ userId, actionsUserId, view, busy, sessions, folders })
  current.current = { userId, actionsUserId, view, busy, sessions, folders }
  const [dragging, setDragging] = useState<string | null>(null)
  const [dropTarget, setDropTarget] = useState<string | null>(null)
  const [dropNotice, setDropNotice] = useState<string | (() => string)>("")
  const list = useRef<HTMLElement>(null)
  const touch = useRef<TouchGesture | null>(null)
  const suppressClick = useRef(false)
  const clearTouch = useCallback(() => {
    const gesture = touch.current
    if (!gesture) return
    window.clearTimeout(gesture.timer)
    cancelAnimationFrame(gesture.frame)
    touch.current = null
  }, [])
  const clearDrag = useCallback(() => {
    clearTouch()
    activeDrag.current = null; setDragging(null); setDropTarget(null)
  }, [clearTouch])
  useEffect(() => {
    const rail = list.current
    const interrupt = (event: PointerEvent) => {
      if (touch.current && touch.current.id !== event.pointerId) clearDrag()
      if (event.isPrimary) suppressClick.current = false
    }
    // Keep native scrolling up to the hold threshold; React's passive listener cannot stop a later pan.
    const preventPan = (event: TouchEvent) => {
      if (touch.current && activeDrag.current && event.cancelable) event.preventDefault()
    }
    rail?.addEventListener("touchmove", preventPan, { passive: false })
    window.addEventListener("pointerdown", interrupt, true)
    const cancel = () => clearDrag()
    const escape = (event: KeyboardEvent) => { if (event.key === "Escape") clearDrag() }
    const hidden = () => { if (document.hidden) clearDrag() }
    window.addEventListener("dragend", cancel)
    window.addEventListener("drop", cancel)
    window.addEventListener("blur", cancel)
    window.addEventListener("pagehide", cancel)
    window.addEventListener("keydown", escape)
    window.addEventListener("taskonaut:access-changed", cancel)
    window.addEventListener("taskonaut:signed-out", cancel)
    document.addEventListener("visibilitychange", hidden)
    return () => {
      clearTouch()
      activeDrag.current = null
      rail?.removeEventListener("touchmove", preventPan)
      window.removeEventListener("pointerdown", interrupt, true)
      window.removeEventListener("dragend", cancel)
      window.removeEventListener("drop", cancel)
      window.removeEventListener("blur", cancel)
      window.removeEventListener("pagehide", cancel)
      window.removeEventListener("keydown", escape)
      window.removeEventListener("taskonaut:access-changed", cancel)
      window.removeEventListener("taskonaut:signed-out", cancel)
      document.removeEventListener("visibilitychange", hidden)
    }
  }, [clearDrag, clearTouch])
  useEffect(clearDrag, [userId, actionsUserId, view, busy, mode, unreadOnly, clearDrag])
  useEffect(() => {
    if (activeDrag.current && !currentDragSession(activeDrag.current, current.current)) clearDrag()
  }, [sessions, clearDrag])
  useEffect(() => {
    if (dropTarget?.startsWith("folder:") && !folders.some(folder => `folder:${folder.id}` === dropTarget)) setDropTarget(null)
  }, [folders, dropTarget])
  const groupExpansionKey = `taskonaut-native-folders:${userId}`
  const [expandedGroups, setExpandedGroups] = useState(() =>
    readExpansion(groupExpansionKey, groupExpansionVersion, ["pinned", "recent", "participated", "shared"]))
  const updateExpandedGroups = (update: (previous: string[]) => string[]) => setExpandedGroups(previous => {
    const next = update(previous)
    if (next !== previous) {
      try { localStorage.setItem(groupExpansionKey, JSON.stringify({ version: groupExpansionVersion, expanded: next })) } catch {}
    }
    return next
  })
  const toggle = (key: string) => updateExpandedGroups(previous =>
    previous.includes(key) ? previous.filter(item => item !== key) : [...previous, key])
  const expandGroup = (key: string) => updateExpandedGroups(previous =>
    previous.includes(key) ? previous : [...previous, key])
  const tree = useMemo(() => sessionTree(sessions), [sessions])
  const grouped = sessionGroups(tree, { ...prefs, mode, unreadOnly, sort: view === "active" ? prefs.sort : "recent" })
  const manualKeys = grouped.roots.map(sessionKey)
  const labels = { today: t('nav.today'), yesterday: t('nav.yesterday'), lastWeek: t('nav.lastWeek'),
    older: t('nav.older'), unread: t('nav.unread'), read: t('nav.read') }
  function reorder(from: string, to: string, after: boolean) {
    if (!manual || userId !== actionsUserId || busy) return
    changeView({ order: moveSession(prefs.order, manualKeys, from, to, after) })
  }
  function manualTarget(element: Element | null, y: number) {
    const row = element?.closest<HTMLElement>(".session-list > .session-branch > .session-row")
    const key = row?.dataset.sessionKey
    if (!row || !key || !list.current?.contains(row)) return null
    const bounds = row.getBoundingClientRect()
    const after = y > bounds.top + bounds.height / 2
    return { key, after, marker: `${after ? "after" : "before"}:${key}` }
  }
  function manualDrop(raw: string, target: ReturnType<typeof manualTarget>) {
    const drag = activeDrag.current
    if (drag && raw === JSON.stringify(drag) && target) {
      const source = currentDragSession(drag, current.current)
      if (source) reorder(sessionKey(source), target.key, target.after)
    }
    clearDrag()
  }
  const captionActions = useRef<HTMLDivElement>(null)
  const pinFocus = useRef<string | null>(null)
  const revealedSelection = useRef<string | null>(null)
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
  // Reveal the actual rendered path once. Background reads must not undo a
  // manual collapse or scroll the list back while the user is browsing it.
  React.useLayoutEffect(() => {
    const key = pinFocus.current
    const row = key ? sessionElement(key) : list.current?.querySelector<HTMLElement>(".session-row.selected")
    const rowKey = row?.dataset.sessionKey
    if (!row || !rowKey) {
      if (!key) revealedSelection.current = null
      return
    }
    const group = row.closest<HTMLElement>(".session-group")?.dataset.groupKey
    const ancestors: string[] = []
    for (let parent = tree.parents.get(rowKey); parent; parent = tree.parents.get(sessionKey(parent))) {
      ancestors.push(sessionKey(parent))
    }
    const path = JSON.stringify([view, group, ...ancestors, rowKey])
    if (!key && revealedSelection.current === path) return
    if (group && mode === "folders" && !expandedGroups.includes(group)) expandGroup(group)
    if (group && mode !== "folders" && expandedGroups.includes(`closed:${group}`)) toggle(`closed:${group}`)
    const missing = ancestors.filter(id => !expandedAgents.includes(id))
    if (missing.length) setExpandedAgents(saveExpandedAgents([...expandedAgents, ...missing]))
    if (!key && row.getClientRects().length) {
      revealedSelection.current = path
      row.scrollIntoView({ block: "nearest", inline: "nearest" })
    }
  }, [selected, tree, folders, view, mode, unreadOnly, expandedGroups, expandedAgents])
  React.useLayoutEffect(() => {
    const key = pinFocus.current
    if (!key) return
    const button = sessionElement(key)?.querySelector<HTMLButtonElement>(".session-menu-trigger")
    if (button && !button.getClientRects().length) return
    pinFocus.current = null
    const target = button ?? listAction()
    target?.focus()
  }, [sessions, expandedAgents, expandedGroups])
  const hiddenOrphanKeys = new Set(tree.orphans.map(sessionKey))
  const deletedRoots = sessions.filter(row => !row.parent_session_id)
  const displaySessions = view === "deleted" ? deletedRoots : sessions.filter(row => grouped.visible(row) && !hiddenOrphanKeys.has(sessionKey(row)))
  const historyNotice = historyNoticeView({ partial, sources, notice })
  const complete = loaded && !loading && !failed && !hasMore && !historyNotice
  const noRows = !displaySessions.length
  const retry = failed || historyNotice?.retry
  // The retry action re-reads the same listing through the shared refresh. If
  // the missing part is still unavailable focus stays on the button; once the
  // notice clears, focus returns to the list instead of the unmounted control.
  const retryFocus = useLoadMoreFocus({
    loading,
    snapshot: () => view,
    resolve: before => before === view && !retry ? list.current : null,
    onMore: onRetry,
  })
  const { buttonProps } = useLoadMoreFocus({
    loading,
    snapshot: () => ({ view, keys: new Set(displaySessions.map(sessionKey)) }),
    resolve: before => {
      if (before.view !== view || !loaded) return null
      // A failed page unmounts the load-more control and renders the retry
      // action in its place, so the pending focus belongs to that action.
      if (failed) return retryFocus.buttonProps.ref.current
      return list.current ? nextSessionAction(list.current, before.keys, pageKeys, hasMore) : null
    },
    onMore: onLoadMore,
  })
  const roots = view === "deleted" ? deletedRoots : grouped.roots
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
  const shared = unfiled.filter(row => !row.participated && !sessionCreatedByMe(row, userId))
  function dragSource(event: React.SyntheticEvent<HTMLDivElement>, row: SidebarSession): SessionDrag | null {
    if (!event.currentTarget.draggable || activeDrag.current ||
      (event.target instanceof Element && event.target.closest("button, input, textarea, select, [role='menuitem']"))) return null
    return { version: 1, userId, sessionId: row.id, nonce: crypto.randomUUID() }
  }
  function beginDrag(drag: SessionDrag) {
    activeDrag.current = drag
    setDragging(drag.sessionId); setDropTarget(null); setDropNotice("")
  }
  function startTouchHold(event: React.PointerEvent<HTMLDivElement>, row: SidebarSession) {
    if (event.pointerType !== "touch" || !event.isPrimary) return
    const drag = dragSource(event, row)
    if (!drag) return
    const gesture = { id: event.pointerId, x: event.clientX, y: event.clientY, timer: 0, frame: 0, moved: false }
    touch.current = gesture
    gesture.timer = window.setTimeout(() => {
      if (touch.current !== gesture) return
      if (!currentDragSession(drag, current.current)) return clearTouch()
      beginDrag(drag)
      suppressClick.current = true
    }, touchHoldMilliseconds)
  }
  function previewTouch() {
    const gesture = touch.current, rail = list.current
    if (!gesture || !rail) return
    const bounds = rail.getBoundingClientRect()
    const { x, y } = gesture
    if (x >= bounds.left && x < bounds.right && y >= bounds.top && y < bounds.bottom) {
      const before = rail.scrollTop
      if (y < bounds.top + 24) rail.scrollTop -= 7
      else if (y > bounds.bottom - 24) rail.scrollTop += 7
      if (rail.scrollTop !== before) gesture.frame = requestAnimationFrame(previewTouch)
    }
    setDropTarget(manual ? manualTarget(document.elementFromPoint(x, y), y)?.marker ?? null : dropTargetAt(x, y, rail)?.key ?? null)
  }
  function moveTouch(event: React.PointerEvent) {
    const gesture = touch.current
    if (gesture?.id !== event.pointerId) return
    if (!gesture.moved) {
      if (Math.hypot(event.clientX - gesture.x, event.clientY - gesture.y) <= touchSlopPixels) return
      if (!activeDrag.current) return clearTouch()
      gesture.moved = true
    }
    gesture.x = event.clientX
    gesture.y = event.clientY
    cancelAnimationFrame(gesture.frame)
    gesture.frame = requestAnimationFrame(previewTouch)
  }
  function endTouch(event: React.PointerEvent) {
    const gesture = touch.current, drag = activeDrag.current
    if (gesture?.id !== event.pointerId) return
    if (!drag) return clearTouch()
    if (manual) return manualDrop(JSON.stringify(drag), gesture.moved ? manualTarget(document.elementFromPoint(event.clientX, event.clientY), event.clientY) : null)
    const found = gesture.moved && dropTargetAt(event.clientX, event.clientY, list.current)
    if (found) applyDrop(JSON.stringify(drag), found.target)
    else clearDrag()
  }
  function startDrag(event: React.DragEvent<HTMLDivElement>, row: SidebarSession) {
    const drag = dragSource(event, row)
    if (!drag || touch.current) { event.preventDefault(); return }
    event.dataTransfer.clearData()
    event.dataTransfer.setData(SESSION_DRAG_TYPE, JSON.stringify(drag))
    event.dataTransfer.effectAllowed = "move"
    beginDrag(drag)
  }
  function accepts(event: React.DragEvent, target: SessionDropTarget): boolean {
    return mode === "folders" && event.dataTransfer.types.includes(SESSION_DRAG_TYPE) &&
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
  // Mouse drops and touch release share one validated write path.
  function applyDrop(raw: string, target: SessionDropTarget) {
    const drag = activeDrag.current, context = current.current
    if (!drag) return
    const move = sessionDrop(raw, drag, context, target)
    clearDrag()
    if (!move) { setDropNotice(() => () => translate('nav.moveChanged')); return }
    expandGroup(move.expand)
    const message = () => sessionDrop(raw, drag, context, target)?.message ?? ""
    if (!move.changed) { setDropNotice(() => message); return }
    setDropNotice("")
    // SessionActions applies the move immediately and rolls it back if saving fails.
    void edit(move.row, move.body, message)
  }
  function drop(event: React.DragEvent, target: SessionDropTarget) {
    if (!accepts(event, target)) return
    event.preventDefault(); event.stopPropagation()
    applyDrop(event.dataTransfer.getData(SESSION_DRAG_TYPE), target)
  }
  function onListBackground(event: React.DragEvent<HTMLElement>): boolean {
    return !(event.target instanceof Element && event.target.closest(".session-group, button"))
  }
  function sessionElement(key: string) {
    return list.current?.querySelector<HTMLElement>(`[data-session-key="${CSS.escape(key)}"]`)
  }
  function listAction() {
    return captionActions.current?.querySelector<HTMLButtonElement>(".sidebar-view-trigger") ?? null
  }
  function focusAfterEdit(key: string) {
    return sessionElement(key)?.closest(".session-group")?.querySelector<HTMLButtonElement>(".session-group-toggle") ?? listAction()
  }
  function rows(items: SidebarSession[], depth = 0): React.ReactNode {
    return items.map(row => {
      const readOnly = sessionIsReadOnly(row)
      const statusLabel = readOnly ? t('nav.readOnlyHistory') : row.unread ? t('nav.unread') : sessionStatusLabel(row.status)
      const active = row.source === "legacy" ? selected === `run=${row.id}` || selected === sessionHash(row) : selected === row.id
      const key = sessionKey(row), descendants = view === "deleted" ? [] : (tree.children.get(key) ?? []).filter(grouped.visible)
      const sortable = manual && !depth && !busy && userId === actionsUserId
      const position = sortable ? manualKeys.indexOf(key) : -1
      const expanded = expandedAgents.includes(key)
      const metaStatus = row.deleted ? t('nav.deleted') : readOnly ? t('nav.readOnlyHistory')
        : row.status === "waiting" ? t('nav.needsInput') : row.status === "failed" ? t('nav.failed')
          : row.status === 'queued' ? t('nav.queued') : row.status === 'running' ? t('nav.running') : row.status === 'saving' ? t('nav.saving') : ""
      const hasVisiblePullRequests = (row.pull_requests ?? []).some(pr => pullRequestState(pr) !== null)
      const indicatorState = !readOnly && ["running", "queued", "saving"].includes(row.status) ? "working"
        : !readOnly && row.status === "waiting" ? "waiting" : !readOnly && row.status === "failed" ? "failed" : ""
      const metaItems: React.ReactNode[] = []
      if (row.pinned && (mode !== "folders" || placements.get(row)?.kind === "folder")) metaItems.push(<Pin size={12} aria-label={t('nav.pinnedSession')} />)
      if (!metaStatus && hasVisiblePullRequests) metaItems.push(<PullRequestIndicators session={row} onOpen={row.deleted ? undefined : onOpenPullRequest} />)
      if (row.surface === "slack") metaItems.push(<img className="session-slack-logo" src={slackLogo} width={14} height={14} alt={t('nav.slackConversation')} title={t('nav.slackConversation')} />)
      const openAside = !readOnly && !row.deleted && row.parent_session_id && onOpenSideChat
        ? () => onOpenSideChat(row) : undefined
      const displayTitle = sessionTitleText(row.title, newChatLabel)
      const updated = formatAge(row.updated_at)
      const offset = titleOffsets.get(displayTitle)
      const dotState = !readOnly && !row.deleted ? indicatorState || (row.unread ? "unread" : "") : ""
      // A PR control is a real action, not part of the title link. Keep it in a
      // sibling meta line so the chat link and the MR target never nest.
      const pullRequestMeta = Boolean(!metaStatus && hasVisiblePullRequests)
      const meta = (dotState || metaItems.length > 0) ? <span className="session-row-meta">
        {dotState && <span className={`session-indicator ${dotState}`} aria-hidden="true" />}
        {metaItems.map((item, index) => <React.Fragment key={index}>{item}</React.Fragment>)}
      </span> : null
      return <div key={key} className="session-branch">
      <div data-session-key={key} draggable={(sortable || mode === "folders") && !busy && view !== "deleted" && userId === actionsUserId && movableSession(row)}
        style={dropTarget === `before:${key}` ? { boxShadow: "inset 0 2px var(--ui-primary)" } :
          dropTarget === `after:${key}` ? { boxShadow: "inset 0 -2px var(--ui-primary)" } : undefined}
        onDragOver={event => {
          if (!sortable || !activeDrag.current || !event.dataTransfer.types.includes(SESSION_DRAG_TYPE)) return
          event.preventDefault()
          setDropTarget(manualTarget(event.currentTarget, event.clientY)?.marker ?? null)
        }}
        onDrop={event => {
          if (!sortable || !activeDrag.current) return
          event.preventDefault()
          manualDrop(event.dataTransfer.getData(SESSION_DRAG_TYPE), manualTarget(event.currentTarget, event.clientY))
        }}
        onDragStart={event => startDrag(event, row)} onDragEnd={clearDrag}
        onPointerDown={event => startTouchHold(event, row)}
        className={`session-row ${depth ? "session-child" : ""} ${descendants.length ? "session-parent" : ""} ${active ? "selected" : ""} ${row.unread ? "unread" : ""} ${dragging === row.id ? "session-dragging" : ""}`}>
      <span className="session-lead">
        {descendants.length > 0 ? <Button type="button" variant="ghost" size="icon-xs" className="session-children-toggle"
          aria-label={t(expanded ? 'nav.collapseAgents' : 'nav.expandAgents', { name: displayTitle })} aria-expanded={expanded}
          aria-controls={`subagents-${encodeURIComponent(key)}`}
          onClick={() => setExpandedAgents(previous => saveExpandedAgents(expanded ? previous.filter(value => value !== key) : [...previous, key]))}>
          <ChevronDown className={expanded ? "" : "closed"} size={12} />
        </Button> : depth ? <span className="session-step-marker" aria-hidden="true" /> :
          sortable && movableSession(row) ? <GripVertical size={14} aria-hidden="true" /> :
          row.surface === "automation" ? <Bot size={14} aria-hidden="true" /> : <MessageSquare size={13} aria-hidden="true" />}
      </span>
      <a draggable={false} href={row.deleted || row.deleting ? undefined : `#${sessionHash(row)}`} title={[displayTitle, metaStatus, updated].filter(Boolean).join(" · ")} aria-label={`${displayTitle} — ${statusLabel}`} aria-current={active && !row.deleted && !row.deleting ? "page" : undefined}>
         <span className="session-title">{offset === undefined ? (row.surface === "automation" ? displayTitle.replace(/^Automation · /, "") : displayTitle) : `… ${displayTitle.slice(offset).trimStart()}`}</span>
         {prefs.folder && row.folder && mode !== "folders" && <span className="session-folder-hint" title={row.folder}>{row.folder}</span>}
         {!pullRequestMeta && meta}
         {prefs.time && updated && <time dateTime={row.updated_at} title={updated}>{shortAge(row.updated_at!)}</time>}
      </a>
      {pullRequestMeta && meta}
      <div className="session-row-actions">
         <SessionMenu session={row} onOpenSideChat={openAside} onPinChange={() => { pinFocus.current = key }}
           orderActions={sortable ? { first: position === 0, last: position === manualKeys.length - 1,
             move: delta => reorder(key, manualKeys[position + delta], delta > 0) } : undefined}
           fallbackFocus={() => focusAfterEdit(key)} />
      </div>
    </div>
    {descendants.length > 0 && <div id={`subagents-${encodeURIComponent(key)}`} className="session-children" role="group" aria-label={t('nav.subagentsOf', { name: displayTitle })} hidden={!expanded}>{rows(descendants, depth + 1)}</div>}
    </div>})
  }
  function section(key: string, label: string, items: SidebarSession[], folder?: SessionFolder) {
    const expanded = mode === "folders" ? expandedGroups.includes(key) : !expandedGroups.includes(`closed:${key}`)
    const target: SessionDropTarget | null = folder ? { kind: "folder", folderId: folder.id }
      : ["recent", "participated", "shared"].includes(key) ? { kind: "unfiled" } : null
    const dropKey = folder ? `folder:${folder.id}` : key
    if (unreadOnly && !items.length) return null
    return <section key={key} data-group-key={key} className={`session-group ${dropTarget === dropKey ? "session-drop-target" : ""}`}
      data-drop-key={target ? dropKey : undefined}
      onDragOver={event => { if (target) dragOver(event, target, dropKey) }}
      onDragLeave={event => leaveDrop(event, dropKey)}
      onDrop={event => { if (target) drop(event, target) }}>
      <div className="session-group-heading"><Button variant="ghost" className="session-group-toggle" aria-expanded={expanded} aria-controls={`sessions-${encodeURIComponent(key)}`} onClick={() => toggle(mode === "folders" ? key : `closed:${key}`)}><ChevronDown className={expanded ? "" : "closed"} size={12} /><span className="session-group-label">{label}</span>{prefs.counts && (items.length > 0 || complete) && <small className="session-group-count">{formatNumber(items.length)}</small>}</Button>
        {folder && <ActionMenu label={t('nav.folderActions', { name: folder.name })}>{close => <FolderActionItems
          busy={busy} individual={individual} close={close}
          onCreateChat={() => void createFolderChat(folder)}
          onRename={() => openEditor({ action: "folder-rename", folder })}
          onRemove={() => openEditor({ action: "folder-remove", folder, fallbackFocus: listAction })} />}</ActionMenu>}
      </div>
      <div id={`sessions-${encodeURIComponent(key)}`} hidden={!expanded}>{rows(items)}{complete && !items.length && <p className="folder-empty">{folder ? t('nav.folderEmpty') : t('nav.sectionEmpty')}</p>}</div>
    </section>
  }
  function showActive() {
    returnToList.current = true
    onViewChange("active")
    list.current?.focus()
  }
  const empty = noRows && complete && (view !== "active" || !folders.length || unreadOnly || mode !== "folders")
  function listStatus() {
    if (failed) return t(loading ? 'nav.loadingSessions' : 'nav.searchFailed')
    if (historyNotice) return historyNotice.text
    if (noRows && (!loaded || loading)) return t('nav.loadingSessions')
    if (noRows && unreadOnly) return t('nav.noUnread')
    if (empty) return t(view === "archived" ? 'nav.archiveEmpty' : view === "deleted" ? 'nav.noDeleted' : 'nav.sectionEmpty')
    return null
  }
  const status = listStatus()
  return <>
    <div className="rail-caption">
      <span className="rail-caption-title">{view === "archived" ? t('nav.archived') : view === "deleted" ? t('nav.deleted') : t('nav.sessions')}</span>
      {prefs.counts && (!noRows || complete) && <small className="rail-caption-count">{formatNumber(displaySessions.length)}{hasMore ? "+" : ""}</small>}
      <div ref={captionActions} className="rail-caption-actions">
        <SidebarView prefs={prefs} change={changeView} view={view} onViewChange={onViewChange} busy={busy}
          createFolder={() => { changeView({ mode: "folders", sort: "recent", unreadOnly: false }); openEditor({ action: "folder-create" }) }} />
      </div>
    </div>
    {dropNotice && <p className="sidebar-drop-notice" role="status">{typeof dropNotice === 'function' ? dropNotice() : dropNotice}</p>}
    {saveFailed && <p className="sidebar-drop-notice" role="alert">{t('nav.preferencesSaveFailed')}</p>}
    <nav ref={list} tabIndex={-1} aria-label={t('nav.conversations')} onKeyDown={navigateSessions} className={`session-list ${dropTarget === "unfiled" ? "session-drop-target" : ""}`}
      onPointerMove={moveTouch} onPointerUp={endTouch}
      onPointerCancel={event => { if (touch.current?.id === event.pointerId) clearDrag() }}
      onLostPointerCapture={event => { if (touch.current?.id === event.pointerId) clearDrag() }}
      onContextMenu={event => { if (touch.current) event.preventDefault() }}
      onClickCapture={event => { if (event.detail && suppressClick.current) { event.preventDefault(); event.stopPropagation() } }}
      onDragOver={event => { if (onListBackground(event)) dragOver(event, { kind: "unfiled" }, "unfiled") }}
      onDragLeave={event => leaveDrop(event, "unfiled")}
      onDrop={event => { if (onListBackground(event)) drop(event, { kind: "unfiled" }) }}>
      {view === "deleted" ? rows(displaySessions) : mode === "none" ? rows(roots) : mode !== "folders" ?
        [...grouped.groups].map(([key, items]) => items.length ? section(key, labels[key as keyof typeof labels], items) : null)
        : (view === "active" || !noRows) && <>
        {pinned.length > 0 && section("pinned", t('nav.pinned'), pinned)}
        {folders.map(folder => section(folder.id, folder.name, nativeRows.filter(row =>
          placements.get(row)?.key === folder.id).sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))), folder))}
        {legacyFolders.map(folder => section(`history-folder:${folder.key}`, folder.name, roots.filter(row =>
          sessionIsReadOnly(row) && !row.pinned && `${row.source ?? "native"}:${row.folder_id ?? row.folder}` === folder.key)))}
        {participated.length > 0 && section("participated", t('nav.participated'), participated)}
        {recent.length > 0 && section("recent", t('nav.recent'), recent)}
        {shared.length > 0 && section("shared", t('nav.sharedSessions'), shared)}
        {dragging && !unfiled.length && sessions.some(row => row.id === dragging && row.folder) &&
          <p className="session-unfile-target">{t("nav.noFolder")}</p>}
      </>}
      {status && <div className="sidebar-history-status" role={failed && !loading ? "alert" : "status"}>
        <p>{status}</p>
        {unreadOnly && noRows && <Button variant="outline" size="sm" onClick={() => changeView({ unreadOnly: false })}>{t('nav.showAll')}</Button>}
        {retry && <Button type="button" variant="outline" size="sm" {...retryFocus.buttonProps}>{t('nav.retryHistory')}</Button>}
        {empty && view === "archived" && <Button type="button" variant="outline" size="sm" onClick={showActive}>{t('nav.showActive')}</Button>}
      </div>}
      {hasMore && !failed && <Button type="button" className="sidebar-load-more" variant="ghost" {...buttonProps}>
        {t(loading ? 'nav.loading' : 'nav.showMore')}
      </Button>}
    </nav>
  </>
}
