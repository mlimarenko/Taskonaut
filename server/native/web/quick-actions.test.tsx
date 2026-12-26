import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { setLocale } from "./i18n"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    return nextLoad(url, context)
  },
})

const {
  QuickActions,
  QUICK_ACTION_LABEL_MAX,
  QUICK_ACTION_PROMPT_MAX,
  applyQuickActionTemplateChange,
  decideQuickActionSearchClose,
  decideQuickActionSearchFieldKey,
  filterQuickActionTemplates,
  quickActionSearchListTarget,
  removeQuickActionTemplate,
  validateQuickActionTemplate,
} = await import("./quick-actions")

setLocale("en")

test("personal template search matches name and text independently and preserves order", () => {
  const byName = { label: "Проверка", prompt: "Open the dashboard" }
  const unrelated = { label: "Release", prompt: "List the changes" }
  const byText = { label: "Review", prompt: "Нужна проверка журнала" }
  const templates = [byName, unrelated, byText]
  assert.deepEqual(filterQuickActionTemplates(templates, ""), templates)
  assert.deepEqual(filterQuickActionTemplates(templates, "  "), templates)
  assert.deepEqual(filterQuickActionTemplates(templates, "  пРоВеРкА  "), [byName, byText])
  assert.deepEqual(filterQuickActionTemplates(templates, "review"), [byText])
  assert.deepEqual(filterQuickActionTemplates(templates, "dashboard"), [byName])
  assert.deepEqual(filterQuickActionTemplates(templates, "missing"), [])
  assert.deepEqual(filterQuickActionTemplates([], ""), [])
})

test("search field keys apply the first template or move focus only when allowed", () => {
  const base = { key: "ArrowDown", composing: false, disabled: false, resultCount: 2 }
  assert.equal(decideQuickActionSearchFieldKey(base), "focusResults")
  assert.equal(decideQuickActionSearchFieldKey({ ...base, key: "Enter" }), "applyFirst")
  assert.equal(decideQuickActionSearchFieldKey({ ...base, key: "Enter", composing: true }), "ignore")
  assert.equal(decideQuickActionSearchFieldKey({ ...base, key: "ArrowDown", composing: true }), "ignore")
  assert.equal(decideQuickActionSearchFieldKey({ ...base, key: "ArrowDown", disabled: true }), "ignore")
  assert.equal(decideQuickActionSearchFieldKey({ ...base, key: "Enter", resultCount: 0 }), "ignore")
  assert.equal(decideQuickActionSearchFieldKey({ ...base, key: "ArrowUp" }), "ignore")
})

test("search result arrows move between results and return to the field", () => {
  assert.equal(quickActionSearchListTarget("ArrowDown", 0, 3), 1)
  assert.equal(quickActionSearchListTarget("ArrowDown", 2, 3), null)
  assert.equal(quickActionSearchListTarget("ArrowUp", 1, 3), 0)
  assert.equal(quickActionSearchListTarget("ArrowUp", 0, 3), "input")
  assert.equal(quickActionSearchListTarget("ArrowDown", 0, 1), null)
  assert.equal(quickActionSearchListTarget("Enter", 0, 3), null)
  assert.equal(quickActionSearchListTarget("ArrowDown", -1, 3), null)
})

test("choosing a search result returns its prompt for the draft and cancelling applies nothing", () => {
  const closed = { connected: true, pendingPrompt: null, disabled: false, hasEditorReturn: true, compact: false }
  const chosen = decideQuickActionSearchClose({ ...closed, pendingPrompt: "Review this change." })
  assert.deepEqual(chosen, { type: "apply", prompt: "Review this change." })
  const cancelled = decideQuickActionSearchClose(closed)
  assert.deepEqual(cancelled, { type: "editor" })
  assert.ok(cancelled.type !== "apply")
})

