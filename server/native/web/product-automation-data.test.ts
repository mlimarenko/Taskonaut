import assert from "node:assert/strict"
import test from "node:test"
import { ApiError } from "./api"
import type { GraphParameterOutput } from "./generated/api"
import {
  automationEditRevision, automationEditorKey, automationGraphSeed, automationLaunchParameters, automationLaunchSeed, automationLaunchTriggers,
  automationReadFailureData, beginAutomationLaunchGraph, changeAutomationRepository, initialAutomationLaunchDraft,
  setAutomationLaunchValue, type AutomationDefinition, type AutomationPreview,
} from "./product-automation-data"

test("an edit keeps its original revision until an explicit reload and blocks conflict retries", () => {
  const originalRevision = 7
  const latestRevision = 8
  assert.equal(automationEditRevision(originalRevision, false), 7)
  assert.equal(automationEditRevision(originalRevision, true), null)
  assert.equal(automationEditRevision(latestRevision, false), 8)
  assert.equal(automationEditRevision(null, false), null)
})

test("using the graph model clears only the saved override, not the exact process revision", () => {
  const saved = { graph: { id: "scheduled-review", revision: 3 }, selection: { model: "saved-model", effort: "high" as const } }
  assert.deepEqual(automationGraphSeed(saved, false), saved)
  const cleared = automationGraphSeed(saved, true)
  assert.deepEqual(cleared, { graph: saved.graph, selection: null })
  assert.equal(automationGraphSeed({ graph: null, selection: saved.selection }, true), null)
  assert.deepEqual(automationGraphSeed(saved, false), saved)
})

test("changing the repository preserves unrelated saved settings", () => {
  const definition: AutomationDefinition = {
    name: "Example", prompt: "Review changes", session_id: null, model: "", graph: null, selection: null,
    mode: "modal", harness: "pydantic-v1", repo_url: "https://example.test/old", github_repository_id: 123,
    environment_id: "auto", connection_ids: [], metadata: { retained: "value" }, queue_events: true, overlap: "allow_all",
    max_runs_per_hour: 9, self_management: { instructions: true, schedule: false }, triggers: [],
  }
  const changed = changeAutomationRepository(definition, "https://example.test/new")
  assert.equal(changed.github_repository_id, null)
  assert.deepEqual(changed.metadata, definition.metadata)
  assert.deepEqual(changed.self_management, definition.self_management)
  assert.equal(changed.queue_events, true)
})

test("failed preview refresh retains the editor source until explicit discard and reload", () => {
  const path = "/product/automations/example/preview"
  const old: Pick<AutomationPreview, "id" | "revision"> = { id: "example", revision: 7 }
  const latest: Pick<AutomationPreview, "id" | "revision"> = { id: "example", revision: 8 }
  const editorKey = automationEditorKey(old.id, 0)
  const retained = automationReadFailureData(path, { path, data: old }, new ApiError("", 500), true)
  assert.equal(retained, old)
  assert.equal(automationEditorKey(retained!.id, 0), editorKey)
  assert.equal(automationEditRevision(old.revision, true), null)
  // A successful fetch alone keeps the mounted editor; only discard-and-reload changes its key and basis.
  assert.equal(automationEditorKey(latest.id, 0), editorKey)
  assert.notEqual(automationEditorKey(latest.id, 1), editorKey)
  assert.equal(automationEditRevision(latest.revision, false), 8)
})

test("permission and missing-resource failures never retain protected preview data", () => {
  const path = "/preview", previous = { path, data: { revision: 7 } }
  for (const status of [401, 403, 404]) assert.equal(automationReadFailureData(path, previous, new ApiError("", status), true), undefined)
  assert.equal(automationReadFailureData("/other", previous, new ApiError("", 500), true), undefined)
  assert.equal(automationReadFailureData(path, previous, new ApiError("", 500), false), undefined)
  assert.equal(automationReadFailureData(path, previous, new ApiError("", 0, "network"), true), previous.data)
})

function launchDefinition(parameters?: AutomationDefinition["parameters"]): AutomationDefinition {
  return {
    name: "Launch fields", prompt: "Run the selected process", session_id: null, model: "", graph: { id: "deploy", revision: 3 }, selection: null,
    mode: "modal", harness: "pydantic-v1", repo_url: "", github_repository_id: null, environment_id: "auto", connection_ids: [],
    metadata: {}, queue_events: false, overlap: "allow_all", max_runs_per_hour: 50,
    self_management: { instructions: false, schedule: false },
    triggers: [{ id: "cron", schedule: { frequency: "daily", time: "09:00", weekday: 1, timezone: "UTC", cron: "", run_at: null } }],
    ...(parameters === undefined ? {} : { parameters }),
  }
}

