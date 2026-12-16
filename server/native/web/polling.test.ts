import assert from "node:assert/strict"
import test from "node:test"
import { ApiError, resetAuthority, send, setAuthority } from "./api"
import { definitiveReadDenial } from "./conversation-read-state"
import { pollPullRequestStatuses, pollVisible } from "./polling"

test("only an opted-in reader continues while hidden and checks again before each read", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const previous = globalThis.document
  const document = Object.assign(new EventTarget(), { hidden: false })
  Object.assign(globalThis, { document })
  const settle = () => new Promise<void>(resolve => setImmediate(resolve))
  const reads: AbortSignal[] = []
  let allowed = true, foreground = 0
  const unexpected = (reason: unknown) => { throw reason }
  const stop = pollVisible(async signal => { reads.push(signal) }, () => 4000, unexpected, { whileHidden: () => allowed })
  const stopOther = pollVisible(async () => { foreground++ }, () => 4000, unexpected)
  try {
    document.hidden = true
    document.dispatchEvent(new Event("visibilitychange"))
    await settle()
    assert.ok(reads[0].aborted)
    assert.equal(reads.length, 2)
    t.mock.timers.tick(4000)
    await settle()
    assert.equal(reads.length, 3)
    allowed = false
    t.mock.timers.tick(4000)
    await settle()
    assert.equal(reads.length, 3)
    assert.equal(foreground, 1)
    document.hidden = false
    document.dispatchEvent(new Event("visibilitychange"))
    await settle()
    assert.equal(reads.length, 4)
    assert.equal(foreground, 2)
  } finally {
    stop()
    stopOther()
    Object.assign(globalThis, { document: previous })
  }
})

test("PR polling pauses on an unrecovered denial and resumes on a proven rotation", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const previousWindow = globalThis.window, previousDocument = globalThis.document, previousFetch = globalThis.fetch
  const window = new EventTarget(), document = Object.assign(new EventTarget(), { hidden: false })
  Object.assign(globalThis, { window, document })
  let requests = 0, clears = 0, accepted = "old", deny = true
  setAuthority({ csrf: "old", user: { id: "actor", role: "member", individual: true } })
  globalThis.fetch = async (input, init) => {
    if (input === "/api/me") return Response.json({ csrf: accepted, user: { id: "actor", role: "member", individual: true } })
    requests++
    return Response.json({}, { status: deny || new Headers(init?.headers).get("X-Taskonaut-CSRF") !== accepted ? 403 : 200 })
  }
  const settle = () => new Promise<void>(resolve => setImmediate(resolve))
  const stop = pollPullRequestStatuses(signal => send("/api/pull-requests/statuses", { method: "POST", signal }), () => { clears++ })
  try {
    await settle()
    assert.equal(requests, 1)
    assert.equal(clears, 1)
    t.mock.timers.tick(60000)
    document.dispatchEvent(new Event("visibilitychange"))
    await settle()
    assert.equal(requests, 1)

    accepted = "rotated"
    await assert.rejects(send("/api/other", { method: "POST" }), (error: unknown) => error instanceof ApiError && error.sessionRefreshed)
    assert.equal(requests, 2, "the failed request is not replayed")
    deny = false
    t.mock.timers.tick(19999)
    assert.equal(requests, 2)
    t.mock.timers.tick(1)
    await settle()
    assert.equal(requests, 3)
    t.mock.timers.tick(20000)
    await settle()
    assert.equal(requests, 4)
  } finally {
    stop()
    resetAuthority()
    Object.assign(globalThis, { window: previousWindow, document: previousDocument, fetch: previousFetch })
  }
})

