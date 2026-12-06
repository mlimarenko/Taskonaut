import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react"
import { Activity, CheckSquare, ChevronLeft, File, Files, GitPullRequest, Maximize2, MessageSquare, Minimize2, Monitor, PanelRightClose, Plus, Search, Sparkles, Target, Terminal, X } from "lucide-react"
import { Button, Input, Popover, PopoverContent, PopoverTrigger, Tabs, TabsList, TabsTrigger, TabsContent } from "@piping-space/ui"
import type { WorkspaceTab } from "./workspace-types"
import { useI18n } from "./i18n"
import { closeLayerOnEscape } from "./disclosure"
import "./panel-tabs.css"

export type PanelState = { tabs: WorkspaceTab[]; activeId: string | null; visible: boolean; expanded: boolean }
export const emptyPanelState: PanelState = { tabs: [], activeId: null, visible: false, expanded: false }
export type PanelAction =
  | { type: "open"; tab: WorkspaceTab }
  | { type: "replace"; id: string; tab: WorkspaceTab }
  | { type: "rename"; id: string; title: string }
  | { type: "select"; id: string }
  | { type: "close"; id: string }
  | { type: "hide" }
  | { type: "show" }
  | { type: "expand" }

export function panelReducer(state: PanelState, action: PanelAction): PanelState {
  if (action.type === "hide") return { ...state, visible: false, expanded: false }
  if (action.type === "show") return { ...state, visible: true }
  if (action.type === "expand") return { ...state, expanded: !state.expanded }
  if (action.type === "rename") return state.tabs.some(tab => tab.id === action.id && tab.title !== action.title)
    ? { ...state, tabs: state.tabs.map(tab => tab.id === action.id ? { ...tab, title: action.title } : tab) } : state
  if (action.type === "select") return state.tabs.some(tab => tab.id === action.id)
    ? { ...state, activeId: action.id, visible: true } : state
  if (action.type === "close") {
    const index = state.tabs.findIndex(tab => tab.id === action.id)
    if (index < 0) return state
    const tabs = state.tabs.filter(tab => tab.id !== action.id)
    return {
      ...state, tabs, activeId: state.activeId === action.id ? tabs[Math.min(index, tabs.length - 1)]?.id ?? null : state.activeId,
      visible: state.visible && tabs.length > 0, expanded: state.expanded && tabs.length > 0,
    }
  }
  if (action.type === "replace") {
    if (!state.tabs.some(tab => tab.id === action.id)) return state
    const alreadyOpen = state.tabs.some(tab => tab.id === action.tab.id && tab.id !== action.id)
    return {
      ...state,
      tabs: alreadyOpen ? state.tabs.filter(tab => tab.id !== action.id) : state.tabs.map(tab => tab.id === action.id ? action.tab : tab),
      activeId: state.activeId === action.id ? action.tab.id : state.activeId,
    }
  }
  const tabs = state.tabs
  const existing = tabs.findIndex(tab => tab.id === action.tab.id)
  return {
    ...state, tabs: existing < 0 ? [...tabs, action.tab] : tabs.map(tab => tab.id === action.tab.id ? action.tab : tab),
    activeId: action.tab.id, visible: true,
  }
}

