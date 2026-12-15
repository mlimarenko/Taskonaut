import assert from "node:assert/strict"
import { readFile } from "node:fs/promises"
import test from "node:test"
import ts from "typescript"

test("diagnostics stop on a failed opt-out and require a confirmed grant without Do Not Track", async t => {
  const originalFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = originalFetch })
  const window = new EventTarget()
  const messages = []
  window.setInterval = () => 0
  let saved = null, failure = "read"
  Object.assign(globalThis, {
    window, document: new EventTarget(), location: { pathname: "/" },
    performance: { now: () => 10, getEntriesByType: () => [] }, PerformanceObserver: undefined,
    localStorage: {
      getItem() {
        if (failure === "read") throw Error("unavailable")
        return saved
      },
      setItem(_key, value) {
        if (failure === "write") throw Error("unavailable")
        if (failure !== "noop") saved = value
        if (failure === "after-write") failure = "read"
      },
    },
  })
  Object.defineProperty(globalThis, "navigator", {
    configurable: true, value: { sendBeacon: (_url, blob) => { messages.push(blob.text()); return true } },
  })
  const source = await readFile(new URL("./rum.ts", import.meta.url), "utf8")
  const js = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } }).outputText
  const rum = await import(`data:text/javascript;base64,${Buffer.from(js).toString("base64")}#storage`)
  const flush = () => window.dispatchEvent(new Event("pagehide"))
  const changed = (key = "taskonaut.rum.consent") => window.dispatchEvent(Object.assign(new Event("storage"), { key, newValue: saved }))
  const states = []
  rum.initializeRum()
  assert.equal(rum.rumPreference(), "read-error")
  const unsubscribe = rum.subscribeRum(() => states.push(rum.rumPreference()))
  failure = ""
  rum.refreshRum()
  for (failure of ["write", "noop", "after-write"]) {
    rum.setRumConsent("granted")
    assert.equal(rum.rumPreference(), "enable-error")
    rum.recordBrowserError()
    flush()
  }
  assert.deepEqual(messages, [])
  failure = ""
  rum.setRumConsent("granted")
  assert.equal(rum.rumPreference(), "granted")
  rum.recordBrowserError()
  failure = "write"
  rum.setRumConsent("denied")
  assert.equal(saved, "granted")
  changed("unrelated")
  changed() // A notification about the earlier grant can arrive after this tab stopped.
  window.dispatchEvent(new Event("focus"))
  assert.equal(rum.rumPreference(), "disable-error")
  rum.recordBrowserError()
  flush()
  assert.deepEqual(messages, [])
  failure = ""
  rum.setRumConsent("denied")
  assert.equal(saved, "denied")
  navigator.doNotTrack = "1"
  rum.setRumConsent("granted")
  assert.equal(saved, "denied")
  saved = "granted"
  changed()
  assert.equal(rum.rumPreference(), "blocked")
  rum.recordBrowserError()
  flush()
  assert.deepEqual(messages, [])
  navigator.doNotTrack = "0"
  document.dispatchEvent(new Event("visibilitychange"))
  rum.recordBrowserError()
  flush()
  assert.equal(messages.length, 1)
  assert.deepEqual(JSON.parse(await messages[0]).events.map(e => e.type), ["error"])
  failure = "read"
  rum.recordBrowserError()
  assert.equal(rum.rumPreference(), "read-error")
  failure = ""
  saved = null
  changed(null)
  assert.equal(rum.rumPreference(), "denied")
  unsubscribe()
  const count = states.length
  rum.setRumConsent("granted")
  assert.equal(states.length, count)
  assert.ok(states.includes("disable-error"))
})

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
  const delayed = Promise.withResolvers()
  let decision = "granted"
  const originalFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = originalFetch })
  Object.assign(globalThis, {
    window,
    document: new EventTarget(),
    location: { pathname: "/", href: "https://taskonaut.example/", origin: "https://taskonaut.example" },
    localStorage: { getItem: () => decision, setItem: (_key, value) => { decision = value } },
    performance: { now: () => 10, getEntriesByType: () => [] },
    PerformanceObserver: undefined,
    fetch: async (url, init) => {
      if (init?.signal?.aborted) throw init.signal.reason
      if (url === "/api/delayed") return delayed.promise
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
  const earlier = fetch("/api/delayed")
  rum.setRumConsent("denied")
  const denied = fetch("/api/delayed")
  rum.setRumConsent("granted")
  delayed.resolve(new Response(null, { status: 503 }))
  await Promise.all([earlier, denied])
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
