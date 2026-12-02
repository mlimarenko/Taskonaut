import assert from "node:assert/strict"
import test from "node:test"
import { ApiError } from "./api"
import { automationEditRevision, automationEditorKey, automationReadFailureData, changeAutomationRepository, type AutomationDefinition, type AutomationPreview } from "./product-automation-data"

test("an edit keeps its original revision until an explicit reload and blocks conflict retries", () => {
  const originalRevision = 7
  const latestRevision = 8
  assert.equal(automationEditRevision(originalRevision, false), 7)
  assert.equal(automationEditRevision(originalRevision, true), null)
  assert.equal(automationEditRevision(latestRevision, false), 8)
  assert.equal(automationEditRevision(null, false), null)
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
