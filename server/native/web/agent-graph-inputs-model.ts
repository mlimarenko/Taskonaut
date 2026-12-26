import type {
  AgentGraphDefinitionOutput, ConnectionView, EventTriggerOutput, ProductAutomationInventory, TimingOutput,
} from "./generated/api"
import { connectorEventSummary, initialWebhookMapping, triggerFiltersOutput, webhookAuthConfigOutput, webhookConnectorOutput, webhookEnvelopeMappingOutput, type AutomationEvent } from "./product-automation-data"

export type GraphEntry = AgentGraphDefinitionOutput["entries"][number]
export type GraphEntryKind = GraphEntry["kind"]
export type GraphEventProvider = EventTriggerOutput["provider"]
/** Server-provided event vocabulary: provider → [event id, label]. */
export type GraphEventChoices = Readonly<ProductAutomationInventory["event_choices"]>

export function externalWaitChoices(choices: GraphEventChoices): GraphEventChoices {
  return Object.fromEntries(Object.entries(choices).flatMap(([provider, events]) => {
    if (provider === "session" || provider === "webhook") return []
    const concrete = events.filter(([event]) => event && event !== "*")
    return concrete.length ? [[provider, concrete]] : []
  }))
}

/** One label source for entry kinds in the panel and the row list. */
export const entryKindLabelKeys = {
  schedule: "graphInputs.kindSchedule", api: "graphInputs.kindApi", event: "graphInputs.kindEvent",
} as const

/** A schedule that the server already accepts: weekdays at 09:00 in the local zone. */
export function defaultTiming(): TimingOutput {
  return {
    frequency: "weekdays", time: "09:00", weekday: 1, cron: "", run_at: null,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
  }
}

/** A complete event with every recorded field, so an authored entry never holds a partial shape. */
export function defaultEvent(provider: GraphEventProvider, event: string): EventTriggerOutput {
  return {
    provider, event, session_id: "", repository: "", repository_id: null, team_id: "", assignee_id: "",
    label_id: "", label: "", channel_id: "", text_contains: "", text_starts_with: "", reaction: "",
    mention: "", include_thread_replies: false, sender_type: "any", action: "", status: "", priority: null,
    conclusion: "", branch: "", project: "", account: "", epic: "", service_id: "", urgency: "", payload_pattern: "",
  }
}

/**
 * The shared event editor returns an input-shaped event. An authored entry keeps
 * every recorded field, so fill the server defaults and copy only present values.
 */
export function graphEvent(event: AutomationEvent): EventTriggerOutput {
  const base: Record<string, unknown> = { ...defaultEvent(event.provider, event.event) }
  for (const key of Object.keys(base)) {
    const value = (event as Record<string, unknown>)[key]
    if (value !== undefined && value !== null) base[key] = value
  }
  const connector = event.webhook_connector ?? null
  return {
    ...base as EventTriggerOutput,
    ...(event.filters ? { filters: triggerFiltersOutput(event.filters) } : {}),
    ...(event.webhook_auth ? { webhook_auth: webhookAuthConfigOutput(event.webhook_auth) } : {}),
    ...(connector
      ? { webhook_connector: webhookConnectorOutput(connector) }
      : {
        ...(event.webhook_envelope ? { webhook_envelope: webhookEnvelopeMappingOutput(event.webhook_envelope) } : {}),
        ...(event.webhook_mapping ? { webhook_mapping: { ...initialWebhookMapping(), ...event.webhook_mapping } } : {}),
      }),
  }
}

/** The server's first advertised event for this connection's provider. */
export function firstEventId(connection: ConnectionView, eventChoices: GraphEventChoices): string {
  return eventChoices[connection.kind]?.[0]?.[0] ?? ""
}

/**
 * Choosing an instance replaces the exact account and its default event; the
 * ID, target step and enabled state stay. The event editor then edits this
 * account's filters, never a sibling account of the same provider.
 */
