import assert from "node:assert/strict"
import test from "node:test"
import {
  carryConnectionChoice, connectionChoiceChanged, connectionChoiceChosen,
  connectionTriggerKind, seedConnectionChoice,
} from "./task-connections-state.ts"

test("a connection control distinguishes no selection from no availability", () => {
  assert.equal(connectionTriggerKind({ loading: false, failed: false, available: true, selected: 0 }), "none-selected")
  assert.equal(connectionTriggerKind({ loading: false, failed: false, available: false, selected: 0 }), "none-available")
  assert.equal(connectionTriggerKind({ loading: false, failed: false, available: true, selected: 2 }), "selected")
  assert.equal(connectionTriggerKind({ loading: true, failed: false, available: false, selected: 0 }), "loading")
  assert.equal(connectionTriggerKind({ loading: false, failed: true, available: false, selected: 0 }), "failed")
})

test("the first catalog answer seeds the explicit defaults once", () => {
  const choice = seedConnectionChoice(null, "actor-a:shared", ["conn-a", "conn-a", "conn-b"])
  assert.deepEqual(choice, { scope: "actor-a:shared", ids: ["conn-a", "conn-b"] })
  assert.equal(connectionChoiceChosen(choice, "actor-a:shared"), true)
  assert.equal(connectionChoiceChanged(choice, "actor-a:shared"), false)
})

test("a catalog with no defaults starts on an explicit empty answer", () => {
  assert.deepEqual(seedConnectionChoice(null, "actor-a:shared", []), { scope: "actor-a:shared", ids: [] })
})

test("a catalog refresh keeps the answer and never adds a new grant", () => {
  const first = seedConnectionChoice(null, "actor-a:shared", ["conn-a"])
  const refreshed = seedConnectionChoice(first, "actor-a:shared", ["conn-a", "conn-b"])
  assert.equal(refreshed, first, "a refresh must not replace the answer")
  assert.deepEqual(refreshed?.ids, ["conn-a"], "a later grant is not added automatically")
})

test("a real context change invalidates the answer and requests review", () => {
  const chosen = seedConnectionChoice(null, "actor-a:shared", ["conn-a"])
  const review = carryConnectionChoice(chosen, "actor-a:private")
  assert.deepEqual(review, { scope: null, ids: ["conn-a"] })
  assert.equal(connectionChoiceChosen(review, "actor-a:private"), false)
  assert.equal(connectionChoiceChanged(review, "actor-a:private"), true)
  assert.equal(carryConnectionChoice(review, "actor-a:shared"), review, "returning to the old context does not resurrect the choice")
})

test("a cross-actor switch never carries a choice", () => {
  const chosen = seedConnectionChoice(null, "actor-a:shared", ["conn-a"])
  const review = carryConnectionChoice(chosen, "actor-b:shared")
  assert.equal(review?.scope, null)
  assert.equal(connectionChoiceChanged(review, "actor-b:shared"), true)
})

test("a strict-mode effect rerun keeps the first answer", () => {
  const scope = "actor-a:shared"
  const seeded = seedConnectionChoice(carryConnectionChoice(null, scope), scope, ["conn-a"])
  const rerun = seedConnectionChoice(carryConnectionChoice(seeded, scope), scope, ["conn-b"])
  assert.equal(rerun, seeded)
  assert.deepEqual(rerun?.ids, ["conn-a"])
  assert.equal(connectionChoiceChanged(rerun, scope), false)
})

test("an empty catalog without defaults continues without connections", () => {
  const choice = seedConnectionChoice(null, "actor-a:shared", [])
  assert.deepEqual(choice, { scope: "actor-a:shared", ids: [] })
  assert.equal(connectionChoiceChosen(choice, "actor-a:shared"), true)
  assert.equal(connectionChoiceChanged(choice, "actor-a:shared"), false)
})

test("an empty catalog preserves a previous selection until explicitly cleared", () => {
  const scope = "actor-a:shared"
  const selected = seedConnectionChoice(null, scope, ["conn-a"])
  const unavailable = seedConnectionChoice(selected, scope, [])
  assert.deepEqual(unavailable, { scope, ids: ["conn-a"] })
  const cleared = { scope, ids: [] }
  assert.deepEqual(seedConnectionChoice(cleared, scope, []), cleared)
  assert.deepEqual(seedConnectionChoice(null, scope, ["conn-a"]), selected, "saved defaults remain selected even when unavailable")
})

test("a pending review is never reseeded by a catalog answer", () => {
  const review = carryConnectionChoice(seedConnectionChoice(null, "actor-a:shared", ["conn-a"]), "actor-a:private")
  assert.equal(seedConnectionChoice(review, "actor-a:private", ["conn-a"]), review)
  assert.equal(connectionChoiceChanged(review, "actor-a:private"), true)
})
