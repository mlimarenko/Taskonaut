import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { setLocale } from "./i18n"
import { LanguageProvider } from "./language-selector"
import { SidebarAccount } from "./sidebar-account"

test("sidebar footer renders one profile menu trigger instead of four icon controls", () => {
  setLocale("ru")
  const markup = renderToStaticMarkup(
    <LanguageProvider>
      <SidebarAccount name="Mikhail Limarenko" settingsActive={false} onNavigate={() => {}} onSignOut={() => {}} />
    </LanguageProvider>,
  )
  assert.match(markup, /class="[^"]*account-trigger[^"]*"/)
  assert.match(markup, /aria-label="Меню аккаунта: Mikhail Limarenko"/)
  assert.match(markup, /aria-haspopup="menu"/)
  assert.match(markup, /account-avatar/)
  assert.match(markup, /Mikhail Limarenko/)
  assert.equal((markup.match(/<button\b/g) ?? []).length, 1)
  assert.doesNotMatch(markup, /appearance-toggle|language-trigger/)
})
