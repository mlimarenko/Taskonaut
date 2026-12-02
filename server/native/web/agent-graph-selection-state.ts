import type { GraphConfigurationOutput, GraphPublication, GraphReference, ModelDescriptor, ModelSelectionInput } from "./generated/api"

/** Model selection belongs to agent entries, never to model-free execution. */
export function selectGraphEntry(publication: GraphPublication | undefined, models: readonly ModelDescriptor[], requested: ModelSelectionInput | null) {
  const entry = publication?.definition.nodes.find(node => node.id === publication.definition.entry_node_id)
  const canOverride = entry?.kind === "agent" && Boolean(publication?.definition.allow_entry_override)
  const override = canOverride ? requested : null
  const effective = entry?.kind === "agent" ? override ?? entry.selection : null
  const descriptor = models.find(model => model.alias === effective?.model)
  const supportedEffort = effective?.effort == null || descriptor?.supported_efforts.includes(effective.effort)
  const supportedEntry = entry?.kind === "agent" || entry?.kind === "deterministic"
    || entry?.kind === "condition" || entry?.kind === "workspace" || entry?.kind === "wait"
  // Keep the two agent blockers apart so the request notice can name the real one.
  const modelAvailable = entry?.kind !== "agent" || Boolean(descriptor)
  const ready = Boolean(publication && supportedEntry && modelAvailable && supportedEffort)
  const configuration: GraphConfigurationOutput | null = ready && publication ? {
    graph: publication.graph,
    selection: override ? { model: override.model, effort: override.effort ?? null } : null,
  } : null
  return { entry, canOverride, override, effective, supportedEntry, modelAvailable, effortSupported: supportedEffort, configuration }
}

/** A local draft wins, then the session's stored choice, then the graph entry default. */
export function resolveEntryChoice<T>(draft: T | null, hasDraft: boolean, persisted: T | null | undefined, entryDefault: T | null | undefined): T | null {
  if (hasDraft) return draft
  if (persisted) return persisted
  return entryDefault ?? null
}

/** One row of the shared graph chooser: the pinned revision, or the newest one that can start. */
export type GraphChoice = {
  graph: GraphReference
  name: string
  /** Highest published revision, so a pinned older choice can show its revision. */
  latestRevision: number
  /** The exact workspace default reference; only known when the catalog fetched it. */
  workspaceDefault: boolean
}

function admissible(publication: GraphPublication, models: readonly ModelDescriptor[]): boolean {
  return selectGraphEntry(publication, models, null).configuration !== null
}

/**
 * The published catalog holds every revision, so the chooser keeps one row per
 * graph. A pinned reference wins for its own graph and is shown exactly as
 * stored, even when it is older; a vanished pin never becomes another revision.
 * The workspace default answers for its graph only when that graph has no pin,
 * and choosing another graph never rewrites it. Every other graph offers its
 * newest admissible revision. The exact default row leads; the rest follow
 * graph-ID order.
 */
export function graphChoices(
  publications: readonly GraphPublication[],
  models: readonly ModelDescriptor[],
  pinned: GraphReference | null,
  workspaceDefault: GraphReference | null,
): GraphChoice[] {
  const groups = new Map<string, { latest: number; newest: GraphPublication | null }>()
  for (const publication of publications) {
    const { id, revision } = publication.graph
    const group = groups.get(id) ?? { latest: 0, newest: null }
    if (revision > group.latest) group.latest = revision
    if (admissible(publication, models) && (!group.newest || group.newest.graph.revision < revision)) group.newest = publication
    groups.set(id, group)
  }
  const choices: GraphChoice[] = []
  for (const id of [...groups.keys()].sort()) {
    const group = groups.get(id)!
    // An explicit choice wins for its graph; otherwise the exact default pins its own ID.
    const fixed = pinned?.id === id ? pinned : workspaceDefault?.id === id ? workspaceDefault : null
    const publication = fixed
      ? publications.find(item => item.graph.id === id && item.graph.revision === fixed.revision) ?? null
      : group.newest
    if (!publication) continue
    choices.push({
      graph: publication.graph,
      name: publication.definition.name,
      latestRevision: group.latest,
      workspaceDefault: workspaceDefault?.id === id && workspaceDefault.revision === publication.graph.revision,
    })
  }
  const exactDefault = choices.findIndex(choice => choice.workspaceDefault)
  if (exactDefault > 0) choices.unshift(...choices.splice(exactDefault, 1))
  return choices
}

