import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { GraphCatalogPublication, ModelDescriptor } from "./generated/api"
import { AgentGraphSelectionControl, AgentGraphSelectionNotice, type useAgentGraphSelection } from "./agent-graph-selection"
import { setLocale } from "./i18n"

const graph = { id: "agent-graph", revision: 1 }
const hidden: ModelDescriptor = {
  alias: "deepseek-pro", label: "DeepSeek Pro", provider: "DeepSeek", model_id: "deepseek-pro",
  transport: "litellm", protocol: "responses", selectable: false, supported_efforts: ["high"],
  default_effort: null, capability_source: null, decision_bound_configured: false,
}
const publication: GraphCatalogPublication = {
  graph, digest: "a".repeat(64), author_id: "author", created_at: "2026-01-01T00:00:00Z",
  owner_id: "owner", last_editor_id: null, visibility: "shared",
  definition: {
    id: graph.id, name: "Agent graph", internal: false, retired: false, entry_node_id: "entry",
    nodes: [{
      id: "entry", kind: "agent", label: "Entry", inputs: {}, outputs: [], outcomes: ["done"],
      limits: { visits: 1, inference_requests: 1, deadline_seconds: 60 },
      selection: { model: hidden.alias, effort: "high" }, instructions: "", tools: [], context: null,
      connector_tools_default: false, connector_reads_only: false,
    }],
    edges: [{ id: "edge-done", source_node_id: "entry", on_outcome: "done", target_node_id: null }],
    allow_entry_override: true, require_youtrack_issue: false, system_policy: "native-v1", result_contract: null,
    entries: [], artifact_outputs: [], needs: [], parameters: [], starters: [],
    limits: { visits: 1, transitions: 1, model_steps: 1, inference_requests: 1, tool_calls: 1, deadline_seconds: 60 },
  },
}

function state(overrides: Partial<ReturnType<typeof useAgentGraphSelection>> = {}): ReturnType<typeof useAgentGraphSelection> {
  return {
    catalog: {
      data: {
        models: [hidden], publications: [publication], selected: graph, persisted: null,
        workspaceDefault: graph, instance: false, parameters: {}, youtrackIssue: null, pinned: null, withdrawn: false,
      },
      loading: false, error: "", reason: null, refresh: () => {},
    },
    reference: graph,
    connectionGraph: graph,
    controlRef: React.createRef(), noticeRef: React.createRef(), retry: null,
    publication,
    pin: null,
    choices: [{ graph, name: "Agent graph", latestRevision: 1, workspaceDefault: true, retained: true, available: true }],
    entry: { id: "entry", label: "Entry", kind: "agent", selection: { model: hidden.alias, effort: "high" } },
    effective: { model: hidden.alias, effort: "high" },
    override: { model: hidden.alias, effort: "high" },
    canOverride: true,
    supportedEntry: true,
    modelAvailable: true,
    effortSupported: true,
    overrideSelectable: false,
    ready: false,
    processState: "selecting",
    choose: () => {},
    chooseModel: () => {},
    admission: () => { throw new Error("not ready") },
    dialogEntry: false,
    consumeDraft: () => {},
    ...overrides,
  }
}

test("a hidden browser draft blocks send and offers clearing the local override", () => {
  setLocale("en")
  const markup = renderToStaticMarkup(<AgentGraphSelectionNotice state={state()} />)
  assert.match(markup, /no longer offered for a new selection/)
  assert.match(markup, /Use graph model/)
  // The same exact route is ready when a server retained it or the graph fixes it.
  assert.equal(renderToStaticMarkup(
    <AgentGraphSelectionNotice state={state({ overrideSelectable: true, ready: true })} />,
  ), "")
})

test("an unavailable pin explains how to start new work instead of offering a retry", () => {
  setLocale("en")
  const markup = renderToStaticMarkup(<AgentGraphSelectionNotice admin state={state({
    processState: "unavailable-pin",
    publication: undefined,
    choices: [],
  })} />)
  assert.match(markup, /role="status"/)
  assert.match(markup, /<a href="#"[^>]*>New chat<\/a>/)
  assert.doesNotMatch(markup, /unpublished|Retry/)
  const withdrawn = state({ processState: "unavailable-pin" })
  withdrawn.catalog.data!.withdrawn = true
  assert.match(renderToStaticMarkup(<AgentGraphSelectionNotice state={withdrawn} />), /was unpublished/)
})

test("an available process needs an explicit choice, not a submission warning", () => {
  const noChoice = state({
    reference: null, connectionGraph: null, publication: undefined, entry: undefined, effective: null,
    choices: [{ graph, name: "Agent graph", latestRevision: 1, workspaceDefault: false, retained: false, available: true }],
  })
  for (const [locale, expected] of [["en", "Choose a process"], ["ru", "Выберите процесс"]] as const) {
    setLocale(locale)
    const markup = renderToStaticMarkup(<AgentGraphSelectionControl state={noChoice} />)
    assert.ok(markup.includes(`>${expected}<`))
    assert.ok(markup.includes(`aria-label="${expected}"`))
    assert.equal(renderToStaticMarkup(<AgentGraphSelectionNotice state={noChoice} />), "")
  }
  const hidden = [graph.id]
  assert.equal(renderToStaticMarkup(<AgentGraphSelectionControl state={noChoice} hiddenGraphIds={hidden} />), "")
  const notice = renderToStaticMarkup(<AgentGraphSelectionNotice state={noChoice} hiddenGraphIds={hidden} />)
  assert.match(notice, /role="status"/)
  assert.match(notice, /href="#settings\/general"/)
  assert.doesNotMatch(notice, /role="alert"/)
  const chosen = state()
  setLocale("en")
  const chosenMarkup = renderToStaticMarkup(<AgentGraphSelectionControl state={chosen} />)
  assert.ok(chosenMarkup.includes("Agent graph"), "chosen name rendered")
  assert.ok(chosenMarkup.includes("r1"), "revision rendered")
})
