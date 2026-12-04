import React, { useId, useRef, useState } from "react"
import { CalendarClock, Link2, Plus, Terminal, Trash2 } from "lucide-react"
import { Label } from "@/components/ui/label"
import { Button, Checkbox } from "@piping-space/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { AgentGraphDefinitionOutput, ConnectionView } from "./generated/api"
import { EventFields, TimingFields } from "./product-automations"
import { automationTiming } from "./automation-helpers.js"
import { connectionProviderLabel } from "./connection-instances"
import { useI18n } from "./i18n"
import {
  addGraphEntry, changeEntryKind, defaultEvent, duplicateEntryIds, entryConnection, entryKindLabelKeys, eventConnections, eventLabel,
  firstEventId, graphEvent, nextEntryId, removeGraphEntry, selectEntryConnection, updateGraphEntry,
  type GraphEntry, type GraphEntryKind, type GraphEventChoices,
} from "./agent-graph-inputs-model"
import { initialWebhookMapping } from "./product-automation-data"
import "./agent-graph-inputs.css"

const kindIcon = { schedule: CalendarClock, api: Terminal, event: Link2 } as const
const kinds: readonly GraphEntryKind[] = ["schedule", "api", "event"]
type Translate = ReturnType<typeof useI18n>["t"]

function webhookEvent() {
  return graphEvent({ ...defaultEvent("webhook", ""), webhook_mapping: initialWebhookMapping() })
}

function sourceName(entry: GraphEntry, connection: ConnectionView | undefined, t: Translate): string {
  if (entry.kind !== "event") return t(entryKindLabelKeys[entry.kind])
  if (entry.event?.provider === "webhook") return t("automation.sourceWebhook")
  return connection ? `${connection.name} · ${connectionProviderLabel(connection.kind)}` : t("graphInputs.connectionMissing", { id: entry.connection_id || "—" })
}

function description(entry: GraphEntry, connection: ConnectionView | undefined, eventChoices: GraphEventChoices, t: Translate): string {
  if (entry.kind === "schedule") return entry.schedule ? automationTiming(entry.schedule) : t("graphInputs.chooseSchedule")
  if (entry.kind === "api") return t("graphInputs.apiSummary", { id: entry.id })
  return [connection ? connectionProviderLabel(connection.kind) : "", eventLabel(entry.event, eventChoices)].filter(Boolean).join(" · ") || t("graphInputs.chooseEvent")
}

/**
 * Authored process inputs beside the dialog entry. Every row declares a real
 * source and the step it starts; firing stays with the automations system, so
 * the panel never schedules, polls or delivers anything itself.
 */
