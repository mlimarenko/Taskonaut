export type { GeneralPreferencesOutput as GeneralPreferences } from "./generated/api"
import type { Me } from "./generated/api"

type AccountPreferences = Pick<Me, "csrf" | "preferences"> & { user: Pick<Me["user"], "id"> }

/** An older account read may update authority, but not undo a newer saved locale. */
export function reconcileAccountPreferences<T extends AccountPreferences>(current: AccountPreferences | null, incoming: T, readRevision: number, localeRevision: number): T {
  if (!current || current.user.id !== incoming.user.id || current.csrf !== incoming.csrf || localeRevision <= readRevision) return incoming
  return { ...incoming, preferences: { ...incoming.preferences, locale: current.preferences.locale } }
}
