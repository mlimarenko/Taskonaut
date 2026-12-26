import assert from "node:assert/strict"
import test from "node:test"
import type { GraphPinnedRevision, GraphPublication, ModelDescriptor, ModelSelectionInput } from "./generated/api"
import {
  clearGraphDraft, decodeGraphDraft, graphChoices, graphDraftStorageKey, graphLibraryOrder, graphRecoveryNeeded, graphSubmission, readGraphDraft,
  resolveAuthoredSelection, resolveGraphSelection, selectGraphEntry, selectPinnedEntry, visibleGraphChoices, writeGraphDraft, type DraftStorage,
} from "./agent-graph-selection-state.ts"

type Entry = GraphPublication["definition"]["nodes"][number]

const model: ModelDescriptor = {
  alias: "preview-model", label: "Preview model", provider: "preview", model_id: "preview",
  transport: "litellm", protocol: "responses", selectable: true, supported_efforts: ["low"],
  default_effort: null, capability_source: null, decision_bound_configured: false,
}
const decisionModel: ModelDescriptor = { ...model, alias: "decisions-alias", protocol: "decisions", decision_bound_configured: true, supported_efforts: [] }

function entry(kind: Entry["kind"]): Entry {
  const base = {
    id: "entry", label: "Entry", inputs: {}, outputs: [], outcomes: ["success"],
    limits: { visits: 1, inference_requests: 1, deadline_seconds: 60 },
  }
  switch (kind) {
    case "agent": return { ...base, kind, selection: { model: model.alias, effort: null }, instructions: "", tools: [], context: null, connector_tools_default: false, connector_reads_only: false }
    case "decision": return { ...base, kind, selection: { model: "decisions-alias", effort: null }, instructions: "Choose", outcomes: ["yes", "no"], choices: { yes: "Proceed", no: "Stop" } }
    case "deterministic": return { ...base, kind, operation: "preview.read", grant_id: "preview-grant", success_outcome: "success", error_outcome: null }
    case "condition": return {
      ...base, kind, predicate: "True", outcomes: ["true", "false", "missing", "error"],
      true_outcome: "true", false_outcome: "false", missing_outcome: "missing", error_outcome: "error",
    }
    case "workspace": return {
      ...base, kind, operation: "workspace_command", remote_inference: false,
      workspace: {
        runner_id: "preview-runner", scope: { actor_id: "preview", workspace_key: "a".repeat(64) },
        image: `preview@sha256:${"b".repeat(64)}`, source_sha: "c".repeat(40),
        storage_id: "preview-storage", helpers_sha256: "d".repeat(64),
      },
      command: { argv: ["/bin/true"], cwd: ".", timeout_seconds: 1, max_output_bytes: 1024 },
      outcomes: ["success", "failure", "timeout", "output_limit"],
      success_outcome: "success", failure_outcome: "failure", timeout_outcome: "timeout", output_limit_outcome: "output_limit",
    }
    case "wait": return {
      ...base, kind, wait: { kind: "timer", duration_seconds: 1 }, timeout_seconds: 30,
      reason: "Wait for the synthetic timer", outcomes: ["satisfied", "timeout", "unavailable"],
      satisfied_outcome: "satisfied", timeout_outcome: "timeout", unavailable_outcome: "unavailable",
    }
    case "subworkflow": return {
      ...base, kind, graph_id: "child", revision: 1, fan_out: null, terminal_maps: {},
      outcomes: ["success", "failure"], success_outcome: "success", failure_outcome: "failure",
      on_error: "collect", workspace: "none", max_attempts: 1,
    }
    case "evidence_gate": return {
      ...base, kind, subject: [], deciders: ["decider"], required_decisions: 1, distinct_model: false,
      outcomes: ["approved", "blocked"], success_outcome: "approved", blocked_outcome: "blocked",
    }
  }
}

function publication(node: Entry, allowOverride = true): GraphPublication {
  return {
    graph: { id: `${node.kind}-graph`, revision: 1 }, digest: "a".repeat(64),
    author_id: "preview", created_at: "2026-11-04T00:00:00Z",
    definition: {
      id: `${node.kind}-graph`, name: "Preview graph", internal: false, retired: false, entry_node_id: node.id, nodes: [node],
      edges: node.outcomes.map(outcome => ({ id: `edge-${outcome}`, source_node_id: node.id, on_outcome: outcome, target_node_id: null })),
      allow_entry_override: allowOverride, require_youtrack_issue: false, system_policy: "native-v1", result_contract: null, entries: [], artifact_outputs: [], needs: [], parameters: [], starters: [],
      limits: { visits: 1, transitions: 1, model_steps: 1, inference_requests: 1, tool_calls: 1, deadline_seconds: 60 },
    },
  }
}

for (const kind of ["deterministic", "condition", "workspace", "wait"] as const) {
  test(`${kind} entry admits without a model catalog or model override`, () => {
    const graph = publication(entry(kind))
    const state = selectGraphEntry(graph, [], { model: "stale-agent-override", effort: "high" })
    assert.deepEqual(state.configuration, { graph: graph.graph, selection: null })
    assert.equal(state.canOverride, false)
    assert.equal(state.effective, null)
    assert.equal(state.override, null)
  })
}

