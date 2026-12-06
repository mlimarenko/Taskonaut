import type { GraphReference } from "./generated/api"

export type HomeDraftStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">

export type ScopedParametersDraft = {
  graphKey: string
  values: Record<string, string>
}

export type ScopedIssueDraft = {
  graphKey: string
  value: string
}

export type HomeDraft = {
  text: string
  goalMode: boolean
  privateSession: boolean | null
  parameters: ScopedParametersDraft | null
  youtrackIssue: ScopedIssueDraft | null
}

const MAX_DRAFT_BYTES = 100_000
const MAX_GRAPH_KEY_LENGTH = 240
const MAX_ISSUE_LENGTH = 200

export function homeSessionStorage(): HomeDraftStorage | undefined {
  try {
    return typeof window === "undefined" ? undefined : window.sessionStorage
  } catch {
    return undefined
  }
}

export function homeDraftStorageKey(userId: string): string | null {
  return userId ? `taskonaut:home-draft:v1:${userId}` : null
}

export function homeGraphKey(reference: GraphReference | null | undefined): string | null {
  return reference ? `${reference.id}:${reference.revision}` : null
}

export function emptyHomeDraft(): HomeDraft {
  return { text: "", goalMode: false, privateSession: null, parameters: null, youtrackIssue: null }
}

function isEmptyDraft(draft: HomeDraft): boolean {
  return !draft.text
    && !draft.goalMode
    && draft.privateSession === null
    && (!draft.parameters || Object.keys(draft.parameters.values).length === 0)
    && (!draft.youtrackIssue || !draft.youtrackIssue.value)
}

function validGraphKey(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= MAX_GRAPH_KEY_LENGTH
}

function decodeParameters(value: unknown): ScopedParametersDraft | null {
  if (!value || typeof value !== "object") return null
  const candidate = value as { graphKey?: unknown; values?: unknown }
  if (!validGraphKey(candidate.graphKey) || !candidate.values || typeof candidate.values !== "object" || Array.isArray(candidate.values)) {
    return null
  }
  const values: Record<string, string> = {}
  for (const [key, entry] of Object.entries(candidate.values as Record<string, unknown>)) {
    if (typeof entry === "string") values[key] = entry
  }
  return Object.keys(values).length ? { graphKey: candidate.graphKey, values } : null
}

function decodeIssue(value: unknown): ScopedIssueDraft | null {
  if (!value || typeof value !== "object") return null
  const candidate = value as { graphKey?: unknown; value?: unknown }
  if (!validGraphKey(candidate.graphKey) || typeof candidate.value !== "string" || !candidate.value || candidate.value.length > MAX_ISSUE_LENGTH) {
    return null
  }
  return { graphKey: candidate.graphKey, value: candidate.value }
}

export function decodeHomeDraft(raw: string | null): HomeDraft | null {
  if (!raw || raw.length > MAX_DRAFT_BYTES) return null
  try {
    const value = JSON.parse(raw) as {
      version?: unknown
      text?: unknown
      goalMode?: unknown
      privateSession?: unknown
      parameters?: unknown
      youtrackIssue?: unknown
    } | null
    if (!value || value.version !== 1) return null
    if (typeof value.text !== "string") return null
    if (typeof value.goalMode !== "boolean") return null
    if (value.privateSession !== null && typeof value.privateSession !== "boolean") return null
    return {
      text: value.text,
      goalMode: value.goalMode,
      privateSession: value.privateSession,
      parameters: decodeParameters(value.parameters),
      youtrackIssue: decodeIssue(value.youtrackIssue),
    }
  } catch {
    return null
  }
}

export function readHomeDraft(storage: HomeDraftStorage | undefined, userId: string): HomeDraft | null {
  const key = homeDraftStorageKey(userId)
  if (!storage || !key) return null
  try {
    return decodeHomeDraft(storage.getItem(key))
  } catch {
    return null
  }
}

export function writeHomeDraft(storage: HomeDraftStorage | undefined, userId: string, draft: HomeDraft): boolean {
  const key = homeDraftStorageKey(userId)
  if (!storage || !key) return false
  if (isEmptyDraft(draft)) {
    clearHomeDraft(storage, userId)
    return true
  }
  try {
    const serialized = JSON.stringify({ version: 1, ...draft })
    if (serialized.length > MAX_DRAFT_BYTES) return false
    storage.setItem(key, serialized)
    return true
  } catch {
    return false
  }
}

export function clearHomeDraft(storage: HomeDraftStorage | undefined, userId: string): void {
  const key = homeDraftStorageKey(userId)
  if (!storage || !key) return
  try {
    storage.removeItem(key)
  } catch {
    /* A blocked browser store leaves no draft to clear. */
  }
}
