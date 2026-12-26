import assert from "node:assert/strict"
import test from "node:test"
import { sessionTitleText } from "./session-title-text"

test("default session title uses the current new-chat label", () => {
  assert.equal(sessionTitleText("New conversation", "Новый чат"), "Новый чат")
  assert.equal(sessionTitleText("New conversation", "New chat"), "New chat")
  assert.equal(sessionTitleText("Мой чат", "Новый чат"), "Мой чат")
})
