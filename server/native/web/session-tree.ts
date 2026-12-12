import { sessionIsReadOnly, sessionKey, type SidebarSession } from "./session-actions"

/** Native ancestry is independent of source-qualified historical session IDs. */
export function sessionTree(sessions: SidebarSession[]) {
  const byKey = new Map(sessions.map(row => [sessionKey(row), row]))
  const parents = new Map<string, SidebarSession>()
  const children = new Map<string, SidebarSession[]>()
  const roots: SidebarSession[] = []
  const orphans: SidebarSession[] = []
  const rank = new Map(sessions.map((row, index) => [sessionKey(row), index]))
  const reachableParent = (row: SidebarSession) => {
    if (sessionIsReadOnly(row)) return undefined
    const parent = byKey.get(`native:${row.parent_session_id}`)
    const seen = new Set([sessionKey(row)])
    let cursor = parent
    while (cursor) {
      const key = sessionKey(cursor)
      if (seen.has(key) || cursor.deleted || cursor.deleting || sessionIsReadOnly(cursor)) return undefined
      if (!cursor.parent_session_id) return parent
      seen.add(key)
      cursor = byKey.get(`native:${cursor.parent_session_id}`)
    }
  }
  for (const row of sessions) {
    if (row.deleted) continue
    if (!row.parent_session_id) { roots.push(row); continue }
    const parent = reachableParent(row)
    if (!parent) { orphans.push(row); continue }
    // Personal placement changes where the branch is drawn, not its ancestry.
    if (row.pinned || row.folder) { roots.push(row); continue }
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
  roots.sort((a, b) => rank.get(sessionKey(a))! - rank.get(sessionKey(b))!)
  return { roots, children, parents, orphans }
}
