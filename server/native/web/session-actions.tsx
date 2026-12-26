import React, { createContext, useContext, useEffect, useRef, useState } from "react"
import { useEditorEscape } from "./disclosure"
import { Archive, ArrowDown, ArrowUp, Check, ChevronRight, Copy, Folder, FolderPlus, History, Mail, MoreHorizontal, PanelRightOpen, Pencil, Pin, RotateCcw, Trash2, X } from "lucide-react"
import { Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, Input, Popover, PopoverContent, PopoverTrigger } from "@/components/ui"
import { createSession, createSessionFolder, deleteSessionFolder, renameSessionFolder, type PullRequestStatus, type SessionFolderView } from "./generated/api"
import { deleteSession, restoreSession, updateSession, type SessionDetailSession, type SessionEdit } from "./generated/api"
import { parentVisitHref } from "./agent-graph-run-presentation"
import { sessionUpdatePatch, type SessionUpdates } from "./session-updates"
import { ApiError } from "./api"
import { folderChatConfirmed } from "./folder-chat"
import { readChatVisibility } from "./chat-visibility-preference"
import { useI18n, t as translate, localizedError, formatNumber, InterfaceError } from "./i18n"
import { sessionTitleText } from "./session-title-text"

export type SidebarSession = {
  id: string; title: string; owner_id: string; status: string; archived: boolean; deleted?: boolean
  can_manage?: boolean; pinned?: boolean; folder?: string; participated?: boolean; created_by_me?: boolean; unread?: boolean; updated_at?: string
  surface?: string
  parent_session_id?: string | null
  source?: "native" | "legacy"; key?: string; url?: string; read_only?: boolean; deleting?: boolean; folder_id?: string | null
  pull_requests?: PullRequestStatus[]
}
export const sessionIsReadOnly = (row: Pick<SidebarSession, "source" | "read_only">) => row.source === "legacy" || row.read_only === true
export const sessionKey = (row: SidebarSession) => row.key ?? `${row.source ?? "native"}:${row.id}`
export const sessionHash = (row: SidebarSession) => `${row.source === "legacy" ? "run=" : ""}${encodeURIComponent(row.id)}`
export type SessionFolder = SessionFolderView
type Action = "rename" | "move" | "archive" | "delete" | "restore" | "folder-create" | "folder-rename" | "folder-remove"
type Editor = { action: Action; session?: SidebarSession; folder?: SessionFolder; fallbackFocus?: () => HTMLElement | null }
type Notice = string | (() => string)
type Actions = {
  userId: string; busy: boolean
  feedback: React.ReactNode
  updates: SessionUpdates
  optimisticSession: <T extends SidebarSession>(row: T) => T
  openEditor: (editor: Editor) => void
  edit: (row: SidebarSession, body: SessionEdit, message: Notice) => Promise<boolean>
  createFolderChat: (folder: SessionFolder) => Promise<void>
  copy: (row: SidebarSession) => void
  openComputer: (id: string) => void
  rememberMenuTrigger: (element: HTMLElement | null) => void
}
const ActionsContext = createContext<Actions | null>(null)
export function useSessionActions() {
  const value = useContext(ActionsContext)
  if (!value) throw new Error("Session actions require their provider.")
  return value
}

