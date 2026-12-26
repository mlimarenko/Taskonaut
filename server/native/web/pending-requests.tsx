import React, { useEffect, useLayoutEffect, useRef, useState } from "react"
import { Check, MessageCircleQuestion } from "lucide-react"
import { Button, Input } from "@/components/ui"
import { Card } from "@/components/ui/card"
import { Notice } from "@/components/ui/alert"
import { ApiError } from "./api"
import { createSessionAnswer, type PendingRequests as Pending } from "./generated/api"
import { toolLabel } from "./tool-labels"
import { classifyActionFailure, type FailureReason } from "./work-status-model"
import { ReasonCard } from "./work-status"
import { ProductCredentialRequest } from "./product-credentials"
import { QuestionChoices, pendingQuestionVisibility, questionActions } from "./question-choices"
import { BrowserLoginCard, type BrowserLoginMetadata, type LoginOutcome } from "./browser-login"
import { jsonText } from "./conversation-parts"
import { localizedError, useI18n } from "./i18n"

const issueText = localizedError

export type AnswerState = "sending" | "sent" | "stale"

export function metadataText(value: { [key: string]: unknown } | undefined, key: string): string | undefined {
  const item = value?.[key]
  return typeof item === "string" ? item : undefined
}
export function browserLoginMetadata(value: { [key: string]: unknown } | undefined): BrowserLoginMetadata | undefined {
  return value && { kind: metadataText(value, "kind"), site: metadataText(value, "site"), reason: metadataText(value, "reason"), workspace_id: metadataText(value, "workspace_id") }
}

export function PendingRequests({ pending, turnId, sessionId, state, textReply, onState, onCredentialResolved, onOpenComputer, onRefresh, refreshFailed }: {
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