/**
 * Presentation only: a graph the account hid leaves the visible chooser. The
 * exact current choice and the workspace default stay listed, so hiding never
 * replaces a selection or strands one, and nothing else about the catalog,
 * publication, pin or admission changes.
 */
export function visibleGraphChoices(
  choices: readonly GraphChoice[],
  hidden: readonly string[],
  keep: GraphReference | null,
): GraphChoice[] {
  if (!hidden.length) return [...choices]
  const hiddenIds = new Set(hidden)
  return choices.filter(choice => !hiddenIds.has(choice.graph.id) || choice.workspaceDefault || keep?.id === choice.graph.id)
}

/** Browser draft of a Home graph choice, before any session stores it. */
export type GraphDraft = { graph: GraphReference; selection: ModelSelectionInput | null }
export type DraftStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">

const efforts = new Set<string>(["none", "minimal", "low", "medium", "high", "xhigh", "max"])

/**
 * One versioned key per signed-in account, following the panel-ratio preference
 * convention. Roles, session IDs and auth tokens stay out of the key so a role
 * change or connection edit does not orphan the draft, while two accounts on one
 * browser still get different slots.
 */
export function graphDraftStorageKey(userId: string): string | null {
  return userId ? `taskonaut:graph-draft:v1:${userId}` : null
}

function validReference(value: unknown): value is GraphReference {
  if (!value || typeof value !== "object") return false
  const candidate = value as { id?: unknown; revision?: unknown }
  return typeof candidate.id === "string" && candidate.id.length > 0 && candidate.id.length <= 200
    && Number.isInteger(candidate.revision) && (candidate.revision as number) > 0
}

function validSelection(value: unknown): value is ModelSelectionInput {
  if (!value || typeof value !== "object") return false
  const candidate = value as { model?: unknown; effort?: unknown }
  return typeof candidate.model === "string" && candidate.model.length > 0 && candidate.model.length <= 200
    && (candidate.effort == null || (typeof candidate.effort === "string" && efforts.has(candidate.effort)))
}

export function decodeGraphDraft(raw: string | null): GraphDraft | null {
  if (!raw || raw.length > 500) return null
  try {
    const value = JSON.parse(raw) as { version?: unknown; graph?: unknown; selection?: unknown } | null
    if (!value || value.version !== 1 || !validReference(value.graph)) return null
    if (value.selection === null) return { graph: value.graph, selection: null }
    if (!validSelection(value.selection)) return null
    return { graph: value.graph, selection: { model: value.selection.model, effort: value.selection.effort ?? null } }
  } catch { return null }
}

export function readGraphDraft(storage: DraftStorage | undefined, key: string | null): GraphDraft | null {
  if (!storage || !key) return null
  try { return decodeGraphDraft(storage.getItem(key)) } catch { return null }
}

export function writeGraphDraft(storage: DraftStorage | undefined, key: string | null, draft: GraphDraft): boolean {
  if (!storage || !key || !validReference(draft.graph) || (draft.selection !== null && !validSelection(draft.selection))) return false
  try {
    storage.setItem(key, JSON.stringify({ version: 1, graph: draft.graph, selection: draft.selection }))
    return true
  } catch { return false }
}

export function clearGraphDraft(storage: DraftStorage | undefined, key: string | null): void {
  if (!storage || !key) return
  try { storage.removeItem(key) } catch { /* A blocked browser store leaves no draft to clear. */ }
}

/**
 * A draft is restored only while its published graph and its allowed entry
 * model are still offered to this account; anything else falls back to the
 * normal default instead of showing or submitting a stale choice.
 */
export function availableGraphDraft(draft: GraphDraft, publications: readonly GraphPublication[], models: readonly ModelDescriptor[]): GraphDraft | null {
  const publication = publications.find(item => item.graph.id === draft.graph.id && item.graph.revision === draft.graph.revision)
  if (!publication) return null
  if (!draft.selection) return draft
  const entry = publication.definition.nodes.find(node => node.id === publication.definition.entry_node_id)
  if (!(publication.definition.allow_entry_override && entry?.kind === "agent")) return { graph: draft.graph, selection: null }
  const descriptor = models.find(model => model.alias === draft.selection!.model)
  if (!descriptor) return null
  return draft.selection.effort == null || descriptor.supported_efforts.includes(draft.selection.effort) ? draft : null
}
