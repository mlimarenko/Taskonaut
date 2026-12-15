import assert from "node:assert/strict"
import test from "node:test"
import type { GraphAccess } from "./generated/api"
import {
  graphAccessChanged, graphAccessDraft, graphLibraryFilters, graphMatchesFilter, graphUserRole,
  graphVisibilityHelpKey, graphVisibilityKey, normalizeGraphAccess, setGraphUserRole, setGraphVisibility,
} from "./agent-graph-access-model.ts"

function access(overrides: Partial<GraphAccess> = {}): GraphAccess {
  return {
    owner_id: "owner", last_editor_id: null, visibility: "selected",
    viewer_ids: [], editor_ids: [], can_edit: true, can_manage: true, ...overrides,
  }
}

test("one person keeps one role and never duplicates the owner", () => {
  const base = graphAccessDraft(access({ owner_id: "owner" }))
  const viewer = setGraphUserRole(base, "person", "run")
  assert.equal(graphUserRole(viewer, "person"), "run")
  const editor = setGraphUserRole(viewer, "person", "edit")
  assert.equal(graphUserRole(editor, "person"), "edit")
  assert.deepEqual(editor.viewer_ids, [])
  assert.deepEqual(editor.editor_ids, ["person"])
  const removed = setGraphUserRole(editor, "person", "none")
  assert.equal(graphUserRole(removed, "person"), "none")
  const owner = setGraphUserRole(removed, "owner", "edit")
  assert.deepEqual(normalizeGraphAccess(owner).editor_ids, [])
})

test("visibility controls which sharing lists survive", () => {
  const selected = graphAccessDraft(access({ viewer_ids: ["viewer"], editor_ids: ["editor"] }))
  const shared = setGraphVisibility(selected, "shared")
  assert.deepEqual(shared.viewer_ids, [])
  assert.deepEqual(shared.editor_ids, ["editor"])
  const privateAccess = setGraphVisibility(shared, "private")
  assert.deepEqual(privateAccess.viewer_ids, [])
  assert.deepEqual(privateAccess.editor_ids, [])
  assert.equal(graphVisibilityKey("private"), "graphs.visibilityPrivate")
  assert.equal(graphVisibilityHelpKey("selected"), "graphs.visibilityHelp.selected")
})

test("normalization removes duplicates and a stale owner role", () => {
  const normalized = normalizeGraphAccess({
    owner_id: "owner", visibility: "selected",
    viewer_ids: ["person", "person", "owner"], editor_ids: ["editor", "editor", "person", "owner"],
  })
  assert.deepEqual(normalized.editor_ids, ["editor", "person"])
  assert.deepEqual(normalized.viewer_ids, [])
})

test("changed sharing fields are detected without comparing capabilities", () => {
  const server = access()
  assert.equal(graphAccessChanged(server, graphAccessDraft(server)), false)
  assert.equal(graphAccessChanged(server, { ...graphAccessDraft(server), visibility: "shared" }), true)
  assert.equal(graphAccessChanged(server, { ...graphAccessDraft(server), viewer_ids: ["person"] }), true)
})

test("library filters separate ownership, shared discovery and the admin archive", () => {
  const mine = { ownerId: "me", visibility: "private" as const, available: true, internal: false, retired: false }
  const shared = { ownerId: "other", visibility: "shared" as const, available: true, internal: true, retired: false }
  const archived = { ownerId: "other", visibility: "private" as const, available: false, internal: false, retired: true }
  const selected = { ownerId: "other", visibility: "selected" as const, available: true, internal: false, retired: false }
  assert.deepEqual(graphLibraryFilters(false), ["all", "available", "mine", "shared"])
  assert.deepEqual(graphLibraryFilters(true), ["all", "available", "mine", "shared", "internal", "archived"])
  assert.equal(graphMatchesFilter(mine, "mine", "me"), true)
  assert.equal(graphMatchesFilter(shared, "mine", "me"), false)
  assert.equal(graphMatchesFilter(shared, "shared", "me"), true)
  assert.equal(graphMatchesFilter(selected, "shared", "me"), false)
  assert.equal(graphMatchesFilter(shared, "internal", "me"), true)
  assert.equal(graphMatchesFilter(archived, "archived", "me"), true)
  assert.equal(graphMatchesFilter(archived, "available", "me"), false)
})
