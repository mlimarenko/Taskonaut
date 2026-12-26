import type { GraphConfigurationInput, GraphConfigurationOutput, GraphPinnedRevision, GraphPublication, GraphReference, ModelDescriptor, ModelSelectionInput } from "./generated/api"
import { supportsStep } from "./model-selection"

export function visibleGraphReference(instance: boolean, selected: GraphReference | null | undefined,
  chosen: GraphReference | null | undefined, initial: GraphReference | null | undefined): GraphReference | null {
  return instance ? selected ?? null : chosen ?? initial ?? selected ?? null
}

type GraphEntryKind = GraphPublication["definition"]["nodes"][number]["kind"]

/** The catalog publication and a stored pin describe the same entry shape. */
type GraphEntryView = {
  graph: GraphReference
  name: string
  entry: { id: string; label: string; kind: GraphEntryKind; selection: ModelSelectionInput | null } | null
  allowEntryOverride: boolean
}

function publicationView(publication: GraphPublication | undefined): GraphEntryView | null {
  if (!publication) return null
  const { definition } = publication
  const node = definition.nodes.find(item => item.id === definition.entry_node_id)
  return {
    graph: publication.graph,
    name: definition.name,
    entry: node ? {
      id: node.id, label: node.label, kind: node.kind,
      selection: node.kind === "agent" || node.kind === "decision" ? node.selection : null,
    } : null,
    allowEntryOverride: definition.allow_entry_override,
  }
}

function pinView(pin: GraphPinnedRevision | null | undefined): GraphEntryView | null {
  if (!pin) return null
  return { graph: pin.graph, name: pin.name, entry: pin.entry, allowEntryOverride: pin.allow_entry_override }
}

function selectEntry(view: GraphEntryView | null, models: readonly ModelDescriptor[], requested: ModelSelectionInput | null, requestedFromDraft = false) {
  const entry = view?.entry ?? undefined
  const canOverride = entry?.kind === "agent" && Boolean(view?.allowEntryOverride)
  const override = canOverride ? requested : null
  const effective = entry?.kind === "agent" ? override ?? entry.selection : null
  // Readiness uses the whole catalog, including routes hidden from new choices:
  // a saved pin or fixed graph selection must still launch.
  const descriptor = models.find(model => model.alias === (entry?.kind === "decision" ? entry.selection?.model : effective?.model))
  const supportedEffort = effective?.effort == null || descriptor?.supported_efforts.includes(effective.effort)
  const supportedEntry = entry?.kind === "agent" || entry?.kind === "deterministic"
    || entry?.kind === "condition" || entry?.kind === "workspace" || entry?.kind === "wait" || entry?.kind === "decision"
  // Keep the two agent blockers apart so the request notice can name the real one.
  const modelAvailable = entry?.kind === "agent" || entry?.kind === "decision" ? Boolean(descriptor && supportsStep(descriptor, entry.kind))
    : true
  // A browser draft has no server-retained pin, so the backend admits its
  // explicit model only while that route is offered for new selections. The
  // published fixed model and a server-retained override stay ready as-is.
  const overrideSelectable = !requestedFromDraft || override === null || descriptor?.selectable === true
  const ready = Boolean(view && supportedEntry && modelAvailable && supportedEffort && overrideSelectable)
  const configuration: GraphConfigurationOutput | null = ready && view ? {
    graph: view.graph,
    selection: override ? { model: override.model, effort: override.effort ?? null } : null,
  } : null
  return { entry, canOverride, override, effective, supportedEntry, modelAvailable, effortSupported: supportedEffort, overrideSelectable, configuration }
}

/** Entry readiness from a catalog publication. */
export function selectGraphEntry(publication: GraphPublication | undefined, models: readonly ModelDescriptor[], requested: ModelSelectionInput | null, requestedFromDraft = false) {
  return selectEntry(publicationView(publication), models, requested, requestedFromDraft)
}

/**
 * Entry readiness from the exact stored pin's authorized projection. A graph
 * the account hid from the catalog still resolves here without becoming a new
 * discovery row or a second catalog.
 */
export function selectPinnedEntry(pin: GraphPinnedRevision | null | undefined, models: readonly ModelDescriptor[], requested: ModelSelectionInput | null, requestedFromDraft = false) {
  return selectEntry(pinView(pin), models, requested, requestedFromDraft)
}

/** Two references name the same exact published revision. */
export function sameGraph(left: GraphReference | null | undefined, right: GraphReference | null | undefined): boolean {
  return Boolean(left && right && left.id === right.id && left.revision === right.revision)
}

