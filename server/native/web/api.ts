import { localizedError, t } from "./i18n.ts"
import type { Me, ValidationError } from "./generated/api"

type SessionAuthority = {
  /** Authority scope: changes only when the signed-in actor's authority is re-read. */
  scope: string
  /** CSRF credential for the next request; follows a same-actor session rotation. */
  credential: string
  userId: string
  role: string
  individual: boolean
}

export type SignedInAuthority = Pick<Me, "csrf"> & { user: Pick<Me["user"], "id" | "role" | "individual"> }

const noAuthority = (): SessionAuthority => ({ scope: "", credential: "", userId: "", role: "", individual: true })
let authority = noAuthority()

/**
 * Adopt the authority returned by `/api/me`. The CSRF value is both the request
 * credential and the authority scope used by UI read guards.
 */
export const setAuthority = (value: SignedInAuthority) => {
  authority = {
    scope: value.csrf, credential: value.csrf,
    userId: value.user.id, role: value.user.role, individual: value.user.individual,
  }
}

/** Drop every session value; the next request must not carry a stale credential. */
export const resetAuthority = () => { authority = noAuthority() }

/** UI authority scope. A same-actor CSRF rotation deliberately does not change it. */
export const csrfToken = () => authority.scope

export class ApiError extends Error {
  details: string
  status: number
  kind: "http" | "network" | "response"
  rawDetail: unknown
  /** A same-actor session rotation was adopted; the caller may retry explicitly. */
  sessionRefreshed = false
  /** W3C trace id of the request, for support reports; empty when unavailable. */
  traceId = ""
  constructor(details: string, status: number, kind: "http" | "network" | "response" = "http", rawDetail?: unknown) {
    super("")
    this.details = details
    this.status = status
    this.kind = kind
    this.rawDetail = rawDetail
    this.name = "Error"
    Object.defineProperty(this, "message", { configurable: true, get: () => this.localizedMessage() })
  }
  localizedMessage(): string {
    // Exact application-owned errors, not pattern matching of provider prose.
    const known = this.knownDetailKey()
    if (known) return t(known)
    // The raw HTTP detail remains available on this error for support and
    // validation; it is never part of the user-facing sentence.
    if (this.sessionRefreshed) return t("common.errorSessionRefreshed")
    if (this.kind === "network") return t("common.errorNetwork")
    if (this.kind === "response") return t("common.errorResponse")
    return responseFailure(this.status)
  }
  private knownDetailKey() {
    if (this.details === "The standing inference budget has incomplete coverage.") return "budget.errorIncomplete"
    if (this.details === "The standing inference budget is exhausted.") return "budget.errorExhausted"
    if (this.details === "Personal spending requires the current individual account.") return "budget.errorPersonalAccount"
    if (this.status === 409 && this.details === "This process requires a private chat.") return "chat.deliveryPrivateOnly"
    if (this.status === 409 && this.details === "Resume the swarm before sending more work.") return "chat.resumeTeamFirst"
    if (this.status === 409 && this.details === "The computer changed. Cancel this request and ask Taskonaut to reopen the sign-in page.") return "chat.signInComputerChanged"
    if (this.isProcessInstanceConflict()) return "chat.processInstanceConflict"
    if (this.status === 409 && this.details === "Graph already exists.") return "graphs.idConflict"
    if (this.status === 403 && this.details === "Current password is incorrect.") return "settings.passwordCurrentIncorrect"
    if (this.status === 422 && this.details === "Choose a different password.") return "settings.passwordSame"
    return null
  }
  isProcessInstanceConflict(): boolean {
    return this.kind === "http" && this.status === 409
      && this.details === "Start a new chat to change the process or its launch parameters."
  }
  /** An HTTP 429 with no application-owned explanation; its outcome is unknown. */
  isGenericRateLimit(): boolean {
    return this.status === 429 && this.kind === "http" && this.knownDetailKey() === null
  }
}

/**
 * A failed send keeps its original error as `cause`. Only a generic 429 points
 * to Activity; known explanations retain their own order and text.
 */
export class SendFailure extends Error {
  readonly cause: unknown
  constructor(cause: unknown) {
    super("")
    this.cause = cause
    this.name = "Error"
    Object.defineProperty(this, "message", { configurable: true, get: () => this.localizedMessage() })
  }
  localizedMessage(): string {
    return this.cause instanceof ApiError && this.cause.isGenericRateLimit()
      ? t("common.errorRateLimitSend")
      : localizedError(this.cause)
  }
}

