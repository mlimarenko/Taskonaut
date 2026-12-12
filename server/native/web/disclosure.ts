import type { KeyboardEvent } from "react"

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
