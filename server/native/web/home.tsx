import React, { useEffect, useRef, useState } from "react"
import { Globe, LockKeyhole } from "lucide-react"
import { Button, useFocusVisibility } from "@/components/ui"
import { SkillComposer } from "./skill-composer"
import { Composer, ComposerSubmit } from "./composer"
import { useDocumentTitle } from "./brand"
import { FirstGoalTerms, GoalChip, goalCommandAction } from "./goal"
import { goalPolicyDraft, goalPolicyTerms } from "./goal-policy"
import "./home.css"
import { csrfToken, SendFailure } from "./api"
import { AttachButton, AttachmentPreviews, useFileDrop, FileDropOverlay, type useAttachments } from "./attachments"
import type { UploadedFile } from "./attachment-uploads"
import type { GeneralPreferences } from "./general-preferences"
import type { NewConversation } from "./conversation-state"
import { createSession, createSessionMessage, getSession, type NewMessage } from "./generated/api"
import { AgentGraphSelectionNotice, useAgentGraphSelection } from "./agent-graph-selection"
import { graphDraftStorageKey } from "./agent-graph-selection-state"
import { clearHomeDraft, emptyHomeDraft, homeSessionStorage, readHomeDraft, writeHomeDraft, type HomeDraft, type ScopedIssueDraft, type ScopedParametersDraft } from "./home-draft"
import { readChatVisibility, rememberChatVisibility } from "./chat-visibility-preference"
import { LaunchBlockerNotice, ProcessLaunchControl, useLaunchBlocker, useLaunchParameters, type LaunchFocusTarget } from "./process-launch"
import { useTaskConnections } from "./task-connections"
import { applyStarter, homeSubmission, isLaunchBlockerError, launchBlockerError, processStarters, type ProcessStarter } from "./process-launch-state"
import { QuickActions } from "./quick-actions"
import { acceptUnconfirmedFirstGoal, acknowledgeGoalRead, submitConversationMessage, useConversationDraft } from "./conversation-draft"
import { beginHomeSubmission, homeSubmissionKey, readHomeSubmission, setHomeAccepted, setHomeSession, takeHomeAccepted, useHomeSubmission } from "./home-submission"
import { authoritativeFirstGoalOutcome, isDefinitiveSubmissionFailure } from "./first-goal-submission"
import { useI18n, InterfaceError, localizedError } from "./i18n"

const NO_QUICK_ACTIONS: ProcessStarter[] = []

