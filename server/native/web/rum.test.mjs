import assert from "node:assert/strict"
import { readFile } from "node:fs/promises"
import test from "node:test"
import ts from "typescript"

async function loadRum(tag) {
  const source = await readFile(new URL("./rum.ts", import.meta.url), "utf8")
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
  return import(`data:text/javascript;base64,${Buffer.from(js).toString("base64")}#${tag}`)
}

test("starts RUM from time zero when server config enables telemetry", async (t) => {
  const originalFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = originalFetch })
  const callbacks = new Map()
  const messages = []
  const configCalls = []
  const window = new EventTarget()
  window.setInterval = () => 0
  window.setTimeout = setTimeout
  Object.assign(globalThis, {
    window,
    document: new EventTarget(),
    location: { pathname: "/", href: "https://taskonaut.example/", origin: "https://taskonaut.example" },
    performance: { now: () => 10, getEntriesByType: () => [{ startTime: 0, responseStart: 80 }] },
    PerformanceObserver: class {
      constructor(callback) { this.callback = callback }
      observe({ type }) { callbacks.set(type, this.callback) }
    },
    fetch: async (url, init) => {
      configCalls.push([url, init])
      return new Response(JSON.stringify({ telemetry_enabled: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      })
    },
  })
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { sendBeacon: (_url, blob) => { messages.push(blob.text()); return true } },
  })
  const rum = await loadRum("enabled")
  await rum.initializeRum()
  assert.equal(configCalls.length, 1)
  assert.equal(configCalls[0][0], "/api/auth/config")
  assert.deepEqual(configCalls[0][1], {
    method: "GET",
    credentials: "omit",
    cache: "no-store",
    referrerPolicy: "no-referrer",
  })
  callbacks.get("paint")({ getEntries: () => [{ name: "first-contentful-paint", startTime: 25 }] })
  callbacks.get("largest-contentful-paint")({ getEntries: () => [{ startTime: 50 }] })
  window.dispatchEvent(new Event("pagehide"))
  const events = (await Promise.all(messages)).flatMap((body) => JSON.parse(body).events)
  assert.deepEqual(events.map((event) => [event.metric, event.value]), [["TTFB", 80], ["FCP", 25], ["LCP", 50]])
})

test("keeps collection off on disabled config, invalid JSON, HTTP failure, network error, and Do Not Track", async (t) => {
  const originalFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = originalFetch })
  const cases = [
    ["disabled", () => Promise.resolve(new Response(JSON.stringify({ telemetry_enabled: false }), { status: 200 }))],
    ["invalid-json", () => Promise.resolve(new Response(JSON.stringify({}), { status: 200 }))],
    ["http-error", () => Promise.resolve(new Response("", { status: 503 }))],
    ["network-error", () => Promise.reject(new Error("offline"))],
    ["dnt", () => Promise.resolve(new Response(JSON.stringify({ telemetry_enabled: true }), { status: 200 }))],
  ]
  for (const [name, respond] of cases) {
    const messages = []
    const window = new EventTarget()
    window.setInterval = () => 0
    Object.assign(globalThis, {
      window,
      document: new EventTarget(),
      location: { pathname: "/", href: "https://taskonaut.example/", origin: "https://taskonaut.example" },
      performance: { now: () => 10, getEntriesByType: () => [] },
      PerformanceObserver: undefined,
      fetch: respond,
    })
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: {
        doNotTrack: name === "dnt" ? "1" : "0",
        sendBeacon: (_url, blob) => { messages.push(blob.text()); return true },
      },
    })
    const rum = await loadRum(`off-${name}`)
    await rum.initializeRum()
    rum.recordBrowserError()
    window.dispatchEvent(new Event("pagehide"))
    assert.deepEqual(messages, [], name)
  }
})

test("superseded aborted reads are not network errors, but timeouts and HTTP refusals are reported", async (t) => {
  const messages = []
  const window = new EventTarget()
  window.setInterval = () => 0
  const controller = new AbortController()
  const timeout = new DOMException("timeout", "TimeoutError")
  const offline = new TypeError("fetch failed")
  const originalFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = originalFetch })
  Object.assign(globalThis, {
    window,
    document: new EventTarget(),
    location: { pathname: "/", href: "https://taskonaut.example/", origin: "https://taskonaut.example" },
    performance: { now: () => 10, getEntriesByType: () => [] },
    PerformanceObserver: undefined,
    fetch: async (url, init) => {
      if (url === "/api/auth/config") {
        return new Response(JSON.stringify({ telemetry_enabled: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        })
      }
      if (init?.signal?.aborted) throw init.signal.reason
      if (url === "/api/timeout") throw timeout
      if (url === "/api/offline") throw offline
      return new Response(null, { status: 403 })
    },
  })
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { sendBeacon: (_url, blob) => { messages.push(blob.text()); return true } },
  })
  const rum = await loadRum("errors")
  await rum.initializeRum()
  controller.abort()
  await assert.rejects(fetch("/api/session/read", { signal: controller.signal }), { name: "AbortError" })
  await assert.rejects(fetch("/api/timeout"), { name: "TimeoutError" })
  await assert.rejects(fetch("/api/offline"), TypeError)
  assert.equal((await fetch("/api/forbidden")).status, 403)
  window.dispatchEvent(new Event("pagehide"))
  const errors = (await Promise.all(messages)).flatMap((body) => JSON.parse(body).events)
  assert.deepEqual(errors.map((event) => [event.error_type, event.status, event.route]), [
    ["network", 0, "/api"], ["network", 0, "/api"], ["http", 403, "/api"],
  ])
})