test("decision entry retains its pinned alias and ignores an agent override", () => {
  const graph = publication(entry("decision"))
  for (const models of [[], [model], [{ ...decisionModel, protocol: "responses" as const }], [{ ...decisionModel, decision_bound_configured: false }]]) {
    const unavailable = selectGraphEntry(graph, models, null)
    assert.equal(unavailable.modelAvailable, false)
    assert.equal(unavailable.configuration, null)
  }
  const state = selectGraphEntry(graph, [decisionModel], { model: "stale-agent-override", effort: "high" })
  assert.equal(state.entry?.kind, "decision")
  assert.equal(state.canOverride, false)
  assert.equal(state.effective, null)
  assert.deepEqual(state.configuration, { graph: graph.graph, selection: null })
  assert.equal(selectGraphEntry(publication(entry("agent")), [{ ...decisionModel, alias: model.alias }], null).configuration, null)
})

for (const kind of ["subworkflow", "evidence_gate"] as const) {
  test(`${kind} entry remains refused`, () => {
    const state = selectGraphEntry(publication(entry(kind)), [model], { model: model.alias })
    assert.equal(state.configuration, null)
    assert.equal(state.supportedEntry, false)
    assert.equal(state.canOverride, false)
  })
}

test("agent entry still requires an available model descriptor", () => {
  const graph = publication(entry("agent"))
  assert.equal(selectGraphEntry(graph, [], null).configuration, null)
  assert.deepEqual(selectGraphEntry(graph, [model], null).configuration, { graph: graph.graph, selection: null })
})

test("a saved hidden route stays ready while new choices omit it", () => {
  const agentGraph = publication(entry("agent"))
  const hiddenAgent = { ...model, selectable: false }
  assert.deepEqual(selectGraphEntry(agentGraph, [hiddenAgent], null).configuration, { graph: agentGraph.graph, selection: null })
  assert.equal(selectGraphEntry(agentGraph, [hiddenAgent], null).modelAvailable, true)

  const decisionGraph = publication(entry("decision"))
  const hiddenDecision = { ...decisionModel, selectable: false }
  assert.deepEqual(selectGraphEntry(decisionGraph, [hiddenDecision], null).configuration, { graph: decisionGraph.graph, selection: null })
  assert.equal(selectGraphEntry(decisionGraph, [hiddenDecision], null).modelAvailable, true)
})

test("the request notice can name a missing model or an unsupported effort", () => {
  const graph = publication(entry("agent"))
  const missing = selectGraphEntry(graph, [], { model: "gone", effort: null })
  assert.equal(missing.modelAvailable, false)
  assert.equal(missing.effortSupported, true)
  assert.equal(missing.supportedEntry, true)
  const unsupported = selectGraphEntry(graph, [model], { model: model.alias, effort: "high" })
  assert.equal(unsupported.modelAvailable, true)
  assert.equal(unsupported.effortSupported, false)
  assert.equal(unsupported.configuration, null)
  assert.equal(selectGraphEntry(graph, [model], { model: model.alias, effort: "low" }).effortSupported, true)
  // A model-free entry is not blocked by the model catalog.
  const deterministic = selectGraphEntry(publication(entry("deterministic")), [], null)
  assert.equal(deterministic.modelAvailable, true)
  assert.equal(deterministic.effortSupported, true)
  // An unsupported step stays a distinct blocker.
  assert.equal(selectGraphEntry(publication(entry("subworkflow")), [model], null).supportedEntry, false)
})

test("only an enabled agent override changes the submitted model", () => {
  const graph = publication(entry("agent"))
  const requested = { model: model.alias, effort: "low" as const }
  assert.deepEqual(selectGraphEntry(graph, [model], requested).configuration, { graph: graph.graph, selection: requested })
  assert.equal(selectGraphEntry(graph, [model], { model: model.alias, effort: "high" }).configuration, null)
  assert.deepEqual(selectGraphEntry(publication(entry("agent"), false), [model], requested).configuration?.selection, null)
})

test("a browser draft cannot author a hidden route while server and fixed choices stay ready", () => {
  const graph = publication(entry("agent"))
  const hidden = { ...model, selectable: false }
  const draft: ModelSelectionInput = { model: hidden.alias, effort: null }
  const blocked = selectGraphEntry(graph, [hidden], draft, true)
  assert.equal(blocked.modelAvailable, true)
  assert.equal(blocked.effortSupported, true)
  assert.equal(blocked.overrideSelectable, false)
  assert.equal(blocked.configuration, null)
  // The same exact route stays ready when the server retained it or when it is
  // the published fixed model, because neither is a new explicit selection.
  for (const requested of [draft, null]) {
    const ready = selectGraphEntry(graph, [hidden], requested, false)
    assert.equal(ready.overrideSelectable, true)
    assert.deepEqual(ready.configuration, { graph: graph.graph, selection: requested })
  }
  // Choosing a route still offered for new selections restores admission.
  const offered = { ...model, alias: "offered-model", label: "Offered model" }
  const selected = selectGraphEntry(graph, [hidden, offered], { model: offered.alias, effort: null }, true)
  assert.equal(selected.overrideSelectable, true)
  assert.deepEqual(selected.configuration, { graph: graph.graph, selection: { model: offered.alias, effort: null } })
})

