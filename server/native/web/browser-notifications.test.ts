import assert from "node:assert/strict"
import test from "node:test"
import {
  NOTIFICATIONS_STORAGE_KEY, notificationSupportState, notifyRunState, RunWatch, setNotificationsEnabled,
} from "./browser-notifications.ts"

test("admission while idle is not completion; a started run notifies only once", () => {
  const run = new RunWatch()
  const idle = { status: "idle", active_turn: null }
  run.admit("next")
  assert.deepEqual(run.observe(idle), [])
  assert.deepEqual(run.observe(idle, [{ id: "other", status: "completed" }, { id: "next", status: "queued" }]), [])
  assert.deepEqual(run.turnIds, ["next"])
  assert.deepEqual(run.observe({ status: "running", active_turn: "next" }), [])
  assert.deepEqual(run.turnIds, ["next"])
  assert.deepEqual(run.observe(idle), ["idle"])
  assert.deepEqual(run.observe(idle), [])
  assert.equal(run.watching, false)
})

test("a turn that ends between reads needs its own confirmed result", () => {
  for (const [status, outcome] of [["completed", "idle"], ["waiting", "waiting"], ["failed", "failed"], ["stopped", null]] as const) {
    const run = new RunWatch()
    run.admit("fast")
    assert.deepEqual(run.observe({ status: "idle", active_turn: null }, [{ id: "fast", status }]), outcome ? [outcome] : [])
    assert.equal(run.watching, false)
  }
})

test("a confirmed failure survives a stale running row and a switch to another turn", () => {
  for (const active_turn of ["first", "second"]) {
    const run = new RunWatch()
    run.admit("first")
    const row = { status: "running", active_turn }
    assert.deepEqual(run.observe(row, [{ id: "first", status: "failed" }], run.turnIds), ["failed"])
    assert.deepEqual(run.turnIds, active_turn === "first" ? [] : ["second"])
    assert.deepEqual(run.observe({ status: "running", active_turn: "second" }), [])
    assert.deepEqual(run.observe({ status: "idle", active_turn: null }, [{ id: "second", status: "completed" }], run.turnIds), ["idle"])
    assert.equal(run.watching, false)
  }
})

test("a partial conversation page does not retire queued turns, an exact missing result does", () => {
  const run = new RunWatch()
  run.admit("first")
  run.admit("second")
  const idle = { status: "idle", active_turn: null }
  assert.deepEqual(run.observe(idle, []), [])
  assert.deepEqual(run.turnIds, ["first", "second"])
  assert.deepEqual(run.observe(idle, [{ id: "second", status: "queued" }], run.turnIds), [])
  assert.deepEqual(run.turnIds, ["second"])
  assert.deepEqual(run.observe(idle, [{ id: "second", status: "waiting" }], run.turnIds), ["waiting"])
  assert.equal(run.watching, false)
})

class MemoryStorage {
  private items = new Map<string, string>()
  getItem(key: string) { return this.items.get(key) ?? null }
  setItem(key: string, value: string) { this.items.set(key, value) }
  removeItem(key: string) { this.items.delete(key) }
}

