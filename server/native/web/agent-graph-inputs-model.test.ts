import assert from "node:assert/strict"
import test from "node:test"
import type { AgentGraphDefinitionOutput, ConnectionPolicyView, ConnectionView } from "./generated/api"
import {
  addGraphEntry, changeEntryKind, defaultEvent, defaultTiming, duplicateEntryIds, entryConnection, eventConnections,
  eventLabel, externalWaitChoices, graphEvent, nextEntryId, removeGraphEntry, selectEntryConnection, updateGraphEntry,
  type GraphEventChoices,
} from "./agent-graph-inputs-model"
import { createGraphNode } from "./agent-graph-fields-model"
import { automationEventFields, automationFieldLabel, automationSourceLabel } from "./automation-helpers.js"
import { changeAutomationEventField } from "./product-automation-data"
import { setLocale } from "./i18n.ts"

test("external waits offer concrete events without changing the automation catalog", () => {
  const catalog: GraphEventChoices = {
    session: [["message", "Message"]], webhook: [["custom", "Custom"]],
    slack: [["*", "Any"]], gitlab: [["*", "Any"], ["push", "Push"]],
  }
  assert.deepEqual(externalWaitChoices(catalog), { gitlab: [["push", "Push"]] })
  assert.equal(catalog.gitlab.length, 2)
})

const slack: ConnectionView = {
  id: "0b3f1c52-6f1d-4f0a-9d4e-2a1a7c5e8d90", instance_id: "slack", name: "Slack #ops", kind: "slack",
  owner_id: "owner", shared: true, read_only: false, enabled: true, revision: 1, source: "product",
  policy: {} as unknown as ConnectionPolicyView, available_operations: [], agent_operations: [], mcp_operation: null, supports_youtrack_issue_scope: false,
}
const choices = { slack: [["message.posted", "New message"], ["reaction.added", "Reaction added"]] as [string, string][] }

/**
 * Two named YouTrack accounts. `ConnectionView` is generated; the provider
 * vocabulary (`event_choices`) is the server's payload until the next SDK
 * regeneration adds the `youtrack` literal to `EventTriggerOutput`.
 */
const youtrackSupport: ConnectionView = { ...slack, id: "5d0f3b4a-2c6e-4a7b-9f10-6c1d8e2a4b31", instance_id: "youtrack", name: "YouTrack support", kind: "youtrack" }
const youtrackDelivery: ConnectionView = { ...slack, id: "8a2c6e1f-4b3d-4c5a-8e9f-1a2b3c4d5e60", instance_id: "youtrack", name: "YouTrack delivery", kind: "youtrack" }
const youtrackChoices: GraphEventChoices = { youtrack: [["issue.created", "Issue created"]] }

function definition(): AgentGraphDefinitionOutput {
  const first = createGraphNode("agent", "entry", "model")
  return {
    id: "process", name: "Process", internal: false, retired: false, entry_node_id: first.id, nodes: [first],
    edges: first.outcomes.map(on_outcome => ({ id: `end-${on_outcome}`, source_node_id: first.id, on_outcome, target_node_id: null })),
    limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
    allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
    artifact_outputs: [], needs: [], entries: [], parameters: [], starters: [],
  }
}

test("a new source gets a stable slug, the dialog step and one complete payload", () => {
  const base = definition()
  const scheduled = addGraphEntry(base, "schedule")
  assert.equal(nextEntryId(base.entries), "entry")
  assert.deepEqual(scheduled.entries.map(entry => [entry.id, entry.kind, entry.target_node_id]), [["entry", "schedule", "entry"]])
  assert.equal(scheduled.entries[0].schedule?.frequency, "weekdays")
  assert.equal(scheduled.entries[0].event, null)
  assert.equal(scheduled.entries[0].enabled, true)
  assert.equal(nextEntryId(scheduled.entries), "entry-2")
  const called = addGraphEntry(scheduled, "api")
  assert.deepEqual([called.entries[1].id, called.entries[1].schedule, called.entries[1].event], ["entry-2", null, null])
  const event = addGraphEntry(called, "event", { connection: slack, event: "message.posted" })
  assert.equal(event.entries[2].connection_id, slack.id)
  assert.deepEqual([event.entries[2].event?.provider, event.entries[2].event?.event], ["slack", "message.posted"])
})

test("a kind switch keeps the ID, target and state and replaces only the source", () => {
  const entry = { ...addGraphEntry(definition(), "schedule").entries[0], enabled: false }
  const event = changeEntryKind(entry, "event", { connection: slack, event: "message.posted" })
  assert.deepEqual([event.id, event.target_node_id, event.enabled, event.kind], ["entry", "entry", false, "event"])
  assert.equal(event.schedule, null)
  assert.equal(event.connection_id, slack.id)
  const api = changeEntryKind(event, "api")
  assert.deepEqual([api.id, api.target_node_id, api.kind, api.connection_id, api.event], ["entry", "entry", "api", "", null])
  assert.equal(changeEntryKind(api, "schedule").schedule?.time, defaultTiming().time)
})

