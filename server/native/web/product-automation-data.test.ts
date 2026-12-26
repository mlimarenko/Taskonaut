import assert from "node:assert/strict"
import test from "node:test"
import { ApiError } from "./api"
import { automationHistoryMerge, automationRunStatus } from "./automation-helpers.js"
import type { GraphParameterOutput } from "./generated/api"
import { setLocale, t } from "./i18n"
import { rebaseValuePreview } from "./draft-rebase.ts"
import { automationRunTone } from "./product-list-status.ts"
import {
  automationEditRevision, automationEnvironmentLabel, automationGraphSeed, automationLaunchParameters, automationLaunchSeed, automationLaunchTriggers,
  automationNativeError, automationOutcomeDetail, automationOverlapLabel, automationRebase, automationReadFailureData, automationRevisionConflict, automationSharingNotice, beginAutomationLaunchGraph,
  changeAutomationFilterField, changeAutomationRepository, changeAutomationWebhookAuth, changeAutomationWebhookEnvelope,
  compactTriggerFilters, compactWebhookAuth, compactWebhookEnvelope, eventFieldVisible, formatCsvList, initialAutomationLaunchDraft,
  parseCsvList, setAutomationLaunchValue,
  type AutomationDefinition, type AutomationEvent, type AutomationPreview,
} from "./product-automation-data"

test("conflict choices interpolate their accessible label and unresolved count in both languages", () => {
  for (const locale of ["en", "ru"] as const) {
    setLocale(locale)
    assert.ok(t("draft.choose", { field: "Count" }).includes("Count"))
    assert.ok(t("draft.chooseAll", { remaining: "3" }).includes("3"))
    assert.doesNotMatch(t("draft.choose", { field: "Count" }), /[{}]/)
    assert.doesNotMatch(t("draft.chooseAll", { remaining: "3" }), /[{}]/)
  }
  setLocale("en")
})

test("an edit keeps its original revision until an explicit reload and blocks conflict retries", () => {
  const originalRevision = 7
  const latestRevision = 8
  assert.equal(automationEditRevision(originalRevision, false), 7)
  assert.equal(automationEditRevision(originalRevision, true), null)
  assert.equal(automationEditRevision(latestRevision, false), 8)
  assert.equal(automationEditRevision(null, false), null)
})

test("only a changed revision opens the comparison, not every 409", () => {
  assert.ok(automationRevisionConflict(new ApiError("The automation changed. Read its current revision.", 409)))
  assert.equal(automationRevisionConflict(new ApiError("The permanent repository identity changed.", 409)), false)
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
  const retained = automationReadFailureData(path, { path, data: old }, new ApiError("", 500), true)
  assert.equal(retained, old)
  assert.equal(automationEditRevision(old.revision, true), null)
  assert.equal(automationEditRevision(latest.revision, false), 8)
})

test("permission and missing-resource failures never retain protected preview data", () => {
  const path = "/preview", previous = { path, data: { revision: 7 } }
  for (const status of [401, 403, 404]) assert.equal(automationReadFailureData(path, previous, new ApiError("", status), true), undefined)
  assert.equal(automationReadFailureData("/other", previous, new ApiError("", 500), true), undefined)
  assert.equal(automationReadFailureData(path, previous, new ApiError("", 500), false), undefined)
  assert.equal(automationReadFailureData(path, previous, new ApiError("", 0, "network"), true), previous.data)
})

