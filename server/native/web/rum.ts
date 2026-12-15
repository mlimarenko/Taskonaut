/**
 * Browser RUM for Taskonaut.
 *
 * Collection is denied until the product stores an explicit `granted`
 * decision in localStorage. Do Not Track always wins. Events are batched and
 * sent with navigator.sendBeacon to the same-origin `/api/telemetry/rum`
 * endpoint; a keepalive fetch is the fallback. Only route classes, status
 * codes, durations and error classifications leave the page. Query
 * strings, cookies, request/response bodies and conversation text are never
 * collected.
 *
 */

const CONSENT_KEY = "taskonaut.rum.consent"
const ENDPOINT = "/api/telemetry/rum"
const FLUSH_INTERVAL_MS = 10_000
const MAX_BATCH = 40
const MAX_BODY_BYTES = 12 * 1024

type RumConsent = "granted" | "denied"
type RumPreference = RumConsent | "blocked" | "read-error" | "enable-error" | "disable-error"
type VitalMetric = "LCP" | "CLS" | "INP" | "TTFB" | "FCP"
type VitalRating = "good" | "needs-improvement" | "poor"

type RumEvent =
  | { type: "vital"; metric: VitalMetric; value: number; rating: VitalRating; route: string }
  | { type: "error"; source: "js" | "api"; error_type: "error" | "rejection" | "http" | "network"; route: string; status: number; duration_ms?: number }
  | { type: "consent"; state: "granted" }

let started = false
let activeGrant: { since: number } | null = null
let initialized = false
let queue: RumEvent[] = []
const sentVitals = new Map<VitalMetric, number>()
let inp = 0
let preference: RumPreference = "denied"
let unconfirmed: RumConsent | null = null
const listeners = new Set<() => void>()
let consentSetInPage = false

function deactivate(): void {
  activeGrant = null
  queue = []
  inp = 0
  sentVitals.clear()
}

function doNotTrackEnabled(): boolean {
  const navigatorFlag = (navigator as Navigator & { doNotTrack?: string | null }).doNotTrack
  const globalFlag = (globalThis as { doNotTrack?: string }).doNotTrack
  return navigatorFlag === "1" || globalFlag === "1"
}

export function rumPreference(): RumPreference { return preference }

export function subscribeRum(listener: () => void) {
  listeners.add(listener)
  refreshRum()
  return () => { listeners.delete(listener) }
}

function readPreference(): RumPreference {
  if (doNotTrackEnabled()) return "blocked"
  if (unconfirmed) return unconfirmed === "denied" ? "disable-error" : "enable-error"
  try {
    return localStorage.getItem(CONSENT_KEY) === "granted" ? "granted" : "denied"
  } catch {
    return "read-error"
  }
}

function applyPreference(next: RumPreference, pregranted = false): void {
  const changed = next !== preference
  preference = next
  if (next === "granted") start(pregranted)
  else deactivate()
  if (changed) listeners.forEach(listener => listener())
}

export function refreshRum(): void {
  applyPreference(readPreference())
}

export function setRumConsent(state: RumConsent): void {
  if (state === "granted" && doNotTrackEnabled()) return refreshRum()
  consentSetInPage = true
  if (state === "denied") deactivate()
  // Keep the local stop even if storage still contains the previous grant.
  unconfirmed = state
  try {
    localStorage.setItem(CONSENT_KEY, state)
    if (localStorage.getItem(CONSENT_KEY) === state) unconfirmed = null
  } catch { /* The preference stays unconfirmed until an explicit retry. */ }
  refreshRum()
}

export function routeTemplate(pathname: string): string {
  return pathname === "/api" || pathname.startsWith("/api/") ? "/api" : "/"
}

function ratingFor(metric: VitalMetric, value: number): VitalRating {
  const limits: Record<VitalMetric, [number, number]> = {
    LCP: [2500, 4000],
    CLS: [0.1, 0.25],
    INP: [200, 500],
    TTFB: [800, 1800],
    FCP: [1800, 3000],
  }
  const [good, poor] = limits[metric]
  return value <= good ? "good" : value > poor ? "poor" : "needs-improvement"
}

function recordVital(metric: VitalMetric, value: number): void {
  if (!activeGrant || !consented()) return
  if (!Number.isFinite(value) || value < 0) return
  const previous = sentVitals.get(metric)
  if (previous !== undefined && Math.abs(previous - value) < 0.01) return
  sentVitals.set(metric, value)
  enqueue({ type: "vital", metric, value, rating: ratingFor(metric, value), route: routeTemplate(location.pathname) })
}

function enqueue(event: RumEvent): void {
  if (!activeGrant || !consented()) return
  queue.push(event)
  if (queue.length >= MAX_BATCH) flush()
}

function send(body: string): void {
  if (!consented()) return
  try {
    const blob = new Blob([body], { type: "application/json" })
    if (navigator.sendBeacon(ENDPOINT, blob)) return
  } catch {
    // Fall through to the keepalive request.
  }
  if (!consented()) return
  try {
    void fetch(ENDPOINT, {
      method: "POST",
      body,
      headers: { "content-type": "application/json" },
      credentials: "same-origin",
      keepalive: true,
    }).catch(() => { /* Telemetry must not create an unhandled rejection. */ })
  } catch {
    // Telemetry must never throw into the application.
  }
}

function flush(): void {
  if (!activeGrant || !consented() || queue.length === 0) return
  const batch = queue.splice(0, MAX_BATCH)
  let body = JSON.stringify({ events: batch })
  while (body.length > MAX_BODY_BYTES && batch.length > 1) {
    batch.pop()
    body = JSON.stringify({ events: batch })
  }
  send(body)
  if (queue.length > 0) window.setTimeout(flush, 0)
}

