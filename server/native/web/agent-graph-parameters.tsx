import React, { useEffect, useId, useState } from "react"
import { Label } from "@/components/ui/label"
import { Button, Checkbox, Input, TextField } from "@/components/ui"
import { usePendingField, usePendingFieldReport, type PendingChange } from "./agent-graph-pending-fields"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { useI18n } from "./i18n"
import {
  authoredParameters, addGraphParameter, addParameterChoice, changeGraphParameterType, graphParameterIssueKeys,
  graphParameterIssues, maxGraphParameters, maxParameterChoices, maxParameterStringLength,
  parseParameterInteger, removeGraphParameter, removeParameterChoice, setParameterDefault, setParameterDefaultValue,
  updateGraphParameter, updateParameterChoice, type GraphParameter, type GraphParameterValue,
} from "./agent-graph-parameters-model"

function IntegerValueField({ id, label, value, disabled, onChange, report }: {
  id: string; label: string; value: number; disabled: boolean; onChange: (value: number) => void; report: PendingChange
}) {
  const { t } = useI18n()
  const pending = usePendingField(report, id)
  const [text, setText] = useState(String(value))
  useEffect(() => { setText(String(value)); pending(false) }, [value, pending])
  const parsed = parseParameterInteger(text)
  return <TextField id={id} label={label} inputMode="numeric" value={text} disabled={disabled}
    error={parsed === null && t("parameters.invalidInteger")} onChange={event => {
      setText(event.target.value)
      const next = parseParameterInteger(event.target.value)
      pending(next === null)
      if (next !== null) onChange(next)
    }} />
}

function ParameterValue({ type, label, value, disabled, onChange, report, choices = [] }: {
  choices?: GraphParameter["choices"]
  type: GraphParameter["type"]; label: string; value: GraphParameterValue; disabled: boolean
  onChange: (value: GraphParameterValue) => void; report: PendingChange
}) {
  const id = useId()
  const { t } = useI18n()
  if (choices.length) {
    const options = [...new Set(choices)]
    const current = options.indexOf(value)
    return <div className="ns-field"><Label htmlFor={id}>{label}</Label>
      <Select value={String(current)} disabled={disabled} onValueChange={key => {
        const next = options[Number(key)]
        if (next !== undefined) onChange(next)
      }}>
        <SelectTrigger id={id} aria-invalid={current < 0}><SelectValue /></SelectTrigger>
        <SelectContent>
          {current < 0 && <SelectItem value="-1" disabled>{JSON.stringify(value)}</SelectItem>}
          {options.map((choice, index) => <SelectItem key={index} value={String(index)}>
            {choice === "" ? t("parameters.emptyString") : String(choice)}
          </SelectItem>)}
        </SelectContent>
      </Select>
    </div>
  }
  if (type === "boolean") {
    return <div className="ns-field"><Label htmlFor={id}>{label}</Label>
      <Select value={String(value)} disabled={disabled} onValueChange={value => onChange(value === "true")}>
        <SelectTrigger id={id}><SelectValue /></SelectTrigger>
        <SelectContent><SelectItem value="true">true</SelectItem><SelectItem value="false">false</SelectItem></SelectContent>
      </Select>
    </div>
  }
  if (type === "integer") {
    return <IntegerValueField id={id} label={label} value={Number(value)} report={report} disabled={disabled} onChange={onChange} />
  }
  return <TextField id={id} label={label} maxLength={maxParameterStringLength} disabled={disabled}
    value={String(value)} onChange={event => onChange(event.target.value)} />
}