export function ActionMenu({ label, caption, children, header = false }: {
  label: string; caption?: string; header?: boolean
  children: (close: () => void, getOpener: () => HTMLButtonElement | null) => React.ReactNode
}) {
  const [open, setOpen] = useState(false)
  const actions = useContext(ActionsContext)
  const trigger = useRef<HTMLButtonElement>(null)
  return <Popover open={open} onOpenChange={value => {
    if (value) actions?.rememberMenuTrigger(trigger.current)
    setOpen(value)
  }}>
    <PopoverTrigger asChild><Button ref={trigger} type="button" className="session-menu-trigger" variant="ghost" size="icon-xs" aria-label={label} aria-haspopup="menu" title={label}><MoreHorizontal size={17} /></Button></PopoverTrigger>
    <PopoverContent className="native-session-menu" role="menu" aria-label={label} align={header ? "end" : "start"} side={header || window.matchMedia("(max-width: 600px)").matches ? "bottom" : "right"} collisionPadding={12}
      onCloseAutoFocus={event => {
        if (document.activeElement?.closest(".sidebar-editor")) event.preventDefault()
      }}
      onKeyDown={event => {
        if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return
        event.preventDefault()
        const items = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)')]
          .filter(item => item.getClientRects().length > 0)
        const index = items.indexOf(document.activeElement as HTMLButtonElement)
        items[event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
          : (index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length]?.focus()
    }}>{caption && <p className="session-menu-caption" role="presentation" title={caption}>{caption}</p>}{children(() => setOpen(false), () => trigger.current)}</PopoverContent>
  </Popover>
}
export function ActionItem({ children, onClick, disabled, className }: { children: React.ReactNode; onClick: () => void; disabled?: boolean; className?: string }) {
  return <Button type="button" role="menuitem" variant="ghost" className={className} disabled={disabled} onClick={onClick}>{children}</Button>
}

type ParentSource = Partial<Pick<SessionDetailSession, "parent_session_id" | "parent_turn_id" | "parent_step_ordinal" | "parent_node_name">>
export type ShowParent = (child: ParentSource) => boolean

export function ParentChatLink({ session, onShowParent, close }: {
  session: ParentSource; onShowParent?: ShowParent; close?: () => void
}) {
  const { t } = useI18n()
  const { parent_session_id: id, parent_turn_id: turn, parent_step_ordinal: step, parent_node_name: node } = session
  if (!id) return null
  const href = parentVisitHref(id, turn, step, location.search)
  const number = step && turn ? formatNumber(step) : null
  const label = number ? t("graphRun.backToStep", { number }) : t("chat.parentChat")
  const name = node && number ? t("graphRun.backToStepNamed", { number, node }) : label
  return <Button asChild variant="ghost" size={onShowParent ? "xs" : "sm"} role={close ? "menuitem" : undefined}
    className={close ? "session-menu-mobile-only" : "parent-chat-link"}>
    <a href={href} aria-label={name} title={number ? name : t("graphRun.stepNotRecorded")} onClick={event => {
      close?.()
      if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return
      if (onShowParent?.(session)) { event.preventDefault(); return }
      if (!href.startsWith("?")) return
      // Following a query link normally reloads the document and loses every tab-local draft.
      event.preventDefault()
      history.pushState(null, "", href)
      window.dispatchEvent(new PopStateEvent("popstate"))
    }}><span>{label}</span></a>
  </Button>
}

