import assert from "node:assert/strict"
import test from "node:test"
import { withMountedDom } from "./dom-harness"

test("session action menu navigates with keyboard, skips disabled items and closes with Escape in a narrow viewport", async () => {
  await withMountedDom(360, async ({ document, container, render, act, settle }) => {
    const React = await import("react")
    const { ActionItem, ActionMenu } = await import("./session-actions")
    const calls: string[] = []

    await render(
      <ActionMenu label="Session actions">
        {close => <>
          <ActionItem onClick={() => { calls.push("rename"); close() }}>Rename</ActionItem>
          <ActionItem onClick={() => { calls.push("copy"); close() }}>Copy</ActionItem>
          <ActionItem disabled onClick={() => calls.push("disabled")}>Disabled</ActionItem>
        </>}
      </ActionMenu>,
    )

    const trigger = container.querySelector<HTMLButtonElement>('button[aria-label="Session actions"]')
    assert.ok(trigger)
    await act(async () => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
    })
    await settle()

    let menu = document.querySelector<HTMLElement>('[role="menu"]')
    assert.ok(menu)
    assert.equal(menu.getAttribute("data-side"), "bottom")

    const items = [...menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]:not(:disabled)')]
    assert.deepEqual(items.map(item => item.textContent), ["Rename", "Copy"])
    const press = async (key: string) => {
      await act(async () => {
        (document.activeElement ?? menu!).dispatchEvent(new KeyboardEvent("keydown", {
          key, code: key, bubbles: true, cancelable: true,
        }))
      })
    }

    items[0].focus()
    await press("ArrowDown")
    assert.equal(document.activeElement, items[1])
    await press("ArrowDown")
    assert.equal(document.activeElement, items[0])
    await press("ArrowUp")
    assert.equal(document.activeElement, items[1])
    await press("Home")
    assert.equal(document.activeElement, items[0])
    await press("End")
    assert.equal(document.activeElement, items[1])
    await act(async () => {
      items[1].dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
    })
    await settle()
    menu = document.querySelector<HTMLElement>('[role="menu"]')
    assert.equal(menu, null)
    assert.deepEqual(calls, ["copy"])

    await act(async () => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
    })
    await settle()
    menu = document.querySelector<HTMLElement>('[role="menu"]')
    assert.ok(menu)
    items[0].focus()
    await press("Escape")
    await settle()
    assert.equal(document.querySelector('[role="menu"]'), null)
  })
})

test("session action menu opens to the right on a wide viewport", async () => {
  await withMountedDom(1024, async ({ document, container, render, act, settle }) => {
    const React = await import("react")
    const { ActionItem, ActionMenu } = await import("./session-actions")

    await render(
      <ActionMenu label="Session actions">
        {close => <ActionItem onClick={close}>Rename</ActionItem>}
      </ActionMenu>,
    )

    const trigger = container.querySelector<HTMLButtonElement>('button[aria-label="Session actions"]')
    assert.ok(trigger)
    await act(async () => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }))
    })
    await settle()
    const menu = document.querySelector<HTMLElement>('[role="menu"]')
    assert.ok(menu)
    assert.equal(menu.getAttribute("data-side"), "right")
  })
})