/**
 * The outgoing configuration: the validated graph plus only an authored model.
 * A graph-only request sends `selection: null`, so the backend resolves the
 * stored override against the current pin instead of re-pinning it here.
 */
export function graphSubmission(
  configuration: GraphConfigurationOutput | null,
  canOverride: boolean,
  authored: ModelSelectionInput | null,
): GraphConfigurationOutput | null {
  if (!configuration) return null
  return {
    graph: configuration.graph,
    selection: canOverride && authored ? { model: authored.model, effort: authored.effort ?? null } : null,
  }
}

/**
 * The model/effort the chooser displays and validates for the reference graph.
 * Mirrors server admission: an explicit draft selection wins; a stored session
 * or automation choice belongs to its own exact graph, so an alternate graph
 * never inherits it, and an absent stored pin (a plain workspace default) is
 * not a pin. Switching away and back to the stored graph restores its exact
 * saved override instead of the publication's model. This is display state;
 * the outgoing payload never re-sends an inherited stored model.
 */
export function resolveGraphSelection(
  reference: GraphReference | null,
  draft: { graph: GraphReference; selection: ModelSelectionInput | null } | null,
  storedGraph: GraphReference | null,
  storedSelection: ModelSelectionInput | null | undefined,
  initial: GraphConfigurationInput | null | undefined,
): ModelSelectionInput | null {
  if (!reference) return null
  if (draft?.selection) return draft.selection
  if (storedSelection && sameGraph(reference, storedGraph)) return storedSelection
  if (initial?.selection && sameGraph(reference, initial.graph)) return initial.selection
  return null
}

/**
 * The model/effort the user actually authored for this request. A stored
 * session choice is resolved by the backend against the current pin and must
 * not be re-sent as a new explicit model: that would re-pin a session whose
 * stored revision moved on the server since load. Draft models and a matching
 * automation configuration remain explicit.
 */
export function resolveAuthoredSelection(
  reference: GraphReference | null,
  draft: { graph: GraphReference; selection: ModelSelectionInput | null } | null,
  initial: GraphConfigurationInput | null | undefined,
): ModelSelectionInput | null {
  if (!reference) return null
  if (draft?.selection) return draft.selection
  if (initial?.selection && sameGraph(reference, initial.graph)) return initial.selection
  return null
}

/** One row of the shared graph chooser: the exact default, a stored or transient pin, or another graph's newest revision. */
export type GraphChoice = {
  graph: GraphReference
  name: string
  /** Highest published revision, so a pinned older choice can show its revision. */
  latestRevision: number
  /** The exact workspace default reference; only known when the catalog fetched it. */
  workspaceDefault: boolean
  /** The default, a stored pin or the transient selection: kept even when hidden. */
  retained: boolean
  /** The publication exists; an explicit older or missing reference stays visible as unavailable. */
  available: boolean
}

/**
 * The published catalog holds every current listed revision, so the chooser
 * keeps every exact row that matters: the workspace default, the stored
 * session/automation pin and the transient selection, plus one newest row per
 * other graph. An authorized pin projection supplies the name and availability
 * of a graph the catalog hides, without adding a discovery row. The valid
 * default leads; an older pin of the same graph stays a distinct row. A missing
 * explicit reference is added as an unavailable row and is never replaced by
 * another revision or dropped in favour of the default. Callers authoring a
 * mutable target can pass `offerLatestRevisions` to also offer the newest
 * published revision of a pinned or default graph beside the exact saved row.
 */
