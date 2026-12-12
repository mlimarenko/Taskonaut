import assert from "node:assert/strict"
import test from "node:test"
import { setLocale } from "./i18n"
import { movableSession, sessionCreatedByMe, sessionDrop, sessionPlacement } from "./sidebar-drag"
import type { SidebarDragContext } from "./sidebar-drag"
import type { SidebarSession } from "./session-actions"

setLocale("en")

const row = (patch: Partial<SidebarSession> = {}): SidebarSession => ({
  id: "5e854ca7-47e3-4ec7-b842-aa742e282fb4", title: "Shared work", source: "native",
  read_only: false, deleted: false, pinned: false, folder: "",
  owner_id: "shared:password:admin", created_by_me: false, participated: false,
  ...patch,
} as SidebarSession)

test("a readable shared session has its own rail placement instead of disappearing", () => {
  assert.equal(sessionCreatedByMe(row({ created_by_me: true }), "me"), true)
  assert.equal(sessionPlacement(row({ created_by_me: true }), [], "me").kind, "recent")
  assert.equal(sessionPlacement(row({ participated: true }), [], "me").kind, "participated")
  assert.equal(sessionPlacement(row(), [], "me").kind, "shared")
  assert.equal(sessionPlacement(row(), [], "me").label, "Shared")
  assert.equal(sessionPlacement(row({ pinned: true }), [], "me").kind, "pinned")
  // A readable shared row is listed but never becomes a drag source.
  assert.equal(movableSession(row({ can_manage: false })), false)
  assert.equal(movableSession(row({ can_manage: true })), true)
})

test("mouse and touch drops share one validated move", () => {
  const active = {
    version: 1 as const, userId: "me", sessionId: row().id,
    nonce: "0f8d3a51-1a2b-4c3d-8e9f-0123456789ab",
  }
  const context: SidebarDragContext = {
    userId: "me", actionsUserId: "me", view: "active", busy: false,
    sessions: [row()], folders: [{ id: "f1", name: "QA Bay" }],
  }
  // A touch gesture serializes the same in-memory drag the mouse publishes.
  const serialized = JSON.stringify(active)
  const filed = sessionDrop(serialized, active, context, { kind: "folder", folderId: "f1" })
  assert.deepEqual(filed?.body, { folder: "QA Bay" })
  assert.equal(filed?.changed, true)
  assert.equal(filed?.expand, "f1")
  assert.equal(sessionDrop(serialized, active, context, { kind: "unfiled" })?.body.folder, "")
  // A stale or unauthorized gesture never writes.
  assert.equal(sessionDrop(serialized, { ...active, nonce: "3f8d3a51-1a2b-4c3d-8e9f-0123456789ab" }, context,
    { kind: "unfiled" }), null)
  assert.equal(sessionDrop(serialized, active, { ...context, busy: true }, { kind: "unfiled" }), null)
  assert.equal(sessionDrop(serialized, active, { ...context, sessions: [row({ can_manage: false })] },
    { kind: "folder", folderId: "f1" }), null)
})
