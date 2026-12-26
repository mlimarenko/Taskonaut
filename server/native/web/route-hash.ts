import { settingsSectionRoute } from "./settings-navigation"

export interface ParsedRouteHash {
  /** Base route without leading `#` or query string (e.g. `""`, `"inbox"`, `"<uuid>"`, `"run=<hex>"`, `"settings/usage"`). */
  route: string
  /** Query parameters parsed from the portion after `?` inside the hash. */
  params: URLSearchParams
  /** Target message ID when opening a conversation from a message search hit. */
  targetMessageId?: string
}

export interface SessionHashReference {
  id: string
  source?: string
  url?: string
  source_session_id?: string | null
  match?: { message_id?: string | number | null; snippet?: string } | null
}

function decodeRoute(value: string): string {
  try {
    return decodeURIComponent(value)
  } catch {
    return value
  }
}

export function normalizeTargetMessageId(value: string | number | null | undefined): string | undefined {
  if (value === null || value === undefined) return undefined
  const text = String(value).trim()
  return text ? text : undefined
}

export function parseRouteHash(rawHash: string): ParsedRouteHash {
  const withoutHash = rawHash.startsWith("#") ? rawHash.slice(1) : rawHash
  const queryIndex = withoutHash.indexOf("?")
  const rawBase = queryIndex >= 0 ? withoutHash.slice(0, queryIndex) : withoutHash
  const queryString = queryIndex >= 0 ? withoutHash.slice(queryIndex + 1) : ""
  const params = new URLSearchParams(queryString)
  const targetMessageId = normalizeTargetMessageId(params.get("message"))

  if (rawBase === "tasks") {
    return { route: "", params }
  }
  const settings = settingsSectionRoute(rawBase)
  if (settings) {
    return { route: settings, params }
  }
  if (rawBase.startsWith("run=") || rawBase.startsWith("settings/")) {
    return {
      route: rawBase,
      params,
      targetMessageId: rawBase.startsWith("run=") ? targetMessageId : undefined,
    }
  }
  const route = decodeRoute(rawBase)
  return {
    route,
    params,
    targetMessageId: route && route !== "settings" ? targetMessageId : undefined,
  }
}

export function formatHashWithParams(base: string, params?: URLSearchParams | null): string {
  const serialized = params?.toString() ?? ""
  return serialized ? `${base}?${serialized}` : base
}

export function sessionReferenceHash(session: SessionHashReference): string {
  const original = session.url?.match(/^\/#run=([a-f0-9]{32})$/)?.[1]
  const base = original
    ? `run=${original}`
    : session.source === "legacy"
      ? `run=${encodeURIComponent(session.id)}`
      : encodeURIComponent(session.id)
  const messageId = normalizeTargetMessageId(session.match?.message_id)
  if (!messageId) return base
  const params = new URLSearchParams()
  params.set("message", messageId)
  return formatHashWithParams(base, params)
}

export function continuationReference<T extends SessionHashReference>(session: T, original: string): T | null {
  return /^[a-f0-9]{32}$/.test(original)
    && session.source === "native"
    && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(session.id)
    && session.source_session_id === original
    && session.url === `/#run=${original}`
    ? session
    : null
}

/**
 * Bounded in-memory store for restoring the Command Palette search state on Browser Back.
 * Never persists to localStorage/sessionStorage so search snippets never leak across sessions.
 */
export class PaletteReturnStore<T extends { authScopeKey: string }> {
  private sequence = 0
  private readonly entries = new Map<number, T>()
  private readonly maxEntries: number

  constructor(maxEntries = 10) {
    this.maxEntries = maxEntries
  }

  save(snapshot: T, existingId?: number): number {
    const id = existingId && this.entries.has(existingId) ? existingId : ++this.sequence
    this.entries.delete(id)
    this.entries.set(id, snapshot)
    while (this.entries.size > this.maxEntries) {
      const oldest = this.entries.keys().next().value
      if (oldest !== undefined) this.entries.delete(oldest)
    }
    return id
  }

  read(id: unknown, authScopeKey: string): T | null {
    if (typeof id !== "number" || !Number.isInteger(id)) return null
    const snapshot = this.entries.get(id)
    if (!snapshot) return null
    if (snapshot.authScopeKey !== authScopeKey) {
      this.entries.delete(id)
      return null
    }
    return snapshot
  }

  remove(id: unknown): void {
    if (typeof id === "number") this.entries.delete(id)
  }

  clear(): void {
    this.entries.clear()
  }
}