test("missing publications cannot produce an admission", () => {
  assert.equal(selectGraphEntry(undefined, [model], null).configuration, null)
})

test("a stored graph displays its saved override but a graph-only send stays null", () => {
  const stored = { id: "agent-graph", revision: 4 }
  const alternate = { id: "beta", revision: 1 }
  const savedModel = { ...model, alias: "saved-model", label: "Saved model" }
  const authoredModel = { ...model, alias: "authored-model", label: "Authored model" }
  const models = [model, savedModel, authoredModel]
  const saved: ModelSelectionInput = { model: savedModel.alias, effort: "low" }
  const publication = revision("agent-graph", 4)
  const back = { graph: stored, selection: null }
  // Display and validation use the exact stored override for its own graph.
  assert.deepEqual(resolveGraphSelection(stored, back, stored, saved, null), saved)
  assert.deepEqual(resolveGraphSelection(stored, null, stored, saved, null), saved)
  assert.equal(resolveGraphSelection(alternate, { graph: alternate, selection: null }, stored, saved, null), null)
  assert.equal(resolveGraphSelection(alternate, null, stored, saved, null), null)
  assert.equal(resolveGraphSelection({ id: "agent-graph", revision: 5 }, null, stored, saved, null), null)

  // Returning to the stored graph shows the saved model ...
  const display = selectGraphEntry(publication, models, resolveGraphSelection(stored, back, stored, saved, null))
  assert.equal(display.effective?.model, savedModel.alias)
  // ... but a graph-only send carries no explicit model, so the backend resolves
  // it against the current pin instead of re-pinning the session.
  assert.deepEqual(graphSubmission(display.configuration, display.canOverride, resolveAuthoredSelection(stored, back, null)),
    { graph: stored, selection: null })
  // A plain send without any local draft is also graph-only.
  const plain = selectGraphEntry(publication, models, resolveGraphSelection(stored, null, stored, saved, null))
  assert.deepEqual(graphSubmission(plain.configuration, plain.canOverride, resolveAuthoredSelection(stored, null, null)),
    { graph: stored, selection: null })
  // An explicitly authored draft model is still serialized.
  const authoredDraft = { graph: stored, selection: { model: authoredModel.alias, effort: null } }
  const authoredDisplay = selectGraphEntry(publication, models, resolveGraphSelection(stored, authoredDraft, stored, saved, null))
  assert.deepEqual(graphSubmission(authoredDisplay.configuration, authoredDisplay.canOverride,
    resolveAuthoredSelection(stored, authoredDraft, null)), { graph: stored, selection: authoredDraft.selection })
  // An alternate graph uses its own entry model and sends no inherited override.
  const alternateDisplay = selectGraphEntry(revision("beta", 1), models,
    resolveGraphSelection(alternate, { graph: alternate, selection: null }, stored, saved, null))
  assert.equal(alternateDisplay.effective?.model, model.alias)
  assert.deepEqual(graphSubmission(alternateDisplay.configuration, alternateDisplay.canOverride,
    resolveAuthoredSelection(alternate, { graph: alternate, selection: null }, null)),
  { graph: alternate, selection: null })
})

test("an authored model without effort serializes effort null", () => {
  const graph = { id: "agent-graph", revision: 4 }
  const authored: ModelSelectionInput = { model: model.alias }
  const display = selectGraphEntry(revision("agent-graph", 4), [model], authored)
  assert.deepEqual(graphSubmission(display.configuration, display.canOverride,
    resolveAuthoredSelection(graph, { graph, selection: authored }, null)),
  { graph, selection: { model: model.alias, effort: null } })
})

test("an explicit initial configuration belongs to its own graph only and still serializes", () => {
  const graph = { id: "agent-graph", revision: 4 }
  const alternate = { id: "beta", revision: 1 }
  const initial = { graph, selection: { model: model.alias, effort: "low" as const } }
  assert.deepEqual(resolveGraphSelection(graph, { graph, selection: null }, null, null, initial), initial.selection)
  assert.deepEqual(resolveGraphSelection(graph, null, null, null, initial), initial.selection)
  assert.equal(resolveGraphSelection(alternate, { graph: alternate, selection: null }, null, null, initial), null)
  // A matching stored session choice wins for display over the initial form default.
  assert.equal(resolveGraphSelection(graph, null, graph, { model: model.alias, effort: null }, initial)?.effort, null)
  // An absent stored pin (a plain workspace default) is not a pin.
  assert.equal(resolveGraphSelection(graph, null, graph, null, null), null)
  // The automation's own configuration remains an explicit outgoing model.
  const display = selectGraphEntry(revision("agent-graph", 4), [model], resolveGraphSelection(graph, { graph, selection: null }, null, null, initial))
  assert.deepEqual(graphSubmission(display.configuration, display.canOverride,
    resolveAuthoredSelection(graph, { graph, selection: null }, initial)), { graph, selection: initial.selection })
  assert.equal(resolveAuthoredSelection(alternate, { graph: alternate, selection: null }, initial), null)
})

