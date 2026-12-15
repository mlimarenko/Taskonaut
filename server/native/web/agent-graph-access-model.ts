import type { GraphAccess } from "./generated/api"

/** Editable part of a graph's sharing state; capability flags stay server-owned. */
export type GraphAccessDraft = Pick<GraphAccess, "owner_id" | "visibility" | "viewer_ids" | "editor_ids">

export type GraphVisibility = GraphAccess["visibility"]
export type GraphUserRole = "none" | "run" | "edit"

/** Library filters are access filters, not publication-state filters. */
export type GraphLibraryFilter = "all" | "available" | "mine" | "shared" | "internal" | "archived"

export interface GraphFilterRow {
  ownerId: string | null
  visibility: GraphVisibility | null
  available: boolean
  internal: boolean
  retired: boolean
}

/** The role one person holds on a graph; owner and editor keep separate authority. */
export function graphUserRole(access: GraphAccessDraft, userId: string): GraphUserRole {
  if (access.editor_ids.includes(userId)) return "edit"
  return access.viewer_ids.includes(userId) ? "run" : "none"
}

/**
 * One person has one role. Choosing edit implies run, so it leaves the viewer
 * list; choosing run leaves the editor list. The owner never keeps a second role.
 */
export function setGraphUserRole(access: GraphAccessDraft, userId: string, role: GraphUserRole): GraphAccessDraft {
  const viewer = access.viewer_ids.filter(id => id !== userId)
  const editor = access.editor_ids.filter(id => id !== userId)
  if (role === "run") viewer.push(userId)
  if (role === "edit") editor.push(userId)
  return { ...access, viewer_ids: viewer, editor_ids: editor }
}

/** Visibility decides which lists are meaningful; stale roles are removed on change. */
export function setGraphVisibility(access: GraphAccessDraft, visibility: GraphVisibility): GraphAccessDraft {
  if (visibility === "private") return { ...access, visibility, viewer_ids: [], editor_ids: [] }
  if (visibility === "shared") return { ...access, visibility, viewer_ids: [] }
  return { ...access, visibility }
}

/** Remove the owner and duplicates from both lists before saving. */
export function normalizeGraphAccess(access: GraphAccessDraft): GraphAccessDraft {
  const once = (ids: readonly string[]) => [...new Set(ids)].filter(id => id !== access.owner_id)
  const editor_ids = once(access.editor_ids)
  const viewer_ids = once(access.viewer_ids).filter(id => !editor_ids.includes(id))
  if (access.visibility === "private") return { ...access, viewer_ids: [], editor_ids: [] }
  if (access.visibility === "shared") return { ...access, viewer_ids: [], editor_ids }
  return { ...access, viewer_ids, editor_ids }
}

export function graphAccessDraft(access: GraphAccess): GraphAccessDraft {
  return {
    owner_id: access.owner_id,
    visibility: access.visibility,
    viewer_ids: [...access.viewer_ids],
    editor_ids: [...access.editor_ids],
  }
}

export function graphAccessChanged(access: GraphAccess, draft: GraphAccessDraft): boolean {
  return access.owner_id !== draft.owner_id
    || access.visibility !== draft.visibility
    || access.viewer_ids.join("\n") !== draft.viewer_ids.join("\n")
    || access.editor_ids.join("\n") !== draft.editor_ids.join("\n")
}

export function graphMatchesFilter(row: GraphFilterRow, filter: GraphLibraryFilter, userId: string): boolean {
  if (filter === "all") return true
  if (filter === "available") return row.available
  if (filter === "mine") return row.ownerId === userId
  if (filter === "shared") return row.visibility === "shared"
  if (filter === "internal") return row.internal
  return row.retired
}

export function graphLibraryFilters(isAdmin: boolean): readonly GraphLibraryFilter[] {
  return isAdmin ? ["all", "available", "mine", "shared", "internal", "archived"] : ["all", "available", "mine", "shared"]
}

export function graphVisibilityKey(visibility: GraphVisibility) {
  return visibility === "private" ? "graphs.visibilityPrivate" as const
    : visibility === "selected" ? "graphs.visibilitySelected" as const
      : "graphs.visibilityShared" as const
}

export function graphVisibilityHelpKey(visibility: GraphVisibility) {
  return visibility === "private" ? "graphs.visibilityHelp.private" as const
    : visibility === "selected" ? "graphs.visibilityHelp.selected" as const
      : "graphs.visibilityHelp.shared" as const
}