test("closing search returns focus to the matching control and ignores detached roots", () => {
  const base = { connected: true, pendingPrompt: null, disabled: false, hasEditorReturn: false, compact: false }
  assert.deepEqual(decideQuickActionSearchClose(base), { type: "focusSearchButton" })
  assert.deepEqual(decideQuickActionSearchClose({ ...base, compact: true }), { type: "focusTrigger" })
  assert.deepEqual(decideQuickActionSearchClose({ ...base, pendingPrompt: "Review this change." }),
    { type: "apply", prompt: "Review this change." })
  assert.deepEqual(decideQuickActionSearchClose({ ...base, pendingPrompt: "Review this change.", disabled: true }),
    { type: "focusSearchButton" })
  assert.deepEqual(decideQuickActionSearchClose({
    ...base, pendingPrompt: "Review this change.", disabled: true, hasEditorReturn: true,
  }), { type: "editor" })
  assert.deepEqual(decideQuickActionSearchClose({ ...base, connected: false, pendingPrompt: "Review this change." }),
    { type: "none" })
})

const starters = [
  { label: "Investigate incident", prompt: "Investigate the current incident." },
  { label: "Review change", prompt: "Review this change." },
]

const saveTemplates = async (templates: { label: string; prompt: string }[]) => templates

test("template validation trims valid input and reports missing or overlong fields", () => {
  assert.deepEqual(validateQuickActionTemplate({ label: "  ", prompt: "Do it" }), {
    errors: { label: "quickActions.labelRequired" }, template: null,
  })
  assert.deepEqual(validateQuickActionTemplate({ label: "Check", prompt: "  " }), {
    errors: { prompt: "quickActions.promptRequired" }, template: null,
  })
  assert.deepEqual(validateQuickActionTemplate({
    label: "x".repeat(QUICK_ACTION_LABEL_MAX + 1), prompt: "p".repeat(QUICK_ACTION_PROMPT_MAX + 1),
  }), {
    errors: { label: "quickActions.labelTooLong", prompt: "quickActions.promptTooLong" }, template: null,
  })
  assert.deepEqual(validateQuickActionTemplate({
    label: ` ${"x".repeat(QUICK_ACTION_LABEL_MAX)} `, prompt: ` ${"p".repeat(QUICK_ACTION_PROMPT_MAX)} `,
  }), {
    errors: {},
    template: { label: "x".repeat(QUICK_ACTION_LABEL_MAX), prompt: "p".repeat(QUICK_ACTION_PROMPT_MAX) },
  })
})

test("personal templates add, edit and delete without mutating the previous list", () => {
  const original: { label: string; prompt: string }[] = []
  const added = applyQuickActionTemplateChange(original, null, { label: " Daily ", prompt: " Run daily " })
  assert.deepEqual(added.errors, {})
  assert.deepEqual(original, [])
  assert.deepEqual(added.templates, [{ label: "Daily", prompt: "Run daily" }])

  const edited = applyQuickActionTemplateChange(added.templates, 0, { label: "Weekly", prompt: "Run weekly" })
  assert.deepEqual(edited.errors, {})
  assert.deepEqual(edited.templates, [{ label: "Weekly", prompt: "Run weekly" }])
  assert.deepEqual(added.templates, [{ label: "Daily", prompt: "Run daily" }])

  const invalid = applyQuickActionTemplateChange(edited.templates, 0, { label: "", prompt: " " })
  assert.deepEqual(invalid.errors, {
    label: "quickActions.labelRequired", prompt: "quickActions.promptRequired",
  })
  assert.deepEqual(invalid.templates, edited.templates)

  const removed = removeQuickActionTemplate(edited.templates, 0)
  assert.deepEqual(removed, [])
  assert.deepEqual(edited.templates, [{ label: "Weekly", prompt: "Run weekly" }])
  assert.deepEqual(removeQuickActionTemplate(edited.templates, 4), edited.templates)
})