function revision(graphId: string, number: number, node: Entry = entry("agent"), name = `${graphId} graph`): GraphPublication {
  const value = publication(node)
  return { ...value, graph: { id: graphId, revision: number }, definition: { ...value.definition, id: graphId, name } }
}

test("the chooser keeps one choice per graph instead of one per published revision", () => {
  const catalog = [
    revision("agent-graph", 1), revision("agent-graph", 2), revision("agent-graph", 3),
    revision("research", 1, entry("agent"), "Research"), revision("research", 2, entry("agent"), "Research"),
    revision("ops", 4, entry("deterministic"), "Ops"), revision("ops", 5, entry("deterministic"), "Ops"),
  ]
  const choices = graphChoices(catalog, [model], { id: "research", revision: 2 }, null)
  assert.deepEqual(choices.map(choice => [choice.graph.id, choice.graph.revision, choice.latestRevision]), [
    ["agent-graph", 3, 3], ["ops", 5, 5], ["research", 2, 2],
  ])
  assert.deepEqual(choices.map(choice => choice.name), ["agent-graph graph", "Ops", "Research"])
})

test("choice order and references do not depend on catalog position", () => {
  const catalog = [revision("b-graph", 1), revision("a-graph", 1), revision("c-graph", 2)]
  const first = graphChoices(catalog, [model], null, null)
  assert.deepEqual(first.map(choice => choice.graph.id), ["a-graph", "b-graph", "c-graph"])
  assert.deepEqual(graphChoices([...catalog].reverse(), [model], null, null), first)
  assert.equal(first[2].graph, catalog[2].graph)
  assert.equal(first[2].name, catalog[2].definition.name)
})

test("an older selected revision stays exact while other graphs offer their newest", () => {
  const catalog = [revision("agent-graph", 3), revision("agent-graph", 4), revision("agent-graph", 5), revision("other", 1), revision("other", 2)]
  const pinned = { id: "agent-graph", revision: 3 }
  const choices = graphChoices(catalog, [model], pinned, null)
  assert.deepEqual(choices.map(choice => choice.graph), [pinned, { id: "other", revision: 2 }])
  assert.deepEqual(choices.map(choice => choice.latestRevision), [5, 2])
})

test("the workspace default marker needs the exact known revision", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5)]
  const workspaceDefault = { id: "agent-graph", revision: 4 }
  const [kept] = graphChoices(catalog, [model], workspaceDefault, workspaceDefault)
  assert.deepEqual(kept.graph, workspaceDefault)
  assert.equal(kept.workspaceDefault, true)
  assert.equal(graphChoices(catalog, [model], null, { id: "agent-graph", revision: 5 })[0].workspaceDefault, true)
  assert.equal(graphChoices(catalog, [model], null, null)[0].workspaceDefault, false)
  // An older pin of the default graph stays a distinct row; the exact default leads.
  const older = graphChoices(catalog, [model], { id: "agent-graph", revision: 4 }, { id: "agent-graph", revision: 5 })
  assert.deepEqual(older.map(choice => [choice.graph.revision, choice.workspaceDefault]), [[5, true], [4, false]])
})

test("a chosen graph keeps the exact workspace default as the leading row", () => {
  const catalog = [
    revision("chosen-graph", 1),
    revision("default-graph", 2, entry("agent"), "Default graph"),
    revision("default-graph", 3, entry("agent"), "Default graph"),
  ]
  const workspaceDefault = { id: "default-graph", revision: 2 }
  const pinned = { id: "chosen-graph", revision: 1 }
  const choices = graphChoices(catalog, [model], pinned, workspaceDefault)
  assert.deepEqual(choices.map(choice => [choice.graph.id, choice.graph.revision]), [["default-graph", 2], ["chosen-graph", 1]])
  assert.deepEqual(choices.map(choice => choice.workspaceDefault), [true, false])
  assert.deepEqual(choices.map(choice => choice.latestRevision), [3, 1])
  // The default pin is lost from the chooser only when that revision is unpublished.
  const vanished = graphChoices([revision("chosen-graph", 1), revision("default-graph", 3)], [model], pinned, workspaceDefault)
  assert.deepEqual(vanished.map(choice => choice.graph), [pinned])
})

test("a vanished pin is never substituted with another revision of its graph", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5), revision("other", 1)]
  const choices = graphChoices(catalog, [model], { id: "agent-graph", revision: 2 }, null)
  // The exact missing pin stays visible as unavailable; the graph's newest is not offered.
  assert.deepEqual(choices.map(choice => [choice.graph.id, choice.graph.revision, choice.available]), [
    ["agent-graph", 2, false], ["other", 1, true],
  ])
  assert.deepEqual(graphChoices(catalog, [model], { id: "gone", revision: 9 }, null)
    .map(choice => [choice.graph.id, choice.available]), [["agent-graph", true], ["gone", false], ["other", true]])
})

