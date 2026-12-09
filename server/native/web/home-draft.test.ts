import assert from "node:assert/strict"
import test from "node:test"
import {
  clearHomeDraft, decodeHomeDraft, emptyHomeDraft, homeDraftStorageKey, homeGraphKey,
  readHomeDraft, writeHomeDraft, type HomeDraft, type HomeDraftStorage,
} from "./home-draft"

function memoryStorage(): HomeDraftStorage & { map: Map<string, string> } {
  const map = new Map<string, string>()
  return {
    map,
    getItem: key => map.get(key) ?? null,
    setItem: (key, value) => { map.set(key, value) },
    removeItem: key => { map.delete(key) },
  }
}

test("home draft round-trips message text, visibility, goal mode, parameters and issue per user", () => {
  const storage = memoryStorage()
  const draft: HomeDraft = {
    text: "Check the deployment plan",
    goalMode: true,
    privateSession: true,
    parameters: { graphKey: "deploy:5", values: { env: "staging", retries: "0" } },
    youtrackIssue: { graphKey: "deploy:5", value: "DEMO-930" },
  }
  assert.equal(writeHomeDraft(storage, "user-a", draft), true)
  assert.deepEqual(readHomeDraft(storage, "user-a"), draft)
  // Another user on the same browser never sees user-a's draft.
  assert.equal(readHomeDraft(storage, "user-b"), null)
  assert.notEqual(homeDraftStorageKey("user-a"), homeDraftStorageKey("user-b"))
  assert.equal(homeGraphKey({ id: "deploy", revision: 5 }), "deploy:5")
})

test("clearing or writing an empty draft removes only that user's slot", () => {
  const storage = memoryStorage()
  storage.setItem("unrelated-key", "keep")
  writeHomeDraft(storage, "user-a", { ...emptyHomeDraft(), text: "Hello" })
  writeHomeDraft(storage, "user-b", { ...emptyHomeDraft(), text: "Other" })

  clearHomeDraft(storage, "user-a")
  assert.equal(readHomeDraft(storage, "user-a"), null)
  assert.equal(readHomeDraft(storage, "user-b")?.text, "Other")
  assert.equal(storage.getItem("unrelated-key"), "keep")

  writeHomeDraft(storage, "user-b", emptyHomeDraft())
  assert.equal(readHomeDraft(storage, "user-b"), null)
  assert.equal(storage.getItem("unrelated-key"), "keep")
})

test("corrupt or denied storage never throws and rejects invalid payloads", () => {
  const denied: HomeDraftStorage = {
    getItem: () => { throw new Error("denied") },
    setItem: () => { throw new Error("denied") },
    removeItem: () => { throw new Error("denied") },
  }
  assert.equal(readHomeDraft(denied, "user-a"), null)
  assert.equal(writeHomeDraft(denied, "user-a", { ...emptyHomeDraft(), text: "Hi" }), false)
  assert.doesNotThrow(() => clearHomeDraft(denied, "user-a"))

  assert.equal(decodeHomeDraft(null), null)
  assert.equal(decodeHomeDraft("{not json"), null)
  assert.equal(decodeHomeDraft(JSON.stringify({ version: 2, text: "x", goalMode: false, privateSession: null })), null)
  assert.equal(decodeHomeDraft(JSON.stringify({ version: 1, text: 123, goalMode: false, privateSession: null })), null)
  assert.equal(decodeHomeDraft(JSON.stringify({ version: 1, text: "ok", goalMode: false, privateSession: "yes" })), null)
})
