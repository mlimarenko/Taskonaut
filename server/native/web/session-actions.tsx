import React, { createContext, useContext, useEffect, useRef, useState } from "react"
import { Archive, Check, ChevronRight, Copy, Download, Folder, FolderPlus, History, Mail, Monitor, MoreHorizontal, PanelRightOpen, Pencil, Pin, RotateCcw, Trash2, X } from "lucide-react"
import { Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, Input, Popover, PopoverContent, PopoverTrigger } from "@piping-space/ui"
import { createSessionFolder, deleteSessionFolder, renameSessionFolder, type PullRequestStatus, type SessionFolderView } from "./generated/api"
import { deleteSession, restoreSession, updateSession, type SessionEdit } from "./generated/api"
import { sessionUpdatePatch, type SessionUpdates } from "./session-updates"
import { downloadDebugTrace } from "./debug-trace"
import { ApiError } from "./api"
import { useI18n, t as translate, localizedError } from "./i18n"

export type SidebarSession = {
  id: string; title: string; owner_id: string; status: string; archived: boolean; deleted?: boolean
  can_manage?: boolean; pinned?: boolean; folder?: string; participated?: boolean; created_by_me?: boolean; unread?: boolean; updated_at?: string
  surface?: string
  parent_session_id?: string | null
  source?: "native" | "legacy"; key?: string; url?: string; read_only?: boolean; deleting?: boolean; folder_id?: string | null
  pull_requests?: PullRequestStatus[]
}
export const sessionIsReadOnly = (row: SidebarSession) => row.source === "legacy" || row.read_only === true
export const sessionKey = (row: SidebarSession) => row.key ?? `${row.source ?? "native"}:${row.id}`
export const sessionHash = (row: SidebarSession) => `${row.source === "legacy" ? "run=" : ""}${encodeURIComponent(row.id)}`
export type SessionFolder = SessionFolderView
type Action = "rename" | "move" | "archive" | "delete" | "restore" | "folder-create" | "folder-rename" | "folder-remove"
type Editor = { action: Action; session?: SidebarSession; folder?: SessionFolder }
type Notice = string | (() => string)
type Actions = {
  userId: string; busy: boolean
  updates: SessionUpdates
  optimisticSession: <T extends SidebarSession>(row: T) => T
  openEditor: (editor: Editor) => void
  edit: (row: SidebarSession, body: SessionEdit, message: Notice) => Promise<boolean>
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
      onKeyDown={event => {
        if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return
        event.preventDefault()
        const items = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)')]
          .filter(item => item.getClientRects().length > 0)
        const index = items.indexOf(document.activeElement as HTMLButtonElement)
        items[event.key === "Home" ? 0 : event.key === "End" ? items.length - 1
          : (index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length]?.focus()
    }}>{caption && <p className="session-menu-caption" role="presentation">{caption}</p>}{children(() => setOpen(false), () => trigger.current)}</PopoverContent>
  </Popover>
}
export function ActionItem({ children, onClick, disabled, className }: { children: React.ReactNode; onClick: () => void; disabled?: boolean; className?: string }) {
  return <Button type="button" role="menuitem" variant="ghost" className={className} disabled={disabled} onClick={onClick}>{children}</Button>
}

export function SessionMenu({ session, header = false, onOpenSideChat, onOpenPanel, parentChatHref }: {
  session: SidebarSession; header?: boolean; onOpenSideChat?: () => void
  onOpenPanel?: (opener: HTMLButtonElement) => void; parentChatHref?: string
}) {
  const { t } = useI18n()
  const actions = useSessionActions()
  const row = actions.optimisticSession(session)
  const [traceBusy, setTraceBusy] = useState(false)
  const [traceError, setTraceError] = useState<unknown>(null)
  const owner = row.can_manage ?? row.owner_id === actions.userId
  const exportTrace = async (close: () => void) => {
    setTraceBusy(true)
    setTraceError(null)
    try {
      await downloadDebugTrace(row.id)
      close()
    } catch (error) {
      setTraceError(error)
    } finally {
      setTraceBusy(false)
    }
  }
  return <ActionMenu header={header} caption={row.title} label={t('nav.sessionActionsFor', { name: row.title })}>{(close, getOpener) => {
    if (sessionIsReadOnly(row)) return <>
      <ActionItem disabled={row.deleted || row.deleting} onClick={() => { close(); location.hash = sessionHash(row) }}><History />{t('nav.openHistory')}</ActionItem>
      <ActionItem onClick={() => { close(); actions.copy(row) }}><Copy />{t('nav.copySessionLink')}</ActionItem>
    </>
    const editor = (action: Action) => { close(); actions.openEditor({ action, session: row }) }
    return <>
      {onOpenPanel && <ActionItem className="session-menu-mobile-only" onClick={() => {
        const opener = getOpener()
        if (opener) { close(); onOpenPanel(opener) }
      }}>
        <PanelRightOpen aria-hidden="true" />{t('chat.openSidePanel')}
      </ActionItem>}
      {parentChatHref && <Button asChild role="menuitem" variant="ghost" className="session-menu-mobile-only">
        <a href={parentChatHref} onClick={close}>{t('chat.parentChat')}</a>
      </Button>}
      <ActionItem disabled={traceBusy} onClick={() => void exportTrace(close)}><Download />{traceBusy ? t('nav.preparingTrace') : t('nav.getTrace')}</ActionItem>
      {traceError != null && <p className="error" role="alert">{localizedError(traceError)}</p>}
      {row.deleted ? <ActionItem disabled={!owner || actions.busy} onClick={() => editor("restore")}><RotateCcw />{t('nav.restoreSession')}</ActionItem> : <>
        {onOpenSideChat && <ActionItem onClick={() => { close(); onOpenSideChat() }}><PanelRightOpen />{t('nav.openSideChat')}</ActionItem>}
        <ActionItem disabled={actions.busy} onClick={() => editor("move")}><Folder />{t('nav.folder')}<ChevronRight className="trailing" /></ActionItem>
        <ActionItem disabled={!owner || actions.busy} onClick={() => editor("rename")}><Pencil />{t('nav.rename')}</ActionItem>
        <ActionItem onClick={() => { close(); actions.copy(row) }}><Copy />{t('nav.copySessionLink')}</ActionItem>
        <ActionItem onClick={() => { close(); actions.openComputer(row.id) }}><Monitor />{t('nav.openComputer')}</ActionItem>
        <ActionItem disabled={actions.busy} onClick={() => { close(); void actions.edit(row, { unread: !row.unread }, () => translate(row.unread ? 'nav.markedRead' : 'nav.markedUnread')) }}><Mail />{row.unread ? t('nav.markRead') : t('nav.markUnread')}</ActionItem>
        <ActionItem disabled={actions.busy} onClick={() => { close(); void actions.edit(row, { pinned: !row.pinned }, () => translate(row.pinned ? 'nav.sessionUnpinned' : 'nav.sessionPinned')) }}><Pin />{row.pinned ? t('nav.unpin') : t('nav.pin')}</ActionItem>
        <hr />
        <ActionItem disabled={!owner || actions.busy} onClick={() => editor("archive")}><Archive />{row.archived ? t('nav.restoreArchive') : t('nav.archive')}</ActionItem>
        <ActionItem disabled={!owner || actions.busy} onClick={() => editor("delete")}><Trash2 />{t('nav.deleteSessionAction')}</ActionItem>
      </>}
    </>
  }}</ActionMenu>
}