/** Retain the stable diagnostic type with field locations, without echoed inputs or private context. */
export function validationIssues(error: unknown): Pick<ValidationError, "type" | "loc" | "msg">[] {
  if (!(error instanceof ApiError) || !Array.isArray(error.rawDetail)) return []
  return error.rawDetail.flatMap((item: unknown) => {
    if (!item || typeof item !== "object" || !("loc" in item) || !("msg" in item)
      || !Array.isArray(item.loc) || typeof item.msg !== "string") return []
    const type = "type" in item && typeof item.type === "string" ? item.type : ""
    const loc = item.loc.filter((part: unknown): part is string | number => typeof part === "string" || typeof part === "number")
    return [{ type, loc, msg: item.msg }]
  })
}

function detailMessage(value: unknown): string | undefined {
  if (!value || typeof value !== "object" || !("detail" in value)) return
  const detail = value.detail
  if (typeof detail === "string" && detail.trim()) return detail
  if (Array.isArray(detail) && typeof detail[0]?.msg === "string") return detail[0].msg
}

function responseFailure(status: number): string {
  if (status === 401) return t("common.errorSession")
  if (status === 403) return t("common.errorForbidden")
  // A rate-limited request may still have been accepted. Do not invite a repeat
  // or claim that nothing ran; the send context points to Activity instead.
  if (status === 429) return t("common.errorRateLimit")
  if (status >= 500) return t("common.errorUnavailable", { status })
  return t("common.errorRequest", { status })
}

/** A fresh W3C trace id per request; the server continues and returns it. */
function traceparentHeader(): string {
  const bytes = new Uint8Array(24)
  crypto.getRandomValues(bytes)
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("")
  return `00-${hex.slice(0, 32)}-${hex.slice(32, 48)}-01`
}

function traceIdOf(traceparent: string | null): string {
  const match = traceparent?.match(/^00-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$/)
  return match ? match[1] : ""
}

type SessionRead = Pick<Me, "csrf"> & { user: Pick<Me["user"], "id" | "role" | "individual"> }

function readSession(value: unknown): SessionRead | null {
  if (!value || typeof value !== "object" || !("csrf" in value) || !("user" in value)) return null
  const csrf = value.csrf
  const user = value.user
  if (typeof csrf !== "string" || !csrf || !user || typeof user !== "object") return null
  if (!("id" in user) || typeof user.id !== "string" || !user.id) return null
  if (!("role" in user) || typeof user.role !== "string") return null
  return { csrf, user: { id: user.id, role: user.role, individual: !("individual" in user) || user.individual !== false } }
}

function notify(name: "taskonaut:signed-out" | "taskonaut:access-changed" | "taskonaut:credential-rotated"): void {
  if (typeof window !== "undefined") window.dispatchEvent(new Event(name))
}

let pendingProbe: { scope: string; credential: string; promise: Promise<boolean> } | null = null

/**
 * A 401 or 403 can mean another tab rotated the shared cookie session while this
 * tab still holds the previous CSRF secret. Read the current session once and
 * compare the actor's authority. A same-actor rotation refreshes the request
 * credential only: no write is replayed, no protected state is cleared, and the
 * new credential never passes through another tab.
 *
 * The gate uses both the authority scope and the credential actually sent. A
 * second request may fail with the previous credential after the first one has
 * already adopted the rotation; it is recovered, not reported as lost access.
 */
function refreshAuthority(requestScope: string, requestCredential: string): Promise<boolean> {
  if (!requestCredential || authority.scope !== requestScope) return Promise.resolve(false)
  if (authority.credential !== requestCredential) return Promise.resolve(true)
  const pending = pendingProbe
  if (pending && pending.scope === requestScope && pending.credential === requestCredential) return pending.promise
  const entry = { scope: requestScope, credential: requestCredential, promise: probeAuthority(requestScope, requestCredential) }
  pendingProbe = entry
  void entry.promise.finally(() => { if (pendingProbe === entry) pendingProbe = null })
  return entry.promise
}

