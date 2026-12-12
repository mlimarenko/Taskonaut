import assert from "node:assert/strict"
import test from "node:test"
import { remoteListSearchLimit, remoteListSearchTooLong } from "./product-list-search.ts"

test("the catalog search limit counts Unicode code points after trimming", () => {
  assert.equal(remoteListSearchLimit, 200)
  assert.equal(remoteListSearchTooLong(""), false)
  assert.equal(remoteListSearchTooLong("Я".repeat(200)), false)
  assert.equal(remoteListSearchTooLong("Я".repeat(201)), true)
  assert.equal(remoteListSearchTooLong(`  ${"Я".repeat(200)}  `), false)
  assert.equal(remoteListSearchTooLong(`  ${"Я".repeat(201)}  `), true)
})

test("an astral character is one code point, matching the server limit", () => {
  assert.equal(remoteListSearchTooLong("𝔜".repeat(200)), false)
  assert.equal(remoteListSearchTooLong("𝔜".repeat(201)), true)
})
