import React, { useEffect, useRef, useState } from "react"
import { Bug, Clock3, Code2, Globe, ListChecks, LockKeyhole, Search } from "lucide-react"
import { Button } from "@piping-space/ui"
import { SkillComposer } from "./skill-composer"
import { Composer, ComposerSubmit } from "./composer"
import { BrandMark, useDocumentTitle } from "./brand"
import { GoalChip, goalCommandAction } from "./goal"
import { SpaceBackdrop } from "./space-backdrop"
import "./home.css"
import { csrfToken } from "./api"
import { AttachButton, AttachmentPreviews, useAttachments, useFileDrop, FileDropOverlay } from "./attachments"
import type { GeneralPreferences } from "./general-preferences"
import type { NewConversation, Session } from "./conversation-state"
import { createSession, createSessionMessage, type NewMessage, type NewSession } from "./generated/api"
import { AgentGraphSelectionControl, AgentGraphSelectionNotice, AgentGraphSelectionSummary, useAgentGraphSelection } from "./agent-graph-selection"
import { graphDraftStorageKey } from "./agent-graph-selection-state"
import { TaskConnectionsControl, TaskConnectionsNotice, useTaskConnections, type TaskConnection } from "./task-connections"
import { useI18n, InterfaceError, formatAge, localizedError } from "./i18n"
const starters = [
  { label: "chat.reviewCode", prompt: "chat.reviewCodePrompt", Icon: Code2 },
  { label: "chat.fixBug", prompt: "chat.fixBugPrompt", Icon: Bug },
  { label: "chat.planFeature", prompt: "chat.planFeaturePrompt", Icon: ListChecks },
] as const
export function homeSubmission(prompt: string, graph: Pick<NewMessage, "graph" | "selection">, privateSession: boolean, attachments: string[], selected: string[], available: TaskConnection[]) {
  const connections = [...new Set(selected)].sort()
  const allowed = new Set(available.filter(row => row.enabled && (privateSession || row.shared)).map(row => row.id))
  if (connections.some(id => !allowed.has(id))) throw new InterfaceError('chat.accountsChanged')
  const body = { prompt, ...graph, attachments, connections }, visibility: NonNullable<NewSession["visibility"]> = privateSession ? "private" : "shared"
  return { body, visibility, signature: JSON.stringify([visibility, body]) }
}

