import React, { useId, useState } from "react"
import { Button, Checkbox, Input } from "@/components/ui"
import { Choice } from "./settings-choice"
import {
  automationEnvelopeFields, automationEventFields, automationFieldLabel, automationFieldPlaceholder,
  automationUniversalFilterFields, automationWebhookAuthModes,
} from "./automation-helpers.js"
import { formatNumber, useI18n } from "./i18n"
import {
  calendarFrequencies, changeAutomationEvent, changeAutomationEventField, changeAutomationFilterField, connectorEventLabel,
  changeAutomationWebhookAuth, changeAutomationWebhookEnvelope, eventFieldVisible, formatCsvList,
  formatEnvelopePath, initialWebhookMapping, onceUtcInput, onceUtcInstant, parseCsvList,
  type AutomationEvent, type AutomationTiming, type TriggerFiltersInput, type WebhookAuthConfigInput,
  type WebhookEnvelopeMappingInput,
} from "./product-automation-data"
import { WebhookConnectorEditor } from "./webhook-connector-editor"

const ianaTimeZones = (() => {
  const zones = typeof Intl.supportedValuesOf === "function" ? Intl.supportedValuesOf("timeZone") : []
  return zones.includes("UTC") ? zones : ["UTC", ...zones]
})()
function timeZoneOptions(current: string): string[] {
  if (!current || ianaTimeZones.includes(current)) return ianaTimeZones
  try { new Intl.DateTimeFormat("en", { timeZone: current }).format(); return [current, ...ianaTimeZones] } catch { return ianaTimeZones }
}
export function TimingFields({ timing, onChange, disabled, label }: { timing: AutomationTiming; onChange: (value: AutomationTiming) => void; disabled: boolean; label: string }) {
  const { t, locale } = useI18n()
  const id = useId(), change = (patch: Partial<AutomationTiming>) => onChange({ ...timing, ...patch })
  const zones = timeZoneOptions(timing.timezone)
  return <div className="pa-timing">
    <div className="ns-field"><label htmlFor={`${id}-frequency`}>{t("automation.repeat")}</label><Choice id={`${id}-frequency`} label={t("automation.repeatFor", { name: label })} value={timing.frequency} options={calendarFrequencies.map(item => ({ ...item, label: item.value === "hourly" ? t("automation.frequencyHourly") : item.value === "daily" ? t("automation.frequencyDaily") : item.value === "weekdays" ? t("automation.frequencyWeekdays") : item.value === "weekly" ? t("automation.frequencyWeekly") : item.value === "cron" ? t("automation.frequencyCron") : t("automation.frequencyOnce") }))} disabled={disabled} onChange={value => change({ frequency: value as AutomationTiming["frequency"] })} /></div>
    {timing.frequency === "once" ? <div className="ns-field"><label htmlFor={`${id}-once`}>{t("automation.dateTimeUtc")}</label><Input id={`${id}-once`} type="datetime-local" step={1} required disabled={disabled} value={onceUtcInput(timing.run_at)} onChange={event => { try { change({ run_at: event.target.value ? onceUtcInstant(event.target.value) : null }) } catch { /* Native date inputs can be incomplete during entry. */ } }} /><p className="ns-field-hint">{t("automation.onceUtcHelp")}</p></div> : <>
      {timing.frequency === "weekly" && <div className="ns-field"><label htmlFor={`${id}-weekday`}>{t("automation.day")}</label><Choice id={`${id}-weekday`} label={t("automation.weekdayFor", { name: label })} value={String(timing.weekday)} options={Array.from({ length: 7 }, (_, value) => ({ value: String(value), label: new Intl.DateTimeFormat(locale, { weekday: "long", timeZone: "UTC" }).format(new Date(Date.UTC(2024, 0, 7 + value))) }))} disabled={disabled} onChange={value => change({ weekday: Number(value) })} /></div>}
      <div className="ns-field"><label htmlFor={`${id}-time`}>{timing.frequency === "cron" ? t("automation.cronExpression") : timing.frequency === "hourly" ? t("automation.hourlyMinute") : t("automation.time")}</label>
        {timing.frequency === "cron" ? <Input id={`${id}-time`} required maxLength={200} disabled={disabled} value={timing.cron} placeholder="0 9 * * 1-5" onChange={event => change({ cron: event.target.value })} />
          : timing.frequency === "hourly" ? <Input id={`${id}-time`} type="number" min={0} max={59} required disabled={disabled} value={Number(timing.time.slice(3))} onChange={event => change({ time: `00:${event.target.value.padStart(2, "0")}` })} />
            : <Input id={`${id}-time`} type="time" required disabled={disabled} value={timing.time} onChange={event => change({ time: event.target.value })} />}
      </div>
      <div className="ns-field"><label htmlFor={`${id}-zone`}>{t("automation.timezone")}</label><Input id={`${id}-zone`} list={`${id}-zone-list`} required disabled={disabled} maxLength={100} value={timing.timezone} placeholder="America/Los_Angeles" autoComplete="off" aria-describedby={`${id}-zone-help`} onChange={event => change({ timezone: event.target.value })} /><datalist id={`${id}-zone-list`}>{zones.map(zone => <option key={zone} value={zone} />)}</datalist><p id={`${id}-zone-help`} className="ns-field-hint">{t("automation.timezoneHelp")}</p></div>
      {timing.frequency === "cron" && <p className="ns-field-hint">{t("automation.cronHelp")}</p>}
    </>}
  </div>
}

