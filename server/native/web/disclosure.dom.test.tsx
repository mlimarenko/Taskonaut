import assert from "node:assert/strict"
import test from "node:test"
import { withMountedDom } from "./dom-harness"

test("Escape keeps one subscribed listener across inline close callbacks and cleans up", async () => {
  await withMountedDom(1024, async ({ window, render, act, settle }) => {
    const React = await import("react")
    const { useEditorEscape } = await import("./disclosure")
    let added = 0, removed = 0
    const add = window.addEventListener.bind(window)
    const remove = window.removeEventListener.bind(window)
    window.addEventListener = ((type: string, listener: EventListenerOrEventListenerObject, options?: boolean | AddEventListenerOptions) => {
      if (type === "keydown") added++
      return add(type, listener, options)
    }) as typeof window.addEventListener
    window.removeEventListener = ((type: string, listener: EventListenerOrEventListenerObject, options?: boolean | EventListenerOptions) => {
      if (type === "keydown") removed++
      return remove(type, listener, options)
    }) as typeof window.removeEventListener

    const closed: number[] = []
    function Harness({ open, id }: { open: boolean; id: number }) {
      useEditorEscape(open, () => closed.push(id))
      return null
    }

    await render(<Harness open id={1} />)
    await settle()
    assert.equal(added, 1)
    await render(<Harness open id={2} />)
    await settle()
    assert.equal(added, 1, "a new inline close callback must not resubscribe")
    assert.equal(removed, 0)

    await act(async () => {
      window.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }))
    })
    assert.deepEqual(closed, [2], "the subscribed effect event calls the latest callback")

    await render(<Harness open={false} id={2} />)
    await settle()
    assert.equal(removed, 1, "closing removes the listener")
    await act(async () => {
      window.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }))
    })
    assert.deepEqual(closed, [2])

    await render(<Harness open id={3} />)
    await settle()
    assert.equal(added, 2)
    await render(null)
    await settle()
    assert.equal(removed, 2, "unmounting removes the listener")
  })
})
