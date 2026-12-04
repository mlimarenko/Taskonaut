import type { AgentGraphDefinitionOutput } from "./generated/api"

/** Editable state that a settings route change must not discard. */
export type GraphEditorDraft = {
  definition: AgentGraphDefinitionOutput
  baseline: AgentGraphDefinitionOutput
  version: number
  selected: string
  scope: "block" | "graph"
  blockTab: "settings" | "data" | "transitions"
  pane: "stage" | "inspector"
}

/**
 * One in-memory draft per graph while the SPA session lives. Leaving Settings
 * for another page remounts the editor, so the route change would otherwise
 * restore the last saved definition and silently drop authored edits.
 */
const drafts = new Map<string, GraphEditorDraft>()

export function readGraphEditorDraft(graphId: string, version: number): GraphEditorDraft | null {
  const draft = drafts.get(graphId)
  if (!draft || draft.version !== version) return null
  return draft
}

export function writeGraphEditorDraft(graphId: string, draft: GraphEditorDraft): void {
  if (graphId) drafts.set(graphId, draft)
}

export function clearGraphEditorDraft(graphId: string): void {
  drafts.delete(graphId)
}