type LayoutShift = PerformanceEntry & { value?: number; hadRecentInput?: boolean }
type PaintEntry = PerformanceEntry & { name?: string }
type EventTiming = PerformanceEntry & { duration?: number }
type NavigationTiming = PerformanceNavigationTiming

function observeVitals(): void {
  if (typeof PerformanceObserver === "undefined") return
  const observe = (type: string, handler: (entries: PerformanceEntryList) => void) => {
    try {
      new PerformanceObserver((list) => {
        const grant = activeGrant
        if (!grant || !consented()) return
        const entries = list.getEntries().filter((entry) => entry.startTime >= 0 && entry.startTime > grant.since)
        if (entries.length) handler(entries)
      }).observe({ type, buffered: true })
    } catch {
      // Unsupported entry type in this browser.
    }
  }
  observe("largest-contentful-paint", (entries) => {
    const last = entries[entries.length - 1]
    if (last) recordVital("LCP", last.startTime)
  })
  observe("layout-shift", (entries) => {
    let cls = 0
    for (const entry of entries) {
      const shift = entry as LayoutShift
      if (!shift.hadRecentInput) cls += shift.value ?? 0
    }
    if (cls > 0) recordVital("CLS", cls)
  })
  observe("event", (entries) => {
    for (const entry of entries) inp = Math.max(inp, (entry as EventTiming).duration ?? 0)
    if (inp > 0) recordVital("INP", inp)
  })
  observe("paint", (entries) => {
    const fcp = entries.find((entry) => (entry as PaintEntry).name === "first-contentful-paint")
    if (fcp) recordVital("FCP", fcp.startTime)
  })
  try {
    const navigation = performance.getEntriesByType("navigation")[0] as NavigationTiming | undefined
    if (navigation && activeGrant && navigation.startTime > activeGrant.since) recordVital("TTFB", Math.max(0, navigation.responseStart - navigation.startTime))
  } catch {
    // Navigation timing unavailable.
  }
}

export function recordBrowserError(): void {
  enqueue({
    type: "error",
    source: "js",
    error_type: "error",
    route: routeTemplate(location.pathname),
    status: 0,
  })
}

function installErrorHandlers(): void {
  window.addEventListener("error", recordBrowserError)
  window.addEventListener("unhandledrejection", () => {
    enqueue({
      type: "error",
      source: "js",
      error_type: "rejection",
      route: routeTemplate(location.pathname),
      status: 0,
    })
  })
}

function apiRequest(input: RequestInfo | URL): { pathname: string; method: string } | null {
  try {
    const url = new URL(typeof input === "string" ? input : input instanceof URL ? input.href : input.url, location.href)
    if (url.origin !== location.origin || !url.pathname.startsWith("/api") || url.pathname === ENDPOINT) return null
    const method = typeof input === "string" || input instanceof URL ? "GET" : input.method || "GET"
    return { pathname: url.pathname, method }
  } catch {
    return null
  }
}

function observeApi(input: RequestInfo | URL, response: Response, duration: number): void {
  const request = apiRequest(input)
  if (request === null || response.ok) return
  enqueue({
    type: "error",
    source: "api",
    error_type: "http",
    route: routeTemplate(request.pathname),
    status: response.status,
    duration_ms: Math.round(duration * 100) / 100,
  })
}

let fetching = false

function wrapFetch(): void {
  if (fetching || typeof globalThis.fetch !== "function") return
  fetching = true
  const original = globalThis.fetch.bind(globalThis)
  globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const grant = activeGrant
    if (!grant) return original(input, init)
    const start = performance.now()
    try {
      const response = await original(input, init)
      if (grant === activeGrant) observeApi(input, response, performance.now() - start)
      return response
    } catch (error) {
      if (grant !== activeGrant) throw error
      const request = apiRequest(input)
      if (request !== null && !(error instanceof DOMException && error.name === "AbortError")) {
        enqueue({
          type: "error",
          source: "api",
          error_type: "network",
          route: routeTemplate(request.pathname),
          status: 0,
          duration_ms: Math.round((performance.now() - start) * 100) / 100,
        })
      }
      throw error
    }
  }
}

function start(pregrantedAtInitialization = false): void {
  if (activeGrant) return
  // Only an unchanged decision at initialization covers the page from time zero.
  activeGrant = { since: pregrantedAtInitialization && !started ? -1 : performance.now() }
  if (started) return
  started = true
  queue = [{ type: "consent", state: "granted" }]
  observeVitals()
  installErrorHandlers()
  wrapFetch()
  window.setInterval(flush, FLUSH_INTERVAL_MS)
  const flushOnHide = () => { if (document.visibilityState === "hidden") flush() }
  document.addEventListener("visibilitychange", flushOnHide)
  window.addEventListener("pagehide", flush)
}

export function initializeRum(): void {
  if (initialized) return
  initialized = true
  window.addEventListener("storage", (event) => {
    if (event.key === CONSENT_KEY || event.key === null) {
      if (event.newValue !== "granted") deactivate()
      // An earlier grant event may arrive after an unsuccessful local opt-out.
      if (unconfirmed === "denied") {
        try { if (localStorage.getItem(CONSENT_KEY) === "granted") return }
        catch { return }
      }
      unconfirmed = null
      refreshRum()
    }
  })
  window.addEventListener("focus", refreshRum)
  document.addEventListener("visibilitychange", refreshRum)
  applyPreference(readPreference(), !consentSetInPage)
}

function consented(): boolean {
  const current = readPreference()
  if (current === "granted") return true
  applyPreference(current)
  return false
}
