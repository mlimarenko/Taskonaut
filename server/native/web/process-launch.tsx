import React, { useId, useState } from "react"
import { Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger, Input } from "@piping-space/ui"
import { Settings2 } from "lucide-react"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import type { GraphParameterOutput } from "./generated/api"
import { AgentGraphSelectionControl, type useAgentGraphSelection } from "./agent-graph-selection"
import { FixedModelLabel, ModelSelectionControl } from "./model-selection"
import { useI18n } from "./i18n"
import { parameterValue, parseLaunchParameters } from "./process-launch-state"
import { TaskConnectionsSettings, type useTaskConnections } from "./task-connections"
import "./process-launch.css"

type GraphState = ReturnType<typeof useAgentGraphSelection>
export function useLaunchParameters(graph: GraphState, scope: string) {
  const identity = graph.reference ? JSON.stringify([scope, graph.reference.id, graph.reference.revision]) : ""
  const [draft, setDraft] = useState<{ identity: string; values: Record<string, string> }>({ identity: "", values: {} })
  const declarations = graph.publication?.definition.parameters ?? []
  const raw = draft.identity === identity ? draft.values : {}
  const { values, valid } = parseLaunchParameters(declarations, raw)
  const setValue = (key: string, value: string | undefined) => setDraft(previous => {
    const values = { ...(previous.identity === identity ? previous.values : {}) }
    if (value === undefined) delete values[key]
    else values[key] = value
    return { identity, values }
  })
  return { declarations, raw, values, valid, setValue }
}

export function ProcessLaunchControl({ graph, parameters, connections, disabled = false, hiddenGraphIds = [] }: {
  graph: GraphState; parameters: ReturnType<typeof useLaunchParameters>; connections: ReturnType<typeof useTaskConnections>; disabled?: boolean; hiddenGraphIds?: readonly string[]
}) {
  const { t } = useI18n()
  const pinned = graph.catalog.data?.instance ?? false
  const reference = graph.reference
  if (!reference || !graph.catalog.data) return null
  const name = graph.publication?.definition.name ?? reference.id
  const values = pinned ? graph.catalog.data.parameters : parameters.raw
  return <div className="process-launch">
    {pinned ? <span className="process-launch-name">{name}<small>r{reference.revision}</small></span>
      : <AgentGraphSelectionControl state={graph} disabled={disabled} hiddenGraphIds={hiddenGraphIds} compact />}
    <Dialog>
      <Tooltip><TooltipTrigger asChild><DialogTrigger asChild><Button type="button" variant="ghost" size="icon-sm" disabled={disabled}
        aria-label={t("graphs.launchSettings")}><Settings2 size={16} aria-hidden="true" /></Button></DialogTrigger></TooltipTrigger>
        <TooltipContent sideOffset={6}>{t("graphs.launchSettings")}</TooltipContent></Tooltip>
      <DialogContent className="process-launch-dialog" closeLabel={t("common.close")}>
        <DialogHeader><DialogTitle>{t("graphs.launchSettings")}</DialogTitle>
          <DialogDescription>{name} · r{reference.revision}</DialogDescription></DialogHeader>
        {graph.effective && (graph.canOverride && !pinned
          ? <ModelSelectionControl models={graph.catalog.data.models} value={graph.effective} onChange={graph.chooseModel} />
          : <FixedModelLabel models={graph.catalog.data.models} value={graph.effective} />)}
        {pinned && graph.catalog.data.youtrackIssue && <p>{t("connections.onlyIssue")}: {graph.catalog.data.youtrackIssue.issue_id}</p>}
        {parameters.declarations.length > 0 && <fieldset className="process-launch-fields">
          <legend>{t("parameters.title")}</legend>
          {parameters.declarations.map(parameter => <ParameterField key={parameter.key} parameter={parameter}
            value={parameterValue(values, parameter.key)} disabled={disabled || pinned} onChange={value => parameters.setValue(parameter.key, value)} />)}
        </fieldset>}
        <TaskConnectionsSettings state={connections} pinned={pinned} pinnedIssue={graph.catalog.data.youtrackIssue}
          issueScoped={Boolean(graph.publication?.definition.require_youtrack_issue)} />
      </DialogContent>
    </Dialog>
  </div>
}

function ParameterField({ parameter, value, disabled, onChange }: {
  parameter: GraphParameterOutput; value: unknown; disabled: boolean; onChange: (value: string | undefined) => void
}) {
  const { t } = useI18n()
  const hintId = useId()
  const [touched, setTouched] = useState(false)
  const resolved = value === undefined || value === null ? parameter.default : value
  const text = resolved === null || resolved === undefined ? "" : String(resolved)
  const choices = parameter.choices.length ? parameter.choices : parameter.type === "boolean" ? [true, false] : []
  const choiceValue = parameter.type === "boolean" ? text === "true" : parameter.type === "integer" ? Number(text) : text
  const missingText = parameter.type === "string" && parameter.required && parameter.default === null
    && (resolved == null || (!text.trim() && !parameter.choices.some(choice => choice === text)))
  const invalidInteger = parameter.type === "integer" && Boolean(text) && (!/^-?\d+$/.test(text) || !Number.isSafeInteger(Number(text)))
  const invalid = touched && (missingText || invalidInteger)
  return <label className="process-launch-field">
    <span>{parameter.label}{parameter.required ? " *" : ""}</span>
    {choices.length ? <select value={resolved === undefined || resolved === null ? "__unset__" : JSON.stringify(choiceValue)} disabled={disabled} required={parameter.required}
      aria-invalid={invalid || undefined} aria-describedby={invalid ? hintId : undefined} onBlur={() => setTouched(true)}
      onChange={event => onChange(event.target.value === "__unset__" ? undefined : String(JSON.parse(event.target.value)))}>
      {parameter.default === null && <option value="__unset__">—</option>}
      {choices.map(choice => <option key={JSON.stringify(choice)} value={JSON.stringify(choice)}>{typeof choice === "boolean" ? t(choice ? "graphs.valueTrue" : "graphs.valueFalse") : String(choice)}</option>)}
    </select> : <Input value={text} disabled={disabled} required={parameter.required}
      inputMode={parameter.type === "integer" ? "numeric" : undefined}
      aria-invalid={invalid || undefined} aria-describedby={invalid ? hintId : undefined} onBlur={() => setTouched(true)}
      onChange={event => onChange(event.target.value)} />}
    {invalid && <span id={hintId} className="error">{t(missingText ? "graphs.parameterNonblank" : "parameters.invalidInteger")}</span>}
  </label>
}