function ParameterRow({ parameter, parameters, definition, disabled, onChange, onRemove, report, pending }: {
  report: PendingChange
  pending: boolean
  parameter: GraphParameter
  parameters: readonly GraphParameter[]
  definition: AgentGraphDefinitionOutput
  disabled: boolean
  onChange: (patch: Partial<GraphParameter>) => void
  onRemove: () => void
}) {
  const { t } = useI18n()
  const id = useId()
  const issues = graphParameterIssues(parameter, parameters)
  const uses = Object.values(definition.nodes).reduce(
    (count, node) => count + Object.values(node.inputs).filter(binding => binding.kind === "input" && binding.key === parameter.key).length,
    0,
  )
  return <fieldset className="agent-graph-node-fields agent-graph-parameter" disabled={disabled}>
    <legend>{parameter.label || parameter.key || t("parameters.newLabel")}</legend>
    {uses > 0 && <p className="ns-muted">{t("parameters.uses", { count: uses })}</p>}
    <div className="agent-graph-form-grid">
      <div className="ns-field"><Label htmlFor={`${id}-key`}>{t("parameters.key")}</Label>
        <Input id={`${id}-key`} value={parameter.key} maxLength={64} required pattern="[a-z][a-z0-9_]{0,63}"
          aria-invalid={issues.some(issue => issue === "invalidKey" || issue === "duplicateKey" || issue === "reservedKey")}
          onChange={event => onChange({ key: event.target.value })} />
        <p className="ns-muted">{t("parameters.keyHelp")}</p>
      </div>
      <div className="ns-field"><Label htmlFor={`${id}-label`}>{t("parameters.label")}</Label>
        <Input id={`${id}-label`} value={parameter.label} maxLength={200} required onChange={event => onChange({ label: event.target.value })} />
      </div>
      <div className="ns-field"><Label htmlFor={`${id}-type`}>{t("parameters.type")}</Label>
        <Select value={parameter.type} onValueChange={type => onChange(changeGraphParameterType(parameter, type as GraphParameter["type"]))}>
          <SelectTrigger id={`${id}-type`}><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="string">{t("parameters.type.string")}</SelectItem>
            <SelectItem value="integer">{t("parameters.type.integer")}</SelectItem>
            <SelectItem value="boolean">{t("parameters.type.boolean")}</SelectItem>
          </SelectContent>
        </Select>
      </div>
    </div>
    <label className="agent-graph-check"><Checkbox checked={parameter.required} onChange={event => onChange({ required: event.target.checked })} /><span>{t("parameters.required")}</span></label>
    <p className="ns-muted">{t("parameters.requiredHelp")}</p>
    {parameter.type === "string" && parameter.choices.length === 0 && (
      <label className="agent-graph-check"><Checkbox checked={Boolean(parameter.multiline)} onChange={event => onChange({ multiline: event.target.checked })} /><span>{t("parameters.multiline")}</span></label>
    )}
    <label className="agent-graph-check"><Checkbox checked={parameter.default !== null} onChange={event => onChange(setParameterDefault(parameter, event.target.checked))} /><span>{t("parameters.useDefault")}</span></label>
    {parameter.default !== null && <ParameterValue type={parameter.type} choices={parameter.choices} label={t("parameters.defaultValue")} value={parameter.default}
      report={report} disabled={disabled} onChange={value => onChange(setParameterDefaultValue(parameter, value))} />}
    <section className="agent-graph-node-fields">
      <h3>{t("parameters.choices")}</h3>
      <p className="ns-muted">{parameter.choices.length ? t("parameters.choicesHelp") : t("parameters.noChoices")}</p>
      {parameter.choices.map((choice, index) => <div className="agent-graph-output-row" key={index}>
        <ParameterValue type={parameter.type} label={t("parameters.choice", { number: index + 1 })} value={choice}
          report={report} disabled={disabled} onChange={value => onChange(updateParameterChoice(parameter, index, value))} />
        <Button type="button" variant="outline" disabled={pending} aria-label={t("parameters.removeChoice", { number: index + 1 })}
          onClick={() => onChange(removeParameterChoice(parameter, index))}>{t("graphFields.remove")}</Button>
      </div>)}
      <Button type="button" variant="outline" disabled={parameter.choices.length >= maxParameterChoices}
        onClick={() => onChange(addParameterChoice(parameter))}>{t("parameters.addChoice")}</Button>
    </section>
    {issues.length > 0 && <div role="alert">{issues.map(issue => <p key={issue}>{t(graphParameterIssueKeys[issue])}</p>)}</div>}
    <Button type="button" variant="outline" disabled={pending} onClick={onRemove}>{t("parameters.remove")}</Button>
  </fieldset>
}

export function GraphParametersPanel({ definition, onChange, disabled, onPending }: {
  onPending?: (field: string | null) => void
  definition: AgentGraphDefinitionOutput
  onChange: (definition: AgentGraphDefinitionOutput) => void
  disabled: boolean
}) {
  const { t } = useI18n()
  const parameters = authoredParameters(definition)
  const { pending, report } = usePendingFieldReport((_, field) => onPending?.(field))
  return <div className="agent-graph-parameters">
    <p className="ns-muted">{t("parameters.help")}</p>
    {parameters.length === 0 && <p className="agent-graph-wiring-empty">{t("parameters.empty")}</p>}
    {parameters.map((parameter, index) => <ParameterRow key={index} parameter={parameter} parameters={parameters} definition={definition}
      disabled={disabled} pending={pending} report={report}
      onChange={patch => onChange(updateGraphParameter(definition, index, patch))}
      onRemove={() => onChange(removeGraphParameter(definition, index))} />)}
    <Button type="button" variant="outline" disabled={disabled || parameters.length >= maxGraphParameters}
      onClick={() => onChange(addGraphParameter(definition, t("parameters.newLabel")))}>{t("parameters.add")}</Button>
  </div>
}
