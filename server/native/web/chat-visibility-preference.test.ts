import assert from "node:assert/strict"
import test from "node:test"
import { readChatVisibility, rememberChatVisibility } from "./chat-visibility-preference"

function withStorage<T>(storage: Pick<Storage, "getItem" | "setItem" | "removeItem"> | undefined, run: () => T): T {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "localStorage")
  try {
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage })
    return run()
  } finally {
    if (previous) Object.defineProperty(globalThis, "localStorage", previous)
    else delete (globalThis as { localStorage?: unknown }).localStorage
  }
}

function memoryStorage() {
  const map = new Map<string, string>()
  return {
    map,
    getItem: (key: string) => map.get(key) ?? null,
    setItem: (key: string, value: string) => { map.set(key, value) },
    removeItem: (key: string) => { map.delete(key) },
  }
}

test("visibility is stored as the exact mode in one key per user", () => {
  const storage = memoryStorage()
  withStorage(storage, () => {
    storage.map.set("taskonaut:unrelated", "keep")
    assert.equal(rememberChatVisibility("user-a", "private"), true)
    assert.equal(storage.map.get("taskonaut:chat-visibility:user-a"), "private")
    assert.equal(readChatVisibility("user-a"), "private")
    assert.equal(readChatVisibility("user-b"), null)
    assert.equal(storage.map.get("taskonaut:unrelated"), "keep")

    assert.equal(rememberChatVisibility("user-a", "shared"), true)
    assert.equal(storage.map.get("taskonaut:chat-visibility:user-a"), "shared")
    assert.equal(readChatVisibility("user-a"), "shared")
    assert.equal(readChatVisibility("user-b"), null)
  })
})

test("only private or shared values are read; denied storage never throws", () => {
  const storage = memoryStorage()
  storage.map.set("taskonaut:chat-visibility:user-a", "workspace")
  withStorage(storage, () => {
    assert.equal(readChatVisibility("user-a"), null)
    assert.equal(rememberChatVisibility("", "private"), false)
    assert.equal(readChatVisibility("user-b"), null)
    storage.map.set("taskonaut:chat-visibility:user-b", "private")
    assert.equal(readChatVisibility("user-b"), "private")
  })

  const denied = {
    getItem: () => { throw new Error("denied") },
    setItem: () => { throw new Error("denied") },
    removeItem: () => { throw new Error("denied") },
  }
  withStorage(denied, () => {
    assert.equal(readChatVisibility("user-a"), null)
    assert.equal(rememberChatVisibility("user-a", "private"), false)
  })
  withStorage(undefined, () => {
    assert.equal(readChatVisibility("user-a"), null)
    assert.equal(rememberChatVisibility("user-a", "private"), false)
  })

  const unwritable = {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
  }
  withStorage(unwritable, () => {
    assert.equal(rememberChatVisibility("user-a", "private"), false)
  })
})
