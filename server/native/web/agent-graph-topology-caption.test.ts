import assert from "node:assert/strict"
import test from "node:test"
import { abbreviateLabel, transitionCaption } from "./agent-graph-topology-caption.ts"

test("a route that ends the run names every outcome that leads there", () => {
  const caption = transitionCaption(["timeout", "unavailable"], "Конец")
  assert.equal(caption.text, "timeout, unavailable → Конец")
  assert.equal(caption.description, "timeout, unavailable → Конец")
  assert.doesNotMatch(caption.text, /\+\d/)
})

test("a single continuing outcome keeps the arrow as the destination", () => {
  assert.deepEqual(transitionCaption(["satisfied"], null), { text: "satisfied", description: "satisfied" })
  assert.deepEqual(transitionCaption(["done"], "Конец"), { text: "done → Конец", description: "done → Конец" })
})

test("several outcomes sharing one next block name that block once", () => {
  const caption = transitionCaption(["approved", "skipped"], "Подготовить вывод")
  assert.equal(caption.text, "approved, skipped → Подготовить вывод")
})

test("a long authored outcome stays identifiable in the canvas and exact in the accessible name", () => {
  const long = "timeout-after-review-window-expired"
  const caption = transitionCaption([long], null)
  assert.equal(caption.text, abbreviateLabel(long))
  assert.ok(caption.text.endsWith("…"))
  assert.equal(caption.description, long)
  assert.equal(abbreviateLabel("  short  "), "short")
})

test("an empty route renders no stray separator", () => {
  assert.deepEqual(transitionCaption([], "Конец"), { text: "Конец", description: "Конец" })
  assert.deepEqual(transitionCaption(["  "], null), { text: "", description: "" })
})