test("run history follows cursor order across equal timestamps and refreshes duplicates in place", () => {
  const first = {
    occurrence: "a", created_at: "2026-01-01T10:00:00Z", engine: "legacy", revision: 1,
    status: "running", outcome: "", session_id: "first", turn_id: null, detail: "",
  }
  const updated = { ...first, status: "completed" }
  const earlier = { ...first, occurrence: "Z", session_id: "second" }
  const page = automationHistoryMerge([first], [updated, earlier])
  assert.deepEqual(page, [updated, earlier])
  assert.deepEqual(automationHistoryMerge(page, []), page)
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

function savedDefinition(patch: Partial<AutomationDefinition> = {}): AutomationDefinition {
  return {
    name: "Saved check", prompt: "Run the saved check", session_id: null, model: "", graph: { id: "deploy", revision: 3 },
    selection: { model: "saved-model", effort: "high" }, mode: "modal", harness: "pydantic-v1", repo_url: "", github_repository_id: null,
    environment_id: "auto", connection_ids: [], metadata: {}, queue_events: false, overlap: "allow_all", max_runs_per_hour: 50,
    self_management: { instructions: false, schedule: false },
    triggers: [{ id: "cron", schedule: { frequency: "daily", time: "09:00", weekday: 1, timezone: "UTC", cron: "", run_at: null } }],
    ...patch,
  }
}

test("a fetched revision transfers remote-only changes and keeps an independent draft", () => {
  const base = savedDefinition({ parameters: { count: 2 } })
  const local = savedDefinition({
    prompt: "My unsaved instructions", parameters: { count: 5 },
  })
  const remote = savedDefinition({ name: "Renamed elsewhere", parameters: { count: 2 } })
  const rebase = automationRebase(base, local, remote)
  assert.deepEqual(rebase.conflicts, [])
  assert.equal(rebase.definition.name, "Renamed elsewhere")
  assert.equal(rebase.definition.prompt, "My unsaved instructions")
  // Related launch parameters stay the draft's exact map; they are never merged key-by-key.
  assert.deepEqual(rebase.definition.parameters, { count: 5 })
  assert.deepEqual(rebase.definition.graph, base.graph)
})

test("a process revision and its launch parameters are one explicit choice", () => {
  const base = savedDefinition({ parameters: { count: 2 } })
  const local = savedDefinition({
    graph: { id: "deploy", revision: 4 }, selection: null, parameters: { count: 9 },
  })
  const remote = savedDefinition({
    graph: { id: "deploy", revision: 5 }, selection: null, parameters: { count: 4, note: "remote" },
  })
  const unresolved = automationRebase(base, local, remote)
  assert.deepEqual(unresolved.conflicts.map(item => item.field), ["process"])
  // Without a choice the draft stays intact, so a partial transfer can never be saved.
  assert.deepEqual(unresolved.definition.graph, local.graph)
  assert.deepEqual(unresolved.definition.parameters, { count: 9 })

  const localChoice = automationRebase(base, local, remote, { process: "local" })
  assert.deepEqual(localChoice.definition.graph, { id: "deploy", revision: 4 })
  assert.deepEqual(localChoice.definition.parameters, { count: 9 })
  const savedChoice = automationRebase(base, local, remote, { process: "saved" })
  assert.deepEqual(savedChoice.definition.graph, { id: "deploy", revision: 5 })
  assert.deepEqual(savedChoice.definition.parameters, { count: 4, note: "remote" })
})

test("a graph change cannot be combined with another tab's entry selection", () => {
  const base = savedDefinition()
  const local = savedDefinition({ selection: { model: "draft-model", effort: "low" } })
  const remote = savedDefinition({ graph: { id: "deploy", revision: 8 } })
  const unresolved = automationRebase(base, local, remote)
  assert.deepEqual(unresolved.conflicts.map(item => item.field), ["process"])
  const draft = automationRebase(base, local, remote, { process: "local" }).definition
  assert.deepEqual(draft.graph, base.graph)
  assert.deepEqual(draft.selection, { model: "draft-model", effort: "low" })
  const saved = automationRebase(base, local, remote, { process: "saved" }).definition
  assert.deepEqual(saved.graph, { id: "deploy", revision: 8 })
  assert.deepEqual(saved.selection, base.selection)
})

test("parameter key order alone is not a conflict or a change", () => {
  const base = savedDefinition({ parameters: { alpha: 1, beta: 2 } })
  const local = savedDefinition({ parameters: { beta: 2, alpha: 1 } })
  const remote = savedDefinition({ parameters: { alpha: 1, beta: 2 } })
  const rebase = automationRebase(base, local, remote)
  assert.deepEqual(rebase.conflicts, [])
  assert.deepEqual(rebase.changes, [])
  assert.deepEqual(rebase.definition.parameters, { beta: 2, alpha: 1 })
})

test("parameter deletion and one changed value stay local without a false conflict", () => {
  const base = savedDefinition({ parameters: { alpha: 1, beta: 2 } })
  const deleted = automationRebase(base, savedDefinition({ parameters: { alpha: 1 } }), base)
  assert.deepEqual(deleted.conflicts, [])
  assert.deepEqual(deleted.definition.parameters, { alpha: 1 })
  const changed = automationRebase(base, savedDefinition({ parameters: { alpha: 9, beta: 2 } }), base)
  assert.deepEqual(changed.conflicts, [])
  assert.deepEqual(changed.definition.parameters, { alpha: 9, beta: 2 })
})

test("a saved process with a new parameter set transfers as one unit", () => {
  const base = savedDefinition({ parameters: { old: true } })
  const remote = savedDefinition({
    graph: { id: "deploy", revision: 9 }, parameters: { next: "saved" },
  })
  const rebase = automationRebase(base, base, remote)
  assert.deepEqual(rebase.conflicts, [])
  assert.deepEqual(rebase.definition.graph, { id: "deploy", revision: 9 })
  assert.deepEqual(rebase.definition.parameters, { next: "saved" })
  assert.deepEqual(rebase.changes.map(item => item.field), ["process"])
})

test("metadata maps are compared by content and transfer whole", () => {
  const ordered = savedDefinition({ metadata: { alpha: "1", beta: "2" } })
  const reordered = savedDefinition({ metadata: { beta: "2", alpha: "1" } })
  const unchanged = automationRebase(ordered, reordered, ordered)
  assert.deepEqual(unchanged.conflicts, [])
  assert.deepEqual(unchanged.changes, [])
  const local = automationRebase(ordered, savedDefinition({ metadata: { alpha: "1", beta: "local" } }), ordered)
  assert.deepEqual(local.definition.metadata, { beta: "local", alpha: "1" })
  const conflict = automationRebase(
    ordered, savedDefinition({ metadata: { alpha: "1", beta: "local" } }),
    savedDefinition({ metadata: { alpha: "1", beta: "saved" } }),
  )
  assert.deepEqual(conflict.conflicts.map(item => item.field), ["metadata"])
  assert.deepEqual(automationRebase(
    ordered, savedDefinition({ metadata: { alpha: "1", beta: "local" } }),
    savedDefinition({ metadata: { alpha: "1", beta: "saved" } }), { metadata: "saved" },
  ).definition.metadata, { alpha: "1", beta: "saved" })
})

test("the longer differing part of a long value stays visible before the choice", () => {
  const prefix = "🙂 общий текст ".repeat(20)
  const draft = `${prefix}A-tail`
  const saved = `${prefix}B-tail`
  const preview = rebaseValuePreview(draft, saved)
  assert.equal(preview.full, true)
  assert.equal(preview.preview.includes("A-tail"), true)
  assert.equal(preview.preview.includes("B-tail"), false)
  assert.equal(rebaseValuePreview(saved, draft).preview.includes("B-tail"), true)
  assert.ok(preview.preview.startsWith("…") && preview.preview.endsWith("A-tail"))
  assert.deepEqual(rebaseValuePreview("short", "another"), { preview: "short", full: false })
})

test("schedule, event and chat assignment are atomic, not merged piecemeal", () => {
  const base = savedDefinition({ session_id: "chat-a", connection_ids: ["c1"] })
  const local = savedDefinition({
    session_id: "chat-b",
    triggers: [{ id: "cron", schedule: { frequency: "weekly", time: "10:00", weekday: 2, timezone: "UTC", cron: "", run_at: null } }],
    connection_ids: ["c1", "c2"],
  })
  const remote = savedDefinition({
    session_id: "chat-a",
    triggers: [{ id: "cron", schedule: { frequency: "daily", time: "18:00", weekday: 1, timezone: "UTC", cron: "", run_at: null } }],
    connection_ids: ["c1", "c3"],
  })
  const rebase = automationRebase(base, local, remote)
  assert.deepEqual(rebase.definition.triggers, local.triggers)
  assert.deepEqual(rebase.definition.connection_ids, local.connection_ids)
  assert.equal(rebase.definition.session_id, "chat-b")
  assert.deepEqual(rebase.conflicts.map(item => item.field), ["destination", "triggers"])
  const chosen = automationRebase(base, local, remote, { triggers: "saved", destination: "local" })
  assert.deepEqual(chosen.definition.triggers, remote.triggers)
  assert.deepEqual(chosen.definition.connection_ids, local.connection_ids)
})

test("switching to an existing chat needs a choice if the draft edited new-chat resources", () => {
  const base = savedDefinition()
  const local = savedDefinition({ environment_id: "build", connection_ids: ["deploy"], prompt: "Independent" })
  const saved = savedDefinition({ session_id: "chat-b" })
  const review = automationRebase(base, local, saved)
  assert.deepEqual(review.conflicts.map(item => item.field), ["destination"])
  assert.deepEqual(review.definition, local)
  assert.deepEqual(automationRebase(base, local, saved, { destination: "saved" }).definition, { ...saved, prompt: "Independent" })
  const independent = automationRebase(base, local, savedDefinition({ repo_url: "https://example.test/a" }))
  assert.equal(independent.conflicts.length, 0)
  assert.equal(independent.definition.environment_id, "build")
  assert.equal(independent.definition.repo_url, "https://example.test/a")
})

test("map order and an identical edit never leave an invisible conflict", () => {
  const base = savedDefinition()
  const local = savedDefinition({ self_management: { instructions: true, schedule: false }, connection_ids: ["y", "x"] })
  const saved = savedDefinition({ self_management: { schedule: false, instructions: true }, connection_ids: ["x", "y"] })
  const review = automationRebase(base, local, saved)
  assert.deepEqual(review.changes, [])
  assert.deepEqual(review.conflicts, [])
  assert.deepEqual(review.definition, saved)
})

test("clearing a model override never restores it or merges a different parameter set", () => {
  const base = savedDefinition()
  const local = savedDefinition({ selection: null })
  const saved = savedDefinition({ parameters: {} })
  const review = automationRebase(base, local, saved)
  assert.deepEqual(review.conflicts.map(item => item.field), ["process"])
  assert.deepEqual(review.definition, local)
  assert.equal(Object.hasOwn(review.definition, "parameters"), false)
  assert.deepEqual(automationRebase(base, local, saved, { process: "saved" }).definition, saved)
})

test("the comparison exposes every changed field once with its conflict state", () => {
  const base = savedDefinition()
  const local = savedDefinition({ prompt: "Local prompt" })
  const remote = savedDefinition({ name: "Remote name" })
  const rebase = automationRebase(base, local, remote)
  const changes = new Map(rebase.changes.map(item => [item.field, item.conflict]))
  assert.equal(changes.get("prompt"), false)
  assert.equal(changes.get("name"), false)
  assert.equal(changes.size, 2)
})

test("known sync diagnostics are localized and unknown server text is not shown", () => {
  assert.equal(automationNativeError("Definition or original authority changed."), t("automation.nativeErrorDefinitionChanged"))
  assert.equal(automationNativeError("Original owner authority is no longer current."), t("automation.nativeErrorAuthorityChanged"))
  const raw = "Traceback: provider secret-value"
  const message = automationNativeError(raw)
  assert.equal(message, t("automation.nativeErrorUnknown"))
  assert.equal(message.includes(raw), false)
  assert.equal(automationNativeError(""), "")
})

test("the shared-resource notice is rendered from the localized catalog", () => {
  const raw = "Canonical definitions and scheduled sessions are shared product resources."
  const message = automationSharingNotice()
  assert.equal(message, t("automation.sharedResources"))
  assert.notEqual(message, raw)
})

test("admitted, lifecycle statuses, outcome details, overlap policies and environment labels localize cleanly", () => {
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    assert.equal(automationRunStatus({ status: "admitted", outcome: "admitted" }), t("automation.admitted"))
    assert.equal(automationRunTone("admitted"), "progress")
    assert.equal(automationRunStatus({ status: "stopped", outcome: "stopped" }), t("automation.runStopped"))
    assert.equal(automationRunTone("stopped"), "disabled")
    assert.equal(automationRunStatus({ status: "cancelled", outcome: "cancelled" }), t("automation.runCancelled"))
    assert.equal(automationRunTone("cancelled"), "disabled")
    assert.equal(automationRunStatus({ status: "interrupted", outcome: "interrupted" }), t("automation.runInterrupted"))
    assert.equal(automationRunTone("interrupted"), "warning")
    assert.equal(automationRunStatus({ status: "queued", outcome: "queued" }), t("automation.runQueued"))
    assert.equal(automationRunTone("queued"), "progress")
    assert.equal(automationRunStatus({ status: "waiting", outcome: "waiting" }), t("automation.runWaiting"))
    assert.equal(automationRunTone("waiting"), "warning")
    assert.equal(automationRunStatus({ status: "included", outcome: "included" }), t("automation.runCompleted"))
    assert.equal(automationRunTone("included"), "success")
    assert.equal(automationRunStatus({ status: "accepted", outcome: "accepted" }), t("automation.admitted"))
    assert.equal(automationRunTone("accepted"), "progress")
    for (const active of ["starting", "saving", "resumed"] as const) {
      assert.equal(automationRunStatus({ status: active, outcome: active }), t("automation.runRunning"))
      assert.equal(automationRunTone(active), "progress")
    }
    assert.equal(automationOutcomeDetail("Admitted by the owner's explicit Run now request."), t("automation.detailManualRun"))
    assert.equal(automationOutcomeDetail("Admitted to the native execution core."), t("automation.detailScheduledRun"))
    assert.equal(automationOutcomeDetail("Overlap policy skipped this occurrence while the previous run is active."), t("automation.detailOverlapSkipped"))
    assert.equal(automationOutcomeDetail("Hourly invocation limit reached."), t("automation.detailRateLimited"))
    assert.equal(automationOutcomeDetail("Custom provider diagnostic"), "Custom provider diagnostic")
    assert.equal(automationOutcomeDetail(null), "")
    assert.equal(automationOverlapLabel("skip", null, false), t("automation.overlapSkip"))
    assert.equal(automationOverlapLabel("queue", null, true), t("automation.overlapQueue"))
    assert.equal(automationOverlapLabel("allow_all", null, false), t("automation.overlapAllowAll"))
    assert.equal(automationOverlapLabel("skip", "chat-1", false), t("automation.waitForChat"))
    assert.equal(automationEnvironmentLabel("none"), t("automation.environmentNone"))
    assert.equal(automationEnvironmentLabel("auto"), t("automation.environmentAuto"))
    assert.equal(automationEnvironmentLabel("env-custom-1"), "env-custom-1")
  }
  setLocale("en")
})

test("mentions are visible across connectors and empty universal filters stay omitted", () => {
  for (const provider of ["github", "gitlab", "youtrack", "jira", "session", "slack", "webhook"] as const) {
    assert.equal(eventFieldVisible({ provider, event: provider === "slack" ? "message.posted" : "issue.created" }, "mention"), true)
  }
  assert.equal(eventFieldVisible({ provider: "slack", event: "reaction.added" }, "mention"), false)
  assert.equal(eventFieldVisible({ provider: "planfix", event: "task.ready" }, "mention"), false)
  assert.deepEqual(parseCsvList(" @a, @b , , @c "), ["@a", "@b", "@c"])
  assert.equal(formatCsvList(["@a", "@b"]), "@a, @b")
  assert.equal(compactTriggerFilters({ mention_handles: [], labels_any: [], regex_match: "" }), null)
  assert.equal(compactWebhookAuth({ mode: "auto", signature_header: "" }), null)
  assert.equal(compactWebhookEnvelope({ event_type: null }), null)

  let event: AutomationEvent = { provider: "webhook", event: "*" }
  event = changeAutomationFilterField(event, "mention_handles", ["@agent"])
  assert.deepEqual(event.filters?.mention_handles, ["@agent"])
  event = changeAutomationFilterField(event, "mention_fields", ["comment"])
  event = changeAutomationFilterField(event, "mention_fields", [])
  assert.equal(event.filters?.mention_fields, undefined)
  event = changeAutomationFilterField(event, "mention_handles", [])
  assert.equal(Object.hasOwn(event, "filters"), false)

  event = changeAutomationWebhookAuth(event, { mode: "hmac_sha256", signature_header: "X-Sig" })
  assert.equal(event.webhook_auth?.mode, "hmac_sha256")
  event = changeAutomationWebhookAuth(event, { mode: "auto", signature_header: "" })
  assert.equal(Object.hasOwn(event, "webhook_auth"), false)

  event = changeAutomationWebhookEnvelope(event, "title", "issue.title")
  assert.deepEqual(event.webhook_envelope?.title, ["issue", "title"])
  event = changeAutomationWebhookEnvelope(event, "title", "")
  assert.equal(Object.hasOwn(event, "webhook_envelope"), false)
})
