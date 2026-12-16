import assert from "node:assert/strict"
import test from "node:test"
import { ApiError } from "./api"
import { readResource } from "./settings-state"

test("a dropped catalog request recovers without repeating a successful read", async () => {
  const { signal } = new AbortController()
  let attempts = 0
  const names = await readResource(signal, async () => {
    if (++attempts === 1) throw new ApiError("", 0, "network")
    return ["orders.get"]
  })
  assert.deepEqual(names, ["orders.get"])
  assert.equal(attempts, 2)
})

test("reads retry transient failures only once and never retry access denials", async () => {
  await Promise.all([403, 429, 502].map(async status => {
    let attempts = 0
    const failure = new ApiError("", status)
    await assert.rejects(readResource(new AbortController().signal, async () => {
      attempts++
      throw failure
    }), error => error === failure)
    assert.equal(attempts, status === 403 ? 1 : 2)
  }))
})

test("leaving the editor during backoff cancels the next read", async () => {
  const controller = new AbortController()
  let attempts = 0
  const result = readResource(controller.signal, async () => {
    attempts++
    throw new ApiError("", 0, "network")
  })
  await Promise.resolve()
  controller.abort()
  await assert.rejects(result, { name: "AbortError" })
  assert.equal(attempts, 1)
})
