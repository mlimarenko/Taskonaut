import assert from "node:assert/strict"
import test from "node:test"
import { setLocale } from "./i18n"
import { movableSession, sessionCreatedByMe, sessionPlacement } from "./sidebar-drag"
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
  assert.equal(sessionPlacement(row(), [], "me").label, "Shared with you")
  assert.equal(sessionPlacement(row({ pinned: true }), [], "me").kind, "pinned")
  // A readable shared row is listed but never becomes a drag source.
  assert.equal(movableSession(row({ can_manage: false })), false)
  assert.equal(movableSession(row({ can_manage: true })), true)
})