test("a vanished pin keeps the valid default leading and appears unavailable", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5)]
  const pinned = { id: "agent-graph", revision: 2 }
  const workspaceDefault = { id: "agent-graph", revision: 5 }
  const choices = graphChoices(catalog, [model], pinned, workspaceDefault)
  assert.deepEqual(choices.map(choice => [choice.graph.revision, choice.available, choice.workspaceDefault]), [
    [5, true, true], [2, false, false],
  ])
  // The missing pin is never replaced by revision 4 or dropped in favour of the default.
  assert.equal(choices.some(choice => choice.graph.revision === 4), false)
})

test("the default and an older selected pin of the same graph stay distinct when hidden", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5), revision("other", 1)]
  const pinned = { id: "agent-graph", revision: 4 }
  const workspaceDefault = { id: "agent-graph", revision: 5 }
  const choices = graphChoices(catalog, [model], pinned, workspaceDefault)
  assert.deepEqual(visibleGraphChoices(choices, ["agent-graph", "other"], pinned).map(choice => [choice.graph.revision, choice.workspaceDefault]), [[5, true], [4, false]])
})

test("an older stored pin and the transient selection remain separate rows", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5)]
  const stored = { id: "agent-graph", revision: 4 }
  const transient = { id: "agent-graph", revision: 5 }
  const workspaceDefault = { id: "agent-graph", revision: 5 }
  const choices = graphChoices(catalog, [model], transient, workspaceDefault, [stored])
  assert.deepEqual(choices.map(choice => [choice.graph.revision, choice.workspaceDefault, choice.retained, choice.available]), [
    [5, true, true, true], [4, false, true, true],
  ])
})

test("choosing another graph keeps the stored pin and the exact transient row", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5), revision("beta", 1)]
  const stored = { id: "agent-graph", revision: 4 }
  const transient = { id: "beta", revision: 1 }
  const workspaceDefault = { id: "agent-graph", revision: 5 }
  const choices = graphChoices(catalog, [model], transient, workspaceDefault, [stored])
  assert.deepEqual(choices.map(choice => [choice.graph.id, choice.graph.revision]), [
    ["agent-graph", 5], ["agent-graph", 4], ["beta", 1],
  ])
  assert.equal(new Set(choices.map(choice => `${choice.graph.id}:${choice.graph.revision}`)).size, choices.length)
  // Both pins survive the account hiding their graphs; only plain alternatives would leave.
  assert.deepEqual(visibleGraphChoices(choices, ["agent-graph", "beta"], transient)
    .map(choice => `${choice.graph.id}:${choice.graph.revision}`),
  ["agent-graph:5", "agent-graph:4", "beta:1"])
})

test("a consumed transient leaves the stored pin and the valid default", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5)]
  const stored = { id: "agent-graph", revision: 4 }
  const workspaceDefault = { id: "agent-graph", revision: 5 }
  const choices = graphChoices(catalog, [model], stored, workspaceDefault, [stored])
  assert.deepEqual(choices.map(choice => [choice.graph.revision, choice.workspaceDefault, choice.available]), [
    [5, true, true], [4, false, true],
  ])
})

test("an unavailable stored pin stays exact and never replaces the valid default", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5)]
  const stored = { id: "agent-graph", revision: 2 }
  const transient = { id: "agent-graph", revision: 5 }
  const workspaceDefault = { id: "agent-graph", revision: 5 }
  const choices = graphChoices(catalog, [model], transient, workspaceDefault, [stored])
  assert.deepEqual(choices.map(choice => [choice.graph.revision, choice.workspaceDefault, choice.available]), [
    [5, true, true], [2, false, false],
  ])
  assert.equal(choices.some(choice => choice.graph.revision === 4), false)
})

test("an unavailable transient selection is retained beside the stored pin", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5)]
  const stored = { id: "agent-graph", revision: 4 }
  const transient = { id: "agent-graph", revision: 9 }
  const workspaceDefault = { id: "agent-graph", revision: 5 }
  const choices = graphChoices(catalog, [model], transient, workspaceDefault, [stored])
  assert.deepEqual(choices.map(choice => [choice.graph.revision, choice.available]), [
    [5, true], [4, true], [9, false],
  ])
})

test("a hidden stored pin stays admissibly projected from its authorized context", () => {
  const hidden = revision("hidden-graph", 1, entry("agent"), "Hidden process")
  const pin: GraphPinnedRevision = {
    graph: hidden.graph, name: hidden.definition.name, allow_entry_override: true,
    entry: { id: "entry", label: "Entry", kind: "agent", selection: { model: model.alias, effort: null } },
  }
  // The catalog omits the hidden graph, so only the stored projection resolves it.
  assert.equal(selectGraphEntry(undefined, [model], null).configuration, null)
  assert.deepEqual(selectPinnedEntry(pin, [model], null).configuration, { graph: pin.graph, selection: null })
  const choices = graphChoices([], [model], pin.graph, null, [pin.graph], [pin])
  assert.deepEqual(choices.map(choice => [choice.graph.id, choice.name, choice.available]), [["hidden-graph", "Hidden process", true]])
})

