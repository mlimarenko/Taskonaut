import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { GraphAccess, GraphUser } from "./generated/api"
import { GraphAccessPanel } from "./agent-graph-access"
import { setLocale } from "./i18n"

setLocale("en")

const users: GraphUser[] = [
  { id: "owner", username: "olga", display_name: "Olga Owner" },
  { id: "editor", username: "eddie", display_name: "Eddie Editor" },
]

function access(overrides: Partial<GraphAccess> = {}): GraphAccess {
  return {
    owner_id: "owner", last_editor_id: "editor", visibility: "selected",
    viewer_ids: [], editor_ids: ["editor"], can_edit: true, can_manage: true, ...overrides,
  }
}

function render(value: GraphAccess) {
  return renderToStaticMarkup(<GraphAccessPanel access={value} users={users} usersLoading={false} usersError=""
    retryUsers={() => {}} graphId="process" graphVersion={3} canManage isDefault={false} busy={false}
    onSaved={() => {}} reloadAccess={async () => value} />)
}

test("access shows the owner, last editor and the two roles", () => {
  const markup = render(access())
  assert.match(markup, /Olga Owner/)
  assert.match(markup, /Eddie Editor/)
  assert.match(markup, /Can run/)
  assert.match(markup, /Can edit/)
  assert.match(markup, /Save access/)
})

test("private access keeps people out of the form", () => {
  const markup = render(access({ visibility: "private", viewer_ids: [], editor_ids: [] }))
  assert.doesNotMatch(markup, /Can run/)
  assert.doesNotMatch(markup, /Can edit/)
  assert.match(markup, /Only the owner can open this process/)
})

test("shared access lists editors without a separate run choice", () => {
  const markup = render(access({ visibility: "shared" }))
  assert.match(markup, /Everyone in the workspace can run this process/)
  assert.doesNotMatch(markup, /Can run/)
  assert.match(markup, /Can edit/)
})
