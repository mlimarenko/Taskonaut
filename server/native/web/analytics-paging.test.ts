import assert from "node:assert/strict"
import test from "node:test"
import { availableOffset, pageBounds } from "./analytics-paging.ts"

test("charge pages follow the server limit and total independently", () => {
  assert.deepEqual(pageBounds(0, 50, 120, 50), { start: 1, end: 50, previous: false, next: true })
  assert.deepEqual(pageBounds(50, 50, 120, 50), { start: 51, end: 100, previous: true, next: true })
  assert.deepEqual(pageBounds(100, 50, 120, 20), { start: 101, end: 120, previous: true, next: false })
})

test("an empty registry has no page controls", () => {
  assert.deepEqual(pageBounds(0, 50, 0, 0), { start: 0, end: 0, previous: false, next: false })
})

test("an out-of-range page never claims it is showing a row", () => {
  assert.deepEqual(pageBounds(50, 50, 50, 0), { start: 0, end: 0, previous: true, next: false })
})

test("a shrunken registry moves to an available page", () => {
  assert.equal(availableOffset(50, 50, 50), 0)
  assert.equal(availableOffset(50, 50, 120), 50)
  assert.equal(availableOffset(100, 50, 120), 100)
  assert.equal(availableOffset(150, 50, 120), 100)
  assert.equal(availableOffset(50, 50, 0), 0)
})
