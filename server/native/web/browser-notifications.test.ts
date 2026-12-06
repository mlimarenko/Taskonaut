import assert from "node:assert/strict"
import test from "node:test"
import {
  NOTIFICATIONS_STORAGE_KEY, notificationSupportState, notifyRunState, setNotificationsEnabled,
} from "./browser-notifications.ts"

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
    assert.equal(next, "enabled")
    assert.equal(store.getItem(NOTIFICATIONS_STORAGE_KEY), "1")
    assert.equal(notifyRunState({ title: "Waiting", body: "Chat 1", sessionId: "s1", tag: "t1" }), true)
    assert.equal(sent.length, 1)
    assert.equal(sent[0]?.title, "Waiting")

    Object.defineProperty(globalThis, "document", { configurable: true, value: { hidden: false } })
    assert.equal(notifyRunState({ title: "Visible", body: "Chat 1", sessionId: "s1", tag: "t2" }), false)
    assert.equal(sent.length, 1)

    const off = await setNotificationsEnabled(false)
    assert.equal(off, "disabled")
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
