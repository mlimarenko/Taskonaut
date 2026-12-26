import assert from "node:assert/strict"
import test from "node:test"
import { withMountedDom } from "./dom-harness"

test("mounted personal-template search dialog filters, applies without sending and cancels with Escape", async () => {
  await withMountedDom(1024, async ({ document, container, render, act, settle }) => {
    const React = await import("react")
    const { QuickActions } = await import("./quick-actions")
    const { setLocale } = await import("./i18n")

    setLocale("en")
    const templates = [
      { label: "Release", prompt: "Open the release checklist" },
      { label: "Daily review", prompt: "Проверь журнал и статус за ночь" },
    ]
    const saveTemplates = async (next: { label: string; prompt: string }[]) => next

    const applied: string[] = []
    function Harness() {
      const [draft, setDraft] = React.useState("Existing draft")
      return (
        <div>
          <textarea aria-label="draft" value={draft} onChange={event => setDraft(event.target.value)} />
          <QuickActions
            starters={[]}
            templates={templates}
            saveTemplates={saveTemplates}
            disabled={false}
            onApply={prompt => {
              applied.push(prompt)
              setDraft(draft ? `${draft}\n\n${prompt}` : prompt)
            }}
          />
        </div>
      )
    }

    await render(<Harness />)

    const draft = container.querySelector("textarea")
    assert.ok(draft)
    const searchButton = [...container.querySelectorAll("button")]
      .find(button => button.textContent?.includes("Search personal templates"))
    assert.ok(searchButton)

    await act(async () => {
      searchButton.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
    })
    await settle()
    let dialog = document.querySelector('[role="dialog"]')
    assert.ok(dialog)
    assert.match(dialog.textContent ?? "", /Search personal templates/)
    const searchInput = dialog.querySelector("input")
    assert.ok(searchInput)

    const setInputValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
    await act(async () => {
      setInputValue.call(searchInput, "  ЖУРНАЛ  ")
      searchInput.dispatchEvent(new Event("input", { bubbles: true }))
    })
    const results = [...dialog.querySelectorAll("li button")].map(button => (button.textContent ?? "").trim())
    assert.deepEqual(results, ["Daily reviewПроверь журнал и статус за ночь"])

    await act(async () => {
      dialog!.querySelector("li button")!.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
    })
    await settle()
    assert.equal(document.querySelector('[role="dialog"]'), null)
    assert.deepEqual(applied, ["Проверь журнал и статус за ночь"])
    assert.equal(draft.value, "Existing draft\n\nПроверь журнал и статус за ночь")

    await act(async () => {
      searchButton.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
    })
    dialog = document.querySelector('[role="dialog"]')
    assert.ok(dialog)
    const cancelInput = dialog.querySelector("input")
    assert.ok(cancelInput)
    await act(async () => {
      setInputValue.call(cancelInput, "release")
      cancelInput.dispatchEvent(new Event("input", { bubbles: true }))
    })
    await act(async () => {
      cancelInput.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }))
    })
    await settle()
    assert.equal(document.querySelector('[role="dialog"]'), null)
    assert.deepEqual(applied, ["Проверь журнал и статус за ночь"])
    assert.equal(draft.value, "Existing draft\n\nПроверь журнал и статус за ночь")
  })
})

test("mounted personal-template management saves through account preferences and rolls back on failure", async () => {
  await withMountedDom(1024, async ({ document, container, render, act, settle }) => {
    const React = await import("react")
    const { QuickActions } = await import("./quick-actions")
    const { setLocale } = await import("./i18n")

    setLocale("en")
    const saved: { label: string; prompt: string }[][] = []
    let fail = false
    const saveTemplates = async (templates: { label: string; prompt: string }[]) => {
      if (fail) throw new Error("save failed")
      saved.push(templates)
      return templates
    }
    function Harness() {
      const [templates, setTemplates] = React.useState<{ label: string; prompt: string }[]>([])
      return <QuickActions starters={[]} templates={templates} disabled={false} onApply={() => {}}
        saveTemplates={async next => {
          const stored = await saveTemplates(next)
          setTemplates(stored)
          return stored
        }} />
    }

    await render(<Harness />)
    const buttonWithText = (text: string) => [...document.querySelectorAll("button")]
      .find(button => button.textContent?.includes(text))
    const click = async (button: Element | undefined | null) => {
      assert.ok(button)
      await act(async () => {
        button.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
      })
      await settle()
    }

    await click(buttonWithText("Personal templates"))
    let dialog = document.querySelector('[role="dialog"]')
    assert.ok(dialog)
    await click(buttonWithText("Add template"))
    dialog = document.querySelector('[role="dialog"]')
    assert.ok(dialog)
    const setInputValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
    const setTextareaValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!
    const labelInput = dialog.querySelector("input")
    const promptInput = dialog.querySelector("textarea")
    assert.ok(labelInput && promptInput)
    await act(async () => {
      setInputValue.call(labelInput, "Daily")
      labelInput.dispatchEvent(new Event("input", { bubbles: true }))
      setTextareaValue.call(promptInput, "Run daily")
      promptInput.dispatchEvent(new Event("input", { bubbles: true }))
    })
    await click(buttonWithText("Save template"))
    assert.deepEqual(saved, [[{ label: "Daily", prompt: "Run daily" }]])
    assert.match(document.querySelector('[role="dialog"]')?.textContent ?? "", /DailyRun daily/)

    fail = true
    await click([...document.querySelectorAll('[role="dialog"] button')]
      .find(button => button.textContent?.trim() === "Delete"))
    await click([...document.querySelectorAll('[role="dialog"] button')]
      .find(button => button.textContent?.trim() === "Delete template"))
    dialog = document.querySelector('[role="dialog"]')
    assert.match(dialog?.textContent ?? "", /Templates could not be saved to your account/)
    assert.match(dialog?.textContent ?? "", /DailyRun daily/)
    assert.equal(saved.length, 1)
  })
})
