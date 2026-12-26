import assert from "node:assert/strict"
import test from "node:test"
import { sessionTree } from "./session-tree.ts"
import { moveSession, sessionGroups, sessionListPreferences, sessionListPreferencesUpdate } from "./session-order.ts"
import type { SidebarSession } from "./session-actions"

const row = (id: string, parent?: string, extra: Partial<SidebarSession> = {}): SidebarSession => ({
  id, title: id, owner_id: "u", status: "idle", archived: false, created_by_me: true,
  parent_session_id: parent ?? null, ...extra,
})

test("server session list preferences map to UI fields and deduplicate order", () => {
  const server = sessionListPreferences({
    mode: "date", sort: "manual", time: false, folder: true, counts: false, unread_only: true,
    order: ["native:a", "native:b", "native:a"],
  })
  assert.deepEqual(server, {
    mode: "date", sort: "manual", time: false, folder: true, counts: false, unreadOnly: true,
    order: ["native:a", "native:b"],
  })
  assert.deepEqual(sessionListPreferencesUpdate(server), {
    mode: "date", sort: "manual", time: false, folder: true, counts: false, unread_only: true,
    order: ["native:a", "native:b"],
  })
})

test("manual order survives filtered pages, refresh and same-id historical rows", () => {
  const order = moveSession(["native:a", "legacy:a", "native:b"], ["native:a", "native:b"], "native:b", "native:a", false)
  assert.deepEqual(order, ["native:b", "legacy:a", "native:a"])
  const tree = sessionTree([row("a"), row("c"), row("b"), row("a", undefined, { source: "legacy" })])
  const { roots } = sessionGroups(tree, { mode: "none", sort: "manual", order, unreadOnly: false })
  assert.deepEqual(roots.map(r => `${r.source ?? "native"}:${r.id}`), [...order, "native:c"])
  assert.deepEqual(moveSession(order, order, "native:b", "native:a", true), ["legacy:a", "native:a", "native:b"])
})

test("last activity and unread grouping keep the unread child with its ancestors", () => {
  const tree = sessionTree([row("parent"), row("child", "parent", { unread: true, updated_at: "2026-03-10T00:01:00" }),
    row("read", undefined, { updated_at: "2026-03-09T23:59:00" }), row("old"), row("missing", "unknown", { unread: true })])
  const date = sessionGroups(tree, { mode: "date", unreadOnly: false, order: [] }, new Date(2026, 2, 10))
  assert.deepEqual([...date.groups.values()].map(items => items.map(r => r.id)), [["parent"], ["read"], [], ["old"]])
  const unseen = sessionGroups(tree, { mode: "unread", unreadOnly: true, order: [] })
  assert.deepEqual(unseen.roots.map(r => r.id), ["parent"])
  assert.equal(unseen.groups.get("read")?.length, 0)
})

test("children attach to their parent and do not become roots", () => {
  const tree = sessionTree([row("parent"), row("child", "parent"), row("grandchild", "child")])
  assert.deepEqual(tree.roots.map(item => item.id), ["parent"])
  assert.deepEqual(tree.children.get("native:parent")?.map(item => item.id), ["child"])
  assert.deepEqual(tree.children.get("native:child")?.map(item => item.id), ["grandchild"])
  assert.equal(tree.orphans.length, 0)
})

test("a child with no loaded parent is hidden instead of promoted to root", () => {
  const tree = sessionTree([row("child", "deleted-parent")])
  assert.deepEqual(tree.roots, [])
  assert.deepEqual(tree.orphans.map(item => item.id), ["child"])
})

test("a deleted parent leaves its children hidden", () => {
  const tree = sessionTree([row("parent", undefined, { deleted: true }), row("child", "parent")])
  assert.deepEqual(tree.roots, [])
  assert.deepEqual(tree.orphans.map(item => item.id), ["child"])
})

test("a read-only parent does not expose its native child as a root", () => {
  const tree = sessionTree([row("parent", undefined, { read_only: true }), row("child", "parent")])
  assert.deepEqual(tree.roots.map(item => item.id), ["parent"])
  assert.deepEqual(tree.orphans.map(item => item.id), ["child"])
})

test("pinning or filing a child moves its branch exactly once and clearing the preference nests it again", () => {
  const parent = row("parent"), grandchild = row("grandchild", "child")
  for (const preference of [{ pinned: true }, { folder: "Review" }, { pinned: true, folder: "Review" }]) {
    const child = row("child", "parent", preference)
    const tree = sessionTree([grandchild, parent, child])
    assert.deepEqual(tree.roots, [child, parent])
    assert.deepEqual(tree.children.get("native:child"), [grandchild])
    assert.equal(tree.children.has("native:parent"), false)
    assert.equal(tree.orphans.length, 0)
    assert.equal(child.parent_session_id, "parent")
    const restored = sessionTree([grandchild, parent, { ...child, pinned: false, folder: "" }])
    assert.deepEqual(restored.roots, [parent])
    assert.equal(restored.parents.get("native:child"), parent)
  }
})

test("personal placement cannot expose a branch with a broken, unreadable or cyclic ancestry", () => {
  for (const ancestor of [[], [row("root", undefined, { deleted: true })], [row("root", undefined, { read_only: true })],
    [row("root", "child")], [row("root", undefined, { source: "legacy" })]]) {
    const child = row("child", "parent", { pinned: true, folder: "Review" })
    const tree = sessionTree([...ancestor, row("parent", "root"), child])
    assert.ok(tree.orphans.includes(child))
    assert.ok(!tree.roots.includes(child))
    assert.equal(tree.parents.has("native:child"), false)
  }
})
