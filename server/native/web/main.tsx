import { SlackMessage } from "./slack-content"
import React, { useCallback, useEffect, useId, useLayoutEffect, useReducer, useRef, useState } from "react"
import { createRoot } from "react-dom/client"
import { Download, Eye, EyeOff, Check, Circle, ExternalLink, Info, Menu, MessageCircleQuestion, MessageSquare, PanelRight, Plus, Search, Users, X } from "lucide-react"
import { Button, ActionGroup, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, Field, Input, Textarea, TextField, useFocusVisibility } from "@/components/ui"
import { Card } from "@/components/ui/card"
import { AppFooter } from "./app-footer"
import { useRunNotifications, type RunObserver } from "./use-run-notifications"
import { SkillComposer } from "./skill-composer"
import { Composer, ComposerSubmit } from "./composer"
import { ConversationReadState, definitiveReadDenial } from "./conversation-read-state"
import { ConversationLifecycle, FirstGoalTerms, GoalChip, GoalEditor, GoalMessageLabel, GoalPanel, StopControl, goalCommandAction, type Goal } from "./goal"
import { goalPolicyDraft, goalPolicyTerms, storedGoalTerms } from "./goal-policy"
import { authoritativeFirstGoalOutcome, isDefinitiveSubmissionFailure } from "./first-goal-submission"
import { SkillMessage } from "./skill-content"
import { SkillMarkdown, SkillMarkdownProvider } from "./skill-markdown"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { TooltipProvider } from "@/components/ui/tooltip"
import "@/theme.css"
import "./style.css"
import "./product-shell.css"
import "./product-list.css"
import "./turn-failure.css"
import "./question-choices.css"
import "./model-selection.css"
import "./process-launch.css"
import { ApiError, csrfToken, resetAuthority, setAuthority, SendFailure } from "./api"
import { getMe, listPullRequestStatuses, startOidcSignIn, listSessionFolders, markSessionRead, type Me, type NewMessage, type PullRequestStatus } from "./generated/api"
import { cancelQueuedTurn, changeSessionVisibility, createSession, createSessionAnswer, createSessionMessage, getAuthConfig, getSession, getSessionActivity, getSessionPlan, listSessionMessages, loginWithPassword, logout, retrySlackDelivery, searchSessions, steerQueuedTurn, stopSession, updateQueuedTurn, type AuthConfig, type PendingRequests as Pending, type PlanStep, type SessionDetail, type SessionDetailSession, type SessionSearchPage, type TerminalDeliveryResult } from "./generated/api"
import { ConversationAccess } from "./conversation-access"
import { rememberChatVisibility } from "./chat-visibility-preference"
import { ProductListPages, ProductListSearch, RefreshButton, useRemoteListSearch } from "./product-list"
import { LaunchBlockerNotice, ProcessLaunchControl, useLaunchBlocker, useLaunchParameters, type LaunchFocusTarget } from "./process-launch"
import { canSubmitConversationInput, launchBlockerError, messageLaunchFields } from "./process-launch-state"
import { useTaskConnections } from "./task-connections"
import { listHistorySessions, searchHistory, type HistorySessionList, type SourcedHistorySession } from "./generated/api"
import { mergeHistorySources, type HistorySourceStates } from "./history-notice"
import { useMessageHighlight } from "./message-highlight"
import { downloadDebugTrace } from "./debug-trace"
import { deferredView } from "./deferred-view"
import { failedTurnsByRoot, newestFailedTurn, SaveWarningNotice, TurnFailure } from "./turn-failure"
import { AuxiliaryPanelNotice, activityForTurn, auxiliaryPanelMode, initialAuxiliaryReadState, type ActivityRead, type AuxiliaryReadState } from "./auxiliary-panel-state"
import { AttachButton, AttachmentPreviews, useAttachments, useFileDrop, FileDropOverlay } from "./attachments"
import slackLogo from "./assets/slack-logo.svg"
import { Home } from "./home"
import { clearHomeDraft, homeSessionStorage } from "./home-draft"
import { appBrand, BrandIdentity, BrandMark, BrandToggle, useDocumentTitle } from "./brand"
import { initializeAppearance } from "./appearance"
import { AppearanceToggle } from "./appearance-toggle"
import { initializeRum } from "./rum"
import { SpaceBackdrop } from "./space-backdrop"
import { activeSession, pollPullRequestStatuses, pollVisible, transientReadFailure } from "./polling"
import { BackgroundReadNotice, BackgroundReadProvider, useBackgroundRead } from "./background-read-state"
import { SessionSidebar, SessionFolder, SidebarSession, SessionListView } from "./sidebar"
import { ParentChatLink, SessionActionsProvider, SessionMenu, sessionIsReadOnly, sessionKey, useSessionActions, type ShowParent } from "./session-actions"
import { SessionTitle } from "./session-title"
import { useSessionUpdates } from "./use-session-updates"
import { WorkspaceOverview, SubagentPanel, WorkspaceResourceProvider, WorkspaceMenuKey } from "./workspace"
import { SwarmPanel } from "./swarm"
import { PullRequestPanel } from "./pull-request"
import { FilesPanel, OutputPanel } from "./output"
import { PanelTabs, emptyPanelState, panelReducer, useFileAccess, type AddTabKind, type PanelAction } from "./panel-tabs"
import { Notice } from "@/components/ui/alert"
import type { ActionSelection, OutputResource, WorkspaceTab } from "./workspace-types"
import { CommandPalette, COMMAND_PALETTE_ID, paletteModifier, type PaletteCurrentSession, type PaletteSearchAdapter, type PaletteSearchSnapshot, type PaletteSession } from "./command-palette"
import { continuationReference, formatHashWithParams, PaletteReturnStore, parseRouteHash, sessionReferenceHash, type SessionHashReference } from "./route-hash"
import { settingsPageTarget, settingsSection, settingsSectionRoute, settingsSectionVisible, visibleSettingsSections } from "./settings-navigation"
import { ShellNavigation } from "./shell-nav"
import { applyLiveEvent, activityJournal, emptyLiveTranscript, type ActivityItem, type LiveEvent } from "./live-transcript"
import { ModelEvidence, TurnProgress } from "./turn-progress"
import { closeDetailsOnEscape, focusUnclaimed } from "./disclosure"
import { toolLabel } from "./tool-labels"
import { activityEventLabel, capabilityName } from "./activity-events"
import { ActionPanel } from "./action-panel"
import { useWorkProgress } from "./use-work-progress"
import { currentWorkTool, isSavedAnswer, numberRuns, orderedWorkMessages, positionWorkSegments, rootTurn, unanchoredWorkSegments, workSegments, type AgentProgress, type WorkSegment } from "./work-timeline"
import { PanelRatioProvider, PanelResizeHandle } from "./panel-resize"
import { canSplitPanel } from "./panel-resize-state"
import { SidebarResizeHandle } from "./sidebar-resize"
import { WorkspaceOverlay, WorkspaceOverlayContent, WorkspaceOverlayTrigger } from "./workspace-overlay"
import { compactWorkspaceNavigation, NavigationDrawer, NavigationDrawerContent, NavigationDrawerTrigger } from "./navigation-drawer"
import { previewFileLink, type OpenFile } from "./file-links"
import { appendReceipt, firstMessage, reconcileHistory, trailingCorrection, waitsBehindActive, type Session, type Turn, type Message, type NewConversation } from "./conversation-state"
import { acceptUnconfirmedFirstGoal, acknowledgeGoalRead, clearConversationDraft, clearConversationDrafts, conversationDraftKey, submitConversationMessage, useConversationDraft } from "./conversation-draft"
import { classifyActionFailure, type FailureReason } from "./work-status-model"
import { ReasonCard } from "./work-status"
import { ProductCredentialRequest } from "./product-credentials"
import { QuestionChoices, pendingQuestionVisibility, questionActions } from "./question-choices"
import { BrowserLoginCard, type BrowserLoginMetadata, type LoginOutcome } from "./browser-login"
import { useI18n, t as translate, formatDate, formatNumber, InterfaceError, localizedError } from "./i18n"
import { LanguageProvider, LanguageSelector, useAccountLocale } from "./language-selector"
import { SidebarAccount } from "./sidebar-account"
import { UtilityAction } from "./utility-action"
import { reconcileAccountPreferences } from "./general-preferences"
import { en as chatEn } from "./locales/chat"

type UiIssueKey = 'chat.sessionReferenceChanged' | 'chat.continuationInvalid' | 'chat.continuationRefresh' | 'chat.invalidSignInDestination' | 'chat.accessChanged' | 'chat.historyChanged' | 'chat.submissionBusy' | 'chat.goalUploadPending' | 'chat.goalConnectionError' | 'chat.goalRefreshFailed' | 'chat.goalChangedRefreshFailed' | 'chat.goalAccessChanged' | 'chat.noGoal' | 'chat.messageRefreshFailed' | 'chat.goalListRefreshFailed'
type QueueIssueKey = "chat.sendNowGone" | "chat.sendNowStarted" | "chat.sendNowOwnRun" | "chat.queuedEditConflict"
class UiIssue extends Error {
  constructor(readonly key: UiIssueKey | QueueIssueKey, readonly reason?: unknown) { super(chatEn[key]) }
  localizedMessage(): string {
    return this.key === 'chat.goalListRefreshFailed' ? translate(this.key, { details: localizedError(this.reason) }) : translate(this.key)
  }
}
function queueIssue(reason: unknown) {
  if (reason instanceof ApiError) {
    if (reason.status === 404 && reason.details === "Message not found.") return new UiIssue("chat.sendNowGone")
    if (reason.status === 409 && reason.details === "The message changed. Review it before saving again.") return new UiIssue("chat.queuedEditConflict")
    if (reason.status === 409 && (reason.details === "This message has already started." || reason.details === "The message was already admitted. Send a correction instead.")) return new UiIssue("chat.sendNowStarted")
    if (reason.status === 409 && reason.details === "This message needs its own run. It will start after the active task.") return new UiIssue("chat.sendNowOwnRun")
  }
  return reason
}
const issueText = localizedError

const ComputerPanel = deferredView(() => import("./computer"), module => module.ComputerPanel)
import { AgentGraphSelectionNotice, resetHomeGraphDraft, useAgentGraphSelection } from "./agent-graph-selection"
import { navigateToGraphStep, requestOpenRunInspector, useLinkedGraphStep } from "./agent-graph-run"

const SettingsPage = deferredView(() => import("./settings"), module => module.SettingsPage)
const ProductHistory = deferredView(() => import("./product-history"), module => module.ProductHistory)
const ProductHistoryPrefix = deferredView(() => import("./product-history"), module => module.ProductHistoryPrefix)

type WorkspaceRequest = { sessionId: string; sequence: number; tab: "computer" | "pull-request" | "side-chat"; url?: string; child?: { id: string; title: string } }

/** A loaded session detail, or the optimistic view of a just-created conversation. */
type View = Partial<Omit<SessionDetail, "session" | "turns" | "messages">> & { session: Session & Partial<Pick<SessionDetailSession, "can_change_visibility" | "pending_visibility">>; turns: Turn[]; messages?: Message[] | null }
function metadataText(value: { [key: string]: unknown } | undefined, key: string): string | undefined {
  const item = value?.[key]
  return typeof item === "string" ? item : undefined
}
function browserLoginMetadata(value: { [key: string]: unknown } | undefined): BrowserLoginMetadata | undefined {
  return value && { kind: metadataText(value, "kind"), site: metadataText(value, "site"), reason: metadataText(value, "reason"), workspace_id: metadataText(value, "workspace_id") }
}

function currentRouteHash() {
  return parseRouteHash(location.hash)
}
function currentRoute() {
  return currentRouteHash().route
}
function decodeRoute(value: string) { try { return decodeURIComponent(value) } catch { return value } }
const searchPaletteSessions: PaletteSearchAdapter = async (query, { signal, limit, cursor }) => {
  const { data } = query
    ? await searchHistory({ query: { source: "all", limit, q: query, cursor: cursor ?? undefined }, signal })
    : await listHistorySessions({ query: { source: "all", limit, cursor: cursor ?? undefined }, signal })
  return { sessions: data.sessions, has_more: data.has_more, next_cursor: data.next_cursor ?? null, notice: data.notice ?? undefined, partial: data.partial, sources: data.sources }
}
/** History rows have no live workspace or save warning; the sidebar keeps its browser-local unread state. */
function historyRow(row: SourcedHistorySession): Session {
  return { ...row, unread: row.unread ?? undefined, workspace: undefined, save_warning: undefined }
}
type SessionReference = SessionHashReference
export { continuationReference, sessionReferenceHash }
function openSessionReference(session: SessionReference) {
  location.hash = sessionReferenceHash(session)
}
type StoredPaletteReturn = PaletteSearchSnapshot & { authScopeKey: string }
const paletteReturnStore = new PaletteReturnStore<StoredPaletteReturn>()
type InventoryState = { hasMore: boolean; loading: boolean; loaded: boolean; notice: string; pageKeys: Set<string>; partial: boolean; sources: HistorySourceStates }
const emptyInventory: InventoryState = { hasMore: false, loading: false, loaded: false, notice: "", pageKeys: new Set<string>(), partial: false, sources: {} }
function currentPaletteReturnId(): number | undefined {
  const state = history.state
  return state && typeof state === "object" && typeof (state as { taskonautPaletteReturnId?: unknown }).taskonautPaletteReturnId === "number"
    ? (state as { taskonautPaletteReturnId: number }).taskonautPaletteReturnId
    : undefined
}
function setCurrentPaletteReturnId(id: number | undefined) {
  const previous = history.state && typeof history.state === "object" ? { ...(history.state as Record<string, unknown>) } : {}
  if (id === undefined) delete previous.taskonautPaletteReturnId
  else previous.taskonautPaletteReturnId = id
  history.replaceState(previous, "")
}