export function SessionMenu({ session, header = false, onOpenSideChat, onOpenPanel, onPinChange, fallbackFocus, orderActions }: {
  orderActions?: { first: boolean; last: boolean; move: (delta: -1 | 1) => void }
  session: SidebarSession; header?: boolean; onOpenSideChat?: () => void
  onOpenPanel?: (opener: HTMLButtonElement) => void
  onPinChange?: () => void; fallbackFocus?: Editor["fallbackFocus"]
}) {
  const { t } = useI18n()
  const actions = useSessionActions()
  const row = actions.optimisticSession(session)
  const title = sessionTitleText(row.title, t('nav.newSession'))
  const owner = row.can_manage ?? row.owner_id === actions.userId
  return <ActionMenu header={header} caption={title} label={t('nav.sessionActionsFor', { name: title })}>{(close, getOpener) => {
    const reorder = orderActions && <>
      <ActionItem disabled={orderActions.first} onClick={() => { close(); orderActions.move(-1) }}><ArrowUp />{t("nav.moveUp")}</ActionItem>
      <ActionItem disabled={orderActions.last} onClick={() => { close(); orderActions.move(1) }}><ArrowDown />{t("nav.moveDown")}</ActionItem>
    </>
    if (sessionIsReadOnly(row)) return <>
      {reorder}
      <ActionItem disabled={row.deleted || row.deleting} onClick={() => { close(); location.hash = sessionHash(row) }}><History />{t('nav.openHistory')}</ActionItem>
      <ActionItem onClick={() => { close(); actions.copy(row) }}><Copy />{t('nav.copySessionLink')}</ActionItem>
    </>
    const editor = (action: Action) => {
      close()
      actions.openEditor({ action, session: row, fallbackFocus })
    }
    return <>
      {onOpenPanel && <ActionItem className="session-menu-mobile-only" onClick={() => {
        const opener = getOpener()
        if (opener) { close(); onOpenPanel(opener) }
      }}>
        <PanelRightOpen aria-hidden="true" />{t('chat.openSidePanel')}
      </ActionItem>}
      {header && <ParentChatLink session={session} close={close} />}
      {reorder}
      {row.deleted ? <ActionItem disabled={!owner || actions.busy} onClick={() => editor("restore")}><RotateCcw />{t('nav.restoreSession')}</ActionItem> : <>
        {onOpenSideChat && <ActionItem onClick={() => { close(); onOpenSideChat() }}><PanelRightOpen />{t('nav.openSideChat')}</ActionItem>}
        <ActionItem disabled={!owner || actions.busy} onClick={() => editor("rename")}><Pencil />{t('nav.rename')}</ActionItem>
        <ActionItem disabled={actions.busy} onClick={() => editor("move")}><Folder />{t('nav.folder')}<ChevronRight className="trailing" /></ActionItem>
        <ActionItem onClick={() => { close(); actions.copy(row) }}><Copy />{t('nav.copySessionLink')}</ActionItem>
        <ActionItem disabled={actions.busy} onClick={() => {
          close()
          onPinChange?.()
          void actions.edit(row, { pinned: !row.pinned }, () => translate(row.pinned ? 'nav.sessionUnpinned' : 'nav.sessionPinned'))
        }}><Pin />{row.pinned ? t('nav.unpin') : t('nav.pin')}</ActionItem>
        <ActionItem disabled={actions.busy} onClick={() => { close(); void actions.edit(row, { unread: !row.unread }, () => translate(row.unread ? 'nav.markedRead' : 'nav.markedUnread')) }}><Mail />{row.unread ? t('nav.markRead') : t('nav.markUnread')}</ActionItem>
        <hr />
        <ActionItem disabled={!owner || actions.busy} onClick={() => editor("archive")}><Archive />{row.archived ? t('nav.restoreArchive') : t('nav.archive')}</ActionItem>
        <ActionItem disabled={!owner || actions.busy} onClick={() => editor("delete")} className="menu-danger"><Trash2 />{t('nav.deleteSessionAction')}</ActionItem>
      </>}
    </>
  }}</ActionMenu>
}

