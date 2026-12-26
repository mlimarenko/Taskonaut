import { useEffectEvent, useLayoutEffect, type KeyboardEvent } from "react"

// Radix may still have the parent layer registered when a nested editor opens.
export function useEditorEscape(open: boolean, close: () => void) {
  const closeNow = useEffectEvent(close)
  useLayoutEffect(() => {
    if (!open) return
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return
      event.stopPropagation()
      if (event.isComposing) return
      event.preventDefault()
      closeNow()
    }
    window.addEventListener("keydown", escape, true)
    return () => window.removeEventListener("keydown", escape, true)
  }, [open])
}

// A delayed close must not take focus back from a newly focused control.
export function focusUnclaimed() {
  return !document.activeElement || document.activeElement === document.body
}

export function closeLayerOnEscape(event: KeyboardEvent<HTMLElement>, close: () => void) {
  if (event.key !== "Escape" || event.defaultPrevented || !event.currentTarget.contains(event.target as Node)) return
  event.preventDefault()
  event.stopPropagation()
  close()
}

export function closeDetailsOnEscape(event: KeyboardEvent<HTMLDetailsElement>) {
  const details = event.currentTarget
  if (details.open) closeLayerOnEscape(event, () => {
    details.open = false
    details.querySelector<HTMLElement>(":scope > summary")?.focus()
  })
}
