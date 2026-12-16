import { useCallback, useSyncExternalStore } from "react"
import type { UploadedFile } from "./attachment-uploads"
import type { Session, Turn } from "./conversation-state"
import type { GoalPolicyDraft } from "./goal-policy"
import type { NewMessage } from "./generated/api"

export type HomeSubmissionAccepted = {
  message: NewMessage
  session: Session
  turn: Turn
  prompt: string
  attachments: UploadedFile[]
}

export type HomeSubmissionRecord = Readonly<{
  requestKey?: string
  visibility?: "private" | "shared"
  session?: Session
  policy?: GoalPolicyDraft
  attachments?: UploadedFile[]
  accepted?: HomeSubmissionAccepted
}>

const EMPTY: HomeSubmissionRecord = Object.freeze({})
const submissions = new Map<string, HomeSubmissionRecord>()
const listeners = new Map<string, Set<() => void>>()

export function homeSubmissionKey(userId: string): string | null {
  return userId ? `${userId}\u0000home-new-chat` : null
}

function notify(userId: string): void {
  for (const listener of listeners.get(userId) ?? []) listener()
}

function write(userId: string, value: HomeSubmissionRecord): void {
  if (Object.keys(value).length) submissions.set(userId, value)
  else submissions.delete(userId)
  notify(userId)
}

export function readHomeSubmission(userId: string): HomeSubmissionRecord {
  return submissions.get(userId) ?? EMPTY
}

export function subscribeHomeSubmission(userId: string, listener: () => void): () => void {
  const set = listeners.get(userId) ?? new Set<() => void>()
  set.add(listener)
  listeners.set(userId, set)
  return () => {
    set.delete(listener)
    if (!set.size) listeners.delete(userId)
  }
}

export function beginHomeSubmission(
  userId: string, requestKey: string, visibility: "private" | "shared", policy: GoalPolicyDraft, attachments: UploadedFile[],
): HomeSubmissionRecord {
  const current = readHomeSubmission(userId)
  if (current.requestKey === requestKey) {
    const next: HomeSubmissionRecord = {
      ...current,
      visibility: current.visibility ?? visibility,
      policy: current.policy ?? policy,
      attachments: current.attachments ?? attachments,
    }
    write(userId, next)
    return next
  }
  const next: HomeSubmissionRecord = {
    requestKey,
    visibility,
    session: current.visibility === visibility ? current.session : undefined,
    policy,
    attachments,
  }
  write(userId, next)
  return next
}

export function setHomeSession(userId: string, requestKey: string, session: Session): void {
  const current = readHomeSubmission(userId)
  if (current.requestKey !== requestKey || current.session === session) return
  write(userId, { ...current, session })
}

export function setHomeAccepted(userId: string, accepted: HomeSubmissionAccepted): void {
  const current = readHomeSubmission(userId)
  if (current.requestKey !== accepted.message.request_key) return
  write(userId, { ...current, accepted })
}

export function takeHomeAccepted(userId: string): HomeSubmissionAccepted | undefined {
  const current = readHomeSubmission(userId)
  if (!current.accepted) return undefined
  write(userId, EMPTY)
  return current.accepted
}

export function useHomeSubmission(userId: string): HomeSubmissionRecord {
  return useSyncExternalStore(
    useCallback((listener: () => void) => subscribeHomeSubmission(userId, listener), [userId]),
    useCallback(() => readHomeSubmission(userId), [userId]),
  )
}

export function clearHomeSubmissions(): void {
  for (const userId of [...submissions.keys()]) write(userId, EMPTY)
}
