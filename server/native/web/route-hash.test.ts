import assert from "node:assert/strict"
import test from "node:test"
import { continuationReference, PaletteReturnStore, parseRouteHash, sessionReferenceHash } from "./route-hash"

test("sessionReferenceHash appends message query param only when match.message_id is present", () => {
  assert.equal(
    sessionReferenceHash({ id: "sess-1", source: "native", match: { message_id: 42, snippet: "deploy" } }),
    "sess-1?message=42",
  )
  assert.equal(
    sessionReferenceHash({ id: "sess-1", source: "native", match: { message_id: null, snippet: "title only" } }),
    "sess-1",
  )
  assert.equal(
    sessionReferenceHash({ id: "sess-1", source: "native" }),
    "sess-1",
  )
  assert.equal(
    sessionReferenceHash({
      id: "legacy-1",
      source: "legacy",
      url: "/#run=0123456789abcdef0123456789abcdef",
      match: { message_id: "msg-99" },
    }),
    "run=0123456789abcdef0123456789abcdef?message=msg-99",
  )
})

test("parseRouteHash separates base route, targetMessageId, and settings query params", () => {
  const native = parseRouteHash("#sess-1?message=42")
  assert.equal(native.route, "sess-1")
  assert.equal(native.targetMessageId, "42")

  const legacy = parseRouteHash("#run=0123456789abcdef0123456789abcdef?message=msg-7")
  assert.equal(legacy.route, "run=0123456789abcdef0123456789abcdef")
  assert.equal(legacy.targetMessageId, "msg-7")

  const report = parseRouteHash("#settings/usage?view=users&preset=7d&model=gpt-5")
  assert.equal(report.route, "settings/usage")
  assert.equal(report.targetMessageId, undefined)
  assert.equal(report.params.get("view"), "users")
  assert.equal(report.params.get("preset"), "7d")
  assert.equal(report.params.get("model"), "gpt-5")

  const alias = parseRouteHash("#spend?view=history")
  assert.equal(alias.route, "settings/usage")
  assert.equal(alias.params.get("view"), "history")
})

test("continuationReference validates native continuation aliases", () => {
  const original = "0123456789abcdef0123456789abcdef"
  const valid = {
    id: "11111111-2222-3333-4444-555555555555",
    source: "native",
    source_session_id: original,
    url: `/#run=${original}`,
  }
  assert.equal(continuationReference(valid, original), valid)
  assert.equal(continuationReference({ ...valid, source: "legacy" }, original), null)
})

test("PaletteReturnStore restores matching auth scope and discards on scope change or clear", () => {
  const store = new PaletteReturnStore<{ authScopeKey: string; query: string; activeKey: string | null }>(2)
  const id1 = store.save({ authScopeKey: "u1:admin:csrf1", query: "deploy", activeKey: "session:native:a" })
  assert.deepEqual(store.read(id1, "u1:admin:csrf1"), {
    authScopeKey: "u1:admin:csrf1",
    query: "deploy",
    activeKey: "session:native:a",
  })

  // Permission/role or CSRF change invalidates and deletes the snapshot
  assert.equal(store.read(id1, "u1:member:csrf2"), null)
  assert.equal(store.read(id1, "u1:admin:csrf1"), null)

  // Updating an existing returnId replaces in place; clear wipes everything
  const id2 = store.save({ authScopeKey: "u1:admin:csrf1", query: "billing", activeKey: "session:native:b" })
  const sameId = store.save({ authScopeKey: "u1:admin:csrf1", query: "billing", activeKey: "session:native:c" }, id2)
  assert.equal(sameId, id2)
  assert.equal(store.read(id2, "u1:admin:csrf1")?.activeKey, "session:native:c")

  store.clear()
  assert.equal(store.read(id2, "u1:admin:csrf1"), null)
})