export function Home({ authScope, userId, admin = false, initiallyPrivate = false, individual = true, productMode = "standalone", connectionVersion = "", preferences, recentSessions, recentLoading, workspaceError, onRetryWorkspace, onSearchSessions, onCreated, onStarted }: {
  authScope: string; userId: string; admin?: boolean; initiallyPrivate?: boolean; individual?: boolean; productMode?: "standalone" | "existing"; connectionVersion?: string; preferences?: GeneralPreferences
  recentSessions: { key: string; title: Session["title"]; href: string; updatedAt?: string }[]; recentLoading: boolean; onSearchSessions: () => void
  workspaceError?: unknown; onRetryWorkspace: () => void
  onCreated: () => Promise<void>; onStarted: (conversation: NewConversation) => void
}) {
  const { t } = useI18n()
  const [draft, setDraft] = useState("")
  const graph = useAgentGraphSelection(`${authScope}:${connectionVersion}`, undefined, true, undefined, graphDraftStorageKey(userId))
  const [privateSession, setPrivateSession] = useState(initiallyPrivate)
  const isPrivate = individual && privateSession
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [goalMode, setGoalMode] = useState(false)
  const pictures = useAttachments(setError)
  // The catalog revision is a refresh input, not part of the authorization
  // context, so the first load cannot read as a context change.
  const accountScope = `${authScope}:${isPrivate ? "private" : "shared"}`
  const connections = useTaskConnections(accountScope, isPrivate, preferences?.connection_ids, connectionVersion)
  const accountsReady = connections.ready
  // A failure of the next-request parameters is reported by their own control,
  // so it must not claim the whole workspace is unavailable.
  const workspaceUnavailable = Boolean(workspaceError)
  const unavailable = Boolean(workspaceError || graph.catalog.error)
  const fileDrop = useFileDrop(pictures.add, setError, busy || unavailable)
  function retryAvailability() {
    setError(null)
    graph.catalog.refresh()
    connections.retry()
    onRetryWorkspace()
  }
  const [composerFocus, setComposerFocus] = useState(0)
  const admission = useRef<{ signature: string; session?: Session; request: string } | null>(null)
  const submitting = useRef(false)
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  useDocumentTitle(t('chat.newSessionTitle'))
  useEffect(() => {
    // A stale connection error must not outlive the state it describes.
    if (accountsReady && error instanceof InterfaceError && error.key === 'chat.reviewConnections') setError(null)
  }, [accountsReady, error])

  async function send(prompt = draft) {
    if (unavailable) return
    if (prompt.trim() === "/goal") { setGoalMode(true); setDraft(""); setComposerFocus(value => value + 1); return }
    if (goalMode && !prompt.trim()) return
    // The graph notice explains an unloaded catalog and the send action is
    // already disabled; a second message would repeat it.
    if (!graph.ready) return
    const auth = csrfToken()
    try { await submit(goalMode ? `/goal --budget none ${prompt}` : prompt) }
    catch (reason) { if (mounted.current && csrfToken() === auth) setError(reason) }
  }

  async function submit(prompt: string): Promise<void> {
    const action = goalCommandAction(prompt)
    if (action && action !== "set") throw new InterfaceError('chat.goalExisting')
    if (submitting.current) throw new InterfaceError('chat.alreadySending')
    if (pictures.uploading) throw new InterfaceError('chat.waitUploads')
    if (pictures.hasErrors) throw new InterfaceError('chat.failedAttachments')
    if (!accountsReady) throw new InterfaceError('chat.reviewConnections')
    if (!prompt.trim() && !pictures.files.length) throw new InterfaceError('chat.enterMessage')
    submitting.current = true
    setBusy(true); setError(null)
    const auth = csrfToken(), attachments = pictures.readyFiles
    const requireCurrent = () => {
      if (!mounted.current || csrfToken() !== auth) throw new InterfaceError('chat.signInChanged')
    }
    try {
      const submission = homeSubmission(prompt, graph.admission(), isPrivate, attachments.map(file => file.id), connections.ids, connections.rows)
      const signature = JSON.stringify([auth, submission.signature])
      if (admission.current?.signature !== signature) admission.current = { signature, request: crypto.randomUUID() }
      const attempt = admission.current
      if (!attempt.session) {
        attempt.session = (await createSession({ body: { visibility: submission.visibility } })).data
      }
      requireCurrent()
      const { data: turn } = await createSessionMessage({ path: { session_id: attempt.session.id }, body: {
        ...submission.body, request_key: attempt.request,
      } })
      requireCurrent()
      if (!("id" in turn)) throw new InterfaceError('chat.conversationNotStarted')
      // The session now owns the graph choice, so the Home draft is cleared.
      graph.consumeDraft()
      onStarted({ session: attempt.session, turn, prompt, attachments })
      // Admission succeeded. A list refresh failure must not invite a second start.
      try { await onCreated() }
      catch { if (mounted.current && csrfToken() === auth) setError(new InterfaceError('chat.refreshFailed')) }
    }
    finally { submitting.current = false; if (mounted.current) setBusy(false) }
  }

  return <section className="home file-drop-zone" {...fileDrop.handlers}>
    {fileDrop.dragging && <FileDropOverlay />}
    <SpaceBackdrop />
    <div className="home-content">
      <header className="home-header">
        <div className="home-title">
          <BrandMark className="home-mark" size={40} />
          <h1>{t('chat.homeTitle')}</h1>
        </div>
        <Button type="button" variant="ghost" size="sm" className="home-privacy-toggle" aria-label={t('chat.privateSession')} aria-pressed={isPrivate} disabled={!individual || busy}
          title={!individual ? t('chat.privateRequiresSignIn') : isPrivate ? t('chat.privateHint') : t('chat.publicHint')}
          onClick={() => setPrivateSession(value => !value)}>
          {isPrivate ? <LockKeyhole /> : <Globe />}{isPrivate ? t('chat.private') : t('chat.public')}
        </Button>
      </header>
      <form className="home-form" onSubmit={event => { event.preventDefault(); void send() }}>
        {workspaceError ? <div className="error" role="alert">
          <span>{t('chat.workspaceUnavailable')}</span>
          <Button type="button" variant="ghost" onClick={retryAvailability}>{t('chat.retry')}</Button>
        </div> : error != null && <p className="error" role="alert">{localizedError(error)}</p>}
        <Composer
          attachments={<AttachmentPreviews files={pictures.files} remove={busy ? undefined : pictures.remove} retry={busy ? undefined : pictures.retry} draft />}
           editor={<SkillComposer focusRequest={composerFocus} value={draft} onChange={setDraft} onSend={prompt => void send(prompt)} onGoalSelect={() => { setGoalMode(true); setDraft("") }} shared={!isPrivate} disabled={busy || workspaceUnavailable} placeholder={goalMode ? t('chat.goalPlaceholder') : t('chat.homePlaceholder')} onPaste={pictures.paste} />}
           attach={<AttachButton add={pictures.add} disabled={busy || workspaceUnavailable} compact />}
           sources={<TaskConnectionsControl state={connections} disabled={busy} />}
           send={<ComposerSubmit disabled={busy || unavailable || !graph.ready || pictures.uploading || pictures.hasErrors || !accountsReady || (!draft.trim() && (goalMode || !pictures.files.length))} />}
            options={{
              leading: goalMode ? <GoalChip disabled={busy} onRemove={() => { setGoalMode(false); setComposerFocus(value => value + 1) }} /> : undefined,
              summary: <AgentGraphSelectionSummary state={graph} />,
              controls: <AgentGraphSelectionControl state={graph} disabled={busy} hiddenGraphIds={preferences?.hidden_graph_ids} />,
          }}
           notice={!workspaceUnavailable && <><AgentGraphSelectionNotice state={graph} admin={admin} /><TaskConnectionsNotice state={connections} disabled={busy} /></>}
          hint={<>
            {busy && <span role="status">{t('chat.sending')}</span>}
            {pictures.uploading && <span role="status">{t('chat.uploadingFiles')}</span>}
              <span className="home-input-hint">{t('chat.composerHint')}</span>
          </>}
        />
      </form>
      <div className="home-starters" role="group" aria-label={t('chat.startPrompt')} aria-hidden={Boolean(draft.trim())}>
        {starters.map(({ label, prompt, Icon }) => <Button key={label} type="button" variant="ghost" aria-label={t(label)} disabled={busy || unavailable || Boolean(draft.trim())}
          onClick={() => {
            setDraft(t(prompt))
            setComposerFocus(value => value + 1)
          }}><Icon aria-hidden="true" /><span>{t(label)}</span></Button>)}
      </div>
      <section className="home-recent" aria-labelledby="home-recent-heading">
        <div className="home-recent-header">
          <h2 id="home-recent-heading">{t('chat.recentSessions')}</h2>
          <Button type="button" variant="ghost" size="sm" onClick={onSearchSessions}><Search aria-hidden="true" />{t('chat.searchSessions')}</Button>
        </div>
        {recentSessions.length > 0 ? <ul>
          {recentSessions.map(row => <li key={row.key}><Button asChild variant="ghost" className="home-recent-link">
            <a href={row.href} title={row.title || t('chat.untitledSession')}><Clock3 aria-hidden="true" /><span>{row.title || t('chat.untitledSession')}</span>
              {row.updatedAt && <span className="home-recent-age">{formatAge(row.updatedAt)}</span>}</a>
          </Button></li>)}
        </ul> : !workspaceError && <p className="muted" role="status">{recentLoading ? t('chat.loadingRecent') : t('chat.noRecent')}</p>}
      </section>
    </div>
  </section>
}