test("a pin projection never offers a hidden process the account did not store", () => {
  const pin: GraphPinnedRevision = {
    graph: { id: "hidden-graph", revision: 1 }, name: "Hidden process", allow_entry_override: false,
    entry: { id: "entry", label: "Entry", kind: "agent", selection: { model: model.alias, effort: null } },
  }
  assert.deepEqual(graphChoices([], [model], null, null, [], [pin]), [])
})

test("a decision pin keeps its exact alias without a catalog publication", () => {
  const pin: GraphPinnedRevision = {
    graph: { id: "decide", revision: 1 }, name: "Decide", allow_entry_override: false,
    entry: { id: "entry", label: "Entry", kind: "decision", selection: { model: decisionModel.alias, effort: null } },
  }
  assert.deepEqual(selectPinnedEntry(pin, [decisionModel], null).configuration, { graph: pin.graph, selection: null })
  assert.equal(selectPinnedEntry(pin, [], null).configuration, null)
})

test("the configure recovery appears only when no usable process row remains", () => {
  const published = revision("agent-graph", 5)
  const missing = { id: "agent-graph", revision: 2 }
  const only = graphChoices([published], [model], missing, null)
  assert.deepEqual(only.map(choice => [choice.graph.revision, choice.available]), [[2, false]])
  assert.equal(graphRecoveryNeeded(missing, undefined, only), true)
  // The valid workspace default remains a usable row.
  const withDefault = graphChoices([published], [model], missing, { id: "agent-graph", revision: 5 })
  assert.equal(withDefault.some(choice => choice.available), true)
  assert.equal(graphRecoveryNeeded(missing, undefined, withDefault), false)
  // Another published graph remains a usable row.
  const withOther = graphChoices([published, revision("other", 1)], [model], missing, null)
  assert.equal(graphRecoveryNeeded(missing, undefined, withOther), false)
  // No selected reference or a present publication never asks for setup.
  assert.equal(graphRecoveryNeeded(null, undefined, []), false)
  assert.equal(graphRecoveryNeeded(published.graph, published, only), false)
})

test("hidden plain alternatives do not hide the configure recovery for a missing pin", () => {
  const catalog = [revision("agent-graph", 5), revision("other", 1)]
  const missing = { id: "agent-graph", revision: 2 }
  const choices = graphChoices(catalog, [model], missing, null)
  // The plain 'other' row keeps setup away while it is visible.
  assert.equal(graphRecoveryNeeded(missing, undefined, choices), false)
  const visible = visibleGraphChoices(choices, ["other"], missing)
  assert.deepEqual(visible.map(choice => [choice.graph.id, choice.available]), [["agent-graph", false]])
  assert.equal(graphRecoveryNeeded(missing, undefined, visible), true)
  // Hiding the missing graph's own id still keeps the retained pin row.
  const hiddenKeep = visibleGraphChoices(choices, ["agent-graph", "other"], missing)
  assert.deepEqual(hiddenKeep.map(choice => choice.graph.id), ["agent-graph"])
  assert.equal(graphRecoveryNeeded(missing, undefined, hiddenKeep), true)
})

test("a conversation keeps its stored pin across transient choices and consumption", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5), revision("beta", 1)]
  const stored = { id: "agent-graph", revision: 4 }
  const workspaceDefault = { id: "agent-graph", revision: 5 }
  const retained = [stored]
  const revisions = (pinned: { id: string; revision: number }) =>
    graphChoices(catalog, [model], pinned, workspaceDefault, retained)
      .map(choice => `${choice.graph.id}:${choice.graph.revision}`)
  // Select A@5 (the default) in a conversation pinned to A@4.
  assert.deepEqual(revisions(workspaceDefault), ["agent-graph:5", "agent-graph:4", "beta:1"])
  // Then choose another graph; the stored A@4 stays available.
  assert.deepEqual(revisions({ id: "beta", revision: 1 }), ["agent-graph:5", "agent-graph:4", "beta:1"])
  // The transient draft is consumed: A@4 is selected and still offered.
  assert.deepEqual(revisions(stored), ["agent-graph:5", "agent-graph:4", "beta:1"])
})

test("the newest published revision is not replaced when it cannot start", () => {
  const catalog = [revision("agent-graph", 3), revision("agent-graph", 4, entry("subworkflow"))]
  const [choice] = graphChoices(catalog, [model], null, null)
  assert.deepEqual(choice.graph, { id: "agent-graph", revision: 4 })
  assert.equal(choice.latestRevision, 4)
  assert.deepEqual(graphChoices(catalog, [model], { id: "agent-graph", revision: 4 }, null)[0].graph, { id: "agent-graph", revision: 4 })
  assert.deepEqual(graphChoices(catalog, [], null, null)[0].graph, { id: "agent-graph", revision: 4 })
})