test("an event editor result keeps every recorded field", () => {
  const event = graphEvent({ provider: "slack", event: "reaction.added", channel_id: "C0123456789", reaction: "rotating_light" })
  assert.equal(event.provider, "slack")
  assert.equal(event.event, "reaction.added")
  assert.equal(event.channel_id, "C0123456789")
  assert.equal(event.reaction, "rotating_light")
  assert.equal(event.text_contains, "")
  assert.equal(event.priority, null)
  assert.equal(event.include_thread_replies, false)
  assert.deepEqual(Object.keys(event).sort(), Object.keys(defaultEvent("slack", "message.posted")).sort())
})

test("entries update and remove by ID without touching their neighbours", () => {
  const base = addGraphEntry(addGraphEntry(definition(), "schedule"), "api")
  const updated = updateGraphEntry(base, "entry-2", { enabled: false, target_node_id: "entry" })
  assert.deepEqual(updated.entries.map(entry => [entry.id, entry.enabled]), [["entry", true], ["entry-2", false]])
  assert.deepEqual(removeGraphEntry(updated, "entry").entries.map(entry => entry.id), ["entry-2"])
})

test("only enabled connections with a server event vocabulary are offered", () => {
  const instances = eventConnections([
    slack,
    { ...slack, id: "other", kind: "notion" },
    { ...slack, id: "off", enabled: false },
  ], choices)
  assert.deepEqual(instances.map(connection => connection.id), [slack.id])
  assert.equal(entryConnection({ ...addGraphEntry(definition(), "event", { connection: slack, event: "" }).entries[0] }, [slack])?.name, "Slack #ops")
  assert.equal(eventLabel(defaultEvent("slack", "reaction.added"), choices), "Reaction added")
  assert.equal(eventLabel(defaultEvent("slack", "unknown.event"), choices), "unknown.event")
})

test("only an exact enabled repetition is reported as a duplicate", () => {
  let entries = addGraphEntry(addGraphEntry(definition(), "schedule"), "schedule")
  assert.deepEqual(duplicateEntryIds(entries.entries), ["entry-2"])
  assert.deepEqual(duplicateEntryIds(updateGraphEntry(entries, "entry-2", { enabled: false }).entries), [])
  const changed = updateGraphEntry(entries, "entry", { schedule: { ...defaultTiming(), frequency: "daily" } })
  assert.deepEqual(duplicateEntryIds(changed.entries), [])
})

test("choosing one of two named YouTrack instances keeps that exact account and its project", () => {
  const both = [youtrackSupport, youtrackDelivery]
  assert.deepEqual(eventConnections(both, youtrackChoices).map(connection => connection.id), both.map(connection => connection.id))
  const added = addGraphEntry(definition(), "event", { connection: youtrackSupport, event: "issue.created" })
  const selected = selectEntryConnection(added.entries[0], youtrackDelivery, youtrackChoices)
  assert.equal(selected.connection_id, youtrackDelivery.id)
  assert.notEqual(selected.connection_id, youtrackSupport.id)
  assert.equal(selected.event?.provider, youtrackDelivery.kind)
  assert.equal(selected.event?.event, "issue.created")

  // The shared EventFields updater writes the project onto the chosen account.
  const entry = { ...added.entries[0], ...selected }
  const event = graphEvent(changeAutomationEventField(entry.event!, "project", "0-1"))
  assert.equal(event.project, "0-1")
  assert.equal(event.text_contains, "")
  assert.equal(entry.connection_id, youtrackDelivery.id)
  assert.equal(entry.target_node_id, "entry")
  assert.equal(entryConnection({ ...entry, event }, both)?.id, youtrackDelivery.id)
})

test("the shared automation event definition describes the YouTrack filters and labels", () => {
  setLocale("ru")
  assert.deepEqual(automationEventFields.youtrack?.map(([field, , , required]) => [field, required === true]),
    [["project", true], ["mention", false], ["text_contains", false]])
  assert.equal(automationFieldLabel("Project"), "ID проекта")
  assert.equal(automationSourceLabel("youtrack"), "YouTrack")
  setLocale("en")
  assert.equal(automationFieldLabel("Project"), "Project ID")
})

test("the last external declaration cannot be removed but can be disabled", () => {
  const single = addGraphEntry(definition(), "api")
  assert.equal(removeGraphEntry(single, "entry"), single)
  const disabled = updateGraphEntry(single, "entry", { enabled: false })
  assert.equal(disabled.entries.length, 1)
  assert.equal(disabled.entries[0].enabled, false)
  const both = addGraphEntry(single, "schedule")
  assert.deepEqual(removeGraphEntry(both, "entry").entries.map(entry => entry.id), ["entry-2"])
})