export function SessionActionsProvider({ userId, folders, refresh, updates, optimisticSession, onOpenComputer, onDeleted, children }: {
  userId: string; folders: SessionFolder[]; refresh: () => Promise<void>
  updates: SessionUpdates; optimisticSession: <T extends SidebarSession>(row: T) => T
  onOpenComputer: (id: string) => void; onDeleted: (id: string) => void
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
  const menuTrigger = useRef<HTMLElement | null>(null), editorOpener = useRef<HTMLElement | null>(null)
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
    const focused = document.activeElement
    editorOpener.current = focused instanceof HTMLElement && focused.closest('[data-radix-popper-content-wrapper]')
      ? menuTrigger.current : focused instanceof HTMLElement ? focused : null
    setError(null); setName(value.action === "folder-create" ? "" : value.folder?.name ?? value.session?.title ?? ""); setEditor(value.session ? { ...value, session: optimisticSession(value.session) } : value)
  }
  async function mutate(action: () => Promise<unknown>, message: Notice) {
    if (busyRef.current) return false
    busyRef.current = true
    ++editSequence.current
    setBusy(true); setError(null); setNotice(""); setRenameRetry(null)
    try { await action(); setEditor(null); await refresh(); setNotice(() => message); return true }
    catch (error) { setError({ reason: error }); return false }
    finally { busyRef.current = false; setBusy(false) }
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
    userId, busy, updates, optimisticSession, openEditor, edit, openComputer: onOpenComputer,
    rememberMenuTrigger: element => { menuTrigger.current = element },
    copy: row => { void navigator.clipboard.writeText(`${location.origin}/#${sessionHash(row)}`).then(
      () => setNotice(() => () => translate('nav.linkCopied')),
      () => setError({ copy: true }),
    ) },
  }}>
    {children}
    {(notice || (error && !editor)) && <div className={`action-toast ${error && !editor ? "error" : ""}`} role={error && !editor ? "alert" : "status"}>{error && !editor ? errorText : typeof notice === 'function' ? notice() : notice}
      {error && !editor && renameRetry && <Button type="button" variant="ghost" size="sm" onClick={() => void edit(renameRetry.row, { title: renameRetry.title }, () => translate('nav.sessionRenamed'))}>{t('nav.retryRename')}</Button>}
      <Button type="button" size="icon-xs" variant="ghost" aria-label={t('nav.dismiss')} onClick={() => { setNotice(""); setError(null); setRenameRetry(null) }}><X size={14} /></Button></div>}
    <Dialog open={Boolean(editor)} onOpenChange={open => { if (!open && !busy) { setEditor(null); setError(null) } }}>
      <DialogContent className="sidebar-editor" closeLabel={t('common.close')} onCloseAutoFocus={event => {
        const target = editorOpener.current
        if (!target?.isConnected) return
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
        {named && <label>{editor?.action === "rename" ? t('nav.sessionName') : t('nav.folderName')}<Input autoFocus value={name} onChange={event => setName(event.target.value)} maxLength={editor?.action === "rename" ? 300 : 200} required disabled={busy} /></label>}
        <div className="dialog-actions"><Button autoFocus={!named} type="button" variant="outline" disabled={busy} onClick={() => { setEditor(null); setError(null) }}>{t('nav.cancel')}</Button>
          <Button type="submit" variant={editor?.action === "delete" ? "destructive" : "default"} disabled={busy || Boolean(named && !name.trim())}>{busy ? t('chat.saving') : editor?.action === "delete" ? t('nav.deleteSession') : editor?.action === "restore" ? t('nav.restoreSession') : editor?.action === "archive" ? editor.session?.archived ? t('nav.restoreSession') : t('nav.archiveSession') : editor?.action === "folder-remove" ? t('nav.removeFolder') : t('nav.save')}</Button></div>
      </form>}
    </DialogContent></Dialog>
  </ActionsContext.Provider>
}
