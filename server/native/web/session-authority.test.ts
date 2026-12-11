import assert from "node:assert/strict"
import test from "node:test"
import { ApiError, csrfToken, resetAuthority, send, setAuthority } from "./api"
import { readGraphEditorDraft, writeGraphEditorDraft, type GraphEditorDraft } from "./agent-graph-editor-draft"

type Browser = { target: EventTarget; restore: () => void }

/** The transport reads `window` at call time; each case gets its own event target. */
function browser(): Browser {
  const previous = (globalThis as { window?: unknown }).window
  const target = new EventTarget()
  ;(globalThis as { window?: unknown }).window = target
  return { target, restore: () => {
    if (previous === undefined) delete (globalThis as { window?: unknown }).window
    else (globalThis as { window?: unknown }).window = previous
  } }
}

function json(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } })
}

function server(csrf: string, user = { id: "actor", role: "member", individual: true }, deny = false) {
  const requests: Request[] = []
  let probes = 0
  let accepted = csrf
  const fetch: typeof globalThis.fetch = async (input, init) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url
    if (url === "/api/me") {
      probes += 1
      return json({ csrf: accepted, user })
    }
    const request = input instanceof Request ? input : new Request(String(input), init)
    requests.push(request)
    if (deny || request.headers.get("x-taskonaut-csrf") !== accepted) return json({ detail: "Refresh the page and try again." }, 403)
    return json({ valid: true })
  }
  return { fetch, requests, probes: () => probes, rotate: (next: string) => { accepted = next }, current: () => accepted }
}

function graphDraft(): GraphEditorDraft {
  const definition = { id: "graph" } as unknown as GraphEditorDraft["definition"]
  return { definition, baseline: definition, version: 1, selected: "agent", scope: "block", blockTab: "settings", pane: "stage" }
}

test("an earlier tab adopts a same-actor session rotation and retries only on an explicit action", async () => {
  const events = browser()
  const originalFetch = globalThis.fetch
  const backend = server("csrf-old")
  globalThis.fetch = backend.fetch
  setAuthority({ csrf: "csrf-old", user: { id: "actor", role: "member", individual: true } })
  const draft = graphDraft()
  writeGraphEditorDraft("graph", draft)
  try {
    // Another tab signed the same actor in again; the shared cookie now carries
    // a new CSRF secret while this tab still remembers the previous one.
    backend.rotate("csrf-new")
    let failure: unknown
    await assert.rejects(
      send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" }),
      (error: unknown) => { failure = error; return error instanceof ApiError && error.status === 403 },
    )
    assert.equal((failure as ApiError).sessionRefreshed, true)
    assert.equal(backend.requests.length, 1, "the failed request is not replayed")
    assert.equal(backend.probes(), 1)
    assert.equal(csrfToken(), "csrf-old", "the authority scope stays stable across a credential rotation")
    assert.equal(readGraphEditorDraft("graph", 1), draft, "the editor draft survives the rotation")

    const response = await send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" })
    assert.equal(response.status, 200)
    assert.equal(backend.requests.length, 2, "recovery is an explicit retry, not a silent replay")
    assert.equal(backend.requests[0].headers.get("x-taskonaut-csrf"), "csrf-old")
    assert.equal(backend.requests[1].headers.get("x-taskonaut-csrf"), "csrf-new")
  } finally {
    globalThis.fetch = originalFetch
    resetAuthority()
    events.restore()
  }
})

test("two raced stale-credential responses both recognize the adopted rotation", async () => {
  const events = browser()
  const originalFetch = globalThis.fetch
  const requests: Request[] = []
  const waiting: Array<(response: Response) => void> = []
  let probes = 0
  globalThis.fetch = ((input, init) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url
    if (url === "/api/me") {
      probes += 1
      return Promise.resolve(json({ csrf: "csrf-new", user: { id: "actor", role: "member", individual: true } }))
    }
    requests.push(input instanceof Request ? input : new Request(String(input), init))
    return new Promise<Response>(resolve => waiting.push(resolve))
  }) as typeof globalThis.fetch
  setAuthority({ csrf: "csrf-old", user: { id: "actor", role: "member", individual: true } })
  try {
    const first = send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "first" })
    const second = send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "second" })
    assert.equal(waiting.length, 2)
    assert.equal(requests.length, 2)
    assert.equal(requests[0].headers.get("x-taskonaut-csrf"), "csrf-old")
    assert.equal(requests[1].headers.get("x-taskonaut-csrf"), "csrf-old")

    // The second response wins the race and adopts the new same-actor credential.
    waiting[1](json({ detail: "Refresh the page and try again." }, 403))
    await assert.rejects(second, (error: unknown) => error instanceof ApiError && error.status === 403 && error.sessionRefreshed)
    assert.equal(probes, 1)

    // The first response still carries the old credential, but the rotation is
    // already adopted: recover it without another probe or a false loss message.
    waiting[0](json({ detail: "Refresh the page and try again." }, 403))
    await assert.rejects(first, (error: unknown) => error instanceof ApiError && error.status === 403 && error.sessionRefreshed)
    assert.equal(probes, 1)
    assert.equal(requests.length, 2, "neither failed mutation was replayed")
    assert.equal(csrfToken(), "csrf-old")
  } finally {
    globalThis.fetch = originalFetch
    resetAuthority()
    events.restore()
  }
})

