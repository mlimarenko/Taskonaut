import assert from "node:assert/strict"
import test from "node:test"
import { ApiError, readJson, resetAuthority, send, sendJson, setAuthority } from "./api"
import { transientReadFailure } from "./polling"

test("shared polling retries known transient failures only while the API boundary normalizes transport errors", async () => {
  assert.equal(transientReadFailure(new TypeError("Cannot read properties of undefined")), false)
  assert.equal(transientReadFailure(Object.assign(new Error("network changed"), { name: "NetworkError" })), false)
  assert.equal(transientReadFailure(new ApiError("", 0, "network")), true)
  assert.equal(transientReadFailure(new ApiError("", 503, "http")), true)
  assert.equal(transientReadFailure(new ApiError("", 429, "http")), true)
  for (const status of [401, 403, 404, 422]) assert.equal(transientReadFailure(new ApiError("", status, "http")), false)

  const malformed = new Response("not json", { status: 200, headers: { "Content-Type": "application/json" } })
  await assert.rejects(readJson(malformed), (error: unknown) => error instanceof ApiError && error.kind === "response" && error.status === 200)

  const interrupted = new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } })
  Object.defineProperty(interrupted, "json", { value: async () => { throw new TypeError("Failed to fetch") } })
  let transport: unknown
  await assert.rejects(readJson(interrupted), (error: unknown) => { transport = error; return error instanceof ApiError })
  assert.equal((transport as ApiError).kind, "network")
  assert.equal((transport as ApiError).status, 0)
  assert.equal(transientReadFailure(transport), true)

  for (const status of [401, 403, 404]) {
    const forbidden = new Response("{}", { status, headers: { "Content-Type": "application/json" } })
    Object.defineProperty(forbidden, "json", { value: async () => { throw new TypeError("Failed to fetch") } })
    let failure: unknown
    await assert.rejects(readJson(forbidden), (error: unknown) => { failure = error; return error instanceof ApiError })
    assert.equal((failure as ApiError).status, status)
    assert.equal((failure as ApiError).kind, "http")
    assert.equal(transientReadFailure(failure), false)
  }
})

test("a network change rejects a write once and body transport failures never replay it", async () => {
  const previousFetch = globalThis.fetch
  const previousWindow = (globalThis as { window?: unknown }).window
  ;(globalThis as { window?: unknown }).window = new EventTarget()
  setAuthority({ csrf: "csrf-current", user: { id: "actor", role: "member", individual: true } })
  let calls = 0
  try {
    globalThis.fetch = async () => { calls++; throw new TypeError("Failed to fetch") }
    await assert.rejects(send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" }),
      (error: unknown) => error instanceof ApiError && error.kind === "network" && error.status === 0)
    assert.equal(calls, 1, "a transport failure must not replay a write")

    calls = 0
    globalThis.fetch = async () => {
      calls++
      const response = new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } })
      const clone = response.clone.bind(response)
      response.clone = () => {
        const body = clone()
        Object.defineProperty(body, "json", { value: async () => { throw new TypeError("Failed to fetch") } })
        return body
      }
      return response
    }
    await assert.rejects(sendJson("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" }),
      (error: unknown) => error instanceof ApiError && error.kind === "network" && error.status === 0)
    assert.equal(calls, 1, "a body transport failure must not replay a write")

    calls = 0
    globalThis.fetch = async input => {
      if (String(input) === "/api/me") return Response.json({ csrf: "csrf-current", user: { id: "actor", role: "member", individual: true } })
      calls++
      const response = new Response("{}", { status: 403, headers: { "Content-Type": "application/json" } })
      Object.defineProperty(response, "json", { value: async () => { throw new TypeError("Failed to fetch") } })
      return response
    }
    await assert.rejects(send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" }),
      (error: unknown) => error instanceof ApiError && error.kind === "http" && error.status === 403)
    assert.equal(calls, 1, "an interrupted forbidden write is not replayed as a network retry")
  } finally {
    globalThis.fetch = previousFetch
    if (previousWindow === undefined) delete (globalThis as { window?: unknown }).window
    else (globalThis as { window?: unknown }).window = previousWindow
    resetAuthority()
  }
})
