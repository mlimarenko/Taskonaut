import { sessionKey, type SidebarSession } from "./session-actions"
import type { SessionListPreferencesInput, SessionListPreferencesOutput } from "./generated/api"
import type { sessionTree } from "./session-tree"

export type Preferences = {
  mode: "folders" | "date" | "unread" | "none"
  sort: "manual" | "recent" | "title"
  time: boolean; folder: boolean; counts: boolean; unreadOnly: boolean; order: string[]
}

export function sessionListPreferences(value: SessionListPreferencesOutput): Preferences {
  return {
    mode: value.mode,
    sort: value.sort,
    time: value.time,
    folder: value.folder,
    counts: value.counts,
    unreadOnly: value.unread_only,
    order: [...new Set(value.order)],
  }
}

export function sessionListPreferencesUpdate(prefs: Preferences): SessionListPreferencesInput {
  return {
    mode: prefs.mode,
    sort: prefs.sort,
    time: prefs.time,
    folder: prefs.folder,
    counts: prefs.counts,
    unread_only: prefs.unreadOnly,
    order: [...new Set(prefs.order)],
  }
}

// Keep unloaded pages and temporarily filtered rows in their original slots.
export function moveSession(order: string[], visible: string[], from: string, to: string, after: boolean) {
  if (from === to || !visible.includes(from) || !visible.includes(to)) return order
  const next = visible.filter(key => key !== from)
  next.splice(next.indexOf(to) + Number(after), 0, from)
  const slots = new Set(visible)
  let index = 0
  return [...new Set([...order, ...visible])].map(key => slots.has(key) ? next[index++] : key)
}

export function sessionGroups(tree: ReturnType<typeof sessionTree>, prefs: Pick<Preferences, "mode" | "order" | "unreadOnly"> & Partial<Pick<Preferences, "sort">>, now = new Date()) {
  const unread = new Set<string>()
  const activity = new Map<string, number>()
  function visit(row: SidebarSession) {
    const key = sessionKey(row)
    if (row.unread) unread.add(key)
    let updated = Date.parse(row.updated_at ?? "") || 0
    for (const child of tree.children.get(key) ?? []) {
      visit(child)
      const childKey = sessionKey(child)
      if (unread.has(childKey)) unread.add(key)
      updated = Math.max(updated, activity.get(childKey)!)
    }
    activity.set(key, updated)
  }
  tree.roots.forEach(visit)
  const visible = (row: SidebarSession) => !prefs.unreadOnly || unread.has(sessionKey(row))
  const roots = tree.roots.filter(visible)
  const groups = new Map<string, SidebarSession[]>()
  if (prefs.sort === "manual") {
    const rank = new Map(prefs.order.map((key, index) => [key, index]))
    roots.sort((a, b) => (rank.get(sessionKey(a)) ?? rank.size) - (rank.get(sessionKey(b)) ?? rank.size))
  } else if (prefs.sort === "title") {
    roots.sort((a, b) => a.title.localeCompare(b.title, undefined, { numeric: true }))
  } else {
    roots.sort((a, b) => activity.get(sessionKey(b))! - activity.get(sessionKey(a))!)
  }
  if (prefs.mode === "date" || prefs.mode === "unread") {
    const midnight = (offset: number) => new Date(now.getFullYear(), now.getMonth(), now.getDate() - offset).getTime()
    const today = midnight(0), yesterday = midnight(1), week = midnight(7)
    const keys = prefs.mode === "date" ? ["today", "yesterday", "lastWeek", "older"] : ["unread", "read"]
    keys.forEach(key => groups.set(key, []))
    for (const row of roots) {
      const key = sessionKey(row), time = activity.get(key)!
      const group = prefs.mode === "unread" ? (unread.has(key) ? "unread" : "read")
        : time >= today ? "today" : time >= yesterday ? "yesterday" : time >= week ? "lastWeek" : "older"
      groups.get(group)!.push(row)
    }
  }
  return { roots, groups, visible }
}