test("two graphs keep their own catalog model and missing models block admission", () => {
  const secondModel = { ...model, alias: "second", label: "Second" }
  const secondEntry = entry("agent")
  if (secondEntry.kind !== "agent") throw new Error("expected agent")
  secondEntry.selection = { model: secondModel.alias, effort: null }
  const graphs = [revision("first", 1), revision("second", 1, secondEntry)]
  assert.deepEqual(graphChoices(graphs, [model, secondModel], null, null).map(row => row.graph.id), ["first", "second"])
  assert.equal(selectGraphEntry(graphs[0], [model, secondModel], null).effective?.model, model.alias)
  assert.equal(selectGraphEntry(graphs[1], [model, secondModel], null).effective?.model, secondModel.alias)
  assert.equal(selectGraphEntry(graphs[1], [model], null).configuration, null)
  assert.equal(selectGraphEntry(graphs[1], [model], null).effective?.model, secondModel.alias)
})

test("dialog resolves only entry_node_id, never another source's target", () => {
  const dialog = entry("agent")
  const other = entry("agent")
  if (dialog.kind !== "agent" || other.kind !== "agent") throw new Error("expected agents")
  other.id = "support"
  other.label = "Support"
  other.selection = { model: "support-model", effort: null }
  const graph = publication(dialog)
  graph.definition.nodes.push(other)
  const supportModel = { ...model, alias: "support-model", label: "Support model" }
  const selected = selectGraphEntry(graph, [model, supportModel], null)
  assert.equal(selected.entry?.id, "entry")
  assert.equal(selected.effective?.model, model.alias)
  assert.deepEqual(selected.configuration, { graph: graph.graph, selection: null })
  const persisted = selectGraphEntry(graph, [model, supportModel], { model: supportModel.alias, effort: null })
  assert.equal(persisted.entry?.id, "entry")
  assert.equal(persisted.effective?.model, supportModel.alias)
})

test("a hidden graph leaves the chooser without touching the other rows", () => {
  const catalog = [revision("agent-graph", 3), revision("other", 2), revision("unused-graph", 1)]
  const choices = graphChoices(catalog, [model], null, null)
  assert.deepEqual(visibleGraphChoices(choices, ["unused-graph"], null).map(choice => choice.graph.id), ["agent-graph", "other"])
  assert.deepEqual(visibleGraphChoices(choices, [], null), choices)
})

test("a hidden graph stays listed and exact while it is the current choice", () => {
  const catalog = [revision("agent-graph", 4), revision("agent-graph", 5), revision("other", 2)]
  const pinned = { id: "agent-graph", revision: 4 }
  const choices = graphChoices(catalog, [model], pinned, null)
  assert.deepEqual(visibleGraphChoices(choices, ["agent-graph"], pinned).map(choice => choice.graph), [pinned, { id: "other", revision: 2 }])
  // A plain newest alternative still hides; a stored/transient pin does not.
  const newest = graphChoices(catalog, [model], null, null)
  assert.deepEqual(visibleGraphChoices(newest, ["agent-graph"], { id: "other", revision: 2 }).map(choice => choice.graph.id), ["other"])
  // Presentation never changes admission of the hidden, still selected revision.
  assert.deepEqual(selectGraphEntry(catalog[0], [model], null).configuration, { graph: pinned, selection: null })
})

test("the workspace default is never hidden and hiding selects nothing", () => {
  const catalog = [revision("default-graph", 3), revision("other", 2), revision("unused-graph", 1)]
  const workspaceDefault = { id: "default-graph", revision: 3 }
  const choices = graphChoices(catalog, [model], null, workspaceDefault)
  const visible = visibleGraphChoices(choices, ["default-graph", "unused-graph"], null)
  assert.deepEqual(visible.map(choice => choice.graph.id), ["default-graph", "other"])
  assert.deepEqual(visible.filter(choice => choice.workspaceDefault).map(choice => choice.graph), [workspaceDefault])
})

test("the process library leads with the exact workspace default and keeps unknown rows", () => {
  const catalog = [revision("alpha", 1), revision("default-graph", 3), revision("zeta", 1)]
  const workspaceDefault = { id: "default-graph", revision: 3 }
  const choices = graphChoices(catalog, [model], null, workspaceDefault)
  const rows = [{ id: "alpha" }, { id: "unavailable" }, { id: "default-graph" }, { id: "zeta" }]
  assert.deepEqual(graphLibraryOrder(rows, choices).map(row => row.id), ["default-graph", "alpha", "zeta", "unavailable"])
  assert.deepEqual(graphLibraryOrder(rows, choices, "default-graph").map(row => row.id),
    ["default-graph", "alpha", "zeta", "unavailable"])
  // A default whose route is unavailable still leads instead of vanishing.
  assert.deepEqual(graphLibraryOrder(rows, choices, "unavailable").map(row => row.id),
    ["unavailable", "default-graph", "alpha", "zeta"])
  // An empty catalog leaves the authored order untouched.
  assert.deepEqual(graphLibraryOrder(rows, []), rows)
  assert.deepEqual(graphLibraryOrder(rows, [], "unavailable").map(row => row.id),
    ["unavailable", "alpha", "default-graph", "zeta"])
})

