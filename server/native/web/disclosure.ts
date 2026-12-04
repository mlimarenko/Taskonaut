import type { KeyboardEvent } from "react"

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
    details.querySelector<HTMLElement>(":scope > summary")?.focus({ preventScroll: true })
  })
}