export function Home({ userId, authScope, admin = false, initiallyPrivate = false, individual = true, connectionVersion = "", preferences, workspaceError, attachments: pictures, onRegisterAttachmentError, onRetryWorkspace, onCreated, onStarted, onSaveQuickActions }: {
  userId: string; authScope: string; admin?: boolean; initiallyPrivate?: boolean; individual?: boolean; connectionVersion?: string; preferences?: GeneralPreferences
  workspaceError?: unknown; attachments: ReturnType<typeof useAttachments>; onRegisterAttachmentError: (handler: ((reason: unknown) => void) | null) => void
  onRetryWorkspace: () => void
  onCreated: () => Promise<void>; onStarted: (conversation: NewConversation) => void
  onSaveQuickActions: (templates: ProcessStarter[]) => Promise<ProcessStarter[]>
}) {
  const { t } = useI18n()
  const homeKey = homeSubmissionKey(userId)
  const { unconfirmedGoal, awaitingGoalRead, sending: submissionSending } = useConversationDraft(homeKey)
  const homeState = useHomeSubmission(userId)
  const activeFirstGoal = Boolean(submissionSending || unconfirmedGoal)
  const heading = useRef<HTMLHeadingElement>(null)
  const viewport = useFocusVisibility()
  const initialDraft = useRef<HomeDraft | null>(null)
  if (initialDraft.current === null) {
    initialDraft.current = readHomeDraft(homeSessionStorage(), userId) ?? emptyHomeDraft()
  }
  const [draft, setDraft] = useState(() => initialDraft.current!.text)
  const [goalMode, setGoalMode] = useState(() => initialDraft.current!.goalMode)
  const [goalPolicy, setGoalPolicy] = useState(() => activeFirstGoal && homeState.policy ? homeState.policy : goalPolicyDraft(null))
  const [privateOverride, setPrivateOverride] = useState<boolean | null>(() => {
    const draft = initialDraft.current!.privateSession
    if (draft !== null) return draft
    return individual && readChatVisibility(userId) === "private" ? true : null
  })
  const [savedParams, setSavedParams] = useState<ScopedParametersDraft | null>(() => initialDraft.current!.parameters)
  const [savedIssue, setSavedIssue] = useState<ScopedIssueDraft | null>(() => initialDraft.current!.youtrackIssue)
  const sentRef = useRef(false)
  const graph = useAgentGraphSelection(`${authScope}:${connectionVersion}`, undefined, true, null, graphDraftStorageKey(userId))
  const parameters = useLaunchParameters(graph, authScope, { persistence: { initial: initialDraft.current.parameters, onChange: setSavedParams } })
  const deliveryRequiresIndividual = graph.publication?.definition.nodes.some(
    node => node.kind === "evidence_gate" && node.delivery != null,
  ) ?? false
  const privateSession = privateOverride ?? initiallyPrivate
  const isPrivate = individual && privateSession
  useEffect(() => { setGoalPolicy(activeFirstGoal && homeState.policy ? homeState.policy : goalPolicyDraft(null)) }, [userId, authScope])
  useEffect(() => { if (!isPrivate) setGoalPolicy(goalPolicyDraft(null)) }, [isPrivate])
  const privacyIssue = deliveryRequiresIndividual && !individual ? "chat.deliveryIndividualSignIn" : null
  const connections = useTaskConnections(authScope, graph.connectionGraph, isPrivate ? "private" : "shared", undefined, {
    initial: initialDraft.current.youtrackIssue,
    onChange: setSavedIssue,
  })
  const [localBusy, setLocalBusy] = useState(false)
  const busy = localBusy || submissionSending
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
  const validatedTerms = useRef<{ key: string; terms: ReturnType<typeof goalPolicyTerms> } | null>(null)
  useEffect(() => { validatedTerms.current = null }, [userId, authScope])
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
      if (!mounted.current || csrfToken() !== auth) return
      if (unconfirmedGoal && isDefinitiveSubmissionFailure(reason)) {
        const outcome = await reconcileFirstGoal(unconfirmedGoal)
        if (!mounted.current || csrfToken() !== auth) return
        if (outcome === "accepted") { setError(null); return }
      }
      setError(reason instanceof InterfaceError ? reason : new SendFailure(reason))
    }
  }

  function deliver(auth: string, visibility: "private" | "shared", policy: ReturnType<typeof goalPolicyDraft>, attachments: UploadedFile[]) {
    return async (message: NewMessage) => {
      const admission = beginHomeSubmission(userId, message.request_key, visibility, policy, attachments)
      if (csrfToken() !== auth) throw new InterfaceError('chat.signInChanged')
      let session = admission.session
      if (!session) {
        session = (await createSession({ body: { visibility: admission.visibility ?? visibility } })).data
        setHomeSession(userId, message.request_key, session)
      }
      if (csrfToken() !== auth) throw new InterfaceError('chat.signInChanged')
      const { data: turn } = await createSessionMessage({ path: { session_id: session.id }, body: message })
      if (csrfToken() !== auth) throw new InterfaceError('chat.signInChanged')
      if (!("id" in turn)) throw new InterfaceError('chat.conversationNotStarted')
      setHomeAccepted(userId, {
        message, session, turn, prompt: message.prompt ?? "", attachments: admission.attachments ?? attachments,
      })
      return turn
    }
  }

  async function reconcileFirstGoal(message: NewMessage): Promise<"accepted" | "unknown"> {
    const record = readHomeSubmission(userId)
    if (!record.session) return "unknown"
    const auth = csrfToken()
    try {
      const { data } = await getSession({ path: { session_id: record.session.id }, query: { include_activity: false, include_messages: true } })
      if (csrfToken() !== auth) return "unknown"
      if (authoritativeFirstGoalOutcome(data.goal, message) !== "accepted") return "unknown"
      const turn = data.turns.at(-1)
      if (!turn) return "unknown"
      acceptUnconfirmedFirstGoal(homeKey, message)
      setHomeAccepted(userId, {
        message, session: record.session, turn, prompt: message.prompt ?? "", attachments: record.attachments ?? [],
      })
      return "accepted"
    } catch {
      return "unknown"
    }
  }

  async function recheckOriginalGoal() {
    const original = unconfirmedGoal
    if (!original || busy) return
    const auth = csrfToken()
    setLocalBusy(true)
    try {
      await reconcileFirstGoal(original)
    } finally {
      if (mounted.current) setLocalBusy(false)
    }
  }

  async function retryOriginalGoal() {
    const original = unconfirmedGoal
    if (!original || busy) return
    const { request_key: _requestKey, ...body } = original
    const record = readHomeSubmission(userId)
    const visibility = record.visibility ?? (isPrivate ? "private" : "shared")
    const policy = record.policy ?? goalPolicy
    const attachments = record.attachments ?? pictures.readyFiles
    const auth = csrfToken()
    setLocalBusy(true); setError(null)
    try {
      await submitConversationMessage(homeKey, "composer", body, deliver(auth, visibility, policy, attachments))
    } catch (reason) {
      if (csrfToken() !== auth) return
      const outcome = isDefinitiveSubmissionFailure(reason) ? await reconcileFirstGoal(original) : "unknown"
      if (csrfToken() !== auth) return
      if (outcome !== "accepted") setError(reason instanceof InterfaceError ? reason : new SendFailure(reason))
    } finally {
      if (mounted.current) setLocalBusy(false)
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
    setLocalBusy(true); setError(null)
    const auth = csrfToken(), attachments = pictures.readyFiles
    try {
      const launch = { ...graph.admission(), parameters: parameters.values, ...(connections.issue ? { youtrack_issue: connections.issue } : {}) }
      const files = attachments.map(file => file.id)
      const termsKey = JSON.stringify([auth, prompt, isPrivate, launch, files, goalPolicy])
      const terms = action === "set" && isPrivate
        ? validatedTerms.current?.key === termsKey ? validatedTerms.current.terms : goalPolicyTerms(goalPolicy, Date.now())
        : null
      validatedTerms.current = terms ? { key: termsKey, terms } : null
      const submission = homeSubmission(prompt, launch, isPrivate, files, terms)
      await submitConversationMessage(homeKey, "composer", submission.body,
        deliver(auth, submission.visibility, goalPolicy, attachments))
    }
    finally { submitting.current = false; if (mounted.current) setLocalBusy(false) }
  }

  useEffect(() => {
    const accepted = homeState.accepted
    if (!accepted) return
    const taken = takeHomeAccepted(userId)
    if (!taken) return
    if (homeKey) acknowledgeGoalRead(homeKey, taken.message)
    sentRef.current = true
    clearHomeDraft(homeSessionStorage(), userId)
    graph.consumeDraft()
    pictures.clear()
    onStarted({ session: taken.session, turn: taken.turn, prompt: taken.prompt, attachments: taken.attachments })
    void onCreated().catch(() => { if (mounted.current) setError(new InterfaceError('chat.refreshFailed')) })
  }, [homeState.accepted])

  const showFirstGoalTerms = isPrivate && !unconfirmedGoal && (goalMode || goalCommandAction(draft) === "set")

  return <section className="home file-drop-zone" {...fileDrop.handlers}
    ref={viewport.setContainer} onFocus={viewport.handleFocus} onBlur={viewport.handleBlur} onScroll={viewport.handleScroll}>
    {fileDrop.dragging && <FileDropOverlay />}
    <div className="home-content">
      <header className="home-header">
        <h1 ref={heading} tabIndex={-1}>{t('nav.newSession')}</h1>
        <Button type="button" variant="ghost" size="sm" className="home-privacy-toggle" data-private={isPrivate} disabled={!individual || busy}
          title={!individual ? t('chat.privateRequiresSignIn') : isPrivate ? t('chat.privateHint') : t('chat.publicHint')}
          onClick={() => {
            if (!individual) return
            const nextPrivate = !privateSession
            setPrivateOverride(nextPrivate)
            rememberChatVisibility(userId, nextPrivate ? "private" : "shared")
          }}>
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
           mode={goalMode || showFirstGoalTerms ? <>{goalMode && <GoalChip disabled={busy} onRemove={() => { setGoalMode(false); setGoalPolicy(goalPolicyDraft(null)); setComposerFocus(value => value + 1) }} />}{showFirstGoalTerms && <FirstGoalTerms draft={goalPolicy} onChange={setGoalPolicy} disabled={busy} />}</> : undefined}
            send={<ComposerSubmit disabled={busy || unavailable || privacyIssue !== null || !graph.ready || pictures.uploading || pictures.hasErrors || !accountsReady || (!draft.trim() && (goalMode || !pictures.files.length))} />}
           notice={<>
             {!workspaceUnavailable && <>
               <AgentGraphSelectionNotice state={graph} admin={admin} hiddenGraphIds={preferences?.hidden_graph_ids} />
                {privacyIssue ? <p className="notice" role="status">{t(privacyIssue)}</p>
                  : <LaunchBlockerNotice blocker={blocker} connections={connections} onOpenSettings={openLaunchSettings} />}
             </>}
             {awaitingGoalRead && !unconfirmedGoal
               ? <p role="status">{t('chat.goalRefreshPending')}</p>
               : unconfirmedGoal ? <div role="alert">
                 <p>{t('chat.unconfirmedGoalRetry')}</p>
                 <details><summary>{t('chat.unconfirmedGoalTerms')}</summary><pre>{unconfirmedGoal.prompt}</pre><pre>{JSON.stringify(unconfirmedGoal.engineering_contract, null, 2)}</pre></details>
                 <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void retryOriginalGoal()}>{t('chat.retryOriginalGoal')}</Button>
                 <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void recheckOriginalGoal()}>{t('chat.recheckGoalStatus')}</Button>
               </div> : null}
             {busy && <p role="status">{t('chat.sending')}</p>}
             {pictures.uploading && <p role="status">{t('chat.uploadingFiles')}</p>}
           </>}
        />
      </form>
      <QuickActions key={userId} starters={starters} templates={preferences?.quick_action_templates ?? NO_QUICK_ACTIONS}
        saveTemplates={onSaveQuickActions} disabled={busy || unavailable || Boolean(unconfirmedGoal)}
        onReturnToEditor={() => setComposerFocus(value => value + 1)}
        onApply={prompt => {
          setDraft(current => applyStarter(current, prompt))
          setComposerFocus(value => value + 1)
        }} />
    </div>
  </section>
}
