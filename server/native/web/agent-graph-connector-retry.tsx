import React, { useEffect, useId, useState } from "react"
import { Checkbox } from "@/components/ui"
import type { AgentGraphDefinitionOutput, ConnectionView, ConnectorRetryPolicyOutput } from "./generated/api"
import { Choice } from "./agent-graph-choice"
import { GraphNumberField } from "./graph-number-field"
import { usePendingField, usePendingFieldReport, type PendingChange } from "./agent-graph-pending-fields"
import { useI18n } from "./i18n"

type Policy = ConnectorRetryPolicyOutput
const defaults: Policy = { max_attempts: 6, window_seconds: 900, initial_interval_seconds: 5, multiplier: 6, max_interval_seconds: 900, retry_on: ["network", "timeout", "rate_limit", "server_error"] }
const categories = ["network", "timeout", "rate_limit", "server_error"] as const

function retryGrants(definition: AgentGraphDefinitionOutput) {
  return new Set(definition.nodes.filter(node => node.kind === "deterministic").map(node => node.grant_id).filter(Boolean))
}

export function retainUsedRetryOverrides(definition: AgentGraphDefinitionOutput): AgentGraphDefinitionOutput {
  const overrides = definition.connector_retry_overrides
  if (!overrides) return definition
  const used = retryGrants(definition)
  const kept = Object.entries(overrides).filter(([id]) => used.has(id))
  if (kept.length === Object.keys(overrides).length && kept.length) return definition
  return { ...definition, connector_retry_overrides: kept.length ? Object.fromEntries(kept) : undefined }
}

export function retryPolicyForMode(mode: string, value?: Policy | null, inherited?: Policy | null): Policy | undefined {
  if (mode === "inherit") return undefined
  if (mode === "off") return { ...defaults, retry_on: [...defaults.retry_on], max_attempts: 1 }
  const source = value ?? inherited ?? defaults
  return { ...source, retry_on: [...source.retry_on], max_attempts: source.max_attempts > 1 ? source.max_attempts : defaults.max_attempts }
}

export function ConnectorRetryEditor({ label, value, inherited, onChange, report, deadline, root = false }: {
  label: string; value?: Policy | null; inherited?: Policy | null; onChange: (value: Policy | undefined) => void
  report: PendingChange; deadline?: number; root?: boolean
}) {
  const { t } = useI18n()
  const validationId = useId()
  const setPending = usePendingField(report, validationId)
  const mode = !value ? "inherit" : value.max_attempts === 1 ? (root ? "inherit" : "off") : "custom"
  const effective = value ?? inherited
  const invalid = !!value && (!value.retry_on.length || value.initial_interval_seconds > value.max_interval_seconds)
  useEffect(() => { setPending(invalid) }, [invalid, setPending])
  return <section className="agent-graph-node-fields">
    <Choice label={label} value={mode} options={[
      { value: "inherit", label: t(root ? "retry.defaultOff" : "retry.inherit") },
      ...(!root ? [{ value: "off", label: t("retry.off") }] : []), { value: "custom", label: t("retry.custom") },
    ]} onChange={mode => onChange(retryPolicyForMode(mode, value, inherited))} />
    {mode === "custom" && value && <>
      <div className="agent-graph-form-grid">
        <GraphNumberField report={report} label={t("retry.attempts")} value={value.max_attempts} min={2} max={20} onChange={max_attempts => onChange({ ...value, max_attempts })} />
        <GraphNumberField report={report} label={t("retry.window")} value={value.window_seconds} max={86400} onChange={window_seconds => onChange({ ...value, window_seconds })} />
        <GraphNumberField report={report} label={t("retry.initial")} value={value.initial_interval_seconds} max={3600} onChange={initial_interval_seconds => onChange({ ...value, initial_interval_seconds })} />
        <GraphNumberField report={report} label={t("retry.multiplier")} value={value.multiplier} max={10} onChange={multiplier => onChange({ ...value, multiplier })} />
        <GraphNumberField report={report} label={t("retry.maximum")} value={value.max_interval_seconds} max={86400} onChange={max_interval_seconds => onChange({ ...value, max_interval_seconds })} />
      </div>
      <fieldset><legend>{t("retry.categories")}</legend>{categories.map(category => <label className="agent-graph-check" key={category}><Checkbox checked={value.retry_on.includes(category)} onChange={event => onChange({ ...value, retry_on: event.target.checked ? [...value.retry_on, category] : value.retry_on.filter(item => item !== category) })} />{t(`retry.${category}`)}</label>)}</fieldset>
      {invalid && <p id={validationId} className="ns-error" role="alert">{t(!value.retry_on.length ? "retry.categoryRequired" : "retry.intervalInvalid")}</p>}
      <p className="ns-muted">{t("retry.explanation")}</p>
    </>}
    {deadline !== undefined && effective && effective.max_attempts > 1 && deadline < effective.window_seconds && <p role="status">{t("retry.deadline", { deadline, window: effective.window_seconds })}</p>}
  </section>
}

export function GraphConnectorRetry({ definition, grants, onChange, report }: { definition: AgentGraphDefinitionOutput; grants: readonly ConnectionView[]; onChange: (definition: AgentGraphDefinitionOutput) => void; report: PendingChange }) {
  const { t } = useI18n()
  const [selected, setSelected] = useState("")
  const fieldId = useId()
  const setPending = usePendingField(report, fieldId)
  const connection = usePendingFieldReport(setPending)
  const ids = [...retryGrants(definition)]
  const id = ids.includes(selected) ? selected : ids[0]
  return <section className="agent-graph-panel"><h3>{t("retry.title")}</h3><p>{t("retry.safety")}</p>
    <ConnectorRetryEditor root label={t("retry.default")} value={definition.connector_retry} report={report} onChange={connector_retry => onChange({ ...definition, connector_retry })} />
    {id ? <><Choice id={fieldId} disabled={connection.pending} label={t("retry.connectionSelect")} value={id} options={ids.map(value => ({ value, label: grants.find(grant => grant.id === value)?.name || value }))} onChange={setSelected} />
      <ConnectorRetryEditor key={id} label={t("retry.connection")} value={definition.connector_retry_overrides?.[id]} inherited={definition.connector_retry} report={connection.report} onChange={policy => {
        const overrides = { ...definition.connector_retry_overrides }
        if (policy) overrides[id] = policy
        else delete overrides[id]
        onChange({ ...definition, connector_retry_overrides: overrides })
      }} /></> : <p>{t("retry.noConnections")}</p>}
  </section>
}