async function probeAuthority(requestScope: string, requestCredential: string): Promise<boolean> {
  let response: Response
  try {
    response = await fetch("/api/me", {
      method: "GET", credentials: "same-origin", cache: "no-store",
      headers: { Accept: "application/json" },
    })
  } catch { return false }
  // The tab already changed authority while this read was in flight; only a
  // same-scope credential adoption is this request's rotation.
  if (authority.scope !== requestScope) return false
  if (authority.credential !== requestCredential) return true
  if (response.status === 401 || response.status === 403) {
    resetAuthority()
    notify("taskonaut:signed-out")
    return false
  }
  if (!response.ok) return false
  let next: SessionRead | null = null
  try { next = readSession(await response.json()) } catch { return false }
  if (!next) return false
  const current = authority
  if (current.userId && current.userId !== next.user.id) {
    // A different actor now owns the shared cookie. Never adopt that credential.
    resetAuthority()
    notify("taskonaut:signed-out")
    return false
  }
  if (current.userId && (current.role !== next.user.role || current.individual !== next.user.individual)) {
    authority = { scope: current.scope, credential: next.csrf, userId: next.user.id, role: next.user.role, individual: next.user.individual }
    notify("taskonaut:access-changed")
    return false
  }
  // Same actor and authority: only the cookie's CSRF secret rotated.
  authority = { ...current, credential: next.csrf }
  if (next.csrf !== requestCredential) notify("taskonaut:credential-rotated")
  return next.csrf !== requestCredential
}

/**
 * The single transport for /api: CSRF headers, one attempt, and ApiError on any
 * failure. Shared by the generated client (api-client.ts) and legacy api<T>().
 * One attempt only: callers must not silently replay a possibly accepted write.
 * A 401/403 is checked against the current session before it is reported, which
 * lets an earlier tab follow a same-actor rotation without a page reload.
 */
export async function send(input: string | Request, init: RequestInit = {}): Promise<Response> {
  const requestScope = authority.scope, credential = authority.credential
  const signal = typeof input === "string" ? init.signal : input.signal
  const headers = typeof input === "string" ? new Headers(init.headers) : input.headers
  headers.set("X-Taskonaut-CSRF", credential)
  headers.set("X-CSRF-Token", credential)
  const requestTraceId = headers.get("traceparent") || traceparentHeader()
  headers.set("traceparent", requestTraceId)
  let response: Response
  try {
    response = await (typeof input === "string" ? fetch(input, { ...init, headers }) : fetch(input))
  } catch (error) {
    if (signal?.aborted || (error instanceof Error && error.name === "AbortError")) throw error
    const failure = new ApiError("", 0, "network")
    failure.traceId = traceIdOf(requestTraceId)
    throw failure
  }
  if (response.ok) return response
  let value: unknown
  try {
    value = await response.json()
  } catch (error) {
    if (signal?.aborted || (error instanceof Error && error.name === "AbortError")) throw error
    // Error pages and empty error bodies must retain their HTTP status. Never
    // show their raw text/HTML (which may contain proxy or backend details).
  }
  if (response.status === 401 || response.status === 403) {
    const refreshed = await refreshAuthority(requestScope, credential)
    const failure = new ApiError(detailMessage(value) ?? "", response.status, "http",
      value && typeof value === "object" && "detail" in value ? value.detail : undefined)
    failure.sessionRefreshed = refreshed
    failure.traceId = traceIdOf(response.headers.get("traceparent")) || traceIdOf(requestTraceId)
    throw failure
  }
  const failure = new ApiError(detailMessage(value) ?? "", response.status, "http",
    value && typeof value === "object" && "detail" in value ? value.detail : undefined)
  failure.traceId = traceIdOf(response.headers.get("traceparent")) || traceIdOf(requestTraceId)
  throw failure
}

export async function readJson(response: Response, signal?: AbortSignal | null): Promise<unknown> {
  try {
    return await response.json()
  } catch (error) {
    if (signal?.aborted || (error instanceof Error && error.name === "AbortError")) throw error
    throw new ApiError("", response.status, "response")
  }
}

/** Validate JSON before the SDK can treat an empty body or proxy page as data. */
export async function sendJson(input: string | Request, init: RequestInit = {}): Promise<Response> {
  const response = await send(input, init)
  const method = typeof input === "string" ? init.method : input.method
  // The generated SDK also exposes SSE. Never consume a live stream as JSON.
  const streaming = response.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase() === "text/event-stream"
  if (!streaming && response.status !== 204 && response.status !== 205 && method !== "HEAD") {
    await readJson(response.clone(), typeof input === "string" ? init.signal : input.signal)
  }
  return response
}

/** Legacy: `T` is an unchecked cast. New code calls the generated SDK from ./generated/api. */
export async function apiRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers)
  if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json")
  const response = await send(`/api${path}`, { ...options, headers })
  if (response.status === 204 || response.status === 205 || options.method === "HEAD") return undefined as T
  return await readJson(response, options.signal) as T
}

/** Legacy: see apiRequest. */
export function api<T>(path: string, method = "GET", body?: unknown, signal?: AbortSignal): Promise<T> {
  return apiRequest<T>(path, { method, signal, body: body === undefined ? undefined : JSON.stringify(body) })
}
