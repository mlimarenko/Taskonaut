import assert from "node:assert/strict"
import test from "node:test"
import { automationFieldLabel, automationUniversalFilterFields } from "./automation-helpers.js"
import { eventLabel, graphEvent } from "./agent-graph-inputs-model"
import { validateProductWebhookConnector } from "./generated/api"
import { client } from "./generated/api/client.gen"
import { InterfaceError, setLocale, t } from "./i18n"
import {
  applyWebhookConnector, compactTriggerFilters, connectorEventSummary, formatWebhookConnector, initialWebhookMapping,
  isInitialWebhookMapping, parseWebhookConnectorJson, removeWebhookConnector, starterWebhookConnector,
  webhookConnectorConflicts, webhookConnectorOutput,
  type AutomationEvent, type WebhookConnectorInput,
} from "./product-automation-data"

const auth = { mode: "hmac_sha256" as const, signature_header: "X-Signature" }
const filters = { branches: ["main"], target_branches: ["release/*"] }

test("connector summaries and graph inputs use authored names and disambiguate duplicate labels", () => {
  const starter = starterWebhookConnector()
  const connector = { ...starter, events: starter.events.map(item => ({ ...item, label: "Alert" })) }
  const event = applyWebhookConnector({ provider: "webhook", event: connector.events[0].id }, connector)
  assert.equal(connectorEventSummary(event), `Grouped alerts · Alert · ${connector.events[0].id}`)
  assert.equal(eventLabel(graphEvent(event), {}), connectorEventSummary(event))
  assert.equal(connectorEventSummary({ ...event, event: "missing" }), "Grouped alerts · missing")
})

test("the editable starter describes grouped critical alert notifications without authentication", () => {
  const starter = starterWebhookConnector()
  assert.equal(starter.name, "Grouped alerts")
  assert.equal(Object.hasOwn(starter, "auth"), false)
  assert.equal("event_type" in starter.envelope, false)
  assert.deepEqual(starter.events.map(event => event.id), ["alert.firing", "alert.resolved"])
  assert.deepEqual(starter.events.map(event => event.where[0].one_of), [["firing"], ["resolved"]])
  for (const event of starter.events) {
    assert.deepEqual(event.where[1], { path: ["commonLabels", "severity"], one_of: ["critical"] })
  }
  const text = formatWebhookConnector(starter)
  assert.deepEqual(parseWebhookConnectorJson(text), starter)
  assert.deepEqual(parseWebhookConnectorJson(formatWebhookConnector(webhookConnectorOutput(starter))), starter)
  assert.throws(() => parseWebhookConnectorJson('{"name":'), error => error instanceof InterfaceError
    && error.localizedMessage() === t("automation.webhookConnectorInvalidJson"))
  assert.throws(() => parseWebhookConnectorJson("[1, 2]"), error => error instanceof InterfaceError)
})

test("applying and editing a connector keeps receiver auth and filters and clears incompatible fields", () => {
  const base: AutomationEvent = {
    provider: "webhook", event: "*", payload_pattern: "priority",
    webhook_mapping: initialWebhookMapping(), webhook_envelope: { title: ["issue", "title"] },
    webhook_auth: auth, filters,
  }
  assert.equal(webhookConnectorConflicts(base), true)
  assert.equal(webhookConnectorConflicts(base, true), true)
  assert.equal(webhookConnectorConflicts({ provider: "webhook", event: "build.ready", webhook_mapping: initialWebhookMapping() }, true), false)
  assert.equal(webhookConnectorConflicts({ provider: "webhook", event: "build.ready", webhook_mapping: { ...initialWebhookMapping(), success_status: 200 } }, true), true)
  const applied = applyWebhookConnector(base, starterWebhookConnector())
  assert.equal(applied.event, "alert.firing")
  assert.equal(applied.webhook_connector?.name, "Grouped alerts")
  assert.equal(Object.hasOwn(applied, "webhook_mapping"), false)
  assert.equal(Object.hasOwn(applied, "webhook_envelope"), false)
  assert.equal(applied.payload_pattern, "")
  assert.deepEqual(applied.webhook_auth, auth)
  assert.deepEqual(applied.filters, filters)
  assert.equal(webhookConnectorConflicts(applied), false)

  const withSecond: WebhookConnectorInput = {
    ...starterWebhookConnector(),
    events: [...starterWebhookConnector().events, {
      id: "other_alert", label: "Other alert", where: [{ path: ["status"], one_of: ["resolved"] }],
    }],
  }
  const selected = applyWebhookConnector({ ...applied, event: "other_alert" }, withSecond)
  assert.equal(selected.event, "other_alert")
  assert.deepEqual(selected.webhook_auth, auth)
  assert.deepEqual(selected.filters, filters)

  const edited = applyWebhookConnector(selected, {
    ...withSecond,
    name: "Renamed alerts",
    events: [{ id: "grouped_alert", label: "Grouped alert", where: withSecond.events[0].where }],
  })
  assert.equal(edited.event, "grouped_alert")
  assert.equal(edited.webhook_connector?.name, "Renamed alerts")
  assert.deepEqual(edited.webhook_auth, auth)
  assert.deepEqual(edited.filters, filters)
})