export function graphChoices(
  publications: readonly GraphPublication[],
  _models: readonly ModelDescriptor[],
  pinned: GraphReference | null,
  workspaceDefault: GraphReference | null,
  retainedGraphs: readonly GraphReference[] = [],
  pins: readonly GraphPinnedRevision[] = [],
  offerLatestRevisions = false,
): GraphChoice[] {
  const groups = new Map<string, { latest: number; newest: GraphPublication | null }>()
  for (const publication of publications) {
    const { id, revision } = publication.graph
    const group = groups.get(id) ?? { latest: 0, newest: null }
    if (revision > group.latest) group.latest = revision
    if (!group.newest || group.newest.graph.revision < revision) group.newest = publication
    groups.set(id, group)
  }
  const pinnedByName = new Map(pins.map(pin => [`${pin.graph.id}:${pin.graph.revision}`, pin]))
  const choices: GraphChoice[] = []
  const byKey = new Map<string, GraphChoice>()
  const add = (reference: GraphReference | null, defaultRow = false, retained = false) => {
    if (!reference) return
    const key = `${reference.id}:${reference.revision}`
    const existing = byKey.get(key)
    if (existing) {
      existing.workspaceDefault ||= defaultRow
      existing.retained ||= defaultRow || retained
      return
    }
    const publication = publications.find(item =>
      item.graph.id === reference.id && item.graph.revision === reference.revision)
    const pin = pinnedByName.get(key)
    const choice: GraphChoice = publication ? {
      graph: publication.graph,
      name: publication.definition.name,
      latestRevision: groups.get(reference.id)?.latest ?? reference.revision,
      workspaceDefault: defaultRow,
      retained: defaultRow || retained,
      available: true,
    } : pin ? {
      graph: reference,
      name: pin.name,
      latestRevision: groups.get(reference.id)?.latest ?? reference.revision,
      workspaceDefault: defaultRow,
      retained: defaultRow || retained,
      available: true,
    } : {
      graph: reference,
      name: reference.id,
      latestRevision: reference.revision,
      workspaceDefault: defaultRow,
      retained: defaultRow || retained,
      available: false,
    }
    choices.push(choice)
    byKey.set(key, choice)
  }
  // The valid workspace default leads even when the stored or transient pin is older.
  const isDefault = (reference: GraphReference) => Boolean(workspaceDefault
    && workspaceDefault.id === reference.id && workspaceDefault.revision === reference.revision)
  if (workspaceDefault && publications.some(item =>
    item.graph.id === workspaceDefault.id && item.graph.revision === workspaceDefault.revision)) {
    add(workspaceDefault, true, true)
  }
  for (const reference of retainedGraphs) add(reference, isDefault(reference), true)
  add(pinned, Boolean(pinned && isDefault(pinned)), true)
  const explicitIds = offerLatestRevisions ? new Set<string>() : new Set(choices.map(choice => choice.graph.id))
  // A missing default is not replaced either: its graph id is not offered another revision
  // unless the caller is authoring a mutable target instead of viewing an immutable pin.
  if (!offerLatestRevisions && workspaceDefault) explicitIds.add(workspaceDefault.id)
  for (const id of [...groups.keys()].sort()) {
    if (explicitIds.has(id)) continue
    add(groups.get(id)!.newest?.graph ?? null)
  }
  // The exact default (even an unavailable one) leads; every other exact row
  // keeps graph-ID order, with the stored pin before the transient selection
  // (or newest revision first when authoring a mutable target).
  return [
    ...choices.filter(choice => choice.workspaceDefault),
    ...choices.filter(choice => !choice.workspaceDefault)
      .sort((left, right) => left.graph.id.localeCompare(right.graph.id)
        || (offerLatestRevisions ? right.graph.revision - left.graph.revision : 0)),
  ]
}

/**
 * The process library follows the chooser's canonical order: the exact
 * workspace default process leads, the rest keep graph-ID order. `leadingId`
 * keeps a default whose route is unavailable at the top instead of dropping it.
 * A row whose graph is absent from the offered catalog keeps its authored order
 * at the end, so no process is replaced.
 */
export function graphLibraryOrder<T extends { id: string }>(
  rows: readonly T[],
  choices: readonly GraphChoice[],
  leadingId?: string | null,
): T[] {
  const rank = new Map(choices.map((choice, index) => [choice.graph.id, index]))
  const missing = choices.length
  const lead = (row: T) => leadingId && row.id === leadingId ? 0 : 1
  return [...rows].sort((left, right) => {
    if (lead(left) !== lead(right)) return lead(left) - lead(right)
    return (rank.get(left.id) ?? missing) - (rank.get(right.id) ?? missing)
  })
}

/**
 * The admin setup path is useful only when no published row can start. A
 * missing pin is itself listed as an unavailable row, so counting rows would
 * hide the recovery action when that row is the only one.
 */
export function graphRecoveryNeeded(
  reference: GraphReference | null,
  resolved: GraphPublication | GraphPinnedRevision | undefined,
  choices: readonly GraphChoice[],
): boolean {
  return Boolean(reference && !resolved && !choices.some(choice => choice.available))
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
  // Default, stored and transient rows stay; only plain newest alternatives hide.
  return choices.filter(choice => !hiddenIds.has(choice.graph.id)
    || choice.retained || choice.workspaceDefault || keep?.id === choice.graph.id)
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