test("new chat shows process and account templates immediately and respects disabled", () => {
  const templates = [{ label: "My template", prompt: "Fill this" }]
  const markup = renderToStaticMarkup(
    <QuickActions starters={starters} templates={templates} saveTemplates={saveTemplates} disabled={false} onApply={() => {}} />,
  )
  assert.ok(markup.includes('class="quick-actions-row"'))
  assert.ok(markup.includes('role="group"'))
  assert.ok(markup.includes('aria-label="Quick actions"'))
  assert.ok(markup.includes("Investigate incident"))
  assert.ok(markup.includes("Review change"))
  assert.ok(markup.includes("My template"))
  assert.ok(markup.includes("Personal templates"))
  assert.ok(!markup.includes("Other template"))

  const disabled = renderToStaticMarkup(
    <QuickActions starters={starters} templates={templates} saveTemplates={saveTemplates} disabled onApply={() => {}} />,
  )
  assert.match(disabled, /<button[^>]*disabled=""[^>]*>.*?Investigate incident/s)
  assert.match(disabled, /<button[^>]*disabled=""[^>]*>.*?Personal templates/s)
})

test("existing chat uses a compact menu trigger instead of an inline row", () => {
  const markup = renderToStaticMarkup(
    <QuickActions starters={starters} templates={[]} saveTemplates={saveTemplates} disabled={false} compact onApply={() => {}} />,
  )
  assert.ok(markup.includes("quick-actions-menu-trigger"))
  assert.ok(markup.includes('aria-label="Quick actions"'))
  assert.ok(!markup.includes("quick-actions-row"))
  const disabled = renderToStaticMarkup(
    <QuickActions starters={starters} templates={[]} saveTemplates={saveTemplates} disabled compact onApply={() => {}} />,
  )
  assert.match(disabled, /<button[^>]*quick-actions-menu-trigger[^>]*disabled=""/)
  assert.match(disabled, /<button[^>]*aria-label="Quick actions"/)
})

test("quick actions copy follows the active locale", () => {
  setLocale("ru")
  try {
    const markup = renderToStaticMarkup(
      <QuickActions starters={starters} templates={[]} saveTemplates={saveTemplates} disabled={false} onApply={() => {}} />,
    )
    assert.ok(markup.includes('aria-label="Быстрые действия"'))
    assert.ok(markup.includes("Личные шаблоны"))
    const compact = renderToStaticMarkup(
      <QuickActions starters={starters} templates={[]} saveTemplates={saveTemplates} disabled={false} compact onApply={() => {}} />,
    )
    assert.ok(compact.includes('aria-label="Быстрые действия"'))
  } finally {
    setLocale("en")
  }
})

function buttonOpeningTag(markup: string, text: string): string {
  const index = markup.indexOf(text)
  const start = markup.lastIndexOf("<button", index)
  return markup.slice(start, markup.indexOf(">", start) + 1)
}

function hasDisabledAttribute(tag: string): boolean {
  return /(?:^|\s)disabled(?=[\s=>])/.test(tag.replace(/\sclass="[^"]*"/g, ""))
}

test("search for personal templates appears in the action row only with templates", () => {
  const withoutTemplates = renderToStaticMarkup(
    <QuickActions starters={starters} templates={[]} saveTemplates={saveTemplates} disabled={false} onApply={() => {}} />,
  )
  assert.ok(!withoutTemplates.includes("Search personal templates"))
  assert.ok(withoutTemplates.includes("Personal templates"))

  const templates = [{ label: "My template", prompt: "Fill this" }]
  const markup = renderToStaticMarkup(
    <QuickActions starters={starters} templates={templates} saveTemplates={saveTemplates} disabled={false} onApply={() => {}} />,
  )
  assert.ok(markup.includes("Search personal templates"))
  assert.ok(!hasDisabledAttribute(buttonOpeningTag(markup, "Search personal templates")))
  const disabled = renderToStaticMarkup(
    <QuickActions starters={starters} templates={templates} saveTemplates={saveTemplates} disabled onApply={() => {}} />,
  )
  assert.ok(hasDisabledAttribute(buttonOpeningTag(disabled, "Search personal templates")))
  setLocale("ru")
  try {
    const ru = renderToStaticMarkup(
      <QuickActions starters={starters} templates={templates} saveTemplates={saveTemplates} disabled={false} onApply={() => {}} />,
    )
    assert.ok(ru.includes("Поиск личных шаблонов"))
  } finally {
    setLocale("en")
  }
})