export function selectEntryConnection(entry: GraphEntry, connection: ConnectionView, eventChoices: GraphEventChoices): Pick<GraphEntry, "connection_id" | "event"> {
  return {
    connection_id: connection.id,
    event: defaultEvent(connection.kind as GraphEventProvider, firstEventId(connection, eventChoices)),
  }
}

/** Stable slug IDs: `entry`, `entry-2`, … never a replacement for an existing entry. */
export function nextEntryId(entries: readonly GraphEntry[]): string {
  if (!entries.some(entry => entry.id === "entry")) return "entry"
  for (let index = 2; ; index += 1) {
    const candidate = `entry-${index}`
    if (!entries.some(entry => entry.id === candidate)) return candidate
  }
}

export function addGraphEntry(definition: AgentGraphDefinitionOutput, kind: GraphEntryKind, source?: { connection: ConnectionView; event: string }): AgentGraphDefinitionOutput {
  const entry: GraphEntry = {
    id: nextEntryId(definition.entries), kind, target_node_id: definition.entry_node_id, enabled: true,
    connection_id: kind === "event" && source ? source.connection.id : "",
    schedule: kind === "schedule" ? defaultTiming() : null,
    event: kind === "event" && source ? defaultEvent(source.connection.kind as GraphEventProvider, source.event) : null,
  }
  return { ...definition, entries: [...definition.entries, entry] }
}

export function updateGraphEntry(definition: AgentGraphDefinitionOutput, id: string, patch: Partial<GraphEntry>): AgentGraphDefinitionOutput {
  return { ...definition, entries: definition.entries.map(entry => entry.id === id ? { ...entry, ...patch } : entry) }
}

/** The last declaration stays: an empty list would admit any external source. */
export function removeGraphEntry(definition: AgentGraphDefinitionOutput, id: string): AgentGraphDefinitionOutput {
  if (definition.entries.length <= 1) return definition
  return { ...definition, entries: definition.entries.filter(entry => entry.id !== id) }
}

/**
 * A kind switch replaces only the source payload: the ID and the target node
 * stay, so re-aiming a source never silently moves the step it starts.
 */
export function changeEntryKind(entry: GraphEntry, kind: GraphEntryKind, source?: { connection: ConnectionView; event: string }): GraphEntry {
  const base = { id: entry.id, target_node_id: entry.target_node_id, enabled: entry.enabled }
  if (kind === "schedule") return { ...base, kind, connection_id: "", schedule: defaultTiming(), event: null }
  if (kind === "api" || !source) return { ...base, kind, connection_id: "", schedule: null, event: null }
  return {
    ...base, kind, connection_id: source.connection.id, schedule: null,
    event: defaultEvent(source.connection.kind as GraphEventProvider, source.event),
  }
}

/** Enabled entries that repeat one exact source; the server rejects those. */
export function duplicateEntryIds(entries: readonly GraphEntry[]): string[] {
  const seen = new Set<string>()
  const duplicates: string[] = []
  for (const entry of entries) {
    if (!entry.enabled) continue
    const key = JSON.stringify([entry.kind, entry.connection_id, entry.schedule, entry.event])
    if (seen.has(key)) duplicates.push(entry.id)
    else seen.add(key)
  }
  return duplicates
}

/** The exact saved account; the authored ID stays visible when it is gone. */
export function entryConnection(entry: GraphEntry, connections: readonly ConnectionView[]): ConnectionView | undefined {
  return entry.connection_id ? connections.find(connection => connection.id === entry.connection_id) : undefined
}

export function eventLabel(event: EventTriggerOutput | null, choices: GraphEventChoices): string {
  if (!event) return ""
  return connectorEventSummary(event) ?? choices[event.provider]?.find(([value]) => value === event.event)?.[1] ?? event.event
}

/** Connections that can produce a provider event, in the server's own vocabulary. */
export function eventConnections(connections: readonly ConnectionView[], choices: GraphEventChoices): ConnectionView[] {
  return connections.filter(connection => Object.hasOwn(choices, connection.kind) && connection.enabled)
}
