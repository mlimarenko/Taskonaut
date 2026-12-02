/** The composer control must state why it shows no connections, not just "0". */
export type ConnectionTriggerKind = "loading" | "failed" | "none-available" | "none-selected" | "selected"

export function connectionTriggerKind(input: { loading: boolean; failed: boolean; available: boolean; selected: number }): ConnectionTriggerKind {
  if (input.loading) return "loading"
  if (input.failed) return "failed"
  if (!input.available) return "none-available"
  return input.selected === 0 ? "none-selected" : "selected"
}

/**
 * A connection answer belongs to the authorization context that produced it.
 * A catalog refresh keeps it; another actor, visibility or session turns it into
 * a pending review instead of inheriting the previous grants.
 */
export type ConnectionChoice = { scope: string | null; ids: string[] } | null

/** The context moved: keep the ids as review evidence, never as an active answer. */
export function carryConnectionChoice(previous: ConnectionChoice, scope: string): ConnectionChoice {
  return previous && previous.scope !== scope && previous.scope !== null ? { scope: null, ids: previous.ids } : previous
}

/** Defaults seed the first catalog answer of a context; a decision or a pending review is never replaced. */
export function seedConnectionChoice(previous: ConnectionChoice, scope: string, defaults: readonly string[]): ConnectionChoice {
  return previous ?? { scope, ids: [...new Set(defaults)] }
}

export function connectionChoiceChosen(choice: ConnectionChoice, scope: string): choice is { scope: string; ids: string[] } {
  return choice !== null && choice.scope === scope
}

export function connectionChoiceChanged(choice: ConnectionChoice, scope: string): boolean {
  return choice !== null && choice.scope !== scope
}
