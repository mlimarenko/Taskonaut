import assert from "node:assert/strict"
import test from "node:test"
import type { JSDOM } from "jsdom"
import { withMountedDom } from "./dom-harness"

function countKeydown(window: JSDOM["window"]) {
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
  return { get added() { return added }, get removed() { return removed } }
}

test("the workspace shortcut stays subscribed while open state and callbacks change on desktop", async () => {
  await withMountedDom(1024, async ({ window, render, act, settle }) => {
    const React = await import("react")
    const { WorkspaceOverlay } = await import("./workspace-overlay")
    const listeners = countKeydown(window)
    const changes: number[] = []
    function Harness({ open, id, callback }: { open: boolean; id: number; callback?: (next: boolean) => void }) {
      return <WorkspaceOverlay open={open} onOpenChange={next => { changes.push(id); callback?.(next) }}>
        <div />
      </WorkspaceOverlay>
    }

    await render(<Harness open id={1} />)
    await settle()
    assert.equal(listeners.added, 1)
    await render(<Harness open id={2} />)
    await settle()
    assert.equal(listeners.added, 1, "new callbacks must not resubscribe the shortcut")
    await act(async () => {
      window.dispatchEvent(new window.KeyboardEvent("keydown", { key: ".", metaKey: true, bubbles: true, cancelable: true }))
    })
    assert.deepEqual(changes, [2])

    await render(<Harness open={false} id={3} />)
    await settle()
    assert.equal(listeners.added, 1)
    await act(async () => {
      window.dispatchEvent(new window.KeyboardEvent("keydown", { key: ".", ctrlKey: true, bubbles: true, cancelable: true }))
    })
    assert.deepEqual(changes, [2, 3])

    await render(null)
    await settle()
    assert.equal(listeners.removed, 1, "unmounting removes the shortcut listener")
  })
})

test("a narrow visible panel covers the overlay, closes it and suppresses the shortcut", async () => {
  await withMountedDom(390, async ({ window, render, act, settle }) => {
    const React = await import("react")
    const { WorkspaceOverlay } = await import("./workspace-overlay")
    const changes: number[] = []
    function Harness({ id, panelVisible, expanded }: { id: number; panelVisible: boolean; expanded: boolean }) {
      return <WorkspaceOverlay open onOpenChange={() => changes.push(id)} panelVisible={panelVisible} panelExpanded={expanded}>
        <div />
      </WorkspaceOverlay>
    }

    await render(<Harness id={1} panelVisible={false} expanded={false} />)
    await settle()
    assert.deepEqual(changes, [], "without a visible panel the narrow overlay stays open")
    await render(<Harness id={2} panelVisible expanded={false} />)
    await settle()
    assert.deepEqual(changes, [2], "covering the overlay closes it through the latest callback")
    await act(async () => {
      window.dispatchEvent(new window.KeyboardEvent("keydown", { key: ".", metaKey: true, bubbles: true, cancelable: true }))
    })
    assert.deepEqual(changes, [2], "the shortcut stays suppressed while covered")
  })
})