export function GraphInputsPanel({ definition, onChange, disabled = false, connections = [], eventChoices = {}, eventsLoading = false, eventsUnavailable = false, retryEvents }: {
  definition: AgentGraphDefinitionOutput
  onChange: (definition: AgentGraphDefinitionOutput) => void
  disabled?: boolean
  connections?: readonly ConnectionView[]
  eventChoices?: GraphEventChoices
  eventsLoading?: boolean
  eventsUnavailable?: boolean
  retryEvents?: () => void
}) {
  const { t } = useI18n()
  const layoutId = useId()
  const [editing, setEditing] = useState<string | null>(null)
  const [removing, setRemoving] = useState<string | null>(null)
  const addRef = useRef<HTMLButtonElement>(null)
  // The server owns the event vocabulary; the editor passes it for authoring.
  const instances = eventConnections(connections, eventChoices)
  const duplicates = duplicateEntryIds(definition.entries)
  const lastEntry = definition.entries.length === 1
  const dialogNode = definition.nodes.find(node => node.id === definition.entry_node_id)
  return <div className="gi-panel">
    <p className="ns-muted">{t("graphInputs.help", { step: dialogNode?.label ?? definition.entry_node_id })}</p>
    {duplicates.length > 0 && <p className="gi-error" role="alert">{t("graphInputs.duplicate")}</p>}
    {definition.entries.length === 0
      ? <p className="gi-empty">{t("graphInputs.empty")}</p>
      : <><ul className="gi-list">{definition.entries.map(entry => {
        const Icon = kindIcon[entry.kind]
        const connection = entryConnection(entry, connections)
        const webhook = entry.event?.provider === "webhook"
        const node = definition.nodes.find(item => item.id === entry.target_node_id)
        const name = sourceName(entry, connection, t)
        const expanded = editing === entry.id
        const fieldsId = `${layoutId}-${entry.id}`
        return <li key={entry.id} className="gi-row" data-disabled={!entry.enabled || undefined} data-open={expanded || undefined}>
          <div className="gi-row-head">
            <span className="gi-icon" aria-hidden="true"><Icon size={16} /></span>
            <div className="gi-row-text"><h4>{name}</h4><p>{description(entry, connection, eventChoices, t)}</p></div>
            {!entry.enabled && <span className="gi-badge">{t("graphInputs.disabledEntry")}</span>}
            <div className="gi-row-actions">
              <Button type="button" variant="outline" size="sm" disabled={disabled}
                aria-expanded={expanded} aria-controls={expanded ? fieldsId : undefined} aria-label={t("graphInputs.edit", { name })}
                onClick={() => { setRemoving(null); setEditing(expanded ? null : entry.id) }}>{expanded ? t("graphInputs.done") : t("graphInputs.editShort")}</Button>
              <Button type="button" variant="ghost" size="icon-sm" disabled={disabled || lastEntry} aria-label={t("graphInputs.remove", { name })}
                aria-describedby={lastEntry ? `${layoutId}-last-entry` : undefined}
                onClick={() => { setEditing(null); setRemoving(removing === entry.id ? null : entry.id) }}><Trash2 size={16} /></Button>
            </div>
          </div>
          <p className="gi-target">{node ? t("graphInputs.targetValue", { step: node.label, id: node.id }) : <span role="alert">{t("graphInputs.targetMissing", { id: entry.target_node_id })}</span>}</p>
          {removing === entry.id && <div className="gi-confirm" role="group" aria-label={t("graphInputs.removeConfirm")}>
            <p>{t("graphInputs.removeConfirm")}</p>
            <div className="gi-confirm-actions">
              <Button type="button" size="sm" disabled={disabled} onClick={() => {
                onChange(removeGraphEntry(definition, entry.id)); setRemoving(null); if (editing === entry.id) setEditing(null)
                addRef.current?.focus()
              }}>{t("graphInputs.confirmRemove")}</Button>
              <Button type="button" size="sm" variant="ghost" onClick={() => setRemoving(null)}>{t("graphInputs.cancel")}</Button>
            </div>
          </div>}
          {expanded && <fieldset id={fieldsId} className="gi-fields" disabled={disabled}>
            <legend className="visually-hidden">{t("graphInputs.edit", { name })}</legend>
            <div className="ns-field"><Label htmlFor={`${fieldsId}-kind`}>{t("graphInputs.kind")}</Label>
              <Select value={entry.kind} disabled={disabled} onValueChange={value => {
                const kind = value as GraphEntryKind
                 const first = instances[0]
                 const next = changeEntryKind(entry, kind,
                   kind === "event" && first ? { connection: first, event: firstEventId(first, eventChoices) } : undefined)
                 onChange(updateGraphEntry(definition, entry.id, kind === "event" && !first
                   ? { ...next, event: webhookEvent() }
                   : next))
              }}>
                <SelectTrigger id={`${fieldsId}-kind`}><SelectValue /></SelectTrigger>
                <SelectContent>{kinds.map(kind => <SelectItem key={kind} value={kind}>{t(entryKindLabelKeys[kind])}</SelectItem>)}</SelectContent>
              </Select>
            </div>
            <div className="ns-field"><Label htmlFor={`${fieldsId}-target`}>{t("graphInputs.target")}</Label>
              <Select value={entry.target_node_id} disabled={disabled}
                onValueChange={target_node_id => onChange(updateGraphEntry(definition, entry.id, { target_node_id }))}>
                <SelectTrigger id={`${fieldsId}-target`}><SelectValue /></SelectTrigger>
                <SelectContent>{definition.nodes.map(item => <SelectItem key={item.id} value={item.id}>{item.label} · {item.id}</SelectItem>)}</SelectContent>
              </Select>
              {!node && <p role="alert">{t("graphInputs.targetMissing", { id: entry.target_node_id })}</p>}
            </div>
            {entry.kind === "schedule" && entry.schedule && <TimingFields label={t(entryKindLabelKeys.schedule)} disabled={disabled}
              timing={entry.schedule} onChange={schedule => onChange(updateGraphEntry(definition, entry.id, { schedule }))} />}
            {entry.kind === "event" && <>
              <div className="ns-field"><Label htmlFor={`${fieldsId}-connection`}>{t("graphInputs.connection")}</Label>
                <Select value={webhook ? "webhook" : entry.connection_id} disabled={disabled} onValueChange={value => {
                  if (value === "webhook") {
                    onChange(updateGraphEntry(definition, entry.id, {
                      connection_id: "", event: webhookEvent(),
                    }))
                    return
                  }
                  const next = instances.find(item => item.id === value)
                  if (next) onChange(updateGraphEntry(definition, entry.id, selectEntryConnection(entry, next, eventChoices)))
                }}>
                  <SelectTrigger id={`${fieldsId}-connection`}><SelectValue placeholder={t("graphInputs.chooseConnection")} /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="webhook">{t("automation.sourceWebhook")}</SelectItem>
                    {entry.connection_id && !connection && <SelectItem value={entry.connection_id}>{t("graphInputs.connectionMissing", { id: entry.connection_id })}</SelectItem>}
                    {instances.map(item => <SelectItem key={item.id} value={item.id}>{item.name} · {connectionProviderLabel(item.kind)}</SelectItem>)}
                  </SelectContent>
                </Select>
                {entry.connection_id && !connection && <p role="alert">{t("graphInputs.connectionMissing", { id: entry.connection_id })} <a className="ns-link" href="#settings/connections">{t("settings.connections")}</a></p>}
                {eventsLoading && <p role="status" className="ns-muted">{t("graphInputs.eventsLoading")}</p>}
                {!eventsLoading && eventsUnavailable && <p role="alert">{t("graphInputs.eventsUnavailable")}{retryEvents && <> <Button type="button" variant="outline" size="sm" onClick={retryEvents}>{t("graphInputs.retryEvents")}</Button></>}</p>}
              </div>
              {entry.event && (webhook || entry.event.provider === connection?.kind)
                ? <EventFields event={entry.event} choices={[...(eventChoices[entry.event.provider] ?? [])].map(([value, label]) => [value, label])}
                  requireWebhookMapping={webhook}
                  disabled={disabled} onChange={event => onChange(updateGraphEntry(definition, entry.id, { event: graphEvent(event) }))} />
                : connection ? <p role="alert">{t("graphInputs.chooseEvent")}</p> : null}
            </>}
            {entry.kind === "api" && <div className="ns-field"><span className="gi-label">{t("graphInputs.apiId")}</span>
              <code className="gi-id">{entry.id}</code>
              <p className="ns-muted">{t("graphInputs.apiHelp")}</p>
            </div>}
            <label className="agent-graph-check"><Checkbox checked={entry.enabled} disabled={disabled}
              onChange={event => onChange(updateGraphEntry(definition, entry.id, { enabled: event.target.checked }))} />{t("graphInputs.enabled")}</label>
          </fieldset>}
        </li>
      })}</ul>{lastEntry && <p className="gi-error" id={`${layoutId}-last-entry`} role="status">{t("graphInputs.lastEntry")}</p>}</>}
    <div className="gi-actions">
      <Button type="button" variant="outline" ref={addRef} disabled={disabled || definition.entries.length >= 32} onClick={() => {
        const id = nextEntryId(definition.entries)
        onChange(addGraphEntry(definition, "schedule"))
        setRemoving(null)
        setEditing(id)
      }}><Plus size={16} />{t("graphInputs.add")}</Button>
      {definition.entries.length >= 32 && <p className="ns-muted">{t("graphInputs.limit")}</p>}
    </div>
    <p className="gi-firing"><a className="ns-link" href="#settings/automations">{t("graphInputs.manageAutomations")}</a> {t("graphInputs.firingHelp")}</p>
  </div>
}
