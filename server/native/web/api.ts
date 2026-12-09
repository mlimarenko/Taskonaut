import { localizedError, t } from "./i18n.ts"
import type { ValidationError } from "./generated/api"

let csrf = ""
export const setCsrf = (value: string) => { csrf = value }
export const csrfToken = () => csrf

export class ApiError extends Error {
  details: string
  status: number
  kind: "http" | "network" | "response"
  rawDetail: unknown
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
    if (this.kind === "network") return t("common.errorNetwork")
    if (this.kind === "response") return t("common.errorResponse")
    return responseFailure(this.status)
  }
  private knownDetailKey(): "budget.errorIncomplete" | "budget.errorExhausted" | "budget.errorPersonalAccount" | "chat.deliveryPrivateOnly" | null {
    if (this.details === "The standing inference budget has incomplete coverage.") return "budget.errorIncomplete"
    if (this.details === "The standing inference budget is exhausted.") return "budget.errorExhausted"
    if (this.details === "Personal spending requires the current individual account.") return "budget.errorPersonalAccount"
    if (this.status === 409 && this.details === "This process requires a private chat.") return "chat.deliveryPrivateOnly"
    return null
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

/**
 * The single transport for /api: CSRF headers, one attempt, and ApiError on any
 * failure. Shared by the generated client (api-client.ts) and legacy api<T>().
 * One attempt only: callers must not silently replay a possibly accepted write.
 */
export async function send(input: string | Request, init: RequestInit = {}): Promise<Response> {
  const requestCsrf = csrf
  const signal = typeof input === "string" ? init.signal : input.signal
  const headers = typeof input === "string" ? new Headers(init.headers) : input.headers
  headers.set("X-Taskonaut-CSRF", requestCsrf)
  headers.set("X-CSRF-Token", requestCsrf)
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
  if (response.status === 401 && csrf === requestCsrf) window.dispatchEvent(new Event("taskonaut:signed-out"))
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