export function CheckField({ label, checked, disabled, onChange }: { label: string; checked: boolean; disabled: boolean; onChange: (value: boolean) => void }) {
  return <label className="check-label"><Checkbox checked={checked} disabled={disabled} onChange={event => onChange(event.target.checked)} />{label}</label>
}

const eventFieldLimits: Record<string, number> = {
  session_id: 36, repository: 200, team_id: 36, assignee_id: 128, label_id: 36, label: 100, channel_id: 32,
  text_contains: 200, text_starts_with: 200, mention: 255, reaction: 100, action: 80, status: 100, conclusion: 60,
  branch: 200, project: 100, epic: 100, service_id: 100, urgency: 30, payload_pattern: 500, account: 2048,
}
type WebhookMapping = NonNullable<AutomationEvent["webhook_mapping"]>
const webhookTypes = ["string", "integer", "boolean"] as const

function WebhookMappingFields({ mapping, disabled, onChange }: {
  mapping: WebhookMapping; disabled: boolean; onChange: (mapping: WebhookMapping) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const showPath = (path: readonly string[]) => path.map(part => part.replaceAll("~", "~0").replaceAll("/", "~1")).join("/")
  const readPath = (value: string) => value.split("/").map(part => part.replaceAll("~1", "/").replaceAll("~0", "~"))
  const typeChoices = webhookTypes.map(value => ({
    value,
    label: t(value === "string" ? "automation.webhookString" : value === "integer" ? "automation.webhookInteger" : "automation.webhookBoolean"),
  }))
  const changeInput = (index: number, patch: Partial<WebhookMapping["inputs"][number]>) =>
    onChange({ ...mapping, inputs: mapping.inputs.map((input, i) => i === index ? { ...input, ...patch } : input) })
  return <div className="pa-event-fields">
    <p id={`${id}-help`} className="ns-field-hint">{t("automation.webhookPathHelp")}</p>
    <div className="pa-timing">{([
      ["event_path", "automation.webhookEventPath"], ["resource_path", "automation.webhookResourcePath"],
      ["version_path", "automation.webhookVersionPath"],
    ] as const).map(([field, label]) => <div className="ns-field" key={field}>
      <label htmlFor={`${id}-${field}`}>{t(label)}</label>
      <Input id={`${id}-${field}`} required disabled={disabled} aria-describedby={`${id}-help`}
        value={showPath(mapping[field] ?? [])} onChange={event => onChange({ ...mapping, [field]: readPath(event.target.value) })} />
    </div>)}
      <div className="ns-field">
        <label htmlFor={`${id}-response`}>{t("automation.webhookResponseCode")}</label>
        <Choice id={`${id}-response`} label={t("automation.webhookResponseCode")} value={String(mapping.success_status ?? 202)}
          disabled={disabled} options={[{ value: "202", label: "202" }, { value: "200", label: "200" }]}
          onChange={value => onChange({ ...mapping, success_status: value === "200" ? 200 : 202 })} />
      </div>
    </div>
    {mapping.inputs.map((item, index) => <fieldset className="pa-timing" key={index} disabled={disabled}>
      <legend>{t("automation.webhookInput", { number: index + 1 })}</legend>
      <div className="ns-field">
        <label htmlFor={`${id}-${index}-name`}>{t("automation.webhookInputName")}</label>
        <Input id={`${id}-${index}-name`} required pattern="[A-Za-z][A-Za-z0-9_]{0,63}" maxLength={64}
          value={item.name} onChange={event => changeInput(index, { name: event.target.value })} />
      </div>
      <div className="ns-field">
        <label htmlFor={`${id}-${index}-path`}>{t("automation.webhookInputPath")}</label>
        <Input id={`${id}-${index}-path`} required value={showPath(item.path)}
          onChange={event => changeInput(index, { path: readPath(event.target.value) })} />
      </div>
      <div className="ns-field">
        <label htmlFor={`${id}-${index}-type`}>{t("automation.webhookInputType")}</label>
        <Choice id={`${id}-${index}-type`} label={t("automation.webhookInputType")} value={item.type}
          disabled={disabled} options={typeChoices} onChange={value => {
            const type = webhookTypes.find(type => type === value)
            if (type) changeInput(index, { type })
          }} />
      </div>
      <Button type="button" variant="ghost" size="sm" disabled={disabled || mapping.inputs.length === 1}
        onClick={() => onChange({ ...mapping, inputs: mapping.inputs.filter((_, i) => i !== index) })}>
        {t("automation.webhookRemoveInput", { number: index + 1 })}
      </Button>
    </fieldset>)}
    <div><Button type="button" variant="outline" size="sm" disabled={disabled || mapping.inputs.length >= 32}
      onClick={() => onChange({ ...mapping, inputs: [...mapping.inputs, { name: "", path: [], type: "string" }] })}>
      {t("automation.webhookAddInput")}
    </Button></div>
  </div>
}

function FilterList({ value, onChange, ...props }: {
  id: string; placeholder: string; disabled: boolean; value: string[]; onChange: (items: string[]) => void
}) {
  const [draft, setDraft] = useState<string | null>(null)
  // Keep the trailing comma while the user is still typing the next item.
  return <Input {...props} maxLength={1000} value={draft ?? formatCsvList(value)}
    onBlur={() => setDraft(null)} onChange={input => {
      setDraft(input.target.value)
      onChange(parseCsvList(input.target.value))
    }} />
}

export function EventFields({ event, choices, disabled, requireWebhookMapping = false, onChange }: {
  event: AutomationEvent; choices: [string, string][]; disabled: boolean; onChange: (event: AutomationEvent) => void
  requireWebhookMapping?: boolean
}) {
  const { t } = useI18n()
  const id = useId()
  const connector = event.provider === "webhook" ? event.webhook_connector ?? null : null
  const options = choices.map(([value, label]) => ({ value, label }))
  if (event.event && !options.some(option => option.value === event.event)) options.unshift({ value: event.event, label: t("automation.savedEvent", { event: event.event }) })
  const connectorOptions = connector?.events.map(item => ({
    value: item.id,
    label: connectorEventLabel(connector, item.id),
  })) ?? []
  if (event.event && !connectorOptions.some(option => option.value === event.event)) {
    connectorOptions.unshift({ value: event.event, label: t("automation.savedEvent", { event: event.event }) })
  }
  return <div className="pa-event-fields">
    <div className="ns-field"><label htmlFor={`${id}-event`}>{t("automation.event")}</label>{event.provider === "webhook"
      ? connector
        ? <Choice id={`${id}-event`} label={t("automation.event")} describedBy={`${id}-connector-event-help`} value={event.event} options={connectorOptions} disabled={disabled} onChange={value => onChange(changeAutomationEvent(event, value))} />
        : <Input id={`${id}-event`} required maxLength={80} value={event.event} disabled={disabled} placeholder={t("automation.anyEventPlaceholder")} onChange={input => onChange(changeAutomationEvent(event, input.target.value))} />
      : <Choice id={`${id}-event`} label={t("automation.eventType")} value={event.event} options={options} disabled={disabled} onChange={value => onChange(changeAutomationEvent(event, value))} />}
      {connector && <p id={`${id}-connector-event-help`} className="ns-field-hint">{t("automation.webhookConnectorEventHelp")}</p>}
    </div>
    {event.provider === "webhook" && !connector && !requireWebhookMapping && <CheckField label={t("automation.webhookMapInputs")} checked={Boolean(event.webhook_mapping)}
      disabled={disabled} onChange={checked => onChange({
        ...event, event: checked && event.event === "*" ? "" : event.event,
        payload_pattern: "", webhook_mapping: checked ? initialWebhookMapping() : null,
      })} />}
    {event.webhook_mapping && !connector && event.provider === "webhook" && <WebhookMappingFields mapping={event.webhook_mapping} disabled={disabled}
      onChange={webhook_mapping => onChange({ ...event, webhook_mapping })} />}
    {event.provider === "webhook" && <WebhookConnectorEditor event={event} disabled={disabled} requireWebhookMapping={requireWebhookMapping} onChange={onChange} />}
    <div className="pa-timing">{(Object.hasOwn(automationEventFields, event.provider) ? automationEventFields[event.provider] : []).filter(([field]) => (event.provider === "planfix" || (!event.webhook_mapping && !event.webhook_connector)) && eventFieldVisible(event, field)).map(([field, label, placeholder, required]) => {
      if (field === "priority") return <div className="ns-field" key={field}>
        <label htmlFor={`${id}-${field}`}>{automationFieldLabel(label)}</label>
        <Choice id={`${id}-${field}`} label={automationFieldLabel(label)} value={String(event.priority ?? "any")} disabled={disabled}
          options={[{ value: "any", label: t("automation.anyPriority") }, ...[0, 1, 2, 3, 4].map(n => ({ value: String(n), label: String(n) }))]}
          onChange={value => onChange(changeAutomationEventField(event, field, value === "any" ? null : Number(value)))} />
      </div>
      const numeric = field === "repository_id"
      return <div className="ns-field" key={field}>
      <label htmlFor={`${id}-${field}`}>{automationFieldLabel(label)}</label><Input id={`${id}-${field}`} type={numeric ? "number" : "text"} min={numeric ? 1 : undefined} max={numeric ? Number.MAX_SAFE_INTEGER : undefined} step={numeric ? 1 : undefined}
        required={field === "reaction" ? event.event === "reaction.added" : field === "repository" && event.provider === "github" && typeof event.repository_id === "number" ? false : required}
        maxLength={eventFieldLimits[field]} placeholder={automationFieldPlaceholder(placeholder)} disabled={disabled} value={typeof event[field] === "string" || typeof event[field] === "number" ? String(event[field]) : ""}
        onChange={input => onChange(changeAutomationEventField(event, field, numeric ? Number.isSafeInteger(input.target.valueAsNumber) ? input.target.valueAsNumber : null : input.target.value))} />
      </div>
    })}</div>
    {event.provider !== "planfix" && !(event.provider === "slack" && event.event === "reaction.added") && eventFieldVisible(event, "sender_type") && <div className="ns-field"><label htmlFor={`${id}-sender`}>{t("automation.sender")}</label><Choice id={`${id}-sender`} label={t("automation.eventSender")} value={typeof event.sender_type === "string" ? event.sender_type : "any"} disabled={disabled} options={[{ value: "any", label: t("automation.anyone") }, { value: "human", label: t("automation.peopleOnly") }, { value: "bot", label: t("automation.botsOnly") }]} onChange={value => onChange(changeAutomationEventField(event, "sender_type", value))} /></div>}
    {event.provider === "slack" && eventFieldVisible(event, "include_thread_replies") && <CheckField label={t("automation.includeThreadReplies")} checked={event.include_thread_replies === true} disabled={disabled} onChange={value => onChange({ ...event, include_thread_replies: value })} />}
    {event.provider !== "planfix" && <details open={Boolean(event.filters)} className="pa-event-filters">
      <summary>{t("automation.universalFilters")}</summary>
      <p className="ns-field-hint">{t("automation.universalFiltersHelp")}</p>
      <div className="pa-timing">{automationUniversalFilterFields.map(([field, labelKey, placeholder]) => {
        const key = field as keyof TriggerFiltersInput
        const isText = key === "regex_match"
        const current = event.filters?.[key]
        const props = { id: `${id}-filter-${field}`, placeholder, disabled }
        return <div className="ns-field" key={field}>
          <label htmlFor={props.id}>{automationFieldLabel(labelKey)}</label>
          {isText
            ? <Input {...props} maxLength={500} value={typeof current === "string" ? current : ""}
              onChange={input => onChange(changeAutomationFilterField(event, key, input.target.value))} />
            : <FilterList {...props} value={Array.isArray(current) ? current : []}
              onChange={items => onChange(changeAutomationFilterField(event, key, items))} />}
        </div>
      })}</div>
      <CheckField label={t("automation.filterAllowSelfMention")} checked={event.filters?.allow_self_mention === true} disabled={disabled}
        onChange={value => onChange(changeAutomationFilterField(event, "allow_self_mention", value))} />
    </details>}
    {event.provider === "webhook" && <details open={Boolean(event.webhook_auth)} className="pa-webhook-auth">
      <summary>{t("automation.webhookAuthTitle")}</summary>
      <div className="pa-timing">
        <div className="ns-field">
          <label htmlFor={`${id}-auth-mode`}>{t("automation.webhookAuthMode")}</label>
          <Choice id={`${id}-auth-mode`} label={t("automation.webhookAuthMode")}
            value={event.webhook_auth?.mode ?? "auto"} disabled={disabled}
            options={automationWebhookAuthModes.map(([value, labelKey]) => ({ value, label: automationFieldLabel(labelKey) }))}
            onChange={value => onChange(changeAutomationWebhookAuth(event, { mode: value as WebhookAuthConfigInput["mode"] }))} />
        </div>
        {(event.webhook_auth?.mode === "hmac_sha256" || Boolean(event.webhook_auth?.signature_header)) && <div className="ns-field">
          <label htmlFor={`${id}-sig-header`}>{t("automation.webhookSignatureHeader")}</label>
          <Input id={`${id}-sig-header`} required={event.webhook_auth?.mode === "hmac_sha256"} maxLength={128} placeholder="X-Signature-256" disabled={disabled}
            value={event.webhook_auth?.signature_header ?? ""}
            onChange={input => onChange(changeAutomationWebhookAuth(event, { signature_header: input.target.value }))} />
        </div>}
        {(event.webhook_auth?.mode === "hmac_sha256" || Boolean(event.webhook_auth?.signature_prefix)) && <div className="ns-field">
          <label htmlFor={`${id}-sig-prefix`}>{t("automation.webhookSignaturePrefix")}</label>
          <Input id={`${id}-sig-prefix`} maxLength={64} placeholder="sha256=" disabled={disabled}
            value={event.webhook_auth?.signature_prefix ?? ""}
            onChange={input => onChange(changeAutomationWebhookAuth(event, { signature_prefix: input.target.value }))} />
        </div>}
        <div className="ns-field">
          <label htmlFor={`${id}-event-header`}>{t("automation.webhookEventHeader")}</label>
          <Input id={`${id}-event-header`} maxLength={128} placeholder="X-Event-Type" disabled={disabled}
            value={event.webhook_auth?.event_header ?? ""}
            onChange={input => onChange(changeAutomationWebhookAuth(event, { event_header: input.target.value }))} />
        </div>
      </div>
    </details>}
    {event.provider === "webhook" && !connector && <details open={Boolean(event.webhook_envelope)} className="pa-webhook-envelope">
      <summary>{t("automation.webhookEnvelopeTitle")}</summary>
      <p className="ns-field-hint">{t("automation.webhookEnvelopeHelp")}</p>
      <div className="pa-timing">{automationEnvelopeFields.map(([field, labelKey, placeholder]) => {
        const key = field as keyof WebhookEnvelopeMappingInput
        const value = formatEnvelopePath(event.webhook_envelope?.[key] as string[] | string | null | undefined)
        return <div className="ns-field" key={field}>
          <label htmlFor={`${id}-env-${field}`}>{automationFieldLabel(labelKey)}</label>
          <Input id={`${id}-env-${field}`} maxLength={256} placeholder={placeholder} disabled={disabled} value={value}
            onChange={input => onChange(changeAutomationWebhookEnvelope(event, key, input.target.value))} />
        </div>
      })}</div>
    </details>}
    {event.provider === "session" && <p className="ns-field-hint">{t("automation.sessionEventHelp")}</p>}
    {event.provider === "slack" && <p className="ns-field-hint">{t("automation.slackEventHelp")}</p>}
    {event.provider === "github" && typeof event.repository_id === "number" && <p className="ns-field-hint">{t("automation.savedRepositoryId", { id: formatNumber(event.repository_id, { useGrouping: false }) })}</p>}
  </div>
}
