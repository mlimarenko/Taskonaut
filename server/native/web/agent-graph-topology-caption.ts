// One owner for the text that names a transition on the shared agent-graph
// topology. A route carries every outcome label that selects it, and a route
// without a next block also names where it goes, so no label collapses into a
// count of hidden outcomes.

export type TransitionCaption = {
  /** Visible text, abbreviated so a long authored label still fits the canvas. */
  text: string
  /** Exact authored labels and destination for the accessible name and title. */
  description: string
}

/** Shorten one authored label without hiding which label it is. */
export function abbreviateLabel(label: string, limit = 18): string {
  const trimmed = label.trim()
  return trimmed.length > limit ? `${trimmed.slice(0, limit - 1)}…` : trimmed
}

/**
 * Name every outcome the route carries. The destination is added when the arrow
 * alone cannot show it: a run that ends here, or several outcomes sharing one
 * next block. `limit` shortens only the visible text; the exact authored labels
 * stay in the description, which the title and the accessible name read out.
 */
export function transitionCaption(outcomes: readonly string[], destination: string | null, limit = 18): TransitionCaption {
  const labels = outcomes.map(item => item.trim()).filter(Boolean)
  const join = (list: string, target: string | null) => target === null ? list : [list, target].filter(Boolean).join(" → ")
  return {
    text: join(labels.map(item => abbreviateLabel(item, limit)).join(", "), destination === null ? null : abbreviateLabel(destination, limit + 6)),
    description: join(labels.join(", "), destination),
  }
}