function Choice({ value, onChange, options, label }: { value: string; onChange: (value: string) => void; options: { value: string; label: string }[]; label: string }) {
  return <Select value={value} onValueChange={onChange}>
    <SelectTrigger aria-label={label}><SelectValue /></SelectTrigger>
    <SelectContent>{options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent>
  </Select>
}

function App() {
  const { t } = useI18n()
  const [me, setMe] = useState<Me | null>(null)
  const [signInNotice, setSignInNotice] = useState<"policy" | "password" | null>(null)
  const localeRevision = useRef(0)
  useAccountLocale(me, patch => {
    ++localeRevision.current
    setMe(current => {
      if (!current || !me || current.user.id !== me.user.id || current.csrf !== me.csrf) return current
      return { ...current, preferences: { ...current.preferences, ...patch } }
    })
  })
  const [ready, setReady] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [refreshError, setRefreshError] = useState<unknown>(null)
  const [historyError, setHistoryError] = useState<unknown>(null)
  const [folders, setFolders] = useState<SessionFolder[]>([])
  const refreshVersion = useRef(0)
  const [sessions, setSessions] = useState<Session[]>([])
  const sessionsNow = useRef(sessions)
  sessionsNow.current = sessions
  const [sessionPageCount, setSessionPageCount] = useState(1)
  const [inventoryState, setInventoryState] = useState(emptyInventory)
  const [navigation, setNavigation] = useState(() => ({ route: currentRoute(), visit: 0 }))
  const navigationNow = useRef(navigation)
  const selectRoute = useCallback((route: string) => {
    const previous = navigationNow.current
    if (previous.route === route) return false
    const next = { route, visit: previous.visit + 1 }
    navigationNow.current = next
    setNavigation(next)
    return true
  }, [])
  const selected = navigation.route
  const [targetMessageId, setTargetMessageId] = useState<string | undefined>(() => currentRouteHash().targetMessageId)
  const [restoredPalette, setRestoredPalette] = useState<PaletteSearchSnapshot | null>(null)
  const [startPrivate, setStartPrivate] = useState(false)
  const [newChatIndex, setNewChatIndex] = useState(0)
  const homeAttachmentError = useRef<((reason: unknown) => void) | null>(null)
  const homeAttachments = useAttachments(reason => { homeAttachmentError.current?.(reason) })
  const registerHomeAttachmentError = useCallback((handler: ((reason: unknown) => void) | null) => {
    homeAttachmentError.current = handler
  }, [])
  const activeUserIdRef = useRef<string | undefined>(undefined)
  useEffect(() => {
    const previous = activeUserIdRef.current
    activeUserIdRef.current = me?.user.id
    if (previous && previous !== me?.user.id) {
      homeAttachments.clear()
      clearConversationDrafts(previous)
    }
  }, [me?.user.id])
  const [workspaceRequest, setWorkspaceRequest] = useState<WorkspaceRequest | null>(null)
  const [prStates, setPrStates] = useState<Record<string, PullRequestStatus[]>>({})
  const [prRefresh, setPrRefresh] = useState(0)
  const [listView, setListView] = useState<SessionListView>("active")
  const listViewRef = useRef(listView)
  listViewRef.current = listView
  const [mobileNav, setMobileNav] = useState(false)
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [sidebarHidden, setSidebarHidden] = useState(false)
  const [currentSession, setCurrentSession] = useState<Session | null>(null)
  const [initialConversation, setInitialConversation] = useState<{ scope: string; value: NewConversation } | null>(null)
  const [routeRevision, setRouteRevision] = useState(0)
  const [continued, setContinued] = useState<{ scope: string; original: string; id: string } | null>(null)
  const continuedNow = useRef(continued)
  continuedNow.current = continued
  const [nativeRoute, setNativeRoute] = useState<{ key: string; ready?: boolean; error?: unknown; view?: View } | null>(null)
  const settingsOpen = selected === "settings" || selected.startsWith("settings/")
  const settingsPage = settingsOpen ? selected.slice("settings/".length) || "overview" : undefined
  const historical = selected.startsWith("run=")
  const scopeKey = `${me?.user.id}:${me?.user.role}:${me?.user.individual}:${me?.csrf}`
  const scopeKeyNow = useRef(scopeKey)
  scopeKeyNow.current = scopeKey
  const connectionVersion = String(routeRevision)
  const catalogScope = `${scopeKey}:${listView}`
  const catalogReady = useRef<string | null>(null)
  const catalogRecovery = useBackgroundRead(catalogScope, () => { void refresh() })
  const sessionUpdates = useSessionUpdates(scopeKey)
  const latestRows = new Map(sessions.filter(row => !sessionIsReadOnly(row)).map(row => [row.id, row]))
  const optimisticSession = <T extends SidebarSession,>(row: T): T => {
    const latest = latestRows.get(row.id)
    return sessionUpdates.apply(sessionIsReadOnly(row) || !latest ? row : { ...row, pinned: latest.pinned, folder: latest.folder })
  }
  const routeScope = `${scopeKey}:${routeRevision}`, routeKey = `${routeScope}:${navigation.visit}:${selected}`
  const { notifications, hiddenRun } = useRunNotifications(routeScope)
  const originalId = historical ? decodeRoute(selected.slice(4)) : ""
  const acceptedStart = (initialConversation?.scope === scopeKey && initialConversation.value.session.id === selected)
    || currentSession?.id === selected
  const nativeSelected = !selected || settingsOpen ? "" : historical
    ? continued?.scope === routeScope && continued.original === originalId ? continued.id : ""
    : me?.product_mode !== "existing" || acceptedStart || (nativeRoute?.key === routeKey && nativeRoute.ready) ? selected : ""
  const prSessionIds = [...new Set([...sessions.filter(row => !row.deleted && !sessionIsReadOnly(row)).map(row => row.id), ...(nativeSelected ? [nativeSelected] : [])])].sort().join(",")
  const prScope = `${scopeKey}:${connectionVersion}:${prSessionIds}`
  const prLoaded = useRef<string | null>(null)
  const prRecovery = useBackgroundRead(`pull-requests:${prScope}`, () => setPrRefresh(value => value + 1))
  const routeError = nativeRoute?.key === routeKey ? nativeRoute.error : undefined
  useEffect(() => {
    if (!me || me.product_mode !== "existing" || !selected || settingsOpen || historical) return
    const controller = new AbortController(), key = routeKey
    // A native UUID can itself be an alias. Only the authenticated read adapter
    // may supply that mapping; ordinary session reads still enforce native ACLs.
    void getSession({ path: { session_id: selected }, query: { resolve: true, include_activity: false, include_messages: true }, signal: controller.signal }).then(({ data: value }) => {
      const session = value.reference
      if (controller.signal.aborted || currentRoute() !== selected) return
      if (!session || session.id !== selected || session.source !== "native") throw new UiIssue('chat.sessionReferenceChanged')
      if (session.source_session_id) {
        const reference = continuationReference(session, session.source_session_id)
        if (!reference) throw new UiIssue('chat.continuationInvalid')
        const original = session.source_session_id
        setContinued({ scope: routeScope, original, id: reference.id })
        const aliasParams = new URLSearchParams()
        const currentTarget = currentRouteHash().targetMessageId
        if (currentTarget) aliasParams.set("message", currentTarget)
        history.replaceState(history.state, "", `#${formatHashWithParams(`run=${original}`, aliasParams)}`)
        selectRoute(`run=${original}`)
      } else setNativeRoute({ key, ready: true, view: value })
    }).catch(reason => {
      if (!controller.signal.aborted && currentRoute() === selected) {
        if (definitiveReadDenial(reason)) {
          notifications.forget(selected)
          clearConversationDraft(conversationDraftKey(me.user.id, selected))
        }
        setCurrentSession(null); setInitialConversation(null); setContinued(null)
        setNativeRoute({ key, error: reason })
      }
    })
    return () => controller.abort()
  }, [me?.product_mode, selected, settingsOpen, historical, routeKey, routeScope, selectRoute, notifications])
  function openHistorySession(reference: SessionReference) {
    if (reference.source !== "native") { openSessionReference(reference); return }
    if (!historical || currentRoute() !== selected) return
    const authorized = continuationReference(reference, originalId)
    if (!authorized) { setError(new UiIssue('chat.continuationRefresh')); return }
    setContinued({ scope: routeScope, original: originalId, id: authorized.id })
    void refresh()
  }
  // Shared inventory refreshes own their errors here and resolve after handling
  // them. Consumers must not recast an inventory failure as a send/history error.
  const refresh = useCallback(async (signal?: AbortSignal) => {
    if (document.hidden) return
    const version = ++refreshVersion.current
    const updateCheckpoint = sessionUpdates.checkpoint()
    // Background polling keeps the existing list and pagination control quiet.
    // Explicit pagination sets loading before starting its new refresh.
    setInventoryState(previous => previous.loaded ? previous : { ...previous, loading: true })
    const inventory = async () => {
      const rows = new Map<string, Session>(), notices = new Set<string>()
      let sources: HistorySourceStates = {}
      let requestedPageStart: number | undefined, partial = false
      let cursor: string | null = null, hasMore = false
      for (let page = 0; page < sessionPageCount; page++) {
        const { data: next }: { data: HistorySessionList } = await listHistorySessions({ query: {
          source: "all", scope: "all", limit: 20, archived: listView === "archived", deleted: listView === "deleted", cursor: cursor ?? undefined,
        }, signal })
        // Action refreshes have no poll signal. A late page must not replace
        // the turn IDs being checked by the hidden tab.
        if (document.hidden || signal?.aborted || version !== refreshVersion.current || listViewRef.current !== listView) return null
        // Earlier pages are read again and may now include a new conversation.
        if (page > 0 && page === sessionPageCount - 1) requestedPageStart = rows.size
        for (const row of next.sessions.map(item => historyRow(item))) {
          let unread = row.unread
          if (row.source === "legacy" && row.read_marker_key && row.completion_marker) {
            try { unread = localStorage.getItem(row.read_marker_key) !== row.completion_marker } catch { unread = false }
          }
          rows.set(sessionKey(row), { ...row, unread })
        }
        for (const row of next.ancestors.map(item => historyRow(item))) {
          if (!rows.has(sessionKey(row))) rows.set(sessionKey(row), row)
        }
        if (next.notice) notices.add(next.notice)
        if (next.partial) partial = true
        sources = mergeHistorySources(sources, next.sources)
        hasMore = Boolean(next.has_more && next.next_cursor && next.next_cursor !== cursor)
        if (!hasMore) break
        cursor = next.next_cursor!
      }
      const sessions = [...rows.values()]
      const pageKeys = new Set(requestedPageStart === undefined ? [] : sessions.slice(requestedPageStart).map(sessionKey))
      return { rows: sessions, hasMore, notice: [...notices].join(" "), pageKeys, partial, sources }
    }
    try {
      const current = () => !signal?.aborted && version === refreshVersion.current && listViewRef.current === listView
      const [historyRead, foldersRead] = await Promise.allSettled([
        inventory().then(result => {
          if (result && current()) {
            sessionUpdates.acceptRead(updateCheckpoint, result.rows)
            result.rows.forEach(row => notifications.observe(row))
            setSessions(result.rows)
            setHistoryError("")
            setInventoryState({ loading: false, loaded: true, hasMore: result.hasMore, notice: result.notice, pageKeys: result.pageKeys, partial: result.partial, sources: result.sources })
          }
        }).catch(reason => {
          if (current()) {
            if (catalogReady.current !== catalogScope || !transientReadFailure(reason)) setHistoryError(reason)
            if (definitiveReadDenial(reason)) { notifications.clear(); setSessions([]) }
          }
          throw reason
        }),
        listSessionFolders({ signal }).then(({ data: groups }) => { if (current()) setFolders(groups) }),
      ])
      if (!current()) return
      // Permission failures take precedence even when the other reader is unavailable.
      if (historyRead.status === "rejected" && definitiveReadDenial(historyRead.reason)) throw historyRead.reason
      if (foldersRead.status === "rejected" && definitiveReadDenial(foldersRead.reason)) throw foldersRead.reason
      if (historyRead.status === "rejected") throw historyRead.reason
      if (foldersRead.status === "rejected") throw foldersRead.reason
      catalogReady.current = catalogScope
      catalogRecovery.success()
      setRefreshError("")
    } catch (reason) {
      if (signal?.aborted || version !== refreshVersion.current) return
      if (definitiveReadDenial(reason)) { notifications.clear(); setSessions([]) }
      // Catalog recovery never becomes an action failure or replays a write.
      if (catalogRecovery.fail(reason, catalogReady.current === catalogScope)) setRefreshError("")
      else {
        catalogReady.current = null
        setRefreshError(reason)
      }
    } finally {
      if (version === refreshVersion.current) setInventoryState(previous => ({ ...previous, loading: false }))
    }
  }, [listView, sessionPageCount, sessionUpdates, notifications, catalogScope, catalogRecovery])

  useEffect(() => {
    getMe().then(({ data: value }) => { setAuthority(value); setMe(value) }).catch(() => {}).finally(() => setReady(true))
    const signedOut = (event: Event) => {
      const signedOutUserId = activeUserIdRef.current
      if (signedOutUserId) {
        clearHomeDraft(homeSessionStorage(), signedOutUserId)
        resetHomeGraphDraft(signedOutUserId)
      }
      clearConversationDrafts()
      homeAttachments.clear()
      paletteReturnStore.clear()
      setRestoredPalette(null)
      const detail = event instanceof CustomEvent ? event.detail : null
      setSignInNotice(detail === "authentication-policy-applied" ? "policy" : detail === "password-changed" ? "password" : null)
      ++refreshVersion.current; resetAuthority(); setMe(null); setSessions([]); setHistoryError(""); setSessionPageCount(1); setInventoryState(emptyInventory); setFolders([]); setWorkspaceRequest(null); setPrStates({}); setCurrentSession(null); setInitialConversation(null); setPaletteOpen(false); setContinued(null); setNativeRoute(null); setRouteRevision(value => value + 1)
    }
    const accessChanged = () => {
      paletteReturnStore.clear()
      setRestoredPalette(null)
      clearConversationDrafts()
      const requestCsrf = csrfToken()
      ++refreshVersion.current
      setSessions([]); setHistoryError(""); setFolders([]); setPrStates({}); setPrRefresh(value => value + 1); setCurrentSession(null); setInitialConversation(null); setPaletteOpen(false)
      setSessionPageCount(1); setInventoryState(emptyInventory)
      setContinued(null); setNativeRoute(null); setRouteRevision(value => value + 1)
      const readRevision = localeRevision.current
      void getMe().then(({ data: value }) => { if (csrfToken() === requestCsrf) { setAuthority(value); setMe(current => reconcileAccountPreferences(current, value, readRevision, localeRevision.current)) } }, () => {})
    }
    const navigate = () => {
      const parsed = currentRouteHash()
      const id = parsed.route
      const alias = continuedNow.current
      if (alias && (id === alias.id || id === `run=${alias.original}`)) {
        // Revisiting the same logical conversation through its native alias
        // must not discard an in-progress composer or its panel tabs.
        const aliasParams = new URLSearchParams()
        if (parsed.targetMessageId) aliasParams.set("message", parsed.targetMessageId)
        history.replaceState(history.state, "", `#${formatHashWithParams(`run=${alias.original}`, aliasParams)}`)
        selectRoute(`run=${alias.original}`); setTargetMessageId(parsed.targetMessageId); setMobileNav(false)
        return
      }
      setTargetMessageId(parsed.targetMessageId); setMobileNav(false)
      // Step and message links can change without leaving the resolved conversation.
      if (selectRoute(id)) {
        setCurrentSession(null); setContinued(null); setNativeRoute(null)
        if (id) setStartPrivate(false)
        setWorkspaceRequest(request => request?.sessionId === id ? request : null)
      }
      const returnId = currentPaletteReturnId()
      const restored = returnId !== undefined ? paletteReturnStore.read(returnId, scopeKeyNow.current) : null
      if (restored) {
        setRestoredPalette(restored)
        setPaletteOpen(true)
      } else {
        setRestoredPalette(null)
      }
    }
    window.addEventListener("taskonaut:signed-out", signedOut)
    window.addEventListener("taskonaut:access-changed", accessChanged)
    window.addEventListener("hashchange", navigate)
    window.addEventListener("popstate", navigate)
    return () => { window.removeEventListener("taskonaut:access-changed", accessChanged); window.removeEventListener("taskonaut:signed-out", signedOut); window.removeEventListener("hashchange", navigate); window.removeEventListener("popstate", navigate) }
  }, [selectRoute])
  const userId = me?.user.id
  const newSession = useCallback(() => {
    if (!userId) return
    clearHomeDraft(homeSessionStorage(), userId)
    resetHomeGraphDraft(userId)
    homeAttachments.clear()
    setNewChatIndex(value => value + 1)
    setStartPrivate(false)
    setMobileNav(false)
    setWorkspaceRequest(null)
    location.hash = ""
  }, [userId])
  useEffect(() => {
    if (!userId) return
    const shortcut = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.repeat || document.querySelector('[data-slot="dialog-content"][data-state="open"]')) return
      if ((event.metaKey || event.ctrlKey) && event.shiftKey && event.key.toLowerCase() === "o") {
        event.preventDefault()
        newSession()
      }
    }
    window.addEventListener("keydown", shortcut)
    return () => window.removeEventListener("keydown", shortcut)
  }, [newSession, userId])
  useEffect(() => {
    if (!me) return
    const stop = pollVisible(signal => document.hidden ? notifications.poll(signal) : refresh(signal),
      () => catalogRecovery.delay(document.hidden || sessionsNow.current.some(row => activeSession(row.status)) ? 4000 : 15000),
      reason => setRefreshError(reason), { whileHidden: notifications.whileHidden })
    return () => { stop(); ++refreshVersion.current }
  }, [me, refresh, notifications, hiddenRun, catalogRecovery])

  useEffect(() => {
    if (!me || !prSessionIds) { setPrStates({}); prLoaded.current = null; return }
    if (prLoaded.current !== prScope) { setPrStates({}); prLoaded.current = null }
    return pollPullRequestStatuses(async signal => {
        const ids = prSessionIds.split(",")
        const batches = await Promise.all(Array.from({ length: Math.ceil(ids.length / 100) }, (_, index) =>
          listPullRequestStatuses({ body: { session_ids: ids.slice(index * 100, (index + 1) * 100) }, signal }).then(({ data }) => data),
        ))
        const states: Record<string, PullRequestStatus[]> = Object.assign({}, ...batches)
        if (!signal.aborted) {
          prLoaded.current = prScope
          prRecovery.success()
          setPrStates(states)
        }
    }, () => {
      prLoaded.current = null
      setPrStates({})
    }, {
      delay: base => prRecovery.delay(base),
      onError: reason => { prRecovery.fail(reason, prLoaded.current === prScope) },
    })
  }, [me?.user.id, me?.user.role, me?.user.individual, me?.csrf, prSessionIds, prScope, prRefresh, prRecovery])

  if (!ready) return <div className="center muted" role="status">{t('nav.openingWorkspace')}</div>
  if (!me) return <Login notice={signInNotice} onLogin={value => { setAuthority(value); setMe(value); setSignInNotice(null); setError(""); setRefreshError("") }} />
  const closeNavigation = () => setMobileNav(false)
  const navigateSettings = (page: string) => { location.hash = `settings/${page}`; closeNavigation() }
  const processesVisible = settingsSectionVisible(settingsSection("agent-graphs"), me.user.role, me.product_mode, me.user.individual)
  const processesOpen = Boolean(settingsPage && settingsPageTarget(settingsPage).id === "agent-graphs")
  const toggleSidebar = () => { if (matchMedia(compactWorkspaceNavigation).matches) setMobileNav(value => !value); else setSidebarHidden(value => !value) }
  return <PanelRatioProvider key={JSON.stringify([me.product_mode || "standalone", me.user.id])} scope={me.product_mode || "standalone"} userId={me.user.id}><SessionActionsProvider key={scopeKey} userId={me.user.id} folders={folders} refresh={refresh} updates={sessionUpdates} optimisticSession={optimisticSession} onOpenSession={sessionId => { location.hash = sessionId; setMobileNav(false) }} onDeleted={id => { if (nativeSelected === id) newSession() }} onOpenComputer={sessionId => {
    setWorkspaceRequest(previous => ({ sessionId, sequence: (previous?.sequence ?? 0) + 1, tab: "computer" }))
    location.hash = sessionId; setMobileNav(false)
  }}><div className={`app${sidebarHidden ? " sidebar-collapsed" : ""}`}>
    <NavigationDrawer open={mobileNav} onOpenChange={setMobileNav}>
    <NavigationDrawerContent label={t('nav.workspaceNavigation')}>
      <SidebarResizeHandle enabled={!sidebarHidden} />
      <div className="sidebar-brand-row"><BrandToggle collapsed={sidebarHidden} onToggle={toggleSidebar} /><Button variant="ghost" size="icon-sm" className="rail-palette-trigger" aria-label={t('nav.searchCommands')} title={`${t('nav.searchCommands')} (${paletteModifier()}+K)`} aria-haspopup="dialog" aria-controls={COMMAND_PALETTE_ID} onClick={() => { closeNavigation(); setPaletteOpen(true) }}><Search size={15} aria-hidden="true" /></Button></div>
      <ShellNavigation onNewChat={newSession} showProcesses={processesVisible} processesOpen={processesOpen} onNavigate={closeNavigation} />
      <SessionSidebar key={me.user.id} sessions={sessions.map(row => ({ ...sessionUpdates.apply(row), pull_requests: sessionIsReadOnly(row) ? [] : prStates[row.id] ?? [] }))} folders={folders} selected={settingsOpen ? "" : nativeSelected || selected} userId={me.user.id} individual={me.user.individual !== false} view={listView}
        {...inventoryState} failed={Boolean(historyError)} onLoadMore={() => {
          setInventoryState(previous => ({ ...previous, loading: true }))
          if (historyError) { void refresh(); return }
          ++refreshVersion.current
          setSessionPageCount(value => value + 1)
        }}
        onRetry={() => {
          setInventoryState(previous => ({ ...previous, loading: true }))
          void refresh()
        }}
        onViewChange={value => { ++refreshVersion.current; setSessions([]); setHistoryError(""); setSessionPageCount(1); setInventoryState(emptyInventory); setListView(value) }}
        onOpenSideChat={row => {
          const host = nativeSelected && nativeSelected !== row.id ? nativeSelected : row.parent_session_id
          if (!host) return
          setWorkspaceRequest(previous => ({ sessionId: host, tab: "side-chat", child: { id: row.id, title: row.title }, sequence: (previous?.sequence ?? 0) + 1 }))
          if (nativeSelected !== host) location.hash = host
          setMobileNav(false)
        }}
        onOpenPullRequest={(sessionId, url) => { setWorkspaceRequest(previous => ({ sessionId, url, tab: "pull-request", sequence: (previous?.sequence ?? 0) + 1 })); location.hash = sessionId; setMobileNav(false) }} />
      {mobileNav && <SessionActionFeedback />}
      <SidebarAccount name={me.user.name} settingsActive={settingsOpen && !processesOpen} onNavigate={closeNavigation} onSignOut={async () => {
        try { const { data: result } = await logout(); window.dispatchEvent(new Event("taskonaut:signed-out")); if (result.logout_url) navigateAuth(result.logout_url, true) }
        catch (reason) { setError(reason) }
      }} />
    </NavigationDrawerContent>
    <div className="app-column">
    {Boolean(error || (selected && refreshError)) && <div className="error global-error" role="alert">{issueText(error || refreshError)}<Button variant="ghost" onClick={() => error ? setError("") : setRefreshError("")}>{t('nav.dismiss')}</Button></div>}
    <BackgroundReadNotice />
    <main className="main">
      <NavigationDrawerTrigger><Button className="mobile-menu" variant="outline" size="icon" aria-label={t('nav.toggleWorkspaceNavigation')}><Menu aria-hidden="true" /></Button></NavigationDrawerTrigger>
      {settingsPage
        ? <React.Suspense fallback={<div className="center muted">{t('nav.openingSettings')}</div>}><SettingsPage accessRevision={routeRevision} onStartChat={privateChat => { newSession(); setStartPrivate(privateChat) }} user={me.user} productMode={me.product_mode} page={settingsPage} onNavigate={navigateSettings} onPreferences={preferences => setMe(current => current?.user.id === me.user.id && current.csrf === me.csrf ? { ...current, preferences: { ...current.preferences, ...preferences } } : current)} /></React.Suspense>
        : historical && !nativeSelected
        ? <React.Suspense fallback={<div className="center muted">{t('nav.openingHistory')}</div>}><ProductHistory key={`${routeScope}:${selected}`} sessionId={originalId} scopeKey={routeScope} targetMessageId={targetMessageId} onOpenSession={openHistorySession} onStartNewNative={newSession} /></React.Suspense>
        : nativeSelected
        ? <Conversation key={`${scopeKey}:${nativeSelected}`} id={nativeSelected} me={me} connectionVersion={connectionVersion} refreshList={refresh} workspaceRequest={workspaceRequest?.sessionId === nativeSelected ? workspaceRequest : null} pullRequests={prStates[nativeSelected] ?? []} onPRUpdated={() => setPrRefresh(value => value + 1)}
          originalSessionId={originalId || undefined} authorityKey={routeScope} targetMessageId={targetMessageId}
          resolved={nativeRoute?.key === routeKey ? nativeRoute.view : undefined}
          initial={initialConversation?.scope === scopeKey && initialConversation.value.session.id === nativeSelected ? initialConversation.value : undefined}
          notifications={notifications} onSession={session => {
            setCurrentSession(session)
            setInitialConversation(previous => previous?.value.session.id === (session?.id ?? nativeSelected) ? null : previous)
          }} />
        : selected
         ? <ConversationReadState key={`${scopeKey}:${navigation.visit}:${selected}`} error={routeError} onRetry={() => setRouteRevision(value => value + 1)} />
        : <Home key={`${scopeKey}:${newChatIndex}`} userId={me.user.id} authScope={`${me.user.id}:${me.user.role}`} initiallyPrivate={startPrivate} preferences={me.preferences} admin={me.user.role === "admin"} individual={me.user.individual !== false} connectionVersion={connectionVersion} attachments={homeAttachments} onRegisterAttachmentError={registerHomeAttachmentError} onCreated={refresh} workspaceError={refreshError} onRetryWorkspace={() => void refresh()}
          onStarted={value => {
            notifications.admit(value.session.id, value.turn)
            notifications.observe(value.session)
            setInitialConversation({ scope: scopeKey, value })
            selectRoute(value.session.id)
            location.hash = value.session.id
          }} />}
    </main>
    {!mobileNav && <SessionActionFeedback />}
    <AppFooter />
    </div>
    </NavigationDrawer>
    <AppCommandPalette open={paletteOpen} onOpenChange={setPaletteOpen} scopeKey={`${scopeKey}:${selected}`} role={me.user.role} productMode={me.product_mode} individual={me.user.individual}
      restoredSearch={restoredPalette}
      onClearRestoredSearch={() => {
        const returnId = currentPaletteReturnId()
        if (returnId !== undefined) {
          paletteReturnStore.remove(returnId)
          setCurrentPaletteReturnId(undefined)
        }
        setRestoredPalette(null)
      }}
      onOpenSession={(session, snapshot) => {
        if (snapshot) {
          const returnId = paletteReturnStore.save({ ...snapshot, authScopeKey: scopeKey }, currentPaletteReturnId())
          setCurrentPaletteReturnId(returnId)
        }
        setRestoredPalette(null)
        openSessionReference(session)
      }}
      current={currentSession?.id === nativeSelected ? { ...currentSession, url: originalId ? `/#run=${originalId}` : currentSession.url } : sessions.find(row => !sessionIsReadOnly(row) && row.id === nativeSelected)}
      historicalId={historical && !nativeSelected ? originalId : undefined} onNewSession={newSession} onToggleSidebar={toggleSidebar} onOpenSettings={navigateSettings} onError={setError} />
  </div></SessionActionsProvider></PanelRatioProvider>
}