test("refreshed denials clear state while transient failures preserve it; obsolete responses cannot clear", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const previousWindow = globalThis.window, previousDocument = globalThis.document
  const window = new EventTarget(), document = Object.assign(new EventTarget(), { hidden: false })
  Object.assign(globalThis, { window, document })
  let requests = 0, clears = 0, statuses = ["previous"], failures = 0, delays = 0
  let rejectLate: (reason: unknown) => void = () => {}
  const refreshed = new ApiError("", 403)
  refreshed.sessionRefreshed = true
  const stop = pollPullRequestStatuses(() => {
    requests++
    if (requests === 1) return Promise.reject(refreshed)
    if (requests === 2) return Promise.reject(new ApiError("", 503))
    return new Promise((_, reject) => { rejectLate = reject })
  }, () => { clears++; statuses = [] }, {
    delay: (base: number) => { delays++; return base },
    onError: reason => { failures++; if (reason instanceof ApiError && reason.status === 403) assert.equal(reason.sessionRefreshed, true) },
  })
  const settle = () => new Promise<void>(resolve => setImmediate(resolve))
  try {
    await settle()
    assert.equal(clears, 1)
    assert.deepEqual(statuses, [])
    assert.equal(failures, 1)
    t.mock.timers.tick(19999); await settle()
    assert.equal(requests, 1)
    t.mock.timers.tick(1); await settle()
    assert.equal(clears, 1)
    assert.equal(failures, 2)
    assert.deepEqual(statuses, [], "a transient status read does not clear again or replay a write")
    assert.ok(delays >= 2, "the caller's bounded delay drives every next poll")
    t.mock.timers.tick(20000); await settle()
    assert.equal(requests, 3)
    stop()
    const stopNextContext = pollPullRequestStatuses(async () => { requests++; statuses = ["current"] }, () => { clears++; statuses = [] })
    await settle()
    rejectLate(new ApiError("", 403))
    await settle()
    assert.equal(requests, 4)
    assert.equal(clears, 1)
    assert.deepEqual(statuses, ["current"])
    stopNextContext()
  } finally {
    stop()
    Object.assign(globalThis, { window: previousWindow, document: previousDocument })
  }
})

test("PR polling keeps loaded rows on a network failure and clears on a permission denial", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const previousWindow = globalThis.window, previousDocument = globalThis.document
  const window = new EventTarget(), document = Object.assign(new EventTarget(), { hidden: false })
  Object.assign(globalThis, { window, document })
  let requests = 0, clears = 0, statuses = ["loaded"]
  const stop = pollPullRequestStatuses(() => {
    requests++
    if (requests === 1) return Promise.reject(new ApiError("", 0, "network"))
    return Promise.reject(new ApiError("", 404))
  }, () => { clears++; statuses = [] })
  const settle = () => new Promise<void>(resolve => setImmediate(resolve))
  try {
    await settle()
    assert.equal(requests, 1)
    assert.equal(clears, 0)
    assert.deepEqual(statuses, ["loaded"])
    t.mock.timers.tick(19999); await settle()
    assert.equal(requests, 1)
    t.mock.timers.tick(1); await settle()
    assert.equal(requests, 2)
    assert.equal(clears, 1)
    assert.deepEqual(statuses, [])
  } finally {
    stop()
    Object.assign(globalThis, { window: previousWindow, document: previousDocument })
  }
})

test("a denied conversation stays quiet across ticks and visibility changes until an explicit retry", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const previousWindow = globalThis.window, previousDocument = globalThis.document
  const window = new EventTarget(), document = Object.assign(new EventTarget(), { hidden: false })
  Object.assign(globalThis, { window, document })
  let requests = 0, failure: unknown = new ApiError("", 404)
  const read = () => {
    requests++
    return failure ? Promise.reject(failure) : Promise.resolve()
  }
  const onError = (reason: unknown) => { if (definitiveReadDenial(reason)) return false }
  const settle = () => new Promise<void>(resolve => setImmediate(resolve))
  const denied = pollVisible(read, () => 1500, onError)
  try {
    await settle()
    assert.equal(requests, 1)
    t.mock.timers.tick(60000); await settle()
    assert.equal(requests, 1)
    document.hidden = true; document.dispatchEvent(new Event("visibilitychange"))
    document.hidden = false; document.dispatchEvent(new Event("visibilitychange"))
    await settle()
    assert.equal(requests, 1, "showing the page does not resurrect a denied read")
    denied()
    // A transient failure keeps the cadence.
    failure = new ApiError("", 503)
    const transient = pollVisible(read, () => 1500, onError)
    await settle(); assert.equal(requests, 2)
    t.mock.timers.tick(1500); await settle(); assert.equal(requests, 3)
    transient()
    // An explicit retry issues one read and resumes normal polling on success.
    failure = undefined
    const retried = pollVisible(read, () => 1500, onError)
    await settle(); assert.equal(requests, 4)
    t.mock.timers.tick(1500); await settle(); assert.equal(requests, 5)
    retried()
  } finally {
    denied()
    Object.assign(globalThis, { window: previousWindow, document: previousDocument })
  }
})