const icons = {
  "pull-request": GitPullRequest, subagent: Sparkles, output: File, computer: Monitor,
  goal: Target, action: Terminal, activity: Activity, plan: CheckSquare, files: Files, "side-chat": MessageSquare,
}
export type AddTabKind = "side-chat" | "files" | "computer" | "activity" | "plan"
export function AddTabMenu({ onAdd }: { onAdd: (kind: AddTabKind) => void }) {
  const { t } = useI18n()
  const choices: { kind: AddTabKind; label: string; description: string }[] = [
    { kind: "side-chat", label: t("workspace.sideChat"), description: t("workspace.sideChatDescription") },
    { kind: "files", label: t("workspace.files"), description: t("workspace.filesDescription") },
    { kind: "computer", label: t("workspace.computer"), description: t("workspace.computerDescription") },
    { kind: "activity", label: t("workspace.activity"), description: t("workspace.activityDescription") },
    { kind: "plan", label: t("workspace.plan"), description: t("workspace.planDescription") },
  ]
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState("")
  const content = useRef<HTMLDivElement>(null)
  const selecting = useRef(false)
  const filtered = choices.filter(item => `${item.label} ${item.description}`.toLowerCase().includes(query.toLowerCase()))
  return <Popover open={open} onOpenChange={value => { setOpen(value); if (value) setQuery("") }}>
    <PopoverTrigger asChild><Button className="panel-add" variant="ghost" size="icon-xs" aria-label={t("workspace.addPanelTab")} title={t("workspace.addTab")}><Plus size={17} aria-hidden="true" /></Button></PopoverTrigger>
    <PopoverContent ref={content} className="panel-add-menu" align="end" collisionPadding={12} onCloseAutoFocus={event => {
      if (selecting.current) { event.preventDefault(); selecting.current = false }
    }}>
      <label className="panel-add-search"><Search size={16} /><Input autoFocus aria-label={t("workspace.searchPanelTabs")} placeholder={t("workspace.search")} value={query} onChange={event => setQuery(event.target.value)}
        onKeyDown={event => { if (event.key === "ArrowDown") { event.preventDefault(); content.current?.querySelector<HTMLButtonElement>('[role="menuitem"]')?.focus() } }} /></label>
      <div role="menu" aria-label={t("workspace.addPanelTab")} onKeyDown={event => {
        if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return
        event.preventDefault()
        const buttons = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
        const index = buttons.indexOf(document.activeElement as HTMLButtonElement)
        buttons[event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1 : (index + (event.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length]?.focus()
      }}>{filtered.map(item => { const Icon = icons[item.kind]; return <Button role="menuitem" key={item.kind} variant="ghost" onClick={() => { selecting.current = true; setOpen(false); onAdd(item.kind) }}><Icon size={17} /><span>{item.label}<small>{item.description}</small></span></Button> })}</div>
      {!filtered.length && <p>{t("workspace.noMatchingTabs")}</p>}
    </PopoverContent>
  </Popover>
}

export function PanelTabs({ state, dispatch, onAdd, children, returnFocus, onReturnFocus }: {
  state: PanelState; dispatch: (action: PanelAction) => void; onAdd: (kind: AddTabKind) => void
  children: (tab: WorkspaceTab, active: boolean) => ReactNode
  returnFocus?: RefObject<HTMLElement | null>
  onReturnFocus?: () => boolean
}) {
  const { t } = useI18n()
  const tablist = useRef<HTMLDivElement>(null)
  const controls = useRef<HTMLDivElement>(null)
  const wasVisible = useRef(false)
  const [addSelection, setAddSelection] = useState(0)
  useEffect(() => {
    const restoringOverlay = !state.visible && wasVisible.current && onReturnFocus?.()
    const opener = returnFocus?.current
    const visibleHeaderAction = () => [...document.querySelectorAll<HTMLElement>(".topbar :is(.session-panel-toggle, .session-menu-trigger)")]
      .find(button => button.getClientRects().length > 0)
    const target = state.visible
      ? tablist.current?.querySelector<HTMLElement>('[aria-selected="true"]') ?? controls.current?.querySelector<HTMLElement>('.panel-add')
      : wasVisible.current && !restoringOverlay ? (opener?.getClientRects().length ? opener : visibleHeaderAction()) : null
    if (!state.visible && returnFocus) returnFocus.current = null
    wasVisible.current = state.visible
    if (!target) return
    const previousFocus = document.activeElement
    const frame = requestAnimationFrame(() => {
      const tab = tablist.current?.querySelector<HTMLElement>('[aria-selected="true"]')?.closest<HTMLElement>(".panel-tab")
      const viewport = tablist.current?.closest<HTMLElement>(".pui-tabs__viewport")
      if (tab && viewport) {
        const bounds = tab.getBoundingClientRect()
        const clip = viewport.getBoundingClientRect()
        if (bounds.left < clip.left) viewport.scrollBy({ left: bounds.left - clip.left })
        else if (bounds.right > clip.right) viewport.scrollBy({ left: bounds.right - clip.right })
      }
      // Do not steal focus if the user has already returned to the composer.
      if (document.activeElement === previousFocus || document.activeElement === document.body) target.focus({ preventScroll: true })
    })
    return () => cancelAnimationFrame(frame)
  }, [state.activeId, state.visible, returnFocus, onReturnFocus, addSelection])
  const selected = Math.max(0, state.tabs.findIndex(tab => tab.id === state.activeId))
  return <Tabs asChild value={state.activeId ?? ""} onValueChange={id => dispatch({ type: "select", id })}><aside className="details-panel tabbed-panel" aria-label={t("workspace.sessionPanel")} hidden={!state.visible}
    onKeyDown={event => closeLayerOnEscape(event, () => dispatch({ type: "hide" }))}>
    <div className="panel-tabbar">
      <div className="panel-tab-actions" ref={controls}>
        <Button type="button" variant="ghost" size="sm" className="panel-back" onClick={() => dispatch({ type: "hide" })}><ChevronLeft size={16} aria-hidden="true" /><span>{t("chat.backToConversation")}</span></Button>
        <AddTabMenu onAdd={kind => { onAdd(kind); setAddSelection(value => value + 1) }} />
        <Button variant="ghost" size="icon-xs" className="panel-expand" aria-label={state.expanded ? t("workspace.restorePanelSize") : t("workspace.expandSidePanel")} title={state.expanded ? t("workspace.restoreSize") : t("workspace.expandPanel")} onClick={() => dispatch({ type: "expand" })}>{state.expanded ? <Minimize2 size={15} /> : <Maximize2 size={15} />}</Button>
        <Button variant="ghost" size="icon-xs" className="panel-hide" aria-label={t("workspace.hideSidePanel")} title={t("workspace.hidePanel")} onClick={() => dispatch({ type: "hide" })}><PanelRightClose size={16} /></Button>
      </div>
      {state.tabs.length > 0 && <TabsList ref={tablist} className="panel-tablist" aria-label={t("workspace.openPanelTabs")} onKeyDown={event => {
        if (!(event.target instanceof HTMLElement) || event.target.getAttribute("role") !== "tab") return
        if (event.key !== "Delete") return
        event.preventDefault()
        const next = state.tabs[selected + 1] ?? state.tabs[selected - 1]
        dispatch({ type: "close", id: state.activeId! })
        if (next) requestAnimationFrame(() => tablist.current?.querySelector<HTMLButtonElement>(`[data-tab-id="${CSS.escape(next.id)}"]`)?.focus())
      }}>
        {state.tabs.map(tab => { const Icon = icons[tab.kind]; return <div key={tab.id} className={`panel-tab ${state.activeId === tab.id ? "selected" : ""}`}>
          <TabsTrigger value={tab.id} data-tab-id={tab.id} title={tab.title}><Icon size={15} aria-hidden="true" /><span>{tab.title}</span></TabsTrigger>
          <Button className="panel-tab-close" variant="ghost" size="icon-xs" aria-label={t("workspace.closeTab", { name: tab.title })} onClick={() => {
            if (state.activeId !== tab.id) tablist.current?.querySelector<HTMLElement>('[aria-selected="true"]')?.focus()
            dispatch({ type: "close", id: tab.id })
          }}><X size={13} aria-hidden="true" /></Button>
        </div> })}
      </TabsList>}
    </div>
    {!state.tabs.length && <div className="panel-empty"><Files /><p>{t("workspace.panelEmpty")}</p></div>}
    {state.tabs.map(tab => <TabsContent forceMount value={tab.id} key={tab.id} className={`panel-tab-content tab-${tab.kind}`} hidden={!state.visible || state.activeId !== tab.id}>
      {children(tab, state.visible && state.activeId === tab.id)}
    </TabsContent>)}
  </aside></Tabs>
}