const launchFields: GraphParameterOutput[] = [
  { key: "enabled", label: "Enabled", type: "boolean", required: true, default: false, choices: [] },
  { key: "count", label: "Count", type: "integer", required: true, default: 0, choices: [] },
  { key: "note", label: "Note", type: "string", required: true, default: "  ", choices: [] },
]

test("saved launch values keep false, zero and whitespace as explicit strings", () => {
  assert.deepEqual(automationLaunchSeed({ enabled: false, count: 0, note: "  " }),
    { enabled: "false", count: "0", note: "  " })
  assert.deepEqual(automationLaunchSeed(null), {})
})

test("a graph change discards the draft so A to B to A cannot resurrect it", () => {
  let draft = beginAutomationLaunchGraph(initialAutomationLaunchDraft(), "deploy:3", { count: 2 })
  draft = setAutomationLaunchValue(draft, "deploy:3", "count", "5")
  assert.equal(draft.values.count, "5")
  draft = beginAutomationLaunchGraph(draft, "deploy:4")
  assert.deepEqual(draft.values, {})
  draft = setAutomationLaunchValue(draft, "deploy:4", "count", "9")
  draft = beginAutomationLaunchGraph(draft, "deploy:3", { count: 2 })
  assert.equal(draft.values.count, "2")
})

test("trigger edits keep compatible draft values and never re-seed a cleared field", () => {
  let draft = beginAutomationLaunchGraph(initialAutomationLaunchDraft(), "deploy:3", { count: 2, note: "saved" })
  draft = setAutomationLaunchValue(draft, "deploy:3", "note", "")
  const sameGraph = beginAutomationLaunchGraph(draft, "deploy:3", { count: 2, note: "saved" })
  assert.equal(sameGraph, draft)
  assert.equal(sameGraph.values.note, "")
})

test("only current launch fields are saved; stale keys and incompatible values are dropped", () => {
  const current = automationLaunchParameters(launchDefinition({ stale: "x", count: 0 }), launchFields,
    { count: "3", enabled: "false", note: "  ", stale: "y" })
  assert.equal(current.valid, true)
  assert.deepEqual(current.parameters, { enabled: false, count: 3, note: "  " })
  assert.equal(automationLaunchParameters(launchDefinition({ stale: "x" }), launchFields, { count: "1.5" }).valid, false)
})

test("a missing map stays omitted when only optional or defaulted fields are visible", () => {
  const optional: GraphParameterOutput[] = [
    { key: "retries", label: "Retries", type: "integer", required: false, default: 3, choices: [] },
    { key: "note", label: "Note", type: "string", required: false, default: "", choices: [] },
  ]
  assert.equal(automationLaunchParameters(launchDefinition(), optional, {}).parameters, undefined)
  assert.deepEqual(automationLaunchParameters(launchDefinition({}), optional, {}).parameters, {})
  assert.equal(automationLaunchParameters(launchDefinition({ stale: 1 }), optional, {}).parameters, undefined)
})

test("an empty applicable set preserves a missing map apart from an explicit empty saved map", () => {
  assert.equal(automationLaunchParameters(launchDefinition(), [], {}).parameters, undefined)
  assert.equal(automationLaunchParameters(launchDefinition(null), [], {}).parameters, undefined)
  assert.deepEqual(automationLaunchParameters(launchDefinition({}), [], {}).parameters, {})
  assert.equal(automationLaunchParameters(launchDefinition({ stale: "x" }), [], {}).parameters, undefined)
})

test("only complete trigger structure is previewable", () => {
  const definition = launchDefinition()
  assert.deepEqual(automationLaunchTriggers(definition.triggers), definition.triggers.map(trigger => ({
    id: trigger.id, schedule: trigger.schedule ?? null, event: null,
  })))
  assert.equal(automationLaunchTriggers([]), null)
  assert.equal(automationLaunchTriggers([{ id: "bad id" }]), null)
  assert.equal(automationLaunchTriggers([{ id: "both", schedule: definition.triggers[0].schedule, event: { provider: "slack", event: "message.posted" } }]), null)
})