test("authoring mode offers the newest published revision beside an older or unavailable pin", () => {
  const catalog = [
    revision("agent-graph", 12), revision("agent-graph", 13),
    revision("default-graph", 4), revision("default-graph", 5),
    revision("other", 2),
  ]
  const pinned = { id: "agent-graph", revision: 12 }
  const workspaceDefault = { id: "default-graph", revision: 4 }
  // Default mode preserves immutable pin suppression.
  assert.deepEqual(graphChoices(catalog, [model], pinned, workspaceDefault).map(choice => choice.graph), [
    workspaceDefault, pinned, { id: "other", revision: 2 },
  ])
  // Authoring mode offers newest published revisions while retaining the exact default and saved rows.
  const authored = graphChoices(catalog, [model], pinned, workspaceDefault, [], [], true)
  assert.deepEqual(authored.map(choice => [choice.graph.id, choice.graph.revision, choice.workspaceDefault, choice.available]), [
    ["default-graph", 4, true, true],
    ["agent-graph", 13, false, true],
    ["agent-graph", 12, false, true],
    ["default-graph", 5, false, true],
    ["other", 2, false, true],
  ])
  // Already-newest pin is not duplicated, and an unavailable pin stays visible beside the newest row.
  const current = graphChoices(catalog, [model], { id: "agent-graph", revision: 13 }, null, [], [], true)
  assert.deepEqual(current.filter(choice => choice.graph.id === "agent-graph").map(choice => choice.graph.revision), [13])
  const missing = graphChoices(catalog, [model], { id: "agent-graph", revision: 9 }, null, [], [], true)
  assert.deepEqual(missing.filter(choice => choice.graph.id === "agent-graph").map(choice => [choice.graph.revision, choice.available]), [
    [13, true], [9, false],
  ])
  // Even if the graph is hidden from the chooser, keeping the saved pin preserves its newer revision too.
  const visible = visibleGraphChoices(authored, ["agent-graph"], pinned)
  assert.deepEqual(visible.filter(choice => choice.graph.id === "agent-graph").map(choice => choice.graph.revision), [13, 12])
})

function memoryStorage(): DraftStorage & { values: Map<string, string> } {
  const values = new Map<string, string>()
  return {
    values,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, String(value)) },
    removeItem: key => { values.delete(key) },
  }
}

const homeDraft = { graph: { id: "agent-graph", revision: 1 }, selection: { model: model.alias, effort: null } }

test("a Home graph draft belongs to one signed-in account", () => {
  const storage = memoryStorage()
  const first = graphDraftStorageKey("first-account"), second = graphDraftStorageKey("second-account")
  assert.ok(first && second)
  assert.notEqual(first, second)
  assert.equal(graphDraftStorageKey(""), null)
  assert.equal(writeGraphDraft(storage, first, homeDraft), true)
  assert.deepEqual(readGraphDraft(storage, first), homeDraft)
  assert.equal(readGraphDraft(storage, second), null)
})

test("a Home without a stored draft keeps the default choice", () => {
  const storage = memoryStorage()
  assert.equal(readGraphDraft(storage, graphDraftStorageKey("owner")), null)
  assert.equal(readGraphDraft(storage, null), null)
  assert.equal(readGraphDraft(undefined, "taskonaut:graph-draft:v1:owner"), null)
})

test("only a versioned draft with a real graph and model decodes", () => {
  const valid = JSON.stringify({ version: 1, graph: { id: "agent-graph", revision: 1 }, selection: null })
  assert.deepEqual(decodeGraphDraft(valid), { graph: { id: "agent-graph", revision: 1 }, selection: null })
  assert.equal(decodeGraphDraft("not-json"), null)
  assert.equal(decodeGraphDraft(JSON.stringify({ version: 2, graph: { id: "agent-graph", revision: 1 }, selection: null })), null)
  assert.equal(decodeGraphDraft(JSON.stringify({ version: 1, graph: { id: "", revision: 1 }, selection: null })), null)
  assert.equal(decodeGraphDraft(JSON.stringify({ version: 1, graph: { id: "agent-graph", revision: 1 }, selection: { model: 7 } })), null)
})

test("a stored draft remains exact when its model is unavailable", () => {
  const storage = memoryStorage(), key = graphDraftStorageKey("owner")
  writeGraphDraft(storage, key, homeDraft)
  const restored = readGraphDraft(storage, key)
  assert.deepEqual(restored, homeDraft)
  assert.equal(selectGraphEntry(publication(entry("agent")), [], restored!.selection).configuration, null)
  assert.deepEqual(readGraphDraft(storage, key), homeDraft)
})

test("clearing the Home draft leaves other stored preferences alone", () => {
  const storage = memoryStorage()
  storage.setItem("taskonaut-appearance", "light")
  storage.setItem("taskonaut-locale", "ru")
  const key = graphDraftStorageKey("owner")
  writeGraphDraft(storage, key, homeDraft)
  clearGraphDraft(storage, key)
  assert.equal(readGraphDraft(storage, key), null)
  assert.equal(storage.getItem("taskonaut-appearance"), "light")
  assert.equal(storage.getItem("taskonaut-locale"), "ru")
})
