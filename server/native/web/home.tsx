import React, { useEffect, useRef, useState } from "react"
import { Globe, LockKeyhole } from "lucide-react"
import { Button, useFocusVisibility } from "@/components/ui"
import { SkillComposer } from "./skill-composer"
import { Composer, ComposerSubmit } from "./composer"
import { useDocumentTitle } from "./brand"
import { GoalChip, goalCommandAction } from "./goal"
import "./home.css"
import { csrfToken, SendFailure } from "./api"
import { AttachButton, AttachmentPreviews, useFileDrop, FileDropOverlay, type useAttachments } from "./attachments"
import type { GeneralPreferences } from "./general-preferences"
import type { NewConversation, Session } from "./conversation-state"
import { createSession, createSessionMessage, type NewSession } from "./generated/api"
import { AgentGraphSelectionNotice, useAgentGraphSelection } from "./agent-graph-selection"
import { graphDraftStorageKey } from "./agent-graph-selection-state"
import { clearHomeDraft, emptyHomeDraft, homeSessionStorage, readHomeDraft, writeHomeDraft, type HomeDraft, type ScopedIssueDraft, type ScopedParametersDraft } from "./home-draft"
import { LaunchBlockerNotice, ProcessLaunchControl, useLaunchBlocker, useLaunchParameters, type LaunchFocusTarget } from "./process-launch"
import { useTaskConnections } from "./task-connections"
import { homeSubmission, isLaunchBlockerError, launchBlockerError, processStarters } from "./process-launch-state"
import { useI18n, InterfaceError, localizedError } from "./i18n"