export function SessionActionsProvider({ userId, folders, refresh, updates, optimisticSession, onOpenComputer, onOpenSession, onDeleted, children }: {
  userId: string; folders: SessionFolder[]; refresh: () => Promise<void>
  updates: SessionUpdates; optimisticSession: <T extends SidebarSession>(row: T) => T
  onOpenComputer: (id: string) => void; onOpenSession: (id: string) => void; onDeleted: (id: string) => void
  children: React.ReactNode
}) {
  const { t } = useI18n()
  const [editor, setEditor] = useState<Editor | null>(null)
  const [name, setName] = useState("")
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false)
  const [error, setError] = useState<{ reason?: unknown; name?: string; copy?: boolean } | null>(null)
  const [notice, setNotice] = useState<Notice | null>(null)
  const [renameRetry, setRenameRetry] = useState<{ row: SidebarSession; title: string } | null>(null)
  const active = useRef(true), editSequence = useRef(0)
  const latestEdits = useRef(new Map<string, number>())
  const menuTrigger = useRef<HTMLElement | null>(null)
  const feedbackDismiss = useRef<HTMLButtonElement>(null)
  const restoreRetryFocus = useRef(false)
  const retryPanel = useRef<Element | null>(null)
  const editorFocus = useRef<{ opener: HTMLElement | null; fallback?: Editor["fallbackFocus"] } | null>(null)
  // The first open uses the shared Dialog focus. Only a transition inside the
  // already open editor focuses its new field with autoFocus.
  const dialogOpen = useRef(false)
  React.useLayoutEffect(() => { dialogOpen.current = Boolean(editor) }, [editor])
  React.useLayoutEffect(() => {
    if (!restoreRetryFocus.current || !(notice || (error && !editor))) return
    restoreRetryFocus.current = false
    if (document.activeElement === document.body || document.activeElement === retryPanel.current) feedbackDismiss.current?.focus()
  }, [notice, error, editor])
  const closeEditor = React.useCallback(() => {
    if (!busyRef.current) { setEditor(null); setError(null) }
  }, [])
  useEditorEscape(Boolean(editor), closeEditor)
  useEffect(() => {
    active.current = true
    const clear = () => { ++editSequence.current; latestEdits.current.clear(); setRenameRetry(null); setError(null); setNotice("") }
    window.addEventListener("taskonaut:access-changed", clear)
    window.addEventListener("taskonaut:signed-out", clear)
    return () => {
      active.current = false
      window.removeEventListener("taskonaut:access-changed", clear)
      window.removeEventListener("taskonaut:signed-out", clear)
    }
  }, [])
  const openEditor = (value: Editor) => {
    if (busyRef.current || (value.session && sessionIsReadOnly(value.session))) return
    if (!editor) {
      const focused = document.activeElement
      const opener = focused instanceof HTMLElement && focused.closest('[data-radix-popper-content-wrapper]')
        ? menuTrigger.current : focused instanceof HTMLElement ? focused : null
      editorFocus.current = { opener, fallback: value.fallbackFocus }
    }
    setNotice(null); setError(null)
    setName(value.action === "folder-create" ? "" : value.folder?.name ?? value.session?.title ?? "")
    setEditor(value.session ? { ...value, session: optimisticSession(value.session) } : value)
  }
  async function mutate(action: () => Promise<unknown>, message: Notice) {
    if (busyRef.current) return false
    busyRef.current = true
    ++editSequence.current
    setBusy(true); setError(null); setNotice(""); setRenameRetry(null)
    try { await action(); await refresh(); setEditor(null); setNotice(() => message); return true }
    catch (error) { setError({ reason: error }); return false }
    finally { busyRef.current = false; setBusy(false) }
  }
  async function createFolderChat(folder: SessionFolder) {
    if (busyRef.current) return
    busyRef.current = true
    const sequence = ++editSequence.current
    setBusy(true); setError(null); setNotice(""); setRenameRetry(null)
    try {
      const visibility = readChatVisibility(userId) ?? "private"
      const { data: created } = await createSession({ body: { visibility, folder_id: folder.id } })
      if (!active.current || sequence !== editSequence.current) return
      if (!folderChatConfirmed(created, folder, userId, visibility)) {
        setError({ reason: new InterfaceError("nav.folderChatNotConfirmed") })
        // The server may have created a chat whose summary cannot be opened as
        // requested. Show its actual state without retrying the create.
        void refresh()
        return
      }
      onOpenSession(created.id)
      setNotice(() => translate('nav.folderChatCreated', { name: created.folder }))
      await refresh()
    } catch (reason) {
      if (!active.current || sequence !== editSequence.current) return
      setError({ reason })
      void refresh()
    } finally {
      busyRef.current = false
      if (active.current) setBusy(false)
    }
  }
  async function edit(row: SidebarSession, body: SessionEdit, message: Notice) {
    if (sessionIsReadOnly(row) || busyRef.current) return false
    const patch = sessionUpdatePatch(body)
    if (!patch) return mutate(() => updateSession({ path: { session_id: row.id }, body }), message)
    if (patch.title !== undefined && (row.owner_id !== userId || row.deleted || row.deleting)) return false
    const sequence = ++editSequence.current
    const key = `${row.id}:${patch.title === undefined ? "preferences" : "title"}`
    latestEdits.current.set(key, sequence)
    setEditor(null); setError(null); setNotice(""); setRenameRetry(null)
    try {
      await updates.update(row, patch)
      if (active.current && sequence === editSequence.current) setNotice(() => message)
      return true
    } catch (error) {
      if (active.current && latestEdits.current.get(key) === sequence && !(error instanceof DOMException && error.name === "AbortError")) {
        setError({ reason: error, name: patch.title })
        if (patch.title !== undefined && !(error instanceof ApiError && [401, 403, 404].includes(error.status)))
          setRenameRetry({ row, title: patch.title })
      }
      return false
    }
  }
  const title = editor ? ({
    rename: t('nav.renameSessionTitle'), move: t('nav.moveSessionTitle'), archive: editor.session?.archived ? t('nav.restoreSessionQuestion') : t('nav.archiveSessionQuestion'),
    delete: t('nav.deleteSessionQuestion'), restore: t('nav.restoreDeletedQuestion'), "folder-create": t('nav.newFolder'),
    "folder-rename": t('nav.renameFolder'), "folder-remove": t('nav.removeFolderQuestion'),
  })[editor.action] : ""
  const named = editor && ["rename", "folder-create", "folder-rename"].includes(editor.action)
  const errorText = error ? error.copy ? t('nav.copyFailed') : error.name !== undefined ? t('nav.renameFailed', { name: error.name, details: localizedError(error.reason) }) : localizedError(error.reason) : ""
  return <ActionsContext.Provider value={{
    userId, busy, updates, optimisticSession, openEditor, edit, createFolderChat, openComputer: onOpenComputer,
    feedback: (notice || (error && !editor)) && <div className={`action-toast ${error && !editor ? "error" : ""}`} role={error && !editor ? "alert" : "status"}><span tabIndex={error && !editor ? 0 : undefined}>{error && !editor ? errorText : typeof notice === 'function' ? notice() : notice}</span>
      {error && !editor && renameRetry && <Button type="button" variant="ghost" size="sm" onClick={event => { restoreRetryFocus.current = document.activeElement === event.currentTarget; retryPanel.current = event.currentTarget.closest(".navigation-drawer"); void edit(renameRetry.row, { title: renameRetry.title }, () => translate('nav.sessionRenamed')) }}>{t('nav.retryRename')}</Button>}
      <Button ref={feedbackDismiss} type="button" size="icon-xs" variant="ghost" aria-label={t('nav.dismiss')} onClick={event => {
        if (document.activeElement === event.currentTarget) {
          const panel = event.currentTarget.closest(".sidebar, .app-column")
          const target = Array.from(panel?.querySelectorAll<HTMLElement>(".session-row.selected .session-menu-trigger, .mobile-menu, .session-menu-trigger") ?? []).find(element => element.getClientRects().length)
          target?.focus()
        }
        setNotice(""); setError(null); setRenameRetry(null)
      }}><X size={14} /></Button></div>,
    rememberMenuTrigger: element => { menuTrigger.current = element },
    copy: row => { void navigator.clipboard.writeText(`${location.origin}/#${sessionHash(row)}`).then(
      () => setNotice(() => () => translate('nav.linkCopied')),
      () => setError({ copy: true }),
    ) },
  }}>
    {children}
    <Dialog open={Boolean(editor)} onOpenChange={open => { if (!open) closeEditor() }}>
      <DialogContent className="sidebar-editor" closeLabel={t('common.close')} onCloseAutoFocus={event => {
        const { opener, fallback } = editorFocus.current ?? {}
        const target = opener?.isConnected && opener.getClientRects().length ? opener : fallback?.()
        if (!target?.isConnected || !target.getClientRects().length) return
        event.preventDefault(); target.focus()
      }}><DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>
        {editor?.action === "delete" ? t('nav.deleteDescription')
          : editor?.action === "restore" ? t('nav.restoreDescription')
          : editor?.action === "folder-remove" ? t('nav.folderRemoveDescription')
          : editor?.action === "archive" ? t('nav.archiveDescription')
          : editor?.action === "rename" ? t('nav.renameDescription')
          : t('nav.folderDescription')}
      </DialogDescription></DialogHeader>
      {error && <p className="error" role="alert">{errorText}</p>}
      {editor?.action === "move" ? <div className="folder-choices">
        {[{ id: "", name: "" }, ...folders].map(folder => <Button key={folder.id} disabled={busy} variant="ghost" onClick={() => void edit(editor.session!, { folder: folder.name }, () => folder.name ? translate('nav.movedTo', { name: folder.name }) : translate('nav.removedFromFolder'))}><Folder /><span>{folder.name || t('nav.noFolder')}</span>{(editor.session!.folder ?? "") === folder.name && <Check className="trailing" />}</Button>)}
        <Button variant="outline" disabled={busy} onClick={() => openEditor({ action: "folder-create", session: editor.session })}><FolderPlus />{t('nav.newFolder')}</Button>
      </div> : <form onSubmit={event => {
        event.preventDefault()
        if (!editor) return
        if (editor.action === "rename") void edit(editor.session!, { title: name.trim() }, () => translate('nav.sessionRenamed'))
        else if (editor.action === "archive") void edit(editor.session!, { archived: !editor.session!.archived }, () => translate(editor.session!.archived ? 'nav.sessionRestored' : 'nav.sessionArchived'))
        else if (editor.action === "delete") void mutate(async () => { await deleteSession({ path: { session_id: editor.session!.id } }); onDeleted(editor.session!.id) }, () => translate('nav.movedDeleted'))
        else if (editor.action === "restore") void mutate(() => restoreSession({ path: { session_id: editor.session!.id } }), () => translate('nav.restoredActive'))
        else if (editor.action === "folder-remove") void mutate(() => deleteSessionFolder({ path: { folder_id: editor.folder!.id } }), () => translate('nav.folderRemoved'))
        else if (editor.action === "folder-rename") void mutate(() => renameSessionFolder({ path: { folder_id: editor.folder!.id }, body: { name } }), () => translate('nav.folderRenamed'))
        else void mutate(async () => {
          const { data: created } = await createSessionFolder({ body: { name } })
          if (editor.session) {
            setEditor({ action: "move", session: editor.session }); await refresh()
            await updateSession({ path: { session_id: editor.session.id }, body: { folder: created.name } })
          }
        }, () => translate(editor.session ? 'nav.folderCreatedMoved' : 'nav.folderCreated'))
      }}>
        {named && <label>{editor?.action === "rename" ? t('nav.sessionName') : t('nav.folderName')}<Input autoFocus={dialogOpen.current} value={name} onChange={event => setName(event.target.value)} maxLength={editor?.action === "rename" ? 300 : 200} required disabled={busy} /></label>}
        <div className="dialog-actions"><Button type="button" variant="outline" disabled={busy} onClick={closeEditor}>{t('nav.cancel')}</Button>
          <Button type="submit" variant={editor?.action === "delete" ? "destructive" : "default"} disabled={busy || Boolean(named && !name.trim())}>{busy ? t('chat.saving') : editor?.action === "delete" ? t('nav.deleteSession') : editor?.action === "restore" ? t('nav.restoreSession') : editor?.action === "archive" ? editor.session?.archived ? t('nav.restoreSession') : t('nav.archiveSession') : editor?.action === "folder-remove" ? t('nav.removeFolder') : t('nav.save')}</Button></div>
      </form>}
    </DialogContent></Dialog>
  </ActionsContext.Provider>
}