function SessionActionFeedback() {
  return useSessionActions().feedback
}

function AppCommandPalette({ current, historicalId, onOpenSession, ...props }: {
  current?: Session; historicalId?: string; open: boolean; onOpenChange: (open: boolean) => void; scopeKey: string; role: string; productMode: "standalone" | "existing"; individual: boolean
  restoredSearch?: PaletteSearchSnapshot | null; onClearRestoredSearch?: () => void
  onOpenSession: (session: PaletteSession, snapshot?: PaletteSearchSnapshot) => void
  onNewSession: () => void; onToggleSidebar: () => void; onOpenSettings: (page: string) => void; onError: (error: unknown) => void
}) {
  const { t } = useI18n()
  const actions = useSessionActions()
  const session: PaletteCurrentSession | undefined = current ? {
    ...actions.optimisticSession(current), source: "native", capabilities: { read: true, rename: current.can_manage ?? current.owner_id === actions.userId, pin: true, move: true },
  } : historicalId ? { id: historicalId, title: t('nav.savedSession'), source: "legacy", read_only: true } : undefined
  return <CommandPalette {...props} scopeLabel={t('nav.accessibleSessions')} currentSession={session} busy={actions.busy} search={searchPaletteSessions}
    destinations={visibleSettingsSections(props.role, props.productMode, props.individual).map(section => ({ page: section.id, label: t(section.labelKey) }))} onOpenSession={onOpenSession}
    onNewFolder={() => actions.openEditor({ action: "folder-create" })}
    onCopySessionLink={async row => { await navigator.clipboard.writeText(`${location.origin}/#${sessionReferenceHash(row)}`) }}
    onRenameSession={() => { if (current) actions.openEditor({ action: "rename", session: current }) }}
    onMoveSession={() => { if (current) actions.openEditor({ action: "move", session: current }) }}
    onSetPinned={async (_row, pinned) => { if (current) await actions.edit(current, { pinned }, () => translate(pinned ? 'nav.sessionPinned' : 'nav.sessionUnpinned')) }} />
}

function navigateAuth(value: string, sameOrigin = false) {
  const url = new URL(value, location.origin)
  if (url.username || url.password || (sameOrigin ? url.origin !== location.origin : url.protocol !== "https:" && url.origin !== location.origin)) throw new UiIssue('chat.invalidSignInDestination')
  location.assign(url.href)
}
function Login({ onLogin, notice }: { onLogin: (me: Me) => void; notice: "policy" | "password" | null }) {
  const { t } = useI18n()
  useDocumentTitle()
  const [config, setConfig] = useState<AuthConfig | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState<"password" | "oidc" | null>(null)
  const [showPassword, setShowPassword] = useState(false)
  const [failedMethod, setFailedMethod] = useState<"password" | "oidc" | null>(null)
  const [callbackFailed, setCallbackFailed] = useState(() => new URLSearchParams(location.search).getAll("signin").includes("failed"))
  const [retry, setRetry] = useState(0)
  useEffect(() => {
    const url = new URL(location.href)
    if (!url.searchParams.getAll("signin").includes("failed")) return
    url.searchParams.delete("signin", "failed")
    history.replaceState(history.state, "", `${url.pathname}${url.search}${url.hash}`)
  }, [])
  useEffect(() => {
    const controller = new AbortController()
    setError(null)
    void getAuthConfig({ signal: controller.signal }).then(({ data: value }) => { if (!controller.signal.aborted) setConfig(value) }, reason => { if (!controller.signal.aborted) setError(reason) })
    return () => controller.abort()
  }, [retry])
  return <main className="login-screen">
    <section className="login" aria-labelledby="login-title">
    <header className="login-header">
      <div className="login-chrome">
        <BrandIdentity size={28} />
        <div className="login-tools"><LanguageSelector /><AppearanceToggle /></div>
      </div>
      <h1 id="login-title">{t('chat.signInTitle')}</h1>
    </header>
    {notice === "policy" && <p role="status">{t('chat.signInPolicyApplied')}</p>}
    {notice === "password" && <p role="status">{t('chat.signInPasswordChanged')}</p>}
    {!config && !error && <p role="status">{t('chat.loadingSignIn')}</p>}
    {config?.password_enabled && <form className="login-password" onSubmit={async event => {
      event.preventDefault(); if (busy) return; setBusy("password"); setError(null); setFailedMethod(null); setCallbackFailed(false)
      const form = new FormData(event.currentTarget)
      try {
        await loginWithPassword({ body: {
          username: String(form.get("username") ?? ""),
          password: String(form.get("password") ?? ""),
        } })
        onLogin((await getMe()).data)
      } catch (reason) { setError(reason); setFailedMethod("password") } finally { setBusy(null) }
    }}>
      <TextField label={t('chat.username')} name="username"
        autoComplete="username" required autoFocus={!config.oidc_enabled} disabled={busy !== null} />
      <Field id="login-password" label={t('chat.password')}
        required error={error != null && failedMethod === "password" ? <span role="alert">{t('chat.passwordSignInFailed')}</span> : undefined}>
        {control => <div className="login-password-input">
          <Input {...control} name="password" type={showPassword ? "text" : "password"}
            autoComplete="current-password" disabled={busy !== null} />
          <UtilityAction type="button" label={t(showPassword ? 'chat.hidePassword' : 'chat.showPassword')}
            aria-controls={control.id} disabled={busy !== null} onClick={() => setShowPassword(value => !value)}>
            {showPassword ? <EyeOff aria-hidden="true" /> : <Eye aria-hidden="true" />}
          </UtilityAction>
        </div>}
      </Field>
      <Button className="login-action" type="submit" disabled={busy !== null}>{busy === "password" ? t('chat.signingIn') : t('chat.signIn')}</Button>
    </form>}
    {config?.password_enabled && config.oidc_enabled && <div className="login-divider">{t('chat.signInAlternative')}</div>}
    {config?.oidc_enabled && <Button variant={config.password_enabled ? "outline" : "default"} className="login-action" disabled={busy !== null} onClick={async () => {
      if (busy) return
      setBusy("oidc"); setError(null); setFailedMethod(null); setCallbackFailed(false)
      try { const { data: result } = await startOidcSignIn({ body: { return_to: "/" } }); navigateAuth(result.url) }
      catch (reason) { setError(reason); setFailedMethod("oidc"); setBusy(null) }
    }}>{busy === "oidc" ? t('chat.signingIn') : t('chat.continueWith', { name: config.oidc_display_name })}</Button>}
    {config?.access_enabled && <><p>{t('chat.accessSignIn')}</p><Button className="login-action" onClick={() => location.reload()}>{t('chat.continueWorkspace')}</Button></>}
    {config && !config.password_enabled && !config.oidc_enabled && !config.access_enabled && <p>{t('chat.noSignIn')}</p>}
    {callbackFailed && <p className="error" role="alert">{t('chat.ssoSignInFailed')}</p>}
    {error != null && failedMethod !== "password" && <p className="error" role="alert">{t(failedMethod === "oidc" ? 'chat.ssoSignInFailed' : 'chat.signInOptionsFailed')}</p>}
    {!config && error != null && <Button className="login-action" variant="outline" onClick={() => setRetry(value => value + 1)}>{t('chat.retrySignIn')}</Button>}
  </section></main>
}

function SlackDeliveryNotice({ delivery, onRetry }: { delivery: NonNullable<SessionDetail["slack_delivery"]>; onRetry?: () => void }) {
  const { t } = useI18n()
  const { rejected, rejected_files: files, file_error_codes: codes, pending, sending } = delivery
  const messages = rejected - files
  return <div className="composer-hint slack-delivery-status" role="status">
    {rejected > 0 ? <>
      <p>{[
        files > 0 && t('chat.slackFiles', { count: files, formattedCount: formatNumber(files) }),
        messages > 0 && t('chat.slackMessages', { count: messages, formattedCount: formatNumber(messages) }),
        codes.includes("missing_scope") && t('chat.slackPermissions'),
      ].filter(Boolean).join(" ")}</p>
      {onRetry && <Button type="button" variant="ghost" size="sm" onClick={onRetry}>{t('chat.retryDelivery')}</Button>}
    </> : sending > 0 ? t('chat.confirmingDelivery') : pending > 0 ? t('chat.waitingDelivery') : null}
  </div>
}

function TerminalDeliveryReply({ delivery }: { delivery: TerminalDeliveryResult }) {
  const { t } = useI18n()
  const mr = delivery.merge_request
  const states = {
    running: "chat.terminalDeliveryRunning",
    checking: "chat.terminalDeliveryChecking",
    blocked: "chat.terminalDeliveryBlocked",
    awaiting_decision: "chat.terminalDeliveryAwaitingDecision",
    accepted: "chat.terminalDeliveryAccepted",
  } as const
  return <div className="terminal-delivery-result">
    <span role="status">{mr && delivery.state === "blocked" ? t("chat.terminalDeliveryBlockedWithMr") : t(states[delivery.state])}</span>
    <Button asChild variant="outline" size="sm">
      <a href={mr?.url ?? `#${sessionReferenceHash({ id: delivery.session_id })}`}
        target={mr ? "_blank" : undefined} rel={mr ? "noreferrer" : undefined}>
        {mr ? t("chat.terminalDeliveryMergeRequest", { iid: mr.iid }) : t("chat.terminalDeliveryDetails")}
      </a>
    </Button>
  </div>
}

type RelatedTab = Extract<WorkspaceTab, { kind: "subagent" | "side-chat" }>

