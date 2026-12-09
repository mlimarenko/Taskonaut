import { sessionIsReadOnly, sessionKey, type SidebarSession } from "./session-actions"

/** Native ancestry is independent of source-qualified historical session IDs. */
export function sessionTree(sessions: SidebarSession[]) {
  const byKey = new Map(sessions.map(row => [sessionKey(row), row]))
  const parents = new Map<string, SidebarSession>()
  const children = new Map<string, SidebarSession[]>()
  const orphans: SidebarSession[] = []
  const rank = new Map(sessions.map((row, index) => [sessionKey(row), index]))
  const candidate = (row: SidebarSession) => {
    if (sessionIsReadOnly(row) || row.pinned || row.folder || !row.parent_session_id) return undefined
    const parent = byKey.get(`native:${row.parent_session_id}`)
    return parent && !parent.deleted && !sessionIsReadOnly(parent) ? parent : undefined
  }
  for (const row of sessions) {
    if (!row.parent_session_id) continue
    const parent = candidate(row)
    if (!parent) { orphans.push(row); continue }
    const seen = new Set([sessionKey(row)])
    let cursor: SidebarSession | undefined = parent, cycle = false
    while (cursor) {
      const key = sessionKey(cursor)
      if (seen.has(key)) { cycle = true; break }
      seen.add(key); cursor = candidate(cursor)
    }
    if (cycle) { orphans.push(row); continue }
    parents.set(sessionKey(row), parent)
    const siblings = children.get(sessionKey(parent)) ?? []
    siblings.push(row); children.set(sessionKey(parent), siblings)
  }
  // A child's recent activity keeps its family reachable near the top.
  for (const row of sessions) {
    let parent = parents.get(sessionKey(row))
    while (parent) {
      const key = sessionKey(parent)
      rank.set(key, Math.min(rank.get(key)!, rank.get(sessionKey(row))!))
      parent = parents.get(key)
    }
  }
  const roots = sessions.filter(row => !row.deleted && !row.parent_session_id && !parents.has(sessionKey(row)))
    .sort((a, b) => rank.get(sessionKey(a))! - rank.get(sessionKey(b))!)
  return { roots, children, parents, orphans }
}