test("a permission denial keeps the session and reports the failure without clearing anything", async () => {
  const events = browser()
  const originalFetch = globalThis.fetch
  const backend = server("csrf-current", undefined, true)
  globalThis.fetch = backend.fetch
  setAuthority({ csrf: "csrf-current", user: { id: "actor", role: "member", individual: true } })
  const seen: string[] = []
  events.target.addEventListener("taskonaut:access-changed", () => seen.push("access-changed"))
  events.target.addEventListener("taskonaut:signed-out", () => seen.push("signed-out"))
  try {
    await assert.rejects(
      send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" }),
      (error: unknown) => error instanceof ApiError && error.status === 403 && error.sessionRefreshed === false,
    )
    assert.equal(backend.requests.length, 1, "a denied request is not replayed")
    assert.equal(backend.probes(), 1)
    assert.equal(csrfToken(), "csrf-current")
    assert.deepEqual(seen, [], "a resource denial is not a session or authority change")
  } finally {
    globalThis.fetch = originalFetch
    resetAuthority()
    events.restore()
  }
})

test("a different actor is never adopted and clears the signed-in scope", async () => {
  const events = browser()
  const originalFetch = globalThis.fetch
  const backend = server("csrf-other-actor", { id: "other", role: "admin", individual: true })
  globalThis.fetch = backend.fetch
  setAuthority({ csrf: "csrf-old", user: { id: "actor", role: "member", individual: true } })
  const seen: string[] = []
  events.target.addEventListener("taskonaut:access-changed", () => seen.push("access-changed"))
  events.target.addEventListener("taskonaut:signed-out", () => seen.push("signed-out"))
  try {
    await assert.rejects(
      send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" }),
      (error: unknown) => error instanceof ApiError && error.status === 403,
    )
    assert.equal(backend.requests.length, 1)
    assert.deepEqual(seen, ["signed-out"])
    assert.equal(csrfToken(), "", "the previous actor's scope is dropped")
  } finally {
    globalThis.fetch = originalFetch
    resetAuthority()
    events.restore()
  }
})

test("a same-actor role change is an access change, not a credential refresh", async () => {
  const events = browser()
  const originalFetch = globalThis.fetch
  const backend = server("csrf-new", { id: "actor", role: "admin", individual: true })
  globalThis.fetch = backend.fetch
  setAuthority({ csrf: "csrf-old", user: { id: "actor", role: "member", individual: true } })
  const seen: string[] = []
  events.target.addEventListener("taskonaut:access-changed", () => seen.push("access-changed"))
  events.target.addEventListener("taskonaut:signed-out", () => seen.push("signed-out"))
  try {
    await assert.rejects(
      send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" }),
      (error: unknown) => error instanceof ApiError && error.status === 403,
    )
    assert.equal(backend.requests.length, 1)
    assert.deepEqual(seen, ["access-changed"])
    assert.equal(csrfToken(), "csrf-old", "the signed-in UI scope changes only after /api/me is re-read")
  } finally {
    globalThis.fetch = originalFetch
    resetAuthority()
    events.restore()
  }
})

test("a lost session clears the credential and signs the tab out", async () => {
  const events = browser()
  const originalFetch = globalThis.fetch
  globalThis.fetch = (async () => json({ detail: "Sign in to the product." }, 401)) as typeof globalThis.fetch
  setAuthority({ csrf: "csrf-old", user: { id: "actor", role: "member", individual: true } })
  const seen: string[] = []
  events.target.addEventListener("taskonaut:access-changed", () => seen.push("access-changed"))
  events.target.addEventListener("taskonaut:signed-out", () => seen.push("signed-out"))
  try {
    await assert.rejects(
      send("http://preview.test/api/settings/agent-graphs/validate", { method: "POST", body: "{}" }),
      (error: unknown) => error instanceof ApiError && error.status === 401,
    )
    assert.deepEqual(seen, ["signed-out"])
    assert.equal(csrfToken(), "")
  } finally {
    globalThis.fetch = originalFetch
    resetAuthority()
    events.restore()
  }
})
