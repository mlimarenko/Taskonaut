import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { Footer, PUBLIC_REPOSITORY_URL } from "./app-footer"
import { setLocale } from "./i18n"

const release = (overrides: Partial<{
  status: "up_to_date" | "update_available" | "unknown"
  latest_version: string | null
  release_url: string | null
}> = {}) => ({
  status: "up_to_date" as const,
  latest_version: "0.0.2",
  release_url: "https://github.com/mlimarenko/taskonaut/releases/tag/v0.0.2",
  ...overrides,
})

test("the footer links the public repository, the API and the running version", () => {
  setLocale("ru")
  const markup = renderToStaticMarkup(<Footer currentVersion="v0.0.2" release={release()} />)
  assert.ok(markup.includes(`href="${PUBLIC_REPOSITORY_URL}"`))
  assert.ok(markup.includes('href="/openapi.json"'))
  assert.ok(markup.includes(">v0.0.2<"))
  assert.ok(markup.includes(">GitHub<"))
  assert.ok(markup.includes(">API<"))
  assert.equal(markup.includes("Доступно обновление"), false)
})

test("only a confirmed newer release adds the green update link", () => {
  setLocale("en")
  const updated = renderToStaticMarkup(<Footer currentVersion="v0.0.2" release={release({
    status: "update_available", latest_version: "0.0.3",
    release_url: "https://github.com/mlimarenko/taskonaut/releases/tag/v0.0.3",
  })} />)
  assert.ok(updated.includes('class="app-footer-update"'))
  assert.ok(updated.includes("Update available v0.0.3"))
  assert.ok(updated.includes('href="https://github.com/mlimarenko/taskonaut/releases/tag/v0.0.3"'))

  for (const state of [
    release({ status: "up_to_date", latest_version: "0.0.3" }),
    release({ status: "unknown", latest_version: null, release_url: null }),
    null,
  ]) {
    const markup = renderToStaticMarkup(<Footer currentVersion="v0.0.2" release={state} />)
    assert.equal(markup.includes("app-footer-update"), false)
  }
})

test("a dev build stays visible and claims no release state", () => {
  const markup = renderToStaticMarkup(<Footer release={null} />)
  assert.ok(markup.includes(">dev<"))
})