function Conversation({ id, me, connectionVersion, refreshList, workspaceRequest, pullRequests, onPRUpdated, sideMode = false, visible = true, onTitle, onSession, notifications, onOpenFile, onOpenAction, onOpenRelatedTab, onShowParent, initial, resolved, originalSessionId, authorityKey, targetMessageId }: { id: string; me: Me; connectionVersion: string; refreshList: () => Promise<void>; workspaceRequest: WorkspaceRequest | null; pullRequests: PullRequestStatus[]; onPRUpdated: () => void; sideMode?: boolean; visible?: boolean; onTitle?: (title: string) => void; onSession?: (session: Session | null) => void; notifications: RunObserver; onOpenFile?: OpenFile; onOpenAction?: (action: ActionSelection) => void; onOpenRelatedTab?: (tab: RelatedTab) => void; onShowParent?: ShowParent; initial?: NewConversation; resolved?: View; originalSessionId?: string; authorityKey?: string; targetMessageId?: string }) {
  const { t } = useI18n()
  const authorName = (name?: string | null) => name === "Shared password sign-in"
    ? t('chat.sharedPasswordUser')
    : name === "Local preview" ? t('chat.localPreviewUser') : name
  const [view, setView] = useState<View | null>(() => initial ? { session: initial.session, turns: [initial.turn] } : resolved?.messages != null ? resolved : null)
  const [messages, setMessages] = useState<Message[]>(() => initial ? [firstMessage(initial)] : resolved?.messages ?? [])
  const [historyState, setHistoryState] = useState<{ complete: boolean; loading: boolean; error: unknown }>(() => ({
    complete: Boolean(initial || resolved?.messages && resolved.messages.length < 200), loading: false, error: "",
  }))
  const [retryingHistory, setRetryingHistory] = useState(false)
  const [plan, setPlan] = useState<PlanStep[]>([])
  const [planRead, setPlanRead] = useState<AuxiliaryReadState>(initialAuxiliaryReadState)
  const [activityRead, setActivityRead] = useState<ActivityRead>(initialAuxiliaryReadState)
  const [planRetry, setPlanRetry] = useState(0)
  const [activityRetry, setActivityRetry] = useState(0)
  const [traceBusy, setTraceBusy] = useState(false)
  const [traceError, setTraceError] = useState<unknown>(null)
  const resolvedOnce = useRef(resolved)
  const viewNow = useRef(view)
  viewNow.current = view
  const sensitiveVersion = useRef(0)
  const draftKey = conversationDraftKey(me.user.id, id)
  const { text: draft, setText: setDraft, goalMode, setGoalMode, sending, unconfirmed, unconfirmedGoal, awaitingGoalRead,
    privateDraft, confirmSharedDraft } = useConversationDraft(draftKey, view?.session.visibility === "private")
  const awaitingGoalReadNow = useRef(awaitingGoalRead)
  awaitingGoalReadNow.current = awaitingGoalRead
  const [firstGoalPolicy, setFirstGoalPolicy] = useState(() => goalPolicyDraft(null))
  const validatedFirstGoal = useRef<{ key: string; terms: ReturnType<typeof goalPolicyTerms> } | null>(null)
  useEffect(() => { setFirstGoalPolicy(goalPolicyDraft(null)); validatedFirstGoal.current = null }, [id, me.user.id, me.csrf])
  const [answer, setAnswer] = useState<{ turnId: string; state: AnswerState } | null>(null)
  const [swarmSpace, setSwarmSpace] = useState<boolean | null>(null)
  const [goalEditorOpen, setGoalEditorOpen] = useState(false)
  const goalDialogOpener = useRef<HTMLElement | null>(null)
  const [launchSettingsOpen, setLaunchSettingsOpen] = useState(false)
  const [launchFocus, setLaunchFocus] = useState<LaunchFocusTarget | null>(null)
  const openLaunchSettings = (field?: string) => {
    if (field) setLaunchFocus(previous => ({ field, seq: (previous?.seq ?? 0) + 1 }))
    setLaunchSettingsOpen(true)
  }
  const [composerFocus, setComposerFocus] = useState(0)
  const graphScope = `${me.user.id}:${me.user.role}:${csrfToken()}:${connectionVersion}:${sensitiveVersion.current}`
  const stepLink = useLinkedGraphStep()
  const graph = useAgentGraphSelection(graphScope, id, Boolean(view))
  const consumeGraphOnShow = useRef(false)
  const sessionActions = useSessionActions()
  const sessionUpdates = sessionActions.updates
  const parameters = useLaunchParameters(graph, `${graphScope}:${id}`, {
    session: view && view.session.id === id ? sessionActions.optimisticSession(view.session) : undefined,
    userId: me.user.id,
  })
  const pinUnavailable = graph.processState === "unavailable-pin"
  const taskConnections = useTaskConnections(graphScope, graph.connectionGraph, view?.session.visibility === "private" ? "private" : "shared", id)
  const mode = me.preferences?.delivery_mode ?? "when_idle"
  const [error, setError] = useState<unknown>(null)
  const [loadError, setLoadError] = useState<unknown>(null)
  // Every conversation read clears the protected view through `clearSensitive`,
  // which records its reason here. A definitive denial is therefore the single
  // terminal signal that stops the conversation poll, whichever read hit it.
  const readDenied = definitiveReadDenial(loadError)
  const [readRetry, setReadRetry] = useState(0)
  const readScope = `${me.user.id}:${me.csrf}:${connectionVersion}:${authorityKey ?? ""}:${id}`
  const sessionRecovery = useBackgroundRead(`${readScope}:session`, () => setReadRetry(value => value + 1))
  const historyRecovery = useBackgroundRead(`${readScope}:history`, () => setReadRetry(value => value + 1))
  const pictures = useAttachments(setError)
  const draftVisibility = useRef<string | undefined>(privateDraft ? "private" : view?.session.visibility)
  const [draftReview, setDraftReview] = useState(Boolean(privateDraft && view?.session.visibility === "shared"))
  const hasDraft = Boolean(draft.trim() || goalMode || pictures.files.length)
  useEffect(() => {
    const visibility = view?.session.visibility
    if (!hasDraft) { draftVisibility.current = visibility; setDraftReview(false) }
    else if (visibility === "private") { draftVisibility.current = visibility; setDraftReview(false) }
    else if ((privateDraft || draftVisibility.current === "private") && visibility === "shared") setDraftReview(true)
    else if (!draftVisibility.current) draftVisibility.current = visibility
  }, [hasDraft, privateDraft, view?.session.visibility])
  const attachFocus = useRef<HTMLButtonElement>(null)
  const [busy, setBusy] = useState(false)
  const receiptMessageId = useRef(-3)
  const [liveText, setLiveText] = useState(emptyLiveTranscript)
  const liveNow = useRef(liveText)
  const [reconnecting, setReconnecting] = useState(false)
  const [streamAttempt, setStreamAttempt] = useState(0)
  const [panelState, dispatchPanel] = useReducer((state: typeof emptyPanelState, action: PanelAction | { type: "reset" }) => action.type === "reset" ? emptyPanelState : panelReducer(state, action), emptyPanelState)
  const [workspaceOpen, setWorkspaceOpen] = useState(false)
  const announcedDelegation = useRef("")
  const automaticWorkspace = useRef(false)
  const { workspaceFocus, denialAction, ...fileAccess } = useFileAccess(id, dispatchPanel, workspaceOpen, panelState.fileDenial)
  const changeWorkspaceOpen = useCallback((open: boolean) => {
    if (open) automaticWorkspace.current = false
    setWorkspaceOpen(open)
  }, [])
  const openedBrowserLogin = useRef("")
  const panelReturnFocus = useRef<HTMLElement | null>(null)
  const panelOverlayOpener = useRef<string | null>(null)
  const restorePanelOverlayFocus = useCallback(() => {
    if (!panelOverlayOpener.current) return false
    setWorkspaceOpen(true)
    return true
  }, [])
  const exportTrace = useCallback(() => {
    setTraceBusy(true)
    setTraceError("")
    void downloadDebugTrace(id).catch(error => setTraceError(error)).finally(() => setTraceBusy(false))
  }, [id])
  const titleCallback = useRef(onTitle)
  titleCallback.current = onTitle
  const sessionCallback = useRef(onSession)
  sessionCallback.current = onSession
  const [editing, setEditing] = useState<Message | null>(null)
  const [sendingNow, setSendingNow] = useState<string | null>(null)
  const fileDrop = useFileDrop(pictures.add, setError, busy || Boolean(editing) || !visible)
  const [editText, setEditText] = useState("")
  const composerInput = useRef<HTMLDivElement>(null)
  const composerViewport = useFocusVisibility()
  const queuedEditTriggers = useRef(new Map<number, HTMLButtonElement>())
  const actionNotice = useRef<HTMLDivElement>(null)
  const queueFocus = useRef<{ turnId: string } | "error" | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const transcript = useRef<HTMLDivElement>(null)
  const followingWork = useRef(!targetMessageId)
  const pinnedTop = useRef<number | null>(null)
  const targetHandled = useRef("")
  const [highlightedMessageId, setHighlightedMessageId] = useMessageHighlight()
  const [targetStatus, setTargetStatus] = useState<"jumped" | "missing" | null>(null)
  const active = view?.turns.find(turn => turn.id === view.session.active_turn)
  const queued = messages.filter(message => (message.is_self ?? message.author_id === me.user.id) && view?.turns.some(turn =>
    turn.id === message.turn_id && waitsBehindActive(turn, active)))
  const visibleMessages = orderedWorkMessages(messages.filter(message =>
    (message.role !== "system" || message.source === "delegation") && !queued.some(item => item.id === message.id)), view?.turns ?? [])
  const correctionId = trailingCorrection(visibleMessages.at(-1), view?.turns ?? [], active?.id)
  const followWork = useCallback(() => {
    const element = transcript.current
    if (!element || !followingWork.current) return
    const article = correctionId == null ? null : element.querySelector<HTMLElement>(`[data-message-id="${correctionId}"]`)
    const anchor = article?.querySelector<HTMLElement>(".message-content") ?? article
    if (anchor) {
      const frame = element.getBoundingClientRect(), box = anchor.getBoundingClientRect()
      if (box.top < frame.top || box.bottom > frame.bottom) {
        anchor.scrollIntoView({ block: box.height > frame.height ? "start" : "center" })
      }
    } else element.scrollTop = element.scrollHeight
    pinnedTop.current = element.scrollTop
  }, [correctionId])
  const workspaceElement = useRef<HTMLDivElement>(null), chatId = useId()
  const readThrough = useRef<number | null>(null)
  const loadVersion = useRef(0)
  const loadFlight = useRef<{ version: number; signal?: AbortSignal; promise: Promise<void> } | null>(null)
  const completeHistory = useRef<{ version: string; messages: Message[] } | null>(null)
  const historyRequest = useRef<{ version: View["transcript_version"]; controller: AbortController } | null>(null)
  const visibleNow = useRef(visible)
  visibleNow.current = visible
  function clearSensitive(message: unknown = new UiIssue('chat.accessChanged')) {
    sessionRecovery.success()
    historyRecovery.success()
    sessionUpdates.invalidate(id)
    ++loadVersion.current
    ++sensitiveVersion.current
    queueFocus.current = null
    historyRequest.current?.controller.abort(); historyRequest.current = null
    clearConversationDraft(draftKey)
    setFirstGoalPolicy(goalPolicyDraft(null))
    validatedFirstGoal.current = null
    setGoalEditorOpen(false)
    resolvedOnce.current = undefined
    readThrough.current = null
    viewNow.current = null
    completeHistory.current = null
    setHistoryState({ complete: false, loading: false, error: "" })
    liveNow.current = emptyLiveTranscript()
    setLiveText(liveNow.current); setView(null); setMessages([]); setPlan([])
    setPlanRead(initialAuxiliaryReadState); setActivityRead(initialAuxiliaryReadState)
    setAnswer(null); setEditing(null); setEditText(""); pictures.clear(); setSendingNow(null); setWorkspaceOpen(false)
    setError(""); setLoadError(message); setBusy(false)
    dispatchPanel({ type: "reset" })
    openedBrowserLogin.current = ""
    panelReturnFocus.current = null
    panelOverlayOpener.current = null
    consumeGraphOnShow.current = false
    notifications.forget(id)
    sessionCallback.current?.(null)
  }
  const clearSensitiveNow = useRef(clearSensitive)
  clearSensitiveNow.current = clearSensitive
  useEffect(() => () => {
    ++loadVersion.current; ++sensitiveVersion.current
    historyRequest.current?.controller.abort()
  }, [])
  useEffect(() => {
    const visibility = () => {
      if (!visible || document.hidden) {
        historyRequest.current?.controller.abort(); historyRequest.current = null
        setHistoryState(previous => ({ ...previous, loading: false }))
      } else if (consumeGraphOnShow.current) {
        consumeGraphOnShow.current = false
        graph.consumeDraft()
        graph.catalog.refresh()
      }
    }
    visibility()
    document.addEventListener("visibilitychange", visibility)
    return () => document.removeEventListener("visibilitychange", visibility)
  }, [visible, graph.catalog.refresh])
  const readHistory = useCallback((next: View, background = true) => {
    const existing = historyRequest.current
    // Session polls do not restart the same transcript's pagination. Its owner
    // is the transcript revision and authority scope, not a metadata refresh.
    if (existing && existing.version === next.transcript_version && !existing.controller.signal.aborted) return
    existing?.controller.abort()
    const request = { version: next.transcript_version, controller: new AbortController() }
    historyRequest.current = request
    const { signal } = request.controller, auth = csrfToken(), scope = sensitiveVersion.current
    const current = () => historyRequest.current === request && !signal.aborted
      && auth === csrfToken() && scope === sensitiveVersion.current
    const cached = next.transcript_version && completeHistory.current?.version === next.transcript_version
      ? completeHistory.current.messages : undefined
    setHistoryState(previous => ({ ...previous, complete: Boolean(cached), loading: true }))
    void (async () => {
      try {
        // Older servers may omit the first page during a rolling deployment.
        const history = [...(cached ?? next.messages ?? (await listSessionMessages({ path: { session_id: id }, signal })).data)]
        if (!current()) return
        let pageSize = cached ? 0 : history.length
        setMessages(previous => reconcileHistory(previous, history, pageSize < 200))
        setHistoryState(previous => ({ ...previous, complete: pageSize < 200, loading: true }))
        while (pageSize === 200 && current()) {
          const after = history.at(-1)!.id
          const { data: page } = await listSessionMessages({ path: { session_id: id }, query: { after }, signal })
          if (!current()) return
          if (page.some(message => message.id <= after)) throw new UiIssue('chat.historyChanged')
          history.push(...page); pageSize = page.length
          setMessages(previous => reconcileHistory(previous, pageSize < 200 ? history : page, pageSize < 200))
          setHistoryState(previous => ({ ...previous, complete: pageSize < 200, loading: true }))
        }
        if (!current()) return
        if (next.transcript_version) completeHistory.current = { version: next.transcript_version, messages: history }
        historyRecovery.success()
        const latestMessage = history.at(-1)?.id ?? 0
        if (visibleNow.current && readThrough.current !== latestMessage) {
          try {
            await markSessionRead({ path: { session_id: id }, body: { message_id: latestMessage }, signal })
          } catch (reason) {
            if (!current()) return
            // A rejected write (including a CSRF rotation) is not a denied read.
            if (definitiveReadDenial(reason)) {
              try {
                await getSession({ path: { session_id: id }, query: { include_activity: false, include_messages: false }, signal })
              } catch (readReason) {
                // A failed access check must not hide the original write failure.
                if (definitiveReadDenial(readReason)) throw readReason
              }
            }
            if (current()) setHistoryState({ complete: true, loading: false, error: new InterfaceError("chat.markReadFailed") })
            return
          }
          if (!current()) return
          readThrough.current = latestMessage
        }
        setHistoryState({ complete: true, loading: false, error: "" })
      } catch (reason) {
        if (!current()) return
        if (definitiveReadDenial(reason)) clearSensitiveNow.current(reason)
        else if (background && historyRecovery.fail(reason, completeHistory.current !== null)) {
          setHistoryState(previous => ({ ...previous, loading: false }))
        } else {
          if (!background) historyRecovery.success()
          setHistoryState(previous => ({ ...previous, loading: false, error: reason }))
        }
      } finally {
        if (historyRequest.current === request) historyRequest.current = null
      }
    })()
  }, [id, historyRecovery])
  const load = useCallback(async (signal?: AbortSignal, share = false, background = Boolean(signal)) => {
    if (document.hidden || signal?.aborted) return
    // Polling and reconnects share a read instead of superseding each other.
    // Explicit action refreshes always start a fresh read.
    const flight = loadFlight.current
    if (share && flight && flight.version === loadVersion.current && !flight.signal?.aborted) return flight.promise
    const version = ++loadVersion.current
    const updateCheckpoint = sessionUpdates.checkpoint()
    const auth = csrfToken()
    const current = () => !signal?.aborted && version === loadVersion.current && auth === csrfToken()
    const request = (async () => {
    try {
      const cached = resolvedOnce.current
      resolvedOnce.current = undefined
      const next: View = cached ?? (await getSession({ path: { session_id: id }, query: { include_activity: false, include_messages: true }, signal })).data
      if (document.hidden || !current()) return
      if (!cached) sessionUpdates.acceptRead(updateCheckpoint, [next.session], true)
      viewNow.current = next
      setView(next)
      if (next.goal && awaitingGoalReadNow.current) acknowledgeGoalRead(draftKey, awaitingGoalReadNow.current)
      notifications.observe(next.session, next.turns)
      sessionCallback.current?.(next.session)
      readHistory(next, background)
      sessionRecovery.success()
      setLoadError("")
    } catch (reason) {
      if (!current()) return
      if (definitiveReadDenial(reason)) {
        clearSensitiveNow.current(reason)
      } else if (background) {
        // Background polls and stream refreshes keep the loaded snapshot.
        if (sessionRecovery.fail(reason, Boolean(viewNow.current))) return
      } else {
        // Explicit action refreshes report their failure to the caller.
        sessionRecovery.success()
      }
      throw reason
    }
    })()
    loadFlight.current = { version, signal, promise: request }
    try { await request }
    finally { if (loadFlight.current?.version === version) loadFlight.current = null }
  }, [id, me.user.id, sideMode, sessionUpdates, readHistory, notifications, sessionRecovery])
  const [goalReadRetry, setGoalReadRetry] = useState(0)
  useEffect(() => {
    if (!awaitingGoalRead) return
    const show = () => { if (!document.hidden) setGoalReadRetry(value => value + 1) }
    document.addEventListener("visibilitychange", show)
    return () => document.removeEventListener("visibilitychange", show)
  }, [awaitingGoalRead])
  useEffect(() => {
    if (!awaitingGoalRead || !visible || document.hidden) return
    let active = true
    void load().then(() => {
      if (active && viewNow.current?.goal) acknowledgeGoalRead(draftKey, awaitingGoalRead)
    }).catch(reason => { if (active) setLoadError(reason) })
    return () => { active = false }
  }, [awaitingGoalRead, draftKey, goalReadRetry, load, visible])
  const historyRetry = useRef<HTMLButtonElement>(null)
  const failedCheckRefresh = useRef<HTMLButtonElement | null>(null)
  useLayoutEffect(() => {
    const trigger = failedCheckRefresh.current
    failedCheckRefresh.current = null
    if (!historyState.error || !trigger || trigger !== document.activeElement) return
    historyRetry.current?.focus()
    historyRetry.current?.closest('[role="alert"]')?.scrollIntoView({ block: "nearest" })
  }, [historyState.error])
  async function refreshHistory(afterCheck?: HTMLButtonElement) {
    const version = sensitiveVersion.current, auth = csrfToken()
    setRetryingHistory(true)
    try { await load(undefined, !afterCheck) }
    catch (reason) {
      if (version === sensitiveVersion.current && auth === csrfToken() && !definitiveReadDenial(reason)) {
        failedCheckRefresh.current = afterCheck ?? null
        setHistoryState(previous => ({ ...previous, error: reason }))
      }
    } finally { setRetryingHistory(false) }
  }
  async function reloadAfterAction(message?: unknown) {
    const version = sensitiveVersion.current, auth = csrfToken()
    try { await load() }
    catch (reason) {
      if (version !== sensitiveVersion.current || auth !== csrfToken()) return
      const denied = definitiveReadDenial(reason)
      setLoadError(denied ? reason : message ?? reason)
    }
  }
  useEffect(() => {
    const accessChanged = () => {
      // A new authority scope may make a denied read valid again. The cleared
      // terminal reason releases the poll gate; one restart issues its read.
      clearSensitiveNow.current()
      setReadRetry(value => value + 1)
    }
    window.addEventListener("taskonaut:access-changed", accessChanged)
    return () => window.removeEventListener("taskonaut:access-changed", accessChanged)
  }, [])
  async function runConversationAction(action: () => Promise<unknown>, onAccepted?: () => void) {
    const version = sensitiveVersion.current
    try {
      await action()
      if (version !== sensitiveVersion.current) return
      onAccepted?.()
      await reloadAfterAction()
    } catch (reason) {
      if (version === sensitiveVersion.current) setError(reason)
    }
  }
  useEffect(() => {
    if (sideMode && !visible) return
    if (readDenied) return
    return pollVisible(signal => load(signal, true), () => {
      const current = viewNow.current
      const base = !current || activeSession(current.session.status) || current.turns.some(turn => activeSession(turn.status)) ? 1500 : 10000
      return Math.max(sessionRecovery.delay(base), historyRecovery.delay(base))
    }, reason => {
      setLoadError(reason)
      // Pause an already-owned poll as well: the render that observes the
      // terminal reason tears this effect down, but no timer may be scheduled.
      return definitiveReadDenial(reason) ? false : undefined
    })
  }, [load, sideMode, visible, readRetry, readDenied, sessionRecovery, historyRecovery])
  const auxiliaryPanel = panelState.visible && visible
    ? panelState.tabs.find(tab => tab.id === panelState.activeId)?.kind : undefined
  useEffect(() => {
    const needsPlan = auxiliaryPanel === "plan" || Boolean(view?.goal)
    if (!view || !needsPlan) return
    const version = sensitiveVersion.current
    setPlanRead(previous => ({ ...previous, loading: true, error: null }))
    return pollVisible(async signal => {
      const { data: rows } = await getSessionPlan({ path: { session_id: id }, signal })
      if (signal.aborted || version !== sensitiveVersion.current) return
      setPlan(rows)
      setPlanRead({ loaded: true, loading: false, error: null })
    }, () => activeSession(viewNow.current?.session.status) ? 1500 : 10000, reason => {
      if (version !== sensitiveVersion.current) return
      if (definitiveReadDenial(reason)) clearSensitiveNow.current(reason)
      else setPlanRead(previous => ({ ...previous, loading: false, error: reason }))
    })
  }, [id, auxiliaryPanel === "plan", Boolean(view?.goal), planRetry])
  const observedTurn = active ?? view?.turns[0]
  const observedId = observedTurn?.id
  useEffect(() => {
    if (!view || auxiliaryPanel !== "activity") return
    const version = sensitiveVersion.current
    const scope = { sessionId: id, observedId }
    setActivityRead(previous => ({ ...activityForTurn(previous, id, observedId), ...scope, loading: true, error: null }))
    return pollVisible(async signal => {
      const { data } = await getSessionActivity({ path: { session_id: id }, signal })
      if (signal.aborted || version !== sensitiveVersion.current) return
      if (data.session_id !== id || !Array.isArray(data.events) || (data.turn === null ? data.events.length > 0 : !data.turn?.id)) {
        setActivityRead({ ...initialAuxiliaryReadState, ...scope, error: new UiIssue("chat.historyChanged") })
        return
      }
      setActivityRead({ ...scope, snapshot: data, loaded: true, loading: false, error: null })
    }, () => activeSession(viewNow.current?.session.status) ? 1500 : 10000, reason => {
      if (version !== sensitiveVersion.current) return
      if (definitiveReadDenial(reason)) clearSensitiveNow.current(reason)
      else setActivityRead(previous => ({ ...previous, loading: false, error: reason }))
    })
  }, [id, observedId, observedTurn?.status, auxiliaryPanel === "activity", Boolean(view), activityRetry])
  useEffect(() => {
    if (!workspaceRequest || sideMode) return
    setWorkspaceOpen(false)
    if (workspaceRequest.tab === "computer") dispatchPanel({ type: "open", tab: { id: "computer", kind: "computer", title: "computer" } })
    else if (workspaceRequest.tab === "side-chat" && workspaceRequest.child) dispatchPanel({ type: "open", tab: {
      id: `side-chat:${workspaceRequest.child.id}`, kind: "side-chat",
      sessionId: workspaceRequest.child.id, title: workspaceRequest.child.title,
    } })
    else if (workspaceRequest.url) dispatchPanel({ type: "open", tab: { id: `pr:${workspaceRequest.url.toLowerCase()}`, kind: "pull-request", title: "pull-request", url: workspaceRequest.url } })
  }, [workspaceRequest, sideMode])
  useEffect(() => { if (visible && !targetMessageId) heading.current?.focus() }, [Boolean(view), visible, targetMessageId])
  const displayedTitle = view ? sessionUpdates.apply(view.session).title : undefined
  useDocumentTitle(sideMode ? null : displayedTitle || t('chat.conversation'))
  useEffect(() => {
    if (sideMode && displayedTitle) titleCallback.current?.(displayedTitle)
  }, [displayedTitle, sideMode])
  useEffect(() => {
    if (!targetMessageId) {
      if (targetHandled.current) followingWork.current = true
      targetHandled.current = ""
      setHighlightedMessageId(null)
      setTargetStatus(null)
      return
    }
    const key = `${id}:${targetMessageId}`
    if (targetHandled.current !== key) {
      followingWork.current = false
      setHighlightedMessageId(null)
      setTargetStatus(null)
    }
  }, [id, targetMessageId])
  useEffect(() => {
    if (!visible || !targetMessageId) return
    const key = `${id}:${targetMessageId}`
    if (targetHandled.current === key) return
    const container = transcript.current
    const escaped = typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(targetMessageId) : targetMessageId.replace(/["\\]/g, "\\$&")
    const node = container?.querySelector<HTMLElement>(`[data-message-id="${escaped}"]`)
    if (node) {
      targetHandled.current = key
      followingWork.current = false
      const reduced = typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches
      node.scrollIntoView({ block: "center", behavior: reduced ? "auto" : "smooth" })
      node.focus({ preventScroll: true })
      setHighlightedMessageId(targetMessageId)
      setTargetStatus("jumped")
      return
    }
    if (historyState.complete && !historyState.loading && view) {
      targetHandled.current = key
      setTargetStatus("missing")
    }
  }, [id, targetMessageId, visible, messages.length, historyState.complete, historyState.loading, Boolean(view)])
  useLayoutEffect(() => {
    const element = transcript.current
    if (!element || !visible || correctionId == null || targetMessageId) return
    // The queue and the process picker can resize after the transcript was restored.
    const observer = new ResizeObserver(followWork)
    observer.observe(element)
    const thread = element.querySelector(".transcript-thread")
    if (thread) observer.observe(thread)
    followWork()
    return () => observer.disconnect()
  }, [visible, correctionId, targetMessageId, followWork])
  useLayoutEffect(() => {
    const target = queueFocus.current
    if (busy || !target) return
    queueFocus.current = null
    if (!visible || !view) return
    if (target === "error") {
      const notice = actionNotice.current
      notice?.querySelector("button")?.focus({ preventScroll: true })
      notice?.scrollIntoView({ block: "start" })
      return
    }
    const node = transcript.current?.querySelector<HTMLElement>(`.message.user[data-turn-id="${CSS.escape(target.turnId)}"]`)
    if (!node) { composerInput.current?.focus(); return }
    node.focus({ preventScroll: true })
    const content = node.querySelector(".message-content") ?? node
    content.scrollIntoView({ block: "nearest" })
  }, [busy, visible, view, error])
  const work = useWorkProgress(
    id, `${authorityKey}:${graphScope}:${id}`,
    active, visible && !swarmSpace,
    () => clearSensitiveNow.current(),
  )
  const activeProgress = active ? work.entries[active.id] : undefined
  const hasWorkingSubagent = !activeProgress?.error && activeProgress?.data?.subagents?.some(agent =>
    ["queued", "starting", "running", "saving", "stopping"].includes(agent.status))
  useEffect(() => {
    if (sideMode || !visible || swarmSpace || !active || !activeSession(active.status) || !hasWorkingSubagent) return
    const identity = `${authorityKey}:${connectionVersion}:${id}:${active.id}`
    if (announcedDelegation.current === identity) return
    announcedDelegation.current = identity
    if (!workspaceOpen) {
      automaticWorkspace.current = true
      setWorkspaceOpen(true)
    }
  }, [sideMode, visible, swarmSpace, active?.id, active?.status, hasWorkingSubagent, authorityKey, connectionVersion, id, workspaceOpen])
  const answerState = answer && answer.turnId === active?.id ? answer.state : null
  const requestAnswered = answerState === "sent"
  const requestClosed = requestAnswered || answerState === "stale"
  // A poll and a manual refresh read the same pending turn. Keep either failure beside its refresh button.
  const answerRefreshFailed = requestClosed && Boolean(view?.pending && loadError) && !readDenied && !(loadError instanceof UiIssue)
  const browserLoginIds = view?.pending?.calls.filter(call => call.tool_name === "request_browser_login")
    .map(call => call.tool_call_id).join(",") ?? ""
  const browserLogin = view?.pending?.calls.find(call => call.tool_name === "request_browser_login")
  const loginMetadata = browserLogin ? browserLoginMetadata(view?.pending?.metadata[browserLogin.tool_call_id]) : undefined
  const canResolveInput = Boolean(active && (view?.can_answer ?? active.actor_id === me.user.id))
  useEffect(() => {
    if (sideMode || !visible || !browserLoginIds || !canResolveInput || requestClosed) return
    const identity = `${id}:${active?.id}:${browserLoginIds}`
    if (openedBrowserLogin.current === identity) return
    openedBrowserLogin.current = identity
    setWorkspaceOpen(false)
    dispatchPanel({ type: "open", tab: { id: "computer", kind: "computer", title: "computer" } })
    const frame = requestAnimationFrame(() =>
      transcript.current?.querySelector(".browser-login-request")?.scrollIntoView({ block: "end" }))
    return () => cancelAnimationFrame(frame)
  }, [id, active?.id, browserLoginIds, canResolveInput, visible, requestClosed, sideMode])
  const textReply = Boolean(view?.session.status === "waiting" && view.can_reply_with_text && active && pictures.files.length === 0)
  const answeringQuestion = textReply && !requestAnswered
  const pinned = graph.catalog.data?.instance ?? false
  const submitMode = editing ? "save" : answeringQuestion ? "reply" : "send"
  const moving = !pinned && sessionUpdates.moving(id) && parameters.declarations.some(p => p.folder_defaults)
  const revokingAccess = submitMode === "send" && view?.session.pending_visibility === "private"
  const canSubmit = !revokingAccess && (submitMode !== "reply" || !answerState) && (submitMode !== "send" || !moving)
    && canSubmitConversationInput(graph.processState, submitMode)
  const launchBlock = useLaunchBlocker(parameters, taskConnections)
  const accountBlocked = !answeringQuestion && !pinned && launchBlock !== null
  const activeId = visible && active && ["running", "saving"].includes(active.status) ? active.id : null
  useEffect(() => {
    if (!activeId) return
    if (liveNow.current.turnId !== activeId) {
      liveNow.current = emptyLiveTranscript(activeId)
      setLiveText(liveNow.current)
    }
    const auth = csrfToken(), version = sensitiveVersion.current
    let closed = false
    let retry: ReturnType<typeof setTimeout> | undefined
    const stream = new EventSource(`/api/sessions/${encodeURIComponent(id)}/events?turn_id=${encodeURIComponent(activeId)}&offset=${liveNow.current.offset + 1}`)
    const current = () => !closed && auth === csrfToken() && version === sensitiveVersion.current && visibleNow.current
    // Stream events can follow a status transition after an in-flight poll began.
    // Start a fresh read so that poll cannot hide the terminal state.
    const refreshSaved = () => { if (current()) void load(undefined, false, true).catch(reason => { if (current()) setLoadError(reason) }) }
    stream.onmessage = event => {
      if (!current() || !/^\d+$/.test(event.lastEventId)) return
      try {
        const value: LiveEvent = JSON.parse(event.data)
        if (!value || typeof value.type !== "string") return
        const next = applyLiveEvent(liveNow.current, value, Number(event.lastEventId))
        if (next !== liveNow.current) { liveNow.current = next; setLiveText(next) }
      } catch { /* A malformed presentation event must not interrupt saved-state refresh. */ }
    }
    stream.addEventListener("connected", () => { if (current()) setReconnecting(false) })
    stream.addEventListener("refresh", refreshSaved)
    stream.addEventListener("finished", () => {
      if (!current()) return
      // A transport can finish before its workflow is available. Only refreshed
      // turn state ends subscription; keep the cursor and retry while still active.
      refreshSaved(); closed = true; stream.close(); setReconnecting(true)
      retry = setTimeout(() => {
        if (auth === csrfToken() && version === sensitiveVersion.current && visibleNow.current) setStreamAttempt(value => value + 1)
      }, 1500)
    })
    function revoked(event: Event) {
      if (!current()) return
      closed = true; stream.close(); setReconnecting(false)
      clearSensitiveNow.current()
      if (event.type === "conversation_revoked") void refreshList()
      else window.dispatchEvent(new Event("taskonaut:access-changed"))
      void load().catch(reason => { if (auth === csrfToken()) setLoadError(reason) })
    }
    stream.addEventListener("conversation_revoked", revoked)
    stream.addEventListener("access_revoked", revoked)
    stream.onerror = () => { if (current()) { setReconnecting(true); refreshSaved() } }
    return () => { closed = true; stream.close(); clearTimeout(retry) }
  }, [activeId, id, load, refreshList, streamAttempt])
  // A new active run starts from a clean transport state.
  useEffect(() => { setReconnecting(false) }, [activeId])
  useEffect(() => {
    if (visible && (!targetMessageId || targetHandled.current === `${id}:${targetMessageId}`)) followWork()
  }, [liveText, followWork, messages.length, id, targetMessageId, visible])

  function refreshProcessAfterConflict(reason: unknown) {
    if (reason instanceof ApiError && reason.isProcessInstanceConflict()) graph.catalog.refresh()
  }

  function postMessage(body: Omit<NewMessage, "request_key">, source: "composer" | "panel") {
    const visibility = viewNow.current?.session.visibility
    if (visibility !== "private" && visibility !== "shared") throw new InterfaceError("chat.draftAccessCheckFailed")
    if (source === "composer" && (draftReview || (draftVisibility.current === "private" && visibility === "shared"))) {
      setDraftReview(true)
      throw new InterfaceError("chat.draftSharedWarning")
    }
    return submitConversationMessage(draftKey, source, { ...body, expected_visibility: visibility }, async (message, retry) => {
      try {
        const { data } = await createSessionMessage({ path: { session_id: id }, body: message })
        return { data, retry }
      } catch (reason) {
        if (reason instanceof ApiError && reason.status === 409) {
          try { await load(); await refreshList() } catch { /* Keep the draft and report the conflict. */ }
          if (source === "composer" && draftVisibility.current === "private" && viewNow.current?.session.visibility === "shared") {
            setDraftReview(true)
          }
        }
        throw reason
      }
    })
  }

  async function reconcileFirstGoal(message: NewMessage): Promise<"accepted" | "unknown"> {
    const auth = csrfToken(), version = sensitiveVersion.current
    const current = () => auth === csrfToken() && version === sensitiveVersion.current
    try {
      const { data } = await getSession({ path: { session_id: id }, query: { include_activity: false, include_messages: true } })
      if (!current()) return "unknown"
      if (authoritativeFirstGoalOutcome(data.goal, message) !== "accepted") return "unknown"
      acceptUnconfirmedFirstGoal(draftKey, message)
      setFirstGoalPolicy(goalPolicyDraft(null))
      validatedFirstGoal.current = null
      pictures.clear()
      graph.consumeDraft()
      return "accepted"
    } catch {
      return "unknown"
    }
  }

  async function recheckOriginalGoal() {
    const original = unconfirmedGoal
    if (!original || busy) return
    const auth = csrfToken(), version = sensitiveVersion.current
    const current = () => auth === csrfToken() && version === sensitiveVersion.current
    setBusy(true)
    try {
      await reconcileFirstGoal(original)
    } finally {
      if (current()) setBusy(false)
    }
  }

  async function retryOriginalGoal() {
    const original = unconfirmedGoal
    if (!original || sending || busy) return
    const { request_key: _requestKey, ...body } = original
    const auth = csrfToken(), version = sensitiveVersion.current
    const current = () => auth === csrfToken() && version === sensitiveVersion.current
    setBusy(true); setError("")
    try {
      await postMessage(body, "composer")
      if (!current()) return
      setFirstGoalPolicy(goalPolicyDraft(null))
      validatedFirstGoal.current = null
      pictures.clear()
      graph.consumeDraft()
      await reloadAfterAction(new UiIssue('chat.goalRefreshFailed'))
      if (current()) await refreshList().catch(reason => { if (current()) setLoadError(new UiIssue('chat.goalListRefreshFailed', reason)) })
    } catch (reason) {
      if (!current()) return
      const outcome = isDefinitiveSubmissionFailure(reason) ? await reconcileFirstGoal(original) : "unknown"
      if (!current()) return
      if (outcome !== "accepted") setError(reason)
    } finally {
      if (current()) setBusy(false)
    }
  }

  async function applyGoal(source: "composer" | "panel", command: string, onSaved?: (goal: Goal) => void, expected = viewNow.current?.goal, terms?: import("./generated/api").EngineeringGoalTermsInput | null): Promise<void> {
    if (sending || busy) throw new UiIssue('chat.submissionBusy')
    const action = goalCommandAction(command)
    const startingGoal = action === "set"
    if (startingGoal && moving) throw new UiIssue('chat.submissionBusy')
    const contract = action === "edit" ? storedGoalTerms(expected?.contract?.terms, terms) : startingGoal ? terms : null
    if (startingGoal && pinUnavailable) throw new InterfaceError("graphs.pinnedUnavailable")
    if (startingGoal && (pictures.uploading || pictures.hasErrors)) {
      throw new UiIssue('chat.goalUploadPending')
    }
    if (startingGoal && accountBlocked && launchBlock) throw launchBlockerError(launchBlock)
    const auth = csrfToken(), version = sensitiveVersion.current
    const current = () => auth === csrfToken() && version === sensitiveVersion.current
    const body = { prompt: command, ...(contract && (startingGoal || expected) ? { engineering_contract: contract } : {}), ...(!startingGoal && expected ? {
      goal_generation: expected.generation, goal_status: expected.status,
    } : {}), ...(startingGoal ? {
      ...messageLaunchFields(pinned ? null : graph.admission(), parameters.values, taskConnections.issue, pinned, false), attachments: pictures.readyFiles.map(file => file.id),
    } : {}) }
    setBusy(true); setError("")
    try {
      const { data: result, retry } = await postMessage(body, source)
      if (!current()) return
      if (startingGoal) { setFirstGoalPolicy(goalPolicyDraft(null)); validatedFirstGoal.current = null }
      const currentGoal = viewNow.current?.goal
      // The server replays the original goal snapshot, even after an edit or a clear.
      const superseded = (startingGoal && retry) || currentGoal?.owner_id !== expected?.owner_id
        || currentGoal?.generation !== expected?.generation || currentGoal?.status !== expected?.status
      if ("goal" in result && !superseded) {
        setView(previous => previous ? { ...previous, goal: result.goal } : previous)
        if (result.goal) onSaved?.(result.goal)
      }
      if (startingGoal && "id" in result && viewNow.current) {
        graph.consumeDraft()
        graph.catalog.refresh()
        if (!superseded) {
          const message = firstMessage({ session: viewNow.current.session, turn: result, prompt: command, attachments: pictures.readyFiles })
          message.id = receiptMessageId.current--
          setMessages(previous => appendReceipt(previous, message))
        }
        pictures.clear()
      }
      if (!superseded && action === "clear") { dispatchPanel({ type: "close", id: "goal" }); setGoalEditorOpen(false) }
      // The mutation is acknowledged. Refresh errors must not retry that mutation.
      await reloadAfterAction(new UiIssue('chat.goalRefreshFailed'))
      if (current()) await refreshList().catch(reason => { if (current()) setLoadError(new UiIssue('chat.goalListRefreshFailed', reason)) })
    } catch (reason) {
      if (!current()) return
      refreshProcessAfterConflict(reason)
      if (reason instanceof ApiError && reason.status === 409) {
        await load().catch(() => { if (current()) setLoadError(new UiIssue('chat.goalChangedRefreshFailed')) })
      }
      if (definitiveReadDenial(reason)) {
        // A reader may not control the goal. Only a failed read revokes the conversation.
        await reloadAfterAction(new UiIssue('chat.goalAccessChanged'))
        if (!current()) return
      }
      throw reason
    } finally {
      if (current()) setBusy(false)
    }
  }

  async function send(promptOverride?: string) {
    if (sending || busy || revokingAccess || (!editing && draftReview)) return
    const input = promptOverride ?? (editing ? editText : draft)
    const prompt = !editing && !answeringQuestion && goalMode && input.trim() ? `/goal --budget none ${input}` : input
    const version = sensitiveVersion.current, auth = csrfToken()
    const current = () => version === sensitiveVersion.current && auth === csrfToken()
    if (!editing && !answeringQuestion && prompt.trim() === "/goal") {
      setGoalMode(true); setDraft(""); setComposerFocus(value => value + 1); return
    }
    if (!editing && !answeringQuestion && prompt.trim() === "/goal edit") {
      if (view?.goal) { openGoal(); setDraft("") }
      else setError(new UiIssue('chat.noGoal'))
      return
    }
    if (!editing && goalMode && !input.trim()) return
    const goalAction = editing || answeringQuestion ? null : goalCommandAction(prompt)
    if (goalAction) {
      // A goal start is graph-admitted like a message; the shared readiness notice owns the reason.
      if (goalAction === "set" && graph.processState !== "ready") return
      try {
        const session = viewNow.current?.session
        const firstPrivate = me.user.individual !== false && session?.visibility === "private" && session.owner_id === me.user.id &&
          ((historyState.complete && !messages.length && !viewNow.current?.turns.length && !viewNow.current?.goal) || unconfirmed)
        const termsKey = JSON.stringify([prompt, firstGoalPolicy, pictures.readyFiles.map(file => file.id)])
        const terms = goalAction === "set" && firstPrivate
          ? unconfirmed && validatedFirstGoal.current?.key === termsKey ? validatedFirstGoal.current.terms : goalPolicyTerms(firstGoalPolicy, Date.now())
          : null
        validatedFirstGoal.current = terms ? { key: termsKey, terms } : null
        await applyGoal("composer", prompt, undefined, undefined, terms)
      }
      catch (reason) {
        if (version !== sensitiveVersion.current) return
        if (unconfirmedGoal && isDefinitiveSubmissionFailure(reason)) {
          const outcome = await reconcileFirstGoal(unconfirmedGoal)
          if (version !== sensitiveVersion.current) return
          if (outcome === "accepted") { setError(""); return }
        }
        setError(reason)
      }
      return
    }
    if (editing) {
      if (busy || !prompt.trim()) return
      setBusy(true); setError("")
      try {
        await updateQueuedTurn({ path: { turn_id: editing.turn_id }, body: { prompt, expected_prompt: editing.content } })
        if (version !== sensitiveVersion.current) return
        setEditing(null); await reloadAfterAction()
      } catch (error) {
        if (version !== sensitiveVersion.current) return
        if (error instanceof ApiError && error.status === 409) {
          await reloadAfterAction()
          if (version !== sensitiveVersion.current) return
        }
        queueFocus.current = "error"
        setError(queueIssue(error))
      } finally {
        if (version === sensitiveVersion.current) setBusy(false)
      }
      return
    }
    if (accountBlocked && launchBlock) { setError(launchBlockerError(launchBlock)); return }
    if ((!prompt.trim() && !pictures.files.length) || busy || pictures.uploading || pictures.hasErrors) return
    if (!canSubmit) return
    setBusy(true); setError("")
    const attachments = pictures.readyFiles
    const body = {
      prompt, mode,
      attachments: attachments.map(file => file.id),
      reply_to: answeringQuestion ? active?.id : undefined,
      ...messageLaunchFields(answeringQuestion || pinned ? null : graph.admission(), parameters.values, taskConnections.issue, pinned, answeringQuestion),
    }
    try {
      const { data: turn } = await postMessage(body, "composer")
      if (!current()) return
      setFirstGoalPolicy(goalPolicyDraft(null))
      followingWork.current = true
      // Invalidate reads begun before admission; they cannot erase this receipt.
      ++loadVersion.current
      if ("id" in turn) notifications.admit(id, turn)
      if (body.reply_to) setAnswer({ turnId: body.reply_to, state: "sent" })
      else if ("id" in turn) {
        if (!pinned && document.hidden) consumeGraphOnShow.current = true
        else {
          graph.consumeDraft()
          if (!pinned) graph.catalog.refresh()
        }
        const message: Message = { id: receiptMessageId.current--, turn_id: turn.id, role: "user",
          author_id: turn.actor_id, is_self: true, content: prompt, attachments }
        setMessages(previous => appendReceipt(previous, message))
        const previous = viewNow.current
        if (previous && !previous.turns.some(item => item.id === turn.id)) {
          const next = { ...previous, turns: [turn, ...previous.turns] }
          viewNow.current = next; setView(next)
        }
      }
      pictures.clear()
      if (document.hidden) return
      // Admission releases the composer. Reads never turn an accepted send into a retry.
      void reloadAfterAction(body.reply_to ? undefined : new UiIssue('chat.messageRefreshFailed'))
      // App.refresh reports inventory failures in its independent global notice.
      void refreshList()
    } catch (e) {
      if (!current()) return
      if (body.reply_to && classifyActionFailure(e, "answer") === "stale_approval") {
        setAnswer({ turnId: body.reply_to, state: "stale" })
        return
      }
      refreshProcessAfterConflict(e)
      setError(e instanceof UiIssue ? e : new SendFailure(e))
    } finally {
      if (current()) setBusy(false)
    }
  }
  async function sendNow(turnId: string, button: HTMLButtonElement) {
    if (busy) return
    const version = sensitiveVersion.current, auth = csrfToken()
    const current = () => version === sensitiveVersion.current && auth === csrfToken()
    button.closest(".queued-message")?.scrollIntoView({ block: "nearest" })
    setBusy(true); setError(""); setSendingNow(turnId)
    try {
      const { data: turn } = await steerQueuedTurn({ path: { turn_id: turnId } })
      if (!current()) return
      followingWork.current = true
      queueFocus.current = { turnId }
      setView(previous => previous ? { ...previous, turns: previous.turns.map(item =>
        item.id === turn.id && item.status === "queued" ? { ...item, ...turn } : item) } : previous)
    } catch (reason) {
      if (!current()) return
      queueFocus.current = "error"
      setError(queueIssue(reason))
    } finally {
      if (current()) {
        setSendingNow(null); setBusy(false)
        void reloadAfterAction()
      }
    }
  }
  function cancelEditing() {
    if (!editing) return
    const messageId = editing.id
    setEditing(null)
    if (error instanceof UiIssue && error.key === "chat.queuedEditConflict") setError("")
    requestAnimationFrame(() => {
      const trigger = queuedEditTriggers.current.get(messageId)
      if (trigger?.isConnected && !trigger.disabled) trigger.focus()
      else composerInput.current?.focus({ preventScroll: true })
    })
  }
  if (!view) return <ConversationReadState error={loadError || error} sideMode={sideMode} onRetry={() => {
    setLoadError(""); setError("")
    setReadRetry(value => value + 1)
  }} />
  const session = sessionUpdates.apply(originalSessionId ? { ...view.session, url: `/#run=${originalSessionId}` } : view.session)
  const lastAnswers = new Map(visibleMessages.filter(isSavedAnswer).map(message => [message.turn_id, message.id]))
  const deliveryReplies = new Map(view.terminal_deliveries?.map(delivery => [lastAnswers.get(delivery.turn_id), delivery]))
  const segments = workSegments(visibleMessages, view.turns)
  // Missing inputs in an unfinished history are not evidence of continuations.
  const unanchored = unanchoredWorkSegments(visibleMessages,
    historyState.complete ? view.turns : view.turns.filter(turn => turn.id === active?.id))
  const workPlacement = positionWorkSegments(visibleMessages, segments, unanchored)
  // Every failed root turn owns its own inline state in its own work segment.
  const failuresByRoot = failedTurnsByRoot(view.turns)
  const failedTurn = newestFailedTurn(view.turns)
  const failedRootId = failedTurn ? rootTurn(failedTurn, view.turns)?.id : undefined
  const currentTool = active ? currentWorkTool(work.entries[active.id]) : undefined
  // The run region owns the only live status line; transport state stays truthful there.
  const runDetail = active && reconnecting ? t('chat.reconnecting') : currentTool ? toolLabel(currentTool.name) : undefined
  // Only a graph-admitted request needs a ready graph; goal view/edit/pause/resume/clear do not.
  const draftGoal = editing ? null : goalCommandAction(draft)
  const graphAdmittedInput = submitMode === "send"
    && (goalMode && Boolean(draft.trim()) ? true : draftGoal ? draftGoal === "set" : true)
  const showFirstGoalTerms = graphAdmittedInput && !editing && !answeringQuestion && !unconfirmedGoal &&
    me.user.individual !== false && session.visibility === "private" && session.owner_id === me.user.id &&
    (historyState.complete && !messages.length && !view.turns.length && !view.goal) &&
    (goalMode || draftGoal === "set")
  function openTab(tab: WorkspaceTab) {
    if (!panelState.visible && document.activeElement instanceof HTMLElement) {
      panelReturnFocus.current = document.activeElement
      panelOverlayOpener.current = document.activeElement.dataset.panelOpener ?? null
    }
    setWorkspaceOpen(false); dispatchPanel({ type: "open", tab })
  }
  function openAction(action: ActionSelection) {
    if (sideMode && onOpenAction) { onOpenAction(action); return }
    openTab({ id: "action", kind: "action", title: "action", action })
  }
  function openAgentTab(agent: Pick<AgentProgress, "id" | "session_id" | "name" | "status" | "avatar">) {
    const show = sideMode ? onOpenRelatedTab : openTab
    show?.(agent.session_id ? {
      id: `side-chat:${agent.session_id}`, kind: "side-chat", title: agent.name, sessionId: agent.session_id,
    } : {
      id: `subagent:${id}:${agent.id}`, kind: "subagent", title: agent.name, sessionId: id, runId: agent.id,
      name: agent.name, status: agent.status, avatar: agent.avatar,
    })
  }
  const selectedTab = panelState.visible ? panelState.tabs.find(tab => tab.id === panelState.activeId) : undefined
  function openOutput(resource: OutputResource, sourceSessionId = id) {
    if (sourceSessionId === id && panelState.fileDenial) { addTab("files"); return }
    const key = `output:${sourceSessionId}:${resource.kind}:${resource.id ?? resource.url}`
    const title = resource.kind === "link" ? resource.name
      : panelState.tabs.find(tab => tab.id === key)?.title ?? t("workspace.outputPreview")
    openTab({ id: key, kind: "output", title, resource, sessionId: sourceSessionId })
  }
  function revealConversation() {
    if (space) setSwarmSpace(false)
    const width = workspaceElement.current?.getBoundingClientRect().width ?? 0
    if (panelState.expanded || !canSplitPanel(width, window.innerWidth)) {
      // A jump targets the conversation, not the picker that opened the panel.
      panelOverlayOpener.current = null
      panelReturnFocus.current = null
      dispatchPanel({ type: "hide" })
    }
  }
  const showParent: ShowParent = child => {
    if (child.parent_session_id !== id) return false
    revealConversation()
    if (child.parent_turn_id && child.parent_step_ordinal) navigateToGraphStep(child.parent_turn_id, child.parent_step_ordinal)
    else requestAnimationFrame(() => heading.current?.focus())
    return true
  }
  function openPanelStep(sourceSessionId = id) {
    return (turnId: string, ordinal: number) => {
      if (sourceSessionId !== id) {
        const chat = panelState.tabs.find(tab => tab.kind === "side-chat" && tab.sessionId === sourceSessionId)
        if (chat) dispatchPanel({ type: "select", id: chat.id })
        else openTab({ id: `side-chat:${sourceSessionId}`, kind: "side-chat", sessionId: sourceSessionId, title: t("chat.sideChat") })
      } else revealConversation()
      navigateToGraphStep(turnId, ordinal)
    }
  }
  function addTab(kind: AddTabKind) {
    openTab({ id: kind === "side-chat" ? `side-chat:new:${crypto.randomUUID()}` : kind, kind, title: kind })
  }
  // The run region owns the one direct entry to the events journal.
  function openActivity() {
    panelReturnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    addTab("activity")
  }
  // Questions remain in the conversation where they can be answered.
  const space = Boolean(session.swarm_id && !sideMode && (swarmSpace ?? session.swarm_id === id)
    && !view.pending && !view.credential_requests?.length)
  function failureForRoot(rootId: string) {
    const own = failuresByRoot.get(rootId)
    if (!own) return undefined
    return {
      sessionId: id, turn: own,
      historical: session.status !== "failed" || own.id !== failedTurn?.id,
      onActivity: sideMode ? undefined : openActivity,
      noSavedAnswer: historyState.complete && !visibleMessages.some(message =>
        (message.turn_id === own.id || message.turn_id === rootId) && isSavedAnswer(message)),
      canInspect: own.is_self ?? own.actor_id === me.user.id,
      onDenied: () => clearSensitiveNow.current(),
    }
  }
  const failure = failedRootId ? failureForRoot(failedRootId) : undefined
  const ownsSessionFailure = session.status === "failed" && !space && Boolean(failure)
  const placedFailure = failedRootId && ([...segments.values()].some(segment => segment.turn.id === failedRootId && !segment.earlier)
    || [...unanchored.values()].some(group => group.some(segment => segment.turn.id === failedRootId)))
  const activeRootId = rootTurn(active, view.turns)?.id
  const latestRunId = activeRootId ?? view.turns.find(turn => !turn.parent_turn && turn.status !== "queued")?.id
  const runNumbers = numberRuns(view.turns)
  function renderProgress(segment: WorkSegment) {
    const turnId = segment.turn.id
    const linkedVisit = !segment.earlier && stepLink?.turnId === turnId ? stepLink.ordinal : null
    const trace = !segment.earlier && visible && !space ? {
      sessionId: id, activeTurnId: activeRootId, scope: graphScope,
      models: graph.catalog.data?.models ?? [], publications: graph.catalog.data?.publications ?? [],
      onOpenArtifact: sideMode ? onOpenFile : openOutput, admin: me.user.role === "admin",
    } : undefined
    return <TurnProgress key={`${authorityKey}:${connectionVersion}:${segment.id}`}
         segment={segment} runNumber={runNumbers.get(turnId)!} visible={visible && !space} trace={trace}
        currentTrace={turnId === latestRunId} linkedVisit={linkedVisit}
        runStatusInBar={!sideMode && turnId === active?.id}
        work={work}
        live={activeId === turnId && liveText.turnId === activeId ? liveText : undefined}
         onContentChange={turnId === activeRootId ? followWork : undefined} selectedAction={selectedTab?.kind === "action" ? selectedTab.action : undefined}
        canOpenChildChat={source => {
          const owner = view?.turns.find(turn => turn.id === source)
          return owner?.is_self ?? owner?.actor_id === me.user.id
        }}
        failure={!segment.earlier ? failureForRoot(turnId) : undefined}
        onOpenVisit={navigateToGraphStep}
        onOpenRunInspector={segment.earlier && visible && !space ? () => requestOpenRunInspector(turnId) : undefined}
        onAction={(source, tool, agent) => openAction({ sessionId: id, turnId: source, toolId: tool.id, agentId: agent?.id, name: tool.name })}
         onSubagent={!sideMode || onOpenRelatedTab ? openAgentTab : undefined} />
  }
  function openGoal() {
    if (sideMode) {
      goalDialogOpener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
      setGoalEditorOpen(true)
    }
    else {
      panelReturnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
      openTab({ id: "goal", kind: "goal", title: "goal" })
    }
  }
  const goal = view.goal
  const applyPanelGoal = applyGoal.bind(null, "panel")
  function commandGoal(command: string, expected: Goal) {
    const version = sensitiveVersion.current
    void applyPanelGoal(command, undefined, expected).catch(reason => { if (version === sensitiveVersion.current) setError(reason) })
  }
  const controlsGoal = Boolean(goal && goal.owner_id === me.user.id)
  const resumeGoal = goal && controlsGoal ? () => commandGoal("/goal resume", goal) : undefined
  const stopControl = session.active_turn || goal?.status === "active"
    ? <StopControl key={`${id}:${me.user.id}`} disabled={busy || (Boolean(goal) && goal?.owner_id !== me.user.id)}
        onStop={() => void runConversationAction(() => stopSession({ path: { session_id: id } }))} />
    : undefined
  const focusRequests = canResolveInput && view.pending && !requestClosed
    ? () => {
      const node = transcript.current?.querySelector<HTMLElement>(".browser-login-request, .pending button:enabled, .question-form :is(button, input, textarea):enabled")
      if (node) { node.scrollIntoView({ block: "center" }); node.focus(); return }
      composerInput.current?.focus()
    }
    : undefined
  const chat = <SkillMarkdownProvider messages={visibleMessages}><section className={`chat file-drop-zone${space ? " swarm-space-mode" : ""}`} id={chatId} {...fileDrop.handlers}>
      <div className="chat-layout"><div className="chat-content">
        {!space && <SpaceBackdrop variant="chat" />}
        {fileDrop.dragging && <FileDropOverlay />}
        {sideMode && view.goal && <Dialog open={goalEditorOpen} onOpenChange={setGoalEditorOpen}><DialogContent className="goal-side-dialog" closeLabel={t('common.close')} onCloseAutoFocus={event => {
          event.preventDefault()
          const target = goalDialogOpener.current?.isConnected ? goalDialogOpener.current : composerInput.current
          target?.focus({ preventScroll: true })
        }}>
          <DialogHeader><DialogTitle>{t('chat.editGoal')}</DialogTitle><DialogDescription>{t('chat.editGoalDescription')}</DialogDescription></DialogHeader>
          <GoalEditor goal={view.goal} sessionId={id} onDenied={() => clearSensitiveNow.current()} canControl={controlsGoal} busy={busy} onSubmit={applyPanelGoal} onCommand={commandGoal} />
        </DialogContent></Dialog>}
        {session.swarm_id && <SwarmPanel key={id} sessionId={id} visible={visible} onChanged={load}
          space={space} onSpaceChange={sideMode ? undefined : setSwarmSpace} />}
        {originalSessionId && !space && <React.Suspense fallback={<div className="muted" role="status">{t('chat.openingEarlierHistory')}</div>}>
          <ProductHistoryPrefix sessionId={originalSessionId} scopeKey={`${authorityKey}:${connectionVersion}`} active={visible} onOpenSession={openSessionReference} />
        </React.Suspense>}
        <div className="chat-stage">
        <div className="transcript" ref={transcript} hidden={space}
          role="region" tabIndex={0} aria-label={t('chat.transcript')}
          onScroll={event => {
            const element = event.currentTarget
            if (element.scrollTop === pinnedTop.current) return
            pinnedTop.current = null
            followingWork.current = element.scrollHeight - element.scrollTop - element.clientHeight < Math.min(180, element.clientHeight / 3)
          }}
          onClickCapture={event => previewFileLink(event, id, sideMode ? onOpenFile : openOutput)}>
          <div className="transcript-thread">
          {targetStatus === "jumped" && <p className="visually-hidden" role="status" aria-live="polite">{t('chat.jumpedToMessage')}</p>}
          {targetStatus === "missing" && <p className="notice" role="status" aria-live="polite">{t('chat.targetMessageUnavailable')}</p>}
          {historyState.complete && !messages.length && !view.turns.length && !session.active_turn && !view.pending &&
            !view.credential_requests?.length && !originalSessionId && session.status === "idle" &&
            <div className="empty-chat"><h2>{t('chat.emptyTitle')}</h2><p className="muted">{t('chat.emptyDescription')}</p></div>}
           {[...visibleMessages.flatMap(message => {
             const turn = view.turns.find(item => item.id === message.turn_id)
             const taskonautReply = message.role === "assistant" && message.source !== "delegation"
             const self = message.is_self ?? message.author_id === me.user.id
            const delivery = deliveryReplies.get(message.id)
            return [
              ...(workPlacement.before.get(message.id)?.map(renderProgress) ?? []),
              <article key={`message:${message.id}`} className={`message ${message.role}${message.role === "user" && self ? " self" : ""}${highlightedMessageId === String(message.id) ? " message-target" : ""}`}
              data-message-id={String(message.id)} tabIndex={-1}
              data-turn-id={message.turn_id}>
              <div className="message-author">{message.source === "slack" && <img src={slackLogo} width={14} height={14} alt="Slack" />}
                {taskonautReply && <BrandMark size={22} />}
                {message.source === "delegation" ? t('chat.parentAgent') : message.role === "assistant" ? appBrand.name : self ? (message.author_name ? t('chat.authorYou', { name: authorName(message.author_name) || message.author_name }) : t('chat.you')) : authorName(message.author_name) || t('chat.unknownSender')}
                {message.source_timestamp && Number.isFinite(new Date(Number(message.source_timestamp) * 1000).valueOf()) && <time className="message-source-time" dateTime={new Date(Number(message.source_timestamp) * 1000).toISOString()} title={formatDate(Number(message.source_timestamp) * 1000, { dateStyle: 'short', timeStyle: 'short' })}>{formatDate(Number(message.source_timestamp) * 1000, { hour: "numeric", minute: "2-digit" })}</time>}
                {message.source_url && <a className="message-source-link" href={message.source_url} target="_blank" rel="noreferrer" aria-label={t('chat.openSourceMessage')} title={t('chat.openSourceMessage')}><ExternalLink size={12} /></a>}
                {message.role === "user" && turn && waitsBehindActive(turn, active) && <span className="status">{t('nav.queued')}</span>}
                {message.role === "user" && turn?.status === "stopped" && <span>{t('chat.stopped')}</span>}
              </div>
              <div className={message.role === "user" ? "user-bubble" : undefined}>
                {message.content && <div className="message-content">{message.role === "assistant" ? <SkillMarkdown>{message.content}</SkillMarkdown> : message.source === "slack" ? <SlackMessage content={message.content} mentions={message.slack_mentions} /> : <SkillMessage content={message.content} />}</div>}
                <AttachmentPreviews files={message.attachments ?? []} />
                {message.deleted && <p>{t('chat.deletedInSlack')}{message.edited_after_start ? ` ${t('chat.startedMayContinue')}` : ""}</p>}
                {message.edited && <p>{t('chat.editedIn', { name: message.edited_in === "web" ? appBrand.name : "Slack" })}{message.edited_after_start ? ` ${t('chat.originalText')}` : ""}</p>}
                {message.attachments_changed && <p>{t('chat.slackAttachmentsChanged')}</p>}
                {message.legacy_review_required && <p>{t('chat.legacyReview')}</p>}
                {message.attachment_status?.filter(file => file.error || file.preview_error).map((file, index) => <p role="status" key={file.file_id ?? index}>{file.name || t('chat.slackAttachment')}: {file.error ? t('chat.slackFileUnavailable') : t('chat.slackPreviewUnavailable')}</p>)}
              </div>
              {delivery && <TerminalDeliveryReply delivery={delivery} />}
              {message.role === "user" && message.sent_as_goal && <GoalMessageLabel />}
              </article>,
              ...(workPlacement.after.get(message.id)?.map(renderProgress) ?? []),
            ]
            }), ...(workPlacement.before.get(null)?.map(renderProgress) ?? [])]}
           {ownsSessionFailure && failure && !placedFailure && <TurnFailure key={failure.turn.id} {...failure} />}
          {!historyState.complete && <p className="muted" role="status">{historyState.loading ? t('chat.loadingHistory') : t('chat.incompleteHistory')}</p>}
          {view.pending && active && (view.can_answer ?? (active.is_self ?? active.actor_id === me.user.id)) && <>
            {view.question_deadline && <p className="notice">{t('chat.questionDeadline', { time: formatDate(view.question_deadline, { hour: "numeric", minute: "2-digit", second: "2-digit" }) })}</p>}
            <PendingRequests key={active.id} pending={view.pending} turnId={active.id} sessionId={id} textReply={textReply}
              state={answerState ?? (submitMode === "reply" && busy ? "sending" : null)}
              refreshFailed={answerRefreshFailed} onRefresh={reloadAfterAction}
              onState={state => {
                if (viewNow.current?.session.active_turn === active.id) setAnswer(state && { turnId: active.id, state })
              }}
              onCredentialResolved={load} onOpenComputer={() => sideMode ? sessionActions.openComputer(id) : addTab("computer")} />
          </>}
          {session.status === "waiting" && !view.can_answer && !view.pending && <p className="notice">{t('chat.waitRequester')}</p>}
          {view.credential_requests?.map(request => <div className="pending" key={request.request_id}><p>{t('chat.needsOrganizationAccess')}</p><ProductCredentialRequest requestId={request.request_id} onResolved={load} /></div>)}
          {session.save_warning && !ownsSessionFailure && <SaveWarningNotice key={`${id}:${session.save_warning}`} warning={session.save_warning} />}
          </div>
        </div>
        <div className="composer-wrap" role="region" tabIndex={0} aria-label={t('chat.messageEditor')}
          ref={composerViewport.setContainer} onFocus={composerViewport.handleFocus}
          onBlur={composerViewport.handleBlur} onScroll={composerViewport.handleScroll}>
          <form onSubmit={e => { e.preventDefault(); void send() }}>
          <div className="composer-context" role="group" aria-label={t('status.title')}>
          {sending && <p className="composer-hint" role="status">{t('chat.sending')}</p>}
          {unconfirmed && !sending && !editing && !error && <p className="composer-hint" role="status">{t("chat.sendUnconfirmed")}</p>}
          {view.session.pending_visibility && <p className="composer-hint" role="status">{t(view.session.pending_visibility === "private" ? "chat.accessPendingPrivate" : "chat.accessPendingShared")}</p>}
          {draftReview && <div className="error" role="alert">{t("chat.draftSharedWarning")}
            <Button type="button" size="sm" variant="outline" onClick={() => { draftVisibility.current = "shared"; confirmSharedDraft(); setDraftReview(false); setError(""); composerInput.current?.focus() }}>{t("chat.draftSharedReview")}</Button>
          </div>}
          {session.surface === "slack" && <p className="composer-hint slack-conversation-hint"><img src={slackLogo} width={14} height={14} alt="Slack" /> {t('chat.slackConversationHint')}</p>}
          {[
            { key: "action", message: error, clear: () => { setError(""); composerInput.current?.focus() } },
            { key: "session", message: !answerRefreshFailed && loadError, clear: () => setLoadError("") },
          ].filter(notice => notice.message).map(notice => <div className="error" role="alert" key={notice.key}
            ref={notice.key === "action" ? actionNotice : undefined}>{issueText(notice.message)}
            <Button type="button" size="sm" variant="ghost" onClick={notice.clear}>{t('nav.dismiss')}</Button>
          </div>)}
          {Boolean(historyState.error) && <Notice error returnFocus={composerInput}>
            {issueText(historyState.error)}
            <RefreshButton ref={historyRetry} size="sm" variant="outline" loading={retryingHistory || historyState.loading} onClick={() => void refreshHistory()}>
              {t(historyState.error instanceof InterfaceError && historyState.error.key === "chat.markReadFailed" ? "chat.retry" : "chat.retryHistory")}
            </RefreshButton>
            <Button type="button" size="sm" variant="ghost" onClick={() => setHistoryState(previous => ({ ...previous, error: "" }))}>{t('nav.dismiss')}</Button>
          </Notice>}
          {answeringQuestion && !answerState && <p className="question-reply-hint">{t('chat.answerPendingHint')}</p>}
          {queued.length > 0 && <div className="queued-messages" aria-label={t('chat.queuedMessages')}>{queued.map(message => {
            const pending = sendingNow === message.turn_id
            const changed = editing?.id === message.id && editing.content !== message.content
            return <div className="queued-message" data-changed={changed || undefined} key={message.id}>
            <span>{pending ? <small className="queued-pending" role="status">{t('chat.sendNowPending')}</small> : <small>{t('chat.queuedAfter')}</small>}
              <span>{message.content ? message.source === "slack" ? <SlackMessage content={message.content} mentions={message.slack_mentions} /> : <SkillMessage content={message.content} /> : t('chat.fileMessage')}</span></span>
            <ActionGroup className="queued-actions" role="group" aria-label={t('chat.queuedActions')} align="end">
              <Button type="button" size="sm" variant="ghost" disabled={busy || Boolean(editing)} onClick={event => void sendNow(message.turn_id, event.currentTarget)}>{t('chat.sendNow')}</Button>
              <Button ref={node => {
                if (node) queuedEditTriggers.current.set(message.id, node)
                else queuedEditTriggers.current.delete(message.id)
              }} type="button" size="sm" variant="ghost" disabled={busy} onClick={() => {
                if (editing?.id !== message.id) setEditText(message.content)
                setEditing(message)
                if (error instanceof UiIssue && error.key === "chat.queuedEditConflict") setError("")
                requestAnimationFrame(() => composerInput.current?.focus())
              }}>{t(changed ? 'chat.keepDraft' : 'chat.edit')}</Button>
              <Button type="button" size="icon-sm" variant="ghost" aria-label={t('chat.cancelQueued')} disabled={busy} onClick={event => {
                if (document.activeElement === event.currentTarget) composerInput.current?.focus()
                void runConversationAction(
                  () => cancelQueuedTurn({ path: { turn_id: message.turn_id } }),
                  () => setEditing(current => current?.id === message.id ? null : current),
                )
              }}><X size={14} /></Button>
            </ActionGroup>
          </div>})}</div>}
          {editing && <div className="editing-message" role="status"><span>{t('chat.editingQueued')}</span><Button type="button" size="sm" variant="ghost" disabled={busy} onClick={cancelEditing}>{t('chat.cancelEdit')}</Button></div>}
           {goal ? <GoalPanel goal={goal}
             lifecycle={<ConversationLifecycle view={view} plan={plan} onPending={focusRequests}
               onActivity={sideMode ? undefined : openActivity} runDetail={runDetail} failureOwned={ownsSessionFailure}
               requestClosed={requestClosed} onEditBudget={controlsGoal ? openGoal : undefined}
               onResume={resumeGoal} stopControl={stopControl} busy={busy} onChanged={refreshHistory} returnFocus={composerInput} />}
            onEdit={openGoal} /> : <ConversationLifecycle view={view} plan={plan}
                onActivity={sideMode ? undefined : openActivity} runDetail={runDetail} failureOwned={ownsSessionFailure}
                requestClosed={requestClosed} onPending={focusRequests} onChanged={refreshHistory} returnFocus={composerInput} stopControl={stopControl} busy={busy} />}
          </div>
          <Composer
            attachments={<AttachmentPreviews files={editing ? editing.attachments ?? [] : pictures.files} remove={editing || busy ? undefined : pictures.remove} retry={editing || busy ? undefined : pictures.retry} draft fallbackFocus={attachFocus} />}
            editor={<SkillComposer ref={composerInput} focusRequest={composerFocus} onGoalSelect={editing ? undefined : () => { setGoalMode(true); setDraft("") }} value={editing ? editText : draft} onChange={editing ? setEditText : setDraft} onSend={prompt => void send(prompt)} shared={session.visibility !== "private"} sessionId={id} disabled={busy} placeholder={goalMode && !editing ? view.goal ? t('chat.replaceGoalPlaceholder') : t('chat.goalPlaceholder') : answeringQuestion ? t('chat.answerPlaceholder') : t('chat.workPlaceholder')} onPaste={editing ? undefined : pictures.paste} />}
             attach={<AttachButton add={pictures.add} disabled={Boolean(editing) || busy} compact focusRef={attachFocus} />}
              send={<ComposerSubmit mode={submitMode}
               disabled={(editing ? !editText.trim() : !draft.trim() && (goalMode || !pictures.files.length)) || busy || sending || (!editing && (draftReview || pictures.uploading || pictures.hasErrors || accountBlocked)) || !canSubmit} />}
              process={graphAdmittedInput && !pinUnavailable ? <ProcessLaunchControl graph={graph} parameters={parameters} connections={taskConnections} disabled={busy} hiddenGraphIds={me.preferences.hidden_graph_ids}
               open={launchSettingsOpen} onOpenChange={setLaunchSettingsOpen} focusTarget={launchFocus} /> : undefined}
               mode={graphAdmittedInput && (goalMode || showFirstGoalTerms) ? <>{goalMode && <GoalChip disabled={busy} replacing={Boolean(goal)} onRemove={() => { setGoalMode(false); setFirstGoalPolicy(goalPolicyDraft(null)); setComposerFocus(value => value + 1) }} />}
                 {showFirstGoalTerms && <FirstGoalTerms draft={firstGoalPolicy} onChange={setFirstGoalPolicy} disabled={busy || sending} />}</> : undefined}
              notice={awaitingGoalRead ? <div role="status">
                <p>{t("chat.goalRefreshPending")}</p>
                <Button type="button" size="sm" variant="outline" onClick={() => setGoalReadRetry(value => value + 1)}>{t("chat.retry")}</Button>
              </div> : unconfirmedGoal ? <div role="alert">
                <p>{t("chat.unconfirmedGoalRetry")}</p>
                <details><summary>{t("chat.unconfirmedGoalTerms")}</summary><pre>{unconfirmedGoal.prompt}</pre><pre>{JSON.stringify(unconfirmedGoal.engineering_contract, null, 2)}</pre></details>
                <Button type="button" size="sm" variant="outline" disabled={busy || sending} onClick={() => void retryOriginalGoal()}>{t("chat.retryOriginalGoal")}</Button>
                <Button type="button" size="sm" variant="outline" disabled={busy || sending} onClick={() => void recheckOriginalGoal()}>{t("chat.recheckGoalStatus")}</Button>
              </div> : graphAdmittedInput ? <>{(!pinned || pinUnavailable) && <AgentGraphSelectionNotice state={graph} admin={me.user.role === "admin"} hiddenGraphIds={me.preferences.hidden_graph_ids} />}{!pinned && <LaunchBlockerNotice blocker={launchBlock} connections={taskConnections} onOpenSettings={openLaunchSettings} />}</> : undefined}
          />
           {session.surface === "slack" && view.slack_delivery && <SlackDeliveryNotice delivery={view.slack_delivery}
             onRetry={session.can_manage ? async () => {
               try { await retrySlackDelivery({ path: { session_id: id } }); await load() } catch (reason) { setError(reason) }
             } : undefined} />}
          {pictures.uploading && <p className="composer-hint" role="status">{t('chat.uploadingFiles')}</p>}
          </form>
        </div>
        </div>
      </div>
      {!sideMode && <WorkspaceOverlayContent
        onFocusCapture={event => { automaticWorkspace.current = false; workspaceFocus.current = event.target }}
        onBlurCapture={() => { workspaceFocus.current = null }}
        onOpenAutoFocus={event => {
          const opener = panelOverlayOpener.current
          if (opener) {
            panelOverlayOpener.current = null
            const target = document.querySelector<HTMLElement>(`.workspace-overlay-content [data-panel-opener="${CSS.escape(opener)}"]`)
            if (target) { event.preventDefault(); target.focus({ preventScroll: true }) }
          } else if (automaticWorkspace.current) event.preventDefault()
        }}
        onCloseAutoFocus={event => { if (automaticWorkspace.current || panelOverlayOpener.current || !focusUnclaimed()) event.preventDefault() }}>
        {panelState.fileDenial ? <Notice error>{localizedError(panelState.fileDenial)}
          <Button ref={denialAction} data-panel-opener="files" type="button" variant="outline" size="sm" onClick={() => {
            addTab("files")
            if (selectedTab?.kind === "files") fileAccess.heading.current?.focus()
          }}>{t("workspace.filesSources")}</Button>
        </Notice> : <WorkspaceOverview id={id} pullRequests={pullRequests} onUpdated={onPRUpdated}
          onPullRequest={(url, title) => openTab({ id: `pr:${url.toLowerCase()}`, kind: "pull-request", url, title })}
          onSubagent={agent => {
            if (agent.session_id) { window.location.hash = agent.session_id; return }
             openAgentTab(agent)
          }}
          onSubagentSideChat={agent => {
             if (agent.session_id) openAgentTab(agent)
          }}
          onOutput={openOutput} />}
      </WorkspaceOverlayContent>}
      </div>
      </section></SkillMarkdownProvider>
  if (sideMode) return <div className="conversation side-conversation">
    <header className="side-chat-heading"><h2 ref={heading} tabIndex={-1} title={session.title}>{session.title}</h2>
      <ParentChatLink session={session} onShowParent={onShowParent} />
      <UtilityAction asChild label={t('chat.openSideAsMain')} tooltip={t('chat.openMainConversation')}>
        <a href={`#${id}`}><ExternalLink aria-hidden="true" /></a>
      </UtilityAction>
    </header>
    {chat}
  </div>
  function toggleSessionPanel(opener: HTMLButtonElement) {
    if (!panelState.visible) {
      panelOverlayOpener.current = null
      panelReturnFocus.current = opener
    }
    dispatchPanel({ type: panelState.visible ? "hide" : "show" })
  }
  return <div className="conversation">
    <WorkspaceResourceProvider id={id} visible={visible && !panelState.fileDenial} expanded={workspaceOpen} onDenied={fileAccess.onAccess}>
    <WorkspaceOverlay open={workspaceOpen} onOpenChange={changeWorkspaceOpen} panelVisible={panelState.visible} panelExpanded={panelState.visible && panelState.expanded}>
    <div ref={workspaceElement} className={`workspace ${panelState.visible ? "with-panel" : "panel-closed"} ${panelState.visible && panelState.expanded ? "panel-expanded" : ""}`}>
      <header className="topbar">
        <div className="session-heading"><h1 ref={heading} tabIndex={-1} title={session.title} aria-label={session.title}>
          <SessionTitle session={session} />
        </h1>
           {session.surface === "slack" ? <span className="privacy-icon" role="img" aria-label={t("nav.slackConversation")} title={t("chat.repliesSlack")}><Users size={14} /></span>
             : view.session.can_change_visibility !== undefined && view.session.pending_visibility !== undefined && <ConversationAccess session={{ visibility: view.session.visibility, can_change_visibility: view.session.can_change_visibility, pending_visibility: view.session.pending_visibility }} change={async (target, expected) => {
               if (expected.visibility !== "private" && expected.visibility !== "shared") return "error"
               const version = sensitiveVersion.current, auth = csrfToken()
               const reconcile = async () => {
                 if (document.hidden) throw new Error("Conversation is hidden")
                 const signal = AbortSignal.timeout(15_000)
                 await load(signal, false, false)
                 if (signal.aborted || document.hidden || version !== sensitiveVersion.current || auth !== csrfToken()) throw new Error("Access refresh did not complete")
                 await refreshList()
               }
               try {
                 const { data } = await changeSessionVisibility({ path: { session_id: id }, body: { visibility: target, expected_visibility: expected.visibility, expected_pending_visibility: expected.pending_visibility }, signal: AbortSignal.timeout(15_000) })
                 if (!data.updated || version !== sensitiveVersion.current || auth !== csrfToken()) return "error"
                 rememberChatVisibility(me.user.id, target)
               } catch (reason) {
                 if (version !== sensitiveVersion.current || auth !== csrfToken()) return "error"
                 if (reason instanceof ApiError && reason.status === 409) {
                   try { await reconcile(); return "conflict" } catch { return "refresh" }
                 }
                 try { await reconcile(); return "error" } catch { return "refresh" }
               }
               try { await reconcile(); return "ok" } catch { return "refresh" }
             }} />}
        </div>
        <div className="header-controls">
           <ParentChatLink session={session} />
           <Button className="session-panel-toggle" variant={panelState.visible ? "secondary" : "ghost"} size="icon-sm" aria-expanded={panelState.visible} aria-label={panelState.visible ? t('chat.hideSidePanel') : t('chat.openSidePanel')} title={panelState.visible ? t('chat.hidePanel') : t('chat.openPanel')} onClick={event => toggleSessionPanel(event.currentTarget)}><PanelRight size={16} aria-hidden="true" /></Button>
          <WorkspaceOverlayTrigger asChild><WorkspaceMenuKey open={workspaceOpen} sessionFailed={session.status === "failed"}
            aria-label={workspaceOpen ? t('chat.closeWorkspace') : t('chat.openWorkspace')} /></WorkspaceOverlayTrigger>
           <SessionMenu session={session} header onOpenPanel={toggleSessionPanel} />
        </div>
      </header>
      {chat}

      <PanelResizeHandle workspace={workspaceElement} enabled={panelState.visible && !panelState.expanded} chatId={chatId} />
      <PanelTabs state={{ ...panelState, tabs: panelState.tabs.map(tab => ({ ...tab, title:
        tab.kind === 'computer' ? t('chat.computer') : tab.kind === 'files' ? t('chat.files')
          : tab.kind === 'activity' ? t('chat.activity') : tab.kind === 'plan' ? t('chat.plan')
            : tab.kind === 'goal' ? t('chat.editGoal') : tab.kind === 'action' ? toolLabel(tab.action.name)
              : tab.kind === 'side-chat' && !tab.sessionId ? t('chat.sideChat')
                : tab.kind === 'pull-request' && tab.title === 'pull-request' ? t('chat.pullRequest') : tab.title,
      })) }} dispatch={dispatchPanel} onAdd={addTab} returnFocus={panelReturnFocus} onReturnFocus={restorePanelOverlayFocus}>{(tab, activeTab) => {
        if (tab.kind === "goal") return view.goal
           ? <GoalEditor goal={view.goal} sessionId={id} active={activeTab} onDenied={() => clearSensitiveNow.current()} canControl={controlsGoal} busy={busy} onSubmit={applyPanelGoal} onCommand={commandGoal} />
          : <div className="panel-empty">{t('chat.goalCleared')}</div>
        if (tab.kind === "action") return <ActionPanel
          key={JSON.stringify([authorityKey, connectionVersion, me.user.id, me.csrf, tab.action])}
          action={{ ...tab.action, name: toolLabel(tab.action.name) }} active={activeTab} onDenied={() => clearSensitiveNow.current()} />
        if (tab.kind === "pull-request") return <PullRequestPanel key={`${connectionVersion}:${session.visibility}:${session.surface}`} sessionId={id} url={tab.url} onBack={() => dispatchPanel({ type: "hide" })} onUpdated={summary => { dispatchPanel({ type: "rename", id: tab.id, title: summary.title }); onPRUpdated() }} />
        if (tab.kind === "subagent") return <SubagentPanel key={JSON.stringify([authorityKey, connectionVersion, me.user.id, me.user.role, id, session.visibility])}
          sessionId={tab.sessionId} agent={{ id: tab.runId, name: tab.name, status: tab.status, avatar: tab.avatar }}
          active={activeTab && visible} onOpenFile={openOutput} onOpenStep={openPanelStep(tab.sessionId)} />
        if (tab.kind === "output") return <OutputPanel sessionId={tab.sessionId} resource={tab.resource} active={activeTab && visible}
          onOpenFile={openOutput} onOpenStep={openPanelStep(tab.sessionId)} onName={title => dispatchPanel({ type: "rename", id: tab.id, title })} />
        if (tab.kind === "files") return <FilesPanel sessionId={id} onOpen={openOutput} active={activeTab && visible}
          denial={panelState.fileDenial} {...fileAccess} />
        if (tab.kind === "computer") return <div className="browser-login-computer">
          {browserLoginIds && canResolveInput && !requestClosed && <div className="browser-login-panel-hint" role="region" aria-label={t('chat.browserInstructions')}>
            <strong>{t('chat.signInComputer')}</strong>
            {loginMetadata?.site && <p>{loginMetadata.site}</p>}
            {loginMetadata?.reason && <p>{loginMetadata.reason}</p>}
            <p>{t('chat.takeControl')}</p>
            <Button type="button" variant="outline" size="sm" onClick={() => {
              panelReturnFocus.current = transcript.current?.querySelector<HTMLButtonElement>(".browser-login-request button[aria-pressed]") ?? null
              dispatchPanel({ type: "hide" })
            }}>{t('chat.backSignInRequest')}</Button>
          </div>}
          <React.Suspense fallback={<div className="panel-empty" role="status">{t('chat.openingComputer')}</div>}><ComputerPanel id={id} hasWorkspace={Boolean(session.workspace)} active={activeTab} /></React.Suspense>
        </div>
        if (tab.kind === "activity") {
          const read = activityForTurn(activityRead, id, observedId)
          const { turn, items } = activityJournal(read.snapshot, liveText, observedTurn)
          const mode = auxiliaryPanelMode(read, items.length > 0)
          return <>
            <AuxiliaryPanelNotice mode={mode} errorText={issueText(read.error)}
              retrying={read.loading} onRetry={() => setActivityRetry(value => value + 1)} />
            {(mode === "loading" || mode === "empty") && <div className="panel-empty"><MessageSquare /><p>{mode === "loading" ? t('chat.loadingActivity') : session.status === "running" ? t('chat.connectingActivity') : t('chat.activityEmpty')}</p></div>}
            {(mode === "ready" || mode === "stale") && items.map(item => <ActivityRow key={JSON.stringify([turn?.id, item.kind, item.id])} item={item}
              onOpen={item.kind === "call" && turn ? () => openAction({ sessionId: id, turnId: turn.id, toolId: item.id, name: item.name }) : undefined} />)}
            <details className="activity-diagnostics" onKeyDown={closeDetailsOnEscape}>
              <summary>{t('chat.activityDiagnostics')}</summary>
              {turn && <ModelEvidence turn={turn} />}
              <div className="activity-toolbar">
                <Button type="button" variant="ghost" size="sm" disabled={traceBusy} aria-busy={traceBusy} onClick={exportTrace}><Download size={15} />{traceBusy ? t('nav.preparingTrace') : t('nav.getTrace')}</Button>
              </div>
              {Boolean(traceError) && <p className="error" role="alert">{issueText(traceError)}</p>}
            </details>
          </>
        }
        if (tab.kind === "plan") {
          const mode = auxiliaryPanelMode(planRead, plan.length > 0)
          return <>
            <AuxiliaryPanelNotice mode={mode} errorText={issueText(planRead.error)}
              retrying={planRead.loading} onRetry={() => setPlanRetry(value => value + 1)} />
            {(mode === "loading" || mode === "empty") && <div className="panel-empty"><Check /><p>{mode === "loading" ? t('chat.loadingPlan') : t('chat.planEmpty')}</p></div>}
            {(mode === "ready" || mode === "stale") && plan.map(task => <div className="plan-row" key={task.id}><span className={`plan-mark ${task.status}`}>{task.status === "completed" ? "✓" : "○"}</span><div>{task.content}<small>{task.status === 'pending' ? t('chat.planPending') : task.status === 'in_progress' ? t('chat.planInProgress') : task.status === 'completed' ? t('chat.planCompleted') : task.status === 'cancelled' ? t('chat.planCancelled') : t('chat.planBlocked')}</small></div></div>)}
          </>
        }
        if (tab.kind === "side-chat") return tab.sessionId
           ? <Conversation key={`${me.user.id}:${tab.sessionId}`} id={tab.sessionId} me={me} connectionVersion={connectionVersion} refreshList={refreshList} notifications={notifications} workspaceRequest={null} pullRequests={[]} onPRUpdated={onPRUpdated} sideMode visible={activeTab} onOpenFile={openOutput} onOpenAction={openAction} onOpenRelatedTab={openTab} onShowParent={showParent} onTitle={title => dispatchPanel({ type: "rename", id: tab.id, title })} />
          : <SideChatPicker parentId={id} onCreated={refreshList} onSelect={selected => dispatchPanel({ type: "replace", id: tab.id, tab: { id: `side-chat:${selected.id}`, kind: "side-chat", sessionId: selected.id, title: selected.title } })} />
        return null
      }}</PanelTabs>
    </div>
    </WorkspaceOverlay>
    </WorkspaceResourceProvider>
  </div>
}

type SideChatSelection = (session: Pick<Session, "id" | "title">) => void

function SideChatPicker({ parentId, onCreated, onSelect }: { parentId: string; onCreated: () => Promise<void>; onSelect: SideChatSelection }) {
  const { t } = useI18n()
  const search = useRemoteListSearch()
  const { query } = search
  const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  return <div className="side-chat-picker"><h2>{t('chat.sideChat')}</h2><p>{t('chat.sideChatDescription')}</p>
    <Button className="side-chat-new" disabled={busy} onClick={async () => {
      setBusy(true); setError(null)
      try {
        // The process and step choose the model; the shell never sends a global default.
        const { data: next } = await createSession({ body: { visibility: "shared" } })
        if (alive.current) onSelect(next)
        // The session already exists; a sidebar refresh failure must not turn
        // a confirmed creation into an invitation to create it again.
        void onCreated().catch(() => {})
      } catch (reason) { if (alive.current) setError(reason) }
      finally { if (alive.current) setBusy(false) }
    }}><Plus size={16} />{busy ? t('chat.creating') : t('chat.newSideChat')}</Button>
    {error != null && <p role="alert">{localizedError(error)}</p>}
    <ProductListSearch search={search} label={t('chat.findSideChat')} placeholder={t('chat.searchConversations')} />
    {query.kind === "ready" && <SideChatResults key={JSON.stringify([parentId, query.term])} parentId={parentId} term={query.term} busy={busy} onSelect={onSelect} input={search.input} />}
    {query.kind === "pending" && <p role="status">{t('chat.loadingConversations')}</p>}
  </div>
}

function SideChatResults({ parentId, term, busy, onSelect, input }: {
  parentId: string; term: string; busy: boolean; onSelect: SideChatSelection; input: React.RefObject<HTMLInputElement | null>
}) {
  const { t } = useI18n()
  const [sessions, setSessions] = useState<SessionSearchPage["sessions"]>([])
  const [next, setNext] = useState<string | null>(null)
  const [request, setRequest] = useState<{ cursor?: string }>({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string>()
  useEffect(() => {
    const controller = new AbortController()
    void searchSessions({ query: { parent_id: parentId, query: term, cursor: request.cursor }, signal: controller.signal }).then(({ data }) => {
      if (controller.signal.aborted) return
      setSessions(previous => [...new Map([...previous, ...data.sessions].map(row => [row.id, row])).values()])
      setNext(data.next_cursor ?? null)
      setLoading(false)
    }, reason => {
      if (controller.signal.aborted) return
      setError(localizedError(reason))
      setLoading(false)
    })
    return () => controller.abort()
  }, [parentId, term, request])
  return <ProductListPages rows={sessions} hasMore={!!next || !!error} loading={busy} loadingMore={loading} error={error}
    emptyFocus={input} label={error ? t("chat.retry") : t("nav.loadMoreResults")} loadingLabel={t("chat.loadingConversations")}
    onMore={() => { setError(undefined); setLoading(true); setRequest({ cursor: next ?? undefined }) }}>
    {actionRef => <>
      {sessions.map(row => <Button ref={actionRef(row.id)} key={row.id} className="side-chat-choice" variant="ghost" disabled={busy} onClick={() => onSelect(row)}><MessageSquare size={16} /><span>{row.title}<small>{row.visibility === "shared" ? t('chat.sharedConversation') : t('chat.privateConversation')}</small></span></Button>)}
      {!loading && !error && !next && !sessions.length && <p role="status">{t('chat.noMatchingConversations')}</p>}
    </>}
  </ProductListPages>
}

function ActivityRow({ item, onOpen }: { item: ActivityItem; onOpen?: () => void }) {
  const { t } = useI18n()
  if (item.kind === "note") {
    const event = activityEventLabel(item)
    return <details className="activity-row" onKeyDown={closeDetailsOnEscape}>
      <summary><Info size={13} aria-hidden="true" />{event
        ? <span className="activity-name">{event}</span>
        : <><span>{t('chat.activityUpdated')}</span><span className="activity-name">{capabilityName(item.name)}</span></>}
      </summary>
      <div className="activity-detail">
        <p className="activity-identity"><code>{item.name}</code></p>
        <pre>{jsonText(item.data)}</pre>
      </div>
    </details>
  }
  const State = item.status === "completed" ? Check : item.status === "failed" ? X : Circle
  const label = toolLabel(item.name)
  return <details className="activity-row" onKeyDown={closeDetailsOnEscape}>
    <summary>
      <State size={13} aria-hidden="true" className={`activity-state ${item.status}`} />
      <span>{t(item.status === "completed" ? 'chat.activityFinished' : item.status === "failed" ? 'chat.activityFailed' : 'chat.activityUsing')}</span>
      <span className="activity-name">{label}</span>
      {item.status === "running" && <span className="running-dot" aria-hidden="true" />}
    </summary>
    <div className="activity-detail">
      <p className="activity-identity"><code>{item.name}</code></p>
      {item.request != null && <><p className="activity-caption">{t('chat.activityRequest')}</p><pre>{jsonText(item.request)}</pre></>}
      {item.output != null
        ? <><p className="activity-caption">{t('chat.activityOutput')}</p><pre>{item.output || t('chat.activityNoOutput')}</pre></>
        : item.status === "running" ? <p className="muted">{t('chat.activityWaiting')}</p> : null}
      {onOpen && <Button type="button" variant="outline" size="sm" onClick={onOpen}>{t('chat.viewContext', { name: label })}</Button>}
    </div>
  </details>
}

function jsonText(value: unknown): string {
  if (typeof value === "string") {
    try { return JSON.stringify(JSON.parse(value), null, 2) }
    catch { return value } // Show malformed arguments as text instead of crashing the request form.
  }
  return JSON.stringify(value, null, 2) ?? ""
}

type AnswerState = "sending" | "sent" | "stale"

function PendingRequests({ pending, turnId, sessionId, state, textReply, onState, onCredentialResolved, onOpenComputer, onRefresh, refreshFailed }: {
  pending: Pending; turnId: string; sessionId: string; state: AnswerState | null; textReply: boolean
  onState: (state: AnswerState | null) => void; onCredentialResolved: () => Promise<void>; onOpenComputer: () => void
  onRefresh: () => Promise<void>; refreshFailed: boolean
}) {
  const { t } = useI18n()
  const [values, setValues] = useState<Record<string, string[]>>({})
  const [custom, setCustom] = useState<Record<string, string>>({})
  const [approvals, setApprovals] = useState<Record<string, boolean>>({})
  const [browserLogins, setBrowserLogins] = useState<Record<string, LoginOutcome>>({})
  const [error, setError] = useState<({ field?: string } & (
    { key: 'chat.completeApprovals' | 'chat.completeQuestions' | 'chat.checkAnswers' }
    | { reason: unknown; failure: FailureReason | null }
  )) | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const form = useRef<HTMLFormElement>(null)
  const action = useRef<HTMLButtonElement>(null)
  const restoreFocus = useRef<HTMLElement | null>(null)
  const requestKey = useRef(crypto.randomUUID())
  const submitting = useRef(false)
  const submitted = state === "sent"
  const refreshOnly = submitted || state === "stale"
  const busy = refreshing || state === "sending"
  const disabled = busy || refreshOnly
  useLayoutEffect(() => {
    if (busy) return
    const target = refreshOnly ? action.current : restoreFocus.current
    const restore = restoreFocus.current !== null
    restoreFocus.current = null
    if (!target?.isConnected || (restore && document.activeElement !== document.body && document.activeElement !== target)) return
    if (restore) target.focus({ preventScroll: true })
    form.current?.querySelector('[role="alert"], .question-receipt')?.scrollIntoView({ block: "nearest" })
    target.scrollIntoView({ block: "nearest" })
  }, [busy, refreshOnly, error, refreshFailed])
  const questions = pending.questions
  const credentials = pending.calls.filter(call => call.tool_name === "credentials_request")
  const logins = pending.calls.filter(call => call.tool_name === "request_browser_login")
  const unknown = pending.calls.some(call => !["ask_user_question", "credentials_request", "request_browser_login"].includes(call.tool_name))
  const isComplete = (nextValues: typeof values, nextCustom: typeof custom, nextLogins = browserLogins) => questions.every(({ id, questions }) => questions.every(question => {
    const key = `${id}:${question.header}`
    return Boolean(nextCustom[key]?.trim() || nextValues[key]?.length)
  })) && pending.approvals.every(call => typeof approvals[call.tool_call_id] === "boolean")
    && logins.every(call => Boolean(nextLogins[call.tool_call_id]))
  const requiresContinue = pending.approvals.length > 0 || credentials.length > 0 || logins.length > 1 || (logins.length > 0 && questions.length > 0)
  const { multiple, autoSubmitChoice, reply } = questionActions(questions, textReply)
  const submitLabel = requiresContinue ? "chat.continue" : reply
  const complete = isComplete(values, custom)
  const feedback = !disabled && error && ("key" in error
    ? <Notice error>{t(error.key)}</Notice>
    : error.failure ? <ReasonCard reason={error.failure} /> : <Notice error>{localizedError(error.reason)}</Notice>)
  async function refresh() {
    if (refreshing) return
    if (action.current === document.activeElement) restoreFocus.current = action.current
    setRefreshing(true); setError(null)
    try { await onRefresh() }
    finally { setRefreshing(false) }
  }
  async function submit(nextValues = values, nextCustom = custom, nextLogins = browserLogins, field?: string) {
    if (submitting.current || disabled || unknown) return
    restoreFocus.current = document.activeElement instanceof HTMLElement && form.current?.contains(document.activeElement)
      ? document.activeElement : null
    if (!isComplete(nextValues, nextCustom, nextLogins)) {
      setError({ field, key: requiresContinue ? 'chat.completeApprovals' : 'chat.completeQuestions' })
      return
    }
    submitting.current = true
    onState("sending"); setError(null)
    const answers = Object.fromEntries(questions.map(({ id, questions }) => [id, { answers: questions.map(question => {
      const key = `${id}:${question.header}`
      return { header: question.header, selected: nextCustom[key]?.trim() ? [] : nextValues[key] ?? [], custom_answer: nextCustom[key]?.trim() || null }
    }) }]))
    try { await createSessionAnswer({ path: { session_id: sessionId }, body: { turn_id: turnId, request_key: requestKey.current, approvals, answers, ...(logins.length ? { browser_logins: nextLogins } : {}) } }) }
    catch (e) {
      submitting.current = false
      const failure = classifyActionFailure(e, "answer")
      if (failure === "stale_approval") onState("stale")
      else {
        onState(null)
        setError(e instanceof ApiError && e.status === 422 ? { field, key: "chat.checkAnswers" } : { field, reason: e, failure })
      }
      return
    }
    // Once accepted, only refresh the conversation; never reopen this answer.
    onState("sent")
    await refresh()
  }
  return <>
    {credentials.map(call => {
      const requestId = metadataText(pending.metadata[call.tool_call_id], "request_id")
      return <div className="pending" key={call.tool_call_id}><h3>{t('chat.secureAccessRequested')}</h3><p>{t('chat.secureAccessPrompt')}</p>{requestId ? <ProductCredentialRequest requestId={requestId} onResolved={onCredentialResolved} /> : <p role="alert">{t('chat.secureFormMissing')}</p>}</div>
    })}
    {unknown && <p className="notice" role="status">{t('chat.unresolvedInput')}</p>}
    {(questions.length > 0 || pending.approvals.length > 0 || logins.length > 0) && <Card asChild>
    <form ref={form} aria-busy={busy} className={questions.length ? "question-form" : "pending"} onSubmit={e => { e.preventDefault(); void submit() }}>
    {questions.length
      ? <div className="question-form-header"><MessageCircleQuestion size={14} aria-hidden="true" /><h3>{t(multiple ? 'chat.questions' : 'chat.question')}</h3>{state === "sending" && <span className="question-send-status" role="status">{t('chat.sending')}</span>}</div>
      : logins.length === 0 && <h3>{t('chat.inputNeeded')}</h3>}
    {logins.map(call => <BrowserLoginCard key={call.tool_call_id} metadata={browserLoginMetadata(pending.metadata[call.tool_call_id])}
      outcome={browserLogins[call.tool_call_id]} disabled={disabled} onOpen={onOpenComputer}
      onAnswer={outcome => {
        if (submitting.current) return
        const next = { ...browserLogins, [call.tool_call_id]: outcome }
        setError(null); setBrowserLogins(next)
        if (!requiresContinue && isComplete(values, custom, next)) void submit(values, custom, next)
      }} />)}
    {questions.map(({ id, questions }) => questions.map(question => {
      const key = `${id}:${question.header}`
      return <QuestionChoices key={key} question={question} selected={values[key] ?? []} customAnswer={custom[key] ?? ""} disabled={disabled}
        {...pendingQuestionVisibility(pending.metadata, id, textReply)}
        feedback={error?.field === key ? feedback : null}
        onConfirm={() => {
          if (requiresContinue && complete) action.current?.focus()
          else void submit(values, custom, browserLogins, key)
        }}
        onSelect={selected => {
          if (submitting.current) return
          const nextValues = { ...values, [key]: selected }, nextCustom = { ...custom, [key]: "" }
          setError(null); setValues(nextValues); setCustom(nextCustom)
          if (autoSubmitChoice && !requiresContinue && isComplete(nextValues, nextCustom)) void submit(nextValues, nextCustom)
        }}
        onCustomAnswer={value => {
          if (submitting.current) return
          setError(null)
          setCustom(previous => ({ ...previous, [key]: value }))
          if (value.trim()) setValues(previous => ({ ...previous, [key]: [] }))
        }} />
    }))}
    {pending.approvals.map(call => {
      const waitAcknowledgement = call.tool_name === "acknowledge_graph_wait"
      return <fieldset key={call.tool_call_id} className={questions.length ? "question-approval" : undefined}>
        <legend>{waitAcknowledgement ? t('chat.acknowledgeWaitQuestion') : t('chat.allowTool', { name: toolLabel(call.tool_name) })}</legend>
        {waitAcknowledgement && <p>{t('chat.acknowledgeWaitDescription')}</p>}
        <pre>{jsonText(call.args)}</pre>
         <div className="question-options">{[true, false].map(value => {
           const selected = approvals[call.tool_call_id] === value
           return <Button key={String(value)} type="button" disabled={disabled} aria-pressed={selected}
              variant={selected ? "secondary" : "outline"} onClick={() => { setError(null); setApprovals(previous => ({ ...previous, [call.tool_call_id]: value })) }}>
             <Check size={14} aria-hidden="true" />
             <span>{t(value ? waitAcknowledgement ? 'chat.acknowledgeWait' : 'chat.allowAction' : 'chat.decline')}</span>
           </Button>
         })}</div>
      </fieldset>
    })}
    {credentials.length > 0 && <p>{t('chat.resolveSecureAccess')}</p>}
    {state === "stale" && <ReasonCard reason="stale_approval" refreshFailed={refreshFailed} />}
    {!error?.field && feedback}
    {submitted && <p role="status" className="question-receipt">{t('chat.answerSent')}</p>}
    {submitted && refreshFailed && <Notice error>{t('chat.answerRefreshFailed')}</Notice>}
    {(refreshOnly || submitLabel) && <div className={questions.length ? "question-form-actions" : undefined}>
      {refreshOnly
        ? <Button ref={action} className="pending-action" type="button" variant="outline" size="sm" disabled={busy} onClick={() => void refresh()}>{t('chat.refreshConversation')}</Button>
        : submitLabel && <Button ref={action} className="pending-action" type="submit" disabled={busy || unknown || !complete}>
            {t(busy ? 'chat.submitting' : submitLabel)}
          </Button>}
    </div>}
    </form>
    </Card>}
  </>
}

initializeAppearance()
initializeRum()
createRoot(document.getElementById("root")!).render(
  <LanguageProvider><TooltipProvider delayDuration={350}><BackgroundReadProvider><App /></BackgroundReadProvider></TooltipProvider></LanguageProvider>,
)
