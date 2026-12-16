import { useCallback, useSyncExternalStore } from "react"
import { ApiError } from "./api"
import { isAmbiguousSubmissionFailure, isFirstGoalMessage } from "./first-goal-submission"
import type { NewMessage } from "./generated/api"
import { InterfaceError } from "./i18n"

type ConversationDraft = Readonly<{ text: string; goalMode: boolean; privateDraft?: boolean }>
type Retry = { message: NewMessage; unconfirmed: boolean }
type ComposerState = {
  draft: ConversationDraft
  pending?: NewMessage
  awaitingGoalRead?: NewMessage
  composer?: Retry
  panel?: Retry
}

// Keep text and its meaning together in this tab only. Uploads belong to the view.
const EMPTY_DRAFT: ConversationDraft = Object.freeze({ text: "", goalMode: false })
const EMPTY: ComposerState = { draft: EMPTY_DRAFT }
const drafts = new Map<string, ComposerState>()
const listeners = new Map<string, Set<() => void>>()

export function conversationDraftKey(userId: string | undefined, sessionId: string): string | null {
  return userId && sessionId ? `${userId}\u0000${sessionId}` : null
}

function state(key: string | null): ComposerState {
  return key ? drafts.get(key) ?? EMPTY : EMPTY
}

export function readConversationDraft(key: string | null): ConversationDraft {
  return state(key).draft
}

function update(key: string, value: ComposerState): void {
  if (value.draft.text || value.draft.goalMode || value.pending || value.awaitingGoalRead || value.composer || value.panel) drafts.set(key, value)
  else if (!drafts.delete(key)) return
  for (const listener of listeners.get(key) ?? []) listener()
}

export function writeConversationDraft(key: string | null, patch: Partial<ConversationDraft>): void {
  if (!key) return
  const current = state(key)
  update(key, { ...current, draft: { ...current.draft, ...patch },
    composer: isUnconfirmedFirstGoal(current.composer) ? current.composer : undefined })
}

export function clearConversationDraft(key: string | null): void {
  if (!key) return
  const current = state(key)
  update(key, {
    draft: EMPTY_DRAFT,
    pending: isFirstGoalMessage(current.pending) ? current.pending : undefined,
    awaitingGoalRead: current.awaitingGoalRead,
    composer: isUnconfirmedFirstGoal(current.composer) ? current.composer : undefined,
  })
}

export function acknowledgeGoalRead(key: string | null, message: NewMessage): void {
  if (!key) return
  const current = state(key)
  if (current.awaitingGoalRead === message) update(key, { ...current, awaitingGoalRead: undefined })
}

/** An authoritative read proved the original first goal was accepted. */
export function acceptUnconfirmedFirstGoal(key: string | null, message: NewMessage): void {
  if (!key) return
  const current = state(key)
  const retry = current.composer
  if (!retry?.unconfirmed || !isFirstGoalMessage(message) || retry.message.request_key !== message.request_key) return
  update(key, { ...current, draft: EMPTY_DRAFT, composer: undefined, awaitingGoalRead: message })
}

export function clearConversationDrafts(userId?: string): void {
  const prefix = userId ? `${userId}\u0000` : ""
  for (const key of [...drafts.keys()]) if (key.startsWith(prefix)) clearConversationDraft(key)
}

function isUnconfirmedFirstGoal(retry?: Retry): boolean {
  return Boolean(retry?.unconfirmed && isFirstGoalMessage(retry.message))
}

function submission(previous: NewMessage | undefined, body: Omit<NewMessage, "request_key">): NewMessage {
  if (previous) {
    const { request_key, ...submitted } = previous
    // Admission may have pinned the process before the response was lost. The
    // next view omits launch fields; a retry still needs the original fingerprint.
    if (submitted.graph && !body.graph) {
      delete submitted.graph
      delete submitted.selection
      delete submitted.parameters
      delete submitted.youtrack_issue
    }
    if (JSON.stringify(submitted) === JSON.stringify(body)) return previous
  }
  return { ...structuredClone(body), request_key: crypto.randomUUID() }
}

// Both controls share a single flight, but neither can consume the other's retry.
export async function submitConversationMessage<T>(
  key: string | null, source: "composer" | "panel", body: Omit<NewMessage, "request_key">,
  send: (message: NewMessage, retry: boolean) => Promise<T>,
): Promise<T> {
  const initial = state(key)
  if (!key || initial.pending || initial.awaitingGoalRead) throw new InterfaceError("chat.submissionBusy")
  const previous = initial[source]
  const attempt = submission(previous?.message, body)
  const replay = attempt === previous?.message
  if (isUnconfirmedFirstGoal(initial.composer) && (source !== "composer" || !replay)) {
    throw new InterfaceError("chat.unconfirmedGoalRetry")
  }
  update(key, { ...initial, pending: attempt, [source]: undefined })
  try {
    const result = await send(attempt, replay)
    const current = state(key)
    if (current.pending === attempt) {
      // Retyping identical text is a new edit. Only the original snapshot was sent.
      const sent = source === "composer" && current.draft === initial.draft
      update(key, { ...current, pending: undefined, awaitingGoalRead: isFirstGoalMessage(attempt) ? attempt : current.awaitingGoalRead,
        draft: sent ? EMPTY_DRAFT : current.draft })
    }
    return result
  } catch (reason) {
    const current = state(key)
    if (current.pending === attempt) {
      // A refused retry says nothing about a lost response to the first submission.
      const unconfirmed = (replay && previous.unconfirmed)
        || (reason instanceof ApiError ? isAmbiguousSubmissionFailure(reason) : isFirstGoalMessage(attempt))
      const retry = (source === "panel" || current.draft === initial.draft)
        && (unconfirmed || !(reason instanceof ApiError && reason.status === 409))
      update(key, { ...current, pending: undefined, [source]: retry || (unconfirmed && isFirstGoalMessage(attempt)) ? { message: attempt, unconfirmed } : undefined })
    }
    throw reason
  }
}

export function subscribeConversationDraft(key: string | null, listener: () => void): () => void {
  if (!key) return () => {}
  const set = listeners.get(key) ?? new Set<() => void>()
  set.add(listener)
  listeners.set(key, set)
  return () => {
    set.delete(listener)
    if (!set.size) listeners.delete(key)
  }
}

export function useConversationDraft(key: string | null, privateSession = false) {
  const { draft, pending, composer, awaitingGoalRead } = useSyncExternalStore(
    useCallback((listener: () => void) => subscribeConversationDraft(key, listener), [key]),
    useCallback(() => state(key), [key]),
  )
  const setText = useCallback((text: string) => writeConversationDraft(key, privateSession ? { text, privateDraft: true } : { text }), [key, privateSession])
  const setGoalMode = useCallback((goalMode: boolean) => writeConversationDraft(key, privateSession ? { goalMode, privateDraft: true } : { goalMode }), [key, privateSession])
  const confirmSharedDraft = useCallback(() => writeConversationDraft(key, { privateDraft: false }), [key])
  return { ...draft, setText, setGoalMode, confirmSharedDraft, sending: Boolean(pending || awaitingGoalRead), awaitingGoalRead, unconfirmed: composer?.unconfirmed ?? false,
    unconfirmedGoal: isUnconfirmedFirstGoal(composer) ? composer!.message : undefined }
}