test("saved connector drafts roundtrip through removal, graph events and the starter mapping boundary", () => {
  const connected = applyWebhookConnector({
    provider: "webhook", event: "*", webhook_auth: auth, filters,
  }, starterWebhookConnector())
  const saved = JSON.parse(JSON.stringify(connected)) as AutomationEvent
  assert.deepEqual(applyWebhookConnector(saved, saved.webhook_connector!).webhook_connector, saved.webhook_connector)

  const plain = removeWebhookConnector(saved)
  assert.equal(Object.hasOwn(plain, "webhook_connector"), false)
  assert.equal(Object.hasOwn(plain, "webhook_mapping"), false)
  assert.deepEqual(plain.webhook_auth, auth)
  assert.deepEqual(plain.filters, filters)

  const graph = removeWebhookConnector(saved, true)
  assert.deepEqual(graph.webhook_mapping, initialWebhookMapping())
  assert.equal(Object.hasOwn(graph, "webhook_connector"), false)
  assert.deepEqual(graph.webhook_auth, auth)
  assert.deepEqual(graph.filters, filters)
  assert.equal(isInitialWebhookMapping(initialWebhookMapping()), true)
  assert.equal(isInitialWebhookMapping({ ...initialWebhookMapping(), success_status: 200 }), false)
  assert.equal(isInitialWebhookMapping(null), false)

  const event = graphEvent(saved)
  assert.equal(event.provider, "webhook")
  assert.equal(event.event, "alert.firing")
  assert.equal(event.webhook_connector?.name, "Grouped alerts")
  assert.equal(event.webhook_connector?.envelope.title?.join("."), "commonAnnotations.summary")
  assert.equal(event.webhook_mapping, undefined)
  assert.deepEqual(event.webhook_auth, { ...auth, signature_prefix: "", event_header: "" })
  assert.deepEqual(event.filters, {
    allow_self_mention: false, branches: ["main"], event_types: [], exclude_authors: [],
    labels_all: [], labels_any: [], mention_fields: ["title", "description", "comment", "body", "note", "text"],
    mention_handles: [], path_globs: [],
    regex_match: "", sender_type: "any", states: [], target_branches: ["release/*"],
  })

  const mapped = graphEvent({ provider: "webhook", event: "build.ready", webhook_mapping: initialWebhookMapping() })
  assert.deepEqual(mapped.webhook_mapping, initialWebhookMapping())
  assert.equal(mapped.webhook_connector, undefined)
})

test("target_branches joins shared universal filters and translates both locales", () => {
  assert.equal(automationUniversalFilterFields.some(([field]) => field === "target_branches"), true)
  assert.deepEqual(compactTriggerFilters({ target_branches: ["release/*"] }), { target_branches: ["release/*"] })
  assert.equal(compactTriggerFilters({ target_branches: [] }), null)
  setLocale("en")
  assert.equal(automationFieldLabel("automation.filterTargetBranches"), "Target branches or globs (optional)")
  setLocale("ru")
  assert.equal(automationFieldLabel("automation.filterTargetBranches"), "Целевые ветки или шаблоны (необязательно)")
  setLocale("en")
})

test("the generated SDK validates a connector directly at the server route", async () => {
  const previousFetch = globalThis.fetch
  const previousBase = client.getConfig().baseUrl
  const requests: Request[] = []
  client.setConfig({ baseUrl: "http://preview.test" })
  const connector = starterWebhookConnector()
  globalThis.fetch = async (input, init) => {
    const request = new Request(input, init)
    requests.push(request)
    return new Response(JSON.stringify(webhookConnectorOutput(connector)), {
      headers: { "Content-Type": "application/json" },
    })
  }
  try {
    const { data } = await validateProductWebhookConnector({ body: connector })
    assert.equal(data.name, "Grouped alerts")
    assert.equal(requests.length, 1)
    assert.equal(requests[0].method, "POST")
    assert.equal(new URL(requests[0].url).pathname, "/api/product/automations/validate-connector")
    assert.deepEqual(await requests[0].clone().json(), connector)
  } finally {
    globalThis.fetch = previousFetch
    client.setConfig({ baseUrl: previousBase })
  }
})