export function Home({ userId, authScope, admin = false, initiallyPrivate = false, individual = true, connectionVersion = "", preferences, workspaceError, attachments: pictures, onRegisterAttachmentError, onRetryWorkspace, onCreated, onStarted }: {
  userId: string; authScope: string; admin?: boolean; initiallyPrivate?: boolean; individual?: boolean; connectionVersion?: string; preferences?: GeneralPreferences
  workspaceError?: unknown; attachments: ReturnType<typeof useAttachments>; onRegisterAttachmentError: (handler: ((reason: unknown) => void) | null) => void
  onRetryWorkspace: () => void
  onCreated: () => Promise<void>; onStarted: (conversation: NewConversation) => void
}) {
  const { t } = useI18n()
  const heading = useRef<HTMLHeadingElement>(null)
  const viewport = useFocusVisibility()
  const initialDraft = useRef<HomeDraft | null>(null)
  if (initialDraft.current === null) {
    initialDraft.current = readHomeDraft(homeSessionStorage(), userId) ?? emptyHomeDraft()
  }
  const [draft, setDraft] = useState(() => initialDraft.current!.text)
  const [goalMode, setGoalMode] = useState(() => initialDraft.current!.goalMode)
  const [privateOverride, setPrivateOverride] = useState<boolean | null>(() => initialDraft.current!.privateSession)
  const [savedParams, setSavedParams] = useState<ScopedParametersDraft | null>(() => initialDraft.current!.parameters)
  const [savedIssue, setSavedIssue] = useState<ScopedIssueDraft | null>(() => initialDraft.current!.youtrackIssue)
  const sentRef = useRef(false)
  const graph = useAgentGraphSelection(`${authScope}:${connectionVersion}`, undefined, true, null, graphDraftStorageKey(userId))
  const parameters = useLaunchParameters(graph, authScope, { initial: initialDraft.current.parameters, onChange: setSavedParams })
  const deliveryRequiresIndividual = graph.publication?.definition.nodes.some(
    node => node.kind === "evidence_gate" && node.delivery != null,
  ) ?? false
  const privateSession = privateOverride ?? initiallyPrivate
  const isPrivate = individual && privateSession
  const privacyIssue = deliveryRequiresIndividual && !individual ? "chat.deliveryIndividualSignIn" : null
  const connections = useTaskConnections(authScope, graph.connectionGraph, isPrivate ? "private" : "shared", undefined, {
    initial: initialDraft.current.youtrackIssue,
    onChange: setSavedIssue,
  })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [launchSettingsOpen, setLaunchSettingsOpen] = useState(false)
  const [launchFocus, setLaunchFocus] = useState<LaunchFocusTarget | null>(null)
  const openLaunchSettings = (field?: string) => {
    if (field) setLaunchFocus(previous => ({ field, seq: (previous?.seq ?? 0) + 1 }))
    setLaunchSettingsOpen(true)
  }
  useEffect(() => {
    onRegisterAttachmentError(setError)
    return () => onRegisterAttachmentError(null)
  }, [onRegisterAttachmentError])
  useEffect(() => {
    if (sentRef.current) return
    writeHomeDraft(homeSessionStorage(), userId, {
      text: draft,
      goalMode,
      privateSession: privateOverride,
      parameters: savedParams,
      youtrackIssue: savedIssue,
    })
  }, [userId, draft, goalMode, privateOverride, savedParams, savedIssue])
  const attachFocus = useRef<HTMLButtonElement>(null)
  const blocker = useLaunchBlocker(parameters, connections)
  const accountsReady = blocker === null
  const starters = processStarters(graph.publication)
  // A failure of the next-request parameters is reported by their own control,
  // so it must not claim the whole workspace is unavailable.
  const workspaceUnavailable = Boolean(workspaceError)
  const unavailable = Boolean(workspaceError || (graph.catalog.error && !graph.catalog.data))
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
    // A stale launch blocker error must not outlive the state it describes.
    if (accountsReady && isLaunchBlockerError(error)) setError(null)
  }, [accountsReady, error])

  async function send(prompt = draft) {
    if (unavailable || privacyIssue) return
    if (prompt.trim() === "/goal") { setGoalMode(true); setDraft(""); setComposerFocus(value => value + 1); return }
    if (goalMode && !prompt.trim()) return
    // The graph notice explains an unloaded catalog and the send action is
    // already disabled; a second message would repeat it.
    if (!graph.ready) return
    const auth = csrfToken()
    try { await submit(goalMode ? `/goal --budget none ${prompt}` : prompt) }
    catch (reason) {
      if (mounted.current && csrfToken() === auth) setError(reason instanceof InterfaceError ? reason : new SendFailure(reason))
    }
  }

  async function submit(prompt: string): Promise<void> {
    const action = goalCommandAction(prompt)
    if (action && action !== "set") throw new InterfaceError('chat.goalExisting')
    if (submitting.current) throw new InterfaceError('chat.alreadySending')
    if (pictures.uploading) throw new InterfaceError('chat.waitUploads')
    if (pictures.hasErrors) throw new InterfaceError('chat.failedAttachments')
    if (blocker) throw launchBlockerError(blocker)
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
      sentRef.current = true
      clearHomeDraft(homeSessionStorage(), userId)
      graph.consumeDraft()
      pictures.clear()
      onStarted({ session: attempt.session, turn, prompt, attachments })
      // Admission succeeded. A list refresh failure must not invite a second start.
      try { await onCreated() }
      catch { if (mounted.current && csrfToken() === auth) setError(new InterfaceError('chat.refreshFailed')) }
    }
    finally { submitting.current = false; if (mounted.current) setBusy(false) }
  }

  return <section className="home file-drop-zone" {...fileDrop.handlers}
    ref={viewport.setContainer} onFocus={viewport.handleFocus} onBlur={viewport.handleBlur} onScroll={viewport.handleScroll}>
    {fileDrop.dragging && <FileDropOverlay />}
    <div className="home-content">
      <header className="home-header">
        <h1 ref={heading} tabIndex={-1}>{t('nav.newSession')}</h1>
        <Button type="button" variant="ghost" size="sm" className="home-privacy-toggle" data-private={isPrivate} disabled={!individual || busy}
          title={!individual ? t('chat.privateRequiresSignIn') : isPrivate ? t('chat.privateHint') : t('chat.publicHint')}
          onClick={() => setPrivateOverride(!privateSession)}>
          {isPrivate ? <LockKeyhole aria-hidden="true" /> : <Globe aria-hidden="true" />}{isPrivate ? t('chat.private') : t('chat.public')}
        </Button>
      </header>
      <form className="home-form" onSubmit={event => { event.preventDefault(); void send() }}>
        {workspaceError ? <div className="error" role="alert">
          <span>{t('chat.workspaceUnavailable')}</span>
          <Button type="button" variant="ghost" onClick={retryAvailability}>{t('chat.retry')}</Button>
        </div> : error != null && (blocker && "focusField" in blocker && isLaunchBlockerError(error)
          ? <div className="error launch-blocker-notice" role="alert">
            <span>{localizedError(error)}</span>
            <Button type="button" size="sm" variant="outline" onClick={() => openLaunchSettings(blocker.focusField)}>{t("graphs.openLaunchSettings")}</Button>
          </div>
          : <p className="error" role="alert">{localizedError(error)}</p>)}
        <Composer
           attachments={<AttachmentPreviews files={pictures.files} remove={busy ? undefined : pictures.remove} retry={busy ? undefined : pictures.retry} draft fallbackFocus={attachFocus} />}
           editor={<SkillComposer focusRequest={composerFocus} value={draft} onChange={setDraft} onSend={prompt => void send(prompt)} onGoalSelect={() => { setGoalMode(true); setDraft("") }} shared={!isPrivate} disabled={busy || workspaceUnavailable} placeholder={goalMode ? t('chat.goalPlaceholder') : t('chat.homePlaceholder')} onPaste={pictures.paste} />}
           attach={<AttachButton add={pictures.add} disabled={busy || workspaceUnavailable} compact focusRef={attachFocus} />}
           process={<ProcessLaunchControl graph={graph} parameters={parameters} connections={connections} disabled={busy} hiddenGraphIds={preferences?.hidden_graph_ids}
             open={launchSettingsOpen} onOpenChange={setLaunchSettingsOpen} focusTarget={launchFocus} />}
           mode={goalMode ? <GoalChip disabled={busy} onRemove={() => { setGoalMode(false); setComposerFocus(value => value + 1) }} /> : undefined}
            send={<ComposerSubmit disabled={busy || unavailable || privacyIssue !== null || !graph.ready || pictures.uploading || pictures.hasErrors || !accountsReady || (!draft.trim() && (goalMode || !pictures.files.length))} />}
           notice={<>
             {!workspaceUnavailable && <>
               <AgentGraphSelectionNotice state={graph} admin={admin} hiddenGraphIds={preferences?.hidden_graph_ids} />
                {privacyIssue ? <p className="notice" role="status">{t(privacyIssue)}</p>
                  : <LaunchBlockerNotice blocker={blocker} connections={connections} onOpenSettings={openLaunchSettings} />}
             </>}
             {busy && <p role="status">{t('chat.sending')}</p>}
             {pictures.uploading && <p role="status">{t('chat.uploadingFiles')}</p>}
           </>}
        />
      </form>
      {starters.length > 0 && !draft.trim() && !goalMode && <div className="home-starters" role="group" aria-label={t('chat.startPrompt')}>
        {starters.map((starter, index) => <Button key={`${index}:${starter.label}`} type="button" variant="ghost" disabled={busy || unavailable}
          onClick={() => {
            if (draft.trim()) return
            setDraft(starter.prompt)
            setComposerFocus(value => value + 1)
          }}><span>{starter.label}</span></Button>)}
      </div>}
    </div>
  </section>
}
