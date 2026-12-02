import assert from "node:assert/strict"
import test from "node:test"
import type { GraphPublication, ModelDescriptor } from "./generated/api"
import {
  availableGraphDraft, clearGraphDraft, decodeGraphDraft, graphChoices, graphDraftStorageKey, readGraphDraft, resolveEntryChoice,
  selectGraphEntry, visibleGraphChoices, writeGraphDraft, type DraftStorage,
} from "./agent-graph-selection-state.ts"

type Entry = GraphPublication["definition"]["nodes"][number]

const model: ModelDescriptor = {
  alias: "preview-model", label: "Preview model", provider: "preview", model_id: "preview",
  transport: "litellm", supported_efforts: ["low"], default_effort: null, capability_source: null,
}

function entry(kind: Entry["kind"]): Entry {
  const base = {
    id: "entry", label: "Entry", inputs: {}, outputs: [], outcomes: ["success"],
    limits: { visits: 1, inference_requests: 1, deadline_seconds: 60 },
  }
  switch (kind) {
    case "agent": return { ...base, kind, selection: { model: model.alias, effort: null }, instructions: "", tools: [], context: null, connector_tools_default: false, connector_reads_only: false }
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
      on_error: "collect", workspace: "none",
    }
  }
}

function publication(node: Entry, allowOverride = true): GraphPublication {
  return {
    graph: { id: `${node.kind}-graph`, revision: 1 }, digest: "a".repeat(64),
    author_id: "preview", created_at: "2026-11-04T00:00:00Z",
    definition: {
      id: `${node.kind}-graph`, name: "Preview graph", entry_node_id: node.id, nodes: [node],
      edges: node.outcomes.map(outcome => ({ id: `edge-${outcome}`, source_node_id: node.id, on_outcome: outcome, target_node_id: null })),
      allow_entry_override: allowOverride, system_policy: "native-v1", result_contract: null,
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

for (const kind of ["subworkflow"] as const) {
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

test("missing publications cannot produce an admission", () => {
  assert.equal(selectGraphEntry(undefined, [model], null).configuration, null)
})

test("entry choice prefers the draft, then the session, then the graph default", () => {
  const entry = { model: "entry-model", effort: null as string | null }
  const session = { model: "session-model", effort: "high" as string | null }
  const draft = { model: "draft-model", effort: null as string | null }
  assert.deepEqual(resolveEntryChoice(draft, true, session, entry), draft)
  assert.deepEqual(resolveEntryChoice(null, true, session, entry), null)
  assert.deepEqual(resolveEntryChoice(null, false, session, entry), session)
  assert.deepEqual(resolveEntryChoice(null, false, null, entry), entry)
  assert.equal(resolveEntryChoice(null, false, undefined, undefined), null)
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
  const older = graphChoices(catalog, [model], { id: "agent-graph", revision: 4 }, { id: "agent-graph", revision: 5 })
  assert.equal(older[0].workspaceDefault, false)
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
  assert.deepEqual(choices.map(choice => choice.graph), [{ id: "other", revision: 1 }])
  assert.deepEqual(graphChoices(catalog, [model], { id: "gone", revision: 9 }, null).map(choice => choice.graph.id), ["agent-graph", "other"])
})

test("graphs without a startable revision are not offered, but a pin is still kept", () => {
  const catalog = [revision("agent-graph", 3), revision("agent-graph", 4, entry("subworkflow"))]
  const [choice] = graphChoices(catalog, [model], null, null)
  assert.deepEqual(choice.graph, { id: "agent-graph", revision: 3 })
  assert.equal(choice.latestRevision, 4)
  assert.deepEqual(graphChoices(catalog, [model], { id: "agent-graph", revision: 4 }, null)[0].graph, { id: "agent-graph", revision: 4 })
  assert.deepEqual(graphChoices(catalog, [], null, null), [])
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
  assert.deepEqual(visibleGraphChoices(choices, ["agent-graph"], { id: "other", revision: 2 }).map(choice => choice.graph.id), ["other"])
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

test("a stored graph or model that is no longer available is not restored", () => {
  const graph = publication(entry("agent"))
  assert.deepEqual(availableGraphDraft(homeDraft, [graph], [model]), homeDraft)
  assert.equal(availableGraphDraft(homeDraft, [], [model]), null)
  assert.equal(availableGraphDraft(homeDraft, [{ ...graph, graph: { ...graph.graph, revision: 2 } }], [model]), null)
  assert.equal(availableGraphDraft(homeDraft, [graph], []), null)
  assert.equal(availableGraphDraft({ ...homeDraft, selection: { model: model.alias, effort: "high" } }, [graph], [model]), null)
})

test("a model override is dropped for a graph that cannot take one", () => {
  const graph = publication(entry("deterministic"))
  assert.deepEqual(availableGraphDraft({ ...homeDraft, graph: graph.graph }, [graph], [model]), { graph: graph.graph, selection: null })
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
