import React, { useEffect, useRef, useState } from "react"
import { Bug, Code2, Globe, ListChecks, LockKeyhole } from "lucide-react"
import { Button } from "@piping-space/ui"
import { SkillComposer } from "./skill-composer"
import { Composer, ComposerSubmit } from "./composer"
import { useDocumentTitle } from "./brand"
import { GoalChip, goalCommandAction } from "./goal"
import "./home.css"
import { csrfToken } from "./api"
import { AttachButton, AttachmentPreviews, useAttachments, useFileDrop, FileDropOverlay } from "./attachments"
import type { GeneralPreferences } from "./general-preferences"
import type { NewConversation, Session } from "./conversation-state"
import { createSession, createSessionMessage, type NewSession } from "./generated/api"
import { AgentGraphSelectionNotice, useAgentGraphSelection } from "./agent-graph-selection"
import { ProcessLaunchControl, useLaunchParameters } from "./process-launch"
import { TaskConnectionsNotice, taskConnectionsReady, useTaskConnections } from "./task-connections"
import { homeSubmission } from "./process-launch-state"
import { useI18n, InterfaceError, localizedError } from "./i18n"
const starters = [
  { label: "chat.reviewCode", prompt: "chat.reviewCodePrompt", Icon: Code2 },
  { label: "chat.fixBug", prompt: "chat.fixBugPrompt", Icon: Bug },
  { label: "chat.planFeature", prompt: "chat.planFeaturePrompt", Icon: ListChecks },
] as const
export function Home({ authScope, admin = false, initiallyPrivate = false, individual = true, connectionVersion = "", preferences, workspaceError, onRetryWorkspace, onCreated, onStarted }: {
  authScope: string; admin?: boolean; initiallyPrivate?: boolean; individual?: boolean; connectionVersion?: string; preferences?: GeneralPreferences
  workspaceError?: unknown; onRetryWorkspace: () => void
  onCreated: () => Promise<void>; onStarted: (conversation: NewConversation) => void
}) {
  const { t } = useI18n()
  const heading = useRef<HTMLHeadingElement>(null)
  const [draft, setDraft] = useState("")
  const graph = useAgentGraphSelection(`${authScope}:${connectionVersion}`)
  const parameters = useLaunchParameters(graph, authScope)
  const [privateSession, setPrivateSession] = useState(initiallyPrivate)
  const isPrivate = individual && privateSession
  const connections = useTaskConnections(authScope, graph.reference, isPrivate ? "private" : "shared")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [goalMode, setGoalMode] = useState(false)
  const pictures = useAttachments(setError)
  const accountsReady = parameters.valid && taskConnectionsReady(connections)
  // A failure of the next-request parameters is reported by their own control,
  // so it must not claim the whole workspace is unavailable.
  const workspaceUnavailable = Boolean(workspaceError)
  const unavailable = Boolean(workspaceError || graph.catalog.error)
  const fileDrop = useFileDrop(pictures.add, setError, busy || unavailable)
  function retryAvailability() {
    setError(null)
    graph.catalog.refresh()
    connections.preview.refresh()
    onRetryWorkspace()
  }
  const [composerFocus, setComposerFocus] = useState(0)
  const admission = useRef<{ signature: string; visibility: NewSession["visibility"]; session?: Session; request: string } | null>(null)
  const submitting = useRef(false)
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  useDocumentTitle(t('nav.newSession'))
  useEffect(() => {
    // Arriving from a workspace control leaves focus on the previous route.
    // A first page load keeps the browser's own focus.
    const active = document.activeElement
    if (!active || active === document.body) return
    heading.current?.focus({ preventScroll: true })
  }, [])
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
      const submission = homeSubmission(prompt, { ...graph.admission(), parameters: parameters.values, ...(connections.issue ? { youtrack_issue: connections.issue } : {}) }, isPrivate, attachments.map(file => file.id))
      const signature = JSON.stringify([auth, submission.signature])
      if (admission.current?.signature !== signature) admission.current = {
        signature, visibility: submission.visibility, request: crypto.randomUUID(),
        session: admission.current?.visibility === submission.visibility ? admission.current.session : undefined,
      }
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
      // The turn has its own revision now; the next new chat should use the workspace default.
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
    <div className="home-content">
      <header className="home-header">
        <h1 ref={heading} tabIndex={-1}>{t('nav.newSession')}</h1>
        <Button type="button" variant="ghost" size="sm" className="home-privacy-toggle" aria-label={t('chat.privateSession')} aria-pressed={isPrivate} disabled={!individual || busy}
          title={!individual ? t('chat.privateRequiresSignIn') : isPrivate ? t('chat.privateHint') : t('chat.publicHint')}
          onClick={() => setPrivateSession(value => !value)}>
          {isPrivate ? <LockKeyhole aria-hidden="true" /> : <Globe aria-hidden="true" />}{isPrivate ? t('chat.private') : t('chat.public')}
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
           process={<ProcessLaunchControl graph={graph} parameters={parameters} connections={connections} disabled={busy} hiddenGraphIds={preferences?.hidden_graph_ids} />}
           mode={goalMode ? <GoalChip disabled={busy} onRemove={() => { setGoalMode(false); setComposerFocus(value => value + 1) }} /> : undefined}
           send={<ComposerSubmit disabled={busy || unavailable || !graph.ready || pictures.uploading || pictures.hasErrors || !accountsReady || (!draft.trim() && (goalMode || !pictures.files.length))} />}
           notice={<>
             {!workspaceUnavailable && <>
               <AgentGraphSelectionNotice state={graph} admin={admin} hiddenGraphIds={preferences?.hidden_graph_ids} />
               {!parameters.valid && <p role="status">{t("graphs.parametersRequired")}</p>}
               <TaskConnectionsNotice state={connections} />
             </>}
             {busy && <p role="status">{t('chat.sending')}</p>}
             {pictures.uploading && <p role="status">{t('chat.uploadingFiles')}</p>}
           </>}
        />
      </form>
      <div className="home-starters" role="group" aria-label={t('chat.startPrompt')} hidden={Boolean(draft.trim())}>
        {starters.map(({ label, prompt, Icon }) => <Button key={label} type="button" variant="ghost" disabled={busy || unavailable}
          onClick={() => {
            setDraft(t(prompt))
            setComposerFocus(value => value + 1)
          }}><Icon aria-hidden="true" /><span>{t(label)}</span></Button>)}
      </div>
    </div>
  </section>
}
