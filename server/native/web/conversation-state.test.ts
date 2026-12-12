import assert from "node:assert/strict"
import test from "node:test"
import { appendReceipt, trailingCorrection, waitsBehindActive } from "./conversation-state.ts"

function turn(id: string, status: string, mode = "when_idle") {
  return { id, status, mode }
}

test("a replayed receipt does not duplicate or replace a saved input for the same turn", () => {
  const saved = { id: 8, turn_id: "one", role: "user", author_id: "actor", content: "updated", sent_as_goal: true } as const
  const history = [saved]
  const receipt = { ...saved, id: -1, content: "original" }
  assert.equal(appendReceipt(history, receipt), history)
  const next = { ...receipt, turn_id: "two" }
  assert.deepEqual(appendReceipt(history, next), [saved, next])
})

test("a queued message leaves the queue only after confirmed promotion", () => {
  const active = turn("active", "running")
  assert.equal(waitsBehindActive(turn("queued", "queued"), active), true)
  assert.equal(waitsBehindActive(turn("queued", "steering"), active), false)
  assert.equal(waitsBehindActive(turn("queued", "queued", "asap"), active), false)
  assert.equal(waitsBehindActive(turn("queued", "queued", "asap"), turn("active", "waiting")), true)
  assert.equal(waitsBehindActive(turn("queued", "queued"), undefined), false)
})

test("follow the last displayed correction only while it belongs to the active run", () => {
  const last = { id: 2, turn_id: "older", role: "user" } as const
  const turns = ["older", "newer"].map(id => ({ id, parent_turn: "active", status: "steering" }))
  assert.equal(trailingCorrection(last, turns, "active"), 2)
  assert.equal(trailingCorrection(last, turns, "next"), undefined)
  assert.equal(trailingCorrection(last, turns), undefined)
  assert.equal(trailingCorrection({ ...last, role: "assistant" }, turns, "active"), undefined)
  assert.equal(trailingCorrection(last, [{ ...turns[0], status: "included" }], "active"), undefined)
})
