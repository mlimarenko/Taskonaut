import assert from "node:assert/strict"
import test from "node:test"
import { sessionTree } from "./session-tree.ts"
import type { SidebarSession } from "./session-actions"

const row = (id: string, parent?: string, extra: Partial<SidebarSession> = {}): SidebarSession => ({
  id, title: id, owner_id: "u", status: "idle", archived: false, created_by_me: true,
  parent_session_id: parent ?? null, ...extra,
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
