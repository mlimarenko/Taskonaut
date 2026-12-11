import assert from "node:assert/strict"
import { readFile } from "node:fs/promises"
import test from "node:test"
import ts from "typescript"

test("vitals exclude denied and delayed entries after consent is renewed", async () => {
  let now = 10
  const callbacks = new Map()
  const messages = []
  const store = new Map()
  const window = new EventTarget()
  window.setInterval = () => 0
  window.setTimeout = setTimeout
  Object.assign(globalThis, {
    window,
    document: new EventTarget(),
    location: { pathname: "/" },
    localStorage: {
      getItem: (key) => store.get(key) ?? null,
      setItem: (key, value) => store.set(key, value),
    },
    performance: { now: () => now, getEntriesByType: () => [] },
    PerformanceObserver: class {
      constructor(callback) { this.callback = callback }
      observe({ type }) { callbacks.set(type, this.callback) }
    },
  })
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { sendBeacon: (_url, blob) => { messages.push(blob.text()); return true } },
  })
  const source = await readFile(new URL("./rum.ts", import.meta.url), "utf8")
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
  const rum = await import(`data:text/javascript;base64,${Buffer.from(js).toString("base64")}`)
  const emit = (entries) => callbacks.get("event")({ getEntries: () => entries })

  rum.initializeRum()
  assert.equal(callbacks.size, 0)
  rum.setRumConsent("granted")
  assert.equal(callbacks.size, 4)
  now = 20
  rum.setRumConsent("denied")
  now = 30
  emit([{ startTime: now, duration: 512 }])
  now = 40
  rum.setRumConsent("granted")
  now = 50
  emit([{ startTime: 35, duration: 900 }, { startTime: now, duration: 112 }])
  window.dispatchEvent(new Event("pagehide"))
  const events = (await Promise.all(messages)).flatMap((body) => JSON.parse(body).events)
  assert.deepEqual(events.filter((event) => event.metric === "INP").map((event) => event.value), [112])
  assert.equal(callbacks.size, 4)
})

test("buffered navigation and paint require consent at initial initialization", async () => {
  const source = await readFile(new URL("./rum.ts", import.meta.url), "utf8")
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
  for (const scenario of ["pregranted", "later-grant", "setter-before-init", "regrant"]) {
    let now = 100
    const callbacks = new Map()
    const messages = []
    const store = new Map(scenario === "pregranted" || scenario === "regrant" ? [["taskonaut.rum.consent", "granted"]] : [])
    const window = new EventTarget()
    window.setInterval = () => 0
    window.setTimeout = setTimeout
    Object.assign(globalThis, {
      window,
      document: new EventTarget(),
      location: { pathname: "/" },
      localStorage: { getItem: (key) => store.get(key) ?? null, setItem: (key, value) => store.set(key, value) },
      performance: { now: () => now, getEntriesByType: () => [{ startTime: 0, responseStart: 80 }] },
      PerformanceObserver: class {
        constructor(callback) { this.callback = callback }
        observe({ type }) { callbacks.set(type, this.callback) }
      },
    })
    Object.defineProperty(globalThis, "navigator", {
      configurable: true,
      value: { sendBeacon: (_url, blob) => { messages.push(blob.text()); return true } },
    })
    const rum = await import(`data:text/javascript;base64,${Buffer.from(js).toString("base64")}#${scenario}`)
    if (scenario === "setter-before-init") rum.setRumConsent("granted")
    rum.initializeRum()
    if (scenario === "later-grant") rum.setRumConsent("granted")
    if (scenario === "regrant") {
      rum.setRumConsent("denied")
      now = 200
      rum.setRumConsent("granted")
    }
    callbacks.get("paint")({ getEntries: () => [
      { name: "first-contentful-paint", startTime: 0 },
      { name: "first-contentful-paint", startTime: now },
    ] })
    callbacks.get("largest-contentful-paint")({ getEntries: () => [{ startTime: 50 }] })
    window.dispatchEvent(new Event("pagehide"))
    const events = (await Promise.all(messages)).flatMap((body) => JSON.parse(body).events)
    const metrics = events.filter((event) => event.type === "vital").map((event) => [event.metric, event.value])
    assert.deepEqual(metrics, scenario === "pregranted" ? [["TTFB", 80], ["FCP", 0], ["LCP", 50]] : [], scenario)
  }
})

test("superseded reads are not network errors, but timeouts and HTTP refusals are reported", async (t) => {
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
    localStorage: { getItem: () => "granted" },
    performance: { now: () => 10, getEntriesByType: () => [] },
    PerformanceObserver: undefined,
    fetch: async (url, init) => {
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
  const source = await readFile(new URL("./rum.ts", import.meta.url), "utf8")
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
  const rum = await import(`data:text/javascript;base64,${Buffer.from(js).toString("base64")}#navigation`)
  rum.initializeRum()
  controller.abort()
  await assert.rejects(fetch("/api/session/read", { signal: controller.signal }), { name: "AbortError" })
  await assert.rejects(fetch("/api/timeout"), { name: "TimeoutError" })
  await assert.rejects(fetch("/api/offline"), TypeError)
  assert.equal((await fetch("/api/forbidden")).status, 403)
  window.dispatchEvent(new Event("pagehide"))
  const errors = (await Promise.all(messages)).flatMap(body => JSON.parse(body).events)
    .filter(event => event.type === "error")
  assert.deepEqual(errors.map(event => [event.error_type, event.status, event.route]), [
    ["network", 0, "/api"], ["network", 0, "/api"], ["http", 403, "/api"],
  ])
})