test("notifications require explicit opt-in and only fire when document is hidden", async () => {
  const store = new MemoryStorage()
  const sent: Array<{ title: string; options?: NotificationOptions }> = []
  class FakeNotification {
    static permission: NotificationPermission = "default"
    static async requestPermission(): Promise<NotificationPermission> {
      FakeNotification.permission = "granted"
      return "granted"
    }
    onclick: (() => void) | null = null
    constructor(title: string, options?: NotificationOptions) {
      sent.push({ title, options })
    }
    close() {}
  }

  const prevStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage")
  const prevNotification = Object.getOwnPropertyDescriptor(globalThis, "Notification")
  const prevDocument = Object.getOwnPropertyDescriptor(globalThis, "document")
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: store })
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: FakeNotification })
  Object.defineProperty(globalThis, "document", { configurable: true, value: { hidden: true } })

  try {
    assert.equal(notificationSupportState(), "disabled")
    assert.equal(notifyRunState({ title: "T", body: "B", sessionId: "s1", tag: "t1" }), false)

    const next = await setNotificationsEnabled(true)
    assert.deepEqual(next, { state: "enabled" })
    assert.equal(store.getItem(NOTIFICATIONS_STORAGE_KEY), "1")
    assert.equal(notifyRunState({ title: "Waiting", body: "Chat 1", sessionId: "s1", tag: "t1" }), true)
    assert.equal(sent.length, 1)
    assert.equal(sent[0]?.title, "Waiting")

    Object.defineProperty(globalThis, "document", { configurable: true, value: { hidden: false } })
    assert.equal(notifyRunState({ title: "Visible", body: "Chat 1", sessionId: "s1", tag: "t2" }), false)
    assert.equal(sent.length, 1)

    const off = await setNotificationsEnabled(false)
    assert.deepEqual(off, { state: "disabled" })
    assert.equal(store.getItem(NOTIFICATIONS_STORAGE_KEY), null)

    FakeNotification.permission = "default"
    const request = new AbortController()
    const pending = setNotificationsEnabled(true, request.signal)
    request.abort()
    assert.deepEqual(await pending, { state: "disabled" })
    assert.equal(store.getItem(NOTIFICATIONS_STORAGE_KEY), null)
    FakeNotification.permission = "default"
    FakeNotification.requestPermission = async () => "default" as const
    assert.deepEqual(await setNotificationsEnabled(true), { state: "disabled", error: "permission" })
    assert.equal(store.getItem(NOTIFICATIONS_STORAGE_KEY), null)
    FakeNotification.requestPermission = async () => { throw Error() }
    assert.deepEqual(await setNotificationsEnabled(true), { state: "disabled", error: "permission" })
    assert.equal(store.getItem(NOTIFICATIONS_STORAGE_KEY), null)
  } finally {
    if (prevStorage) Object.defineProperty(globalThis, "localStorage", prevStorage)
    else delete (globalThis as { localStorage?: unknown }).localStorage
    if (prevNotification) Object.defineProperty(globalThis, "Notification", prevNotification)
    else delete (globalThis as { Notification?: unknown }).Notification
    if (prevDocument) Object.defineProperty(globalThis, "document", prevDocument)
    else delete (globalThis as { document?: unknown }).document
  }
})

test("storage failures preserve the confirmed preference and fail closed on unreadable storage", async () => {
  const store = new MemoryStorage()
  let failure: "read" | "write" | "remove" | "noop" | null = null
  const wrapped = {
    getItem(key: string) { if (failure === "read") throw Error(); return store.getItem(key) },
    setItem(key: string, value: string) {
      if (failure === "write") throw Error()
      if (failure !== "noop") store.setItem(key, value)
    },
    removeItem(key: string) { if (failure === "remove") throw Error(); store.removeItem(key) },
  }
  let sent = 0
  class FakeNotification {
    static permission: NotificationPermission = "granted"
    constructor() { sent++ }
  }
  const storageDescriptor = Object.getOwnPropertyDescriptor(globalThis, "localStorage")
  const notificationDescriptor = Object.getOwnPropertyDescriptor(globalThis, "Notification")
  const documentDescriptor = Object.getOwnPropertyDescriptor(globalThis, "document")
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: wrapped })
  Object.defineProperty(globalThis, "Notification", { configurable: true, value: FakeNotification })
  Object.defineProperty(globalThis, "document", { configurable: true, value: { hidden: true } })
  try {
    failure = "write"
    assert.deepEqual(await setNotificationsEnabled(true), { state: "disabled", error: "enable" })
    failure = "noop"
    assert.deepEqual(await setNotificationsEnabled(true), { state: "disabled", error: "enable" })
    failure = "read"
    assert.deepEqual(await setNotificationsEnabled(true), { state: "storage-error", error: "enable" })
    assert.equal(store.getItem(NOTIFICATIONS_STORAGE_KEY), "1")
    failure = null
    assert.equal(notificationSupportState(), "enabled")
    failure = "remove"
    assert.deepEqual(await setNotificationsEnabled(false), { state: "enabled", error: "disable" })
    failure = "read"
    assert.equal(notificationSupportState(), "storage-error")
    assert.equal(notifyRunState({ title: "T", body: "B", sessionId: "", tag: "t" }), false)
    assert.equal(sent, 0)
    failure = null
    assert.deepEqual(await setNotificationsEnabled(false), { state: "disabled" })
    Object.defineProperty(globalThis, "localStorage", { configurable: true, get() { throw Error() } })
    assert.equal(notificationSupportState(), "storage-error")
    assert.deepEqual(await setNotificationsEnabled(true), { state: "storage-error", error: "enable" })
  } finally {
    if (storageDescriptor) Object.defineProperty(globalThis, "localStorage", storageDescriptor)
    else delete (globalThis as { localStorage?: unknown }).localStorage
    if (notificationDescriptor) Object.defineProperty(globalThis, "Notification", notificationDescriptor)
    else delete (globalThis as { Notification?: unknown }).Notification
    if (documentDescriptor) Object.defineProperty(globalThis, "document", documentDescriptor)
    else delete (globalThis as { document?: unknown }).document
  }
})
