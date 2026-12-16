import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { SessionFolderView, SessionSummary } from "./generated/api"
import { folderChatConfirmed } from "./folder-chat"
import { setLocale } from "./i18n"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    if (url.endsWith(".svg")) return { format: "module", source: 'export default ""', shortCircuit: true }
    return nextLoad(url, context)
  },
})

const { FolderActionItems } = await import("./sidebar")

setLocale("en")

const folder: SessionFolderView = { id: "f1", name: "Reports" }
const userId = "user-1"

function summary(patch: Partial<SessionSummary> = {}): SessionSummary {
  return {
    id: "5e854ca7-47e3-4ec7-b842-aa742e282fb4", title: "New conversation", owner_id: userId,
    visibility: "private", surface: "web", model: "", status: "idle", active_turn: null,
    archived: false, deleted: false, workspace: null, save_warning: null,
    updated_at: "2026-12-16T00:00:00Z", folder: folder.name, ...patch,
  }
}

test("folder chat confirmation requires the requested visibility, folder and owner", () => {
  assert.equal(folderChatConfirmed(summary(), folder, userId, "private"), true)
  assert.equal(folderChatConfirmed(summary({ visibility: "shared" }), folder, userId, "shared"), true)
  assert.equal(folderChatConfirmed(summary(), folder, userId, "shared"), false)
  for (const patch of [
    { id: "" },
    { owner_id: "other" },
    { visibility: "shared" },
    { surface: "slack" },
    { folder: "" },
    { folder: "Other" },
    { archived: true },
    { deleted: true },
    { active_turn: "turn-1" },
  ] satisfies Partial<SessionSummary>[]) {
    assert.equal(folderChatConfirmed(summary(patch), folder, userId, "private"), false, JSON.stringify(patch))
  }
})

test("folder actions use the standard new chat label for individual users", () => {
  const props = { busy: false, close: () => {}, onCreateChat: () => {}, onRename: () => {}, onRemove: () => {} }
  const individual = renderToStaticMarkup(<FolderActionItems {...props} individual />)
  assert.equal((individual.match(/role="menuitem"/g) ?? []).length, 3)
  assert.match(individual, /role="menuitem"[^>]*>.*New chat/s)

  setLocale("ru")
  const russian = renderToStaticMarkup(<FolderActionItems {...props} individual />)
  assert.match(russian, /Новый чат/)

  setLocale("en")
  const shared = renderToStaticMarkup(<FolderActionItems {...props} individual={false} />)
  assert.equal((shared.match(/role="menuitem"/g) ?? []).length, 2)
  assert.doesNotMatch(shared, /New chat/)
})
