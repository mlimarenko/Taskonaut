import React, { useEffect, useId, useState } from "react"
import { Label } from "@/components/ui/label"
import { Button, Checkbox, Input } from "@piping-space/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { useI18n } from "./i18n"
import {
  authoredParameters, addGraphParameter, addParameterChoice, changeGraphParameterType, graphParameterIssueKeys,
  graphParameterIssues, maxGraphParameters, maxParameterChoices, maxParameterInteger, maxParameterStringLength,
  parseParameterInteger, removeGraphParameter, removeParameterChoice, setParameterDefault, setParameterDefaultValue,
  updateGraphParameter, updateParameterChoice, type GraphParameter, type GraphParameterValue,
} from "./agent-graph-parameters-model"

function IntegerValueField({ id, label, value, disabled, onChange }: {
  id: string; label: string; value: number; disabled: boolean; onChange: (value: number) => void
}) {
  const { t } = useI18n()
  const [text, setText] = useState(String(value))
  useEffect(() => { setText(String(value)) }, [value])
  const parsed = parseParameterInteger(text)
  return <div className="ns-field">
    <Label htmlFor={id}>{label}</Label>
    <Input id={id} inputMode="numeric" value={text} disabled={disabled} aria-invalid={parsed === null}
      onChange={event => {
        setText(event.target.value)
        const next = parseParameterInteger(event.target.value)
        if (next !== null) onChange(next)
      }} />
    {parsed === null && <p role="alert">{t("parameters.invalidInteger")}</p>}
  </div>
}

function DefaultValue({ parameter, disabled, onChange }: {
  parameter: GraphParameter; disabled: boolean; onChange: (value: GraphParameterValue) => void
}) {
  const { t } = useI18n()
  const id = useId()
  if (parameter.type === "boolean") {
    return <div className="ns-field"><Label htmlFor={id}>{t("parameters.defaultValue")}</Label>
      <Select value={String(parameter.default ?? false)} disabled={disabled} onValueChange={value => onChange(value === "true")}>
        <SelectTrigger id={id}><SelectValue /></SelectTrigger>
        <SelectContent><SelectItem value="true">true</SelectItem><SelectItem value="false">false</SelectItem></SelectContent>
      </Select>
    </div>
  }
  if (parameter.type === "integer") {
    return <IntegerValueField id={id} label={t("parameters.defaultValue")} value={typeof parameter.default === "number" ? parameter.default : 0}
      disabled={disabled} onChange={onChange} />
  }
  return <div className="ns-field"><Label htmlFor={id}>{t("parameters.defaultValue")}</Label>
    <Input id={id} maxLength={maxParameterStringLength} disabled={disabled}
      value={typeof parameter.default === "string" ? parameter.default : ""}
      onChange={event => onChange(event.target.value)} />
  </div>
}

function ChoiceValue({ parameter, index, disabled, onChange }: {
  parameter: GraphParameter; index: number; disabled: boolean; onChange: (value: GraphParameterValue) => void
}) {
  const id = useId()
  const [text, setText] = useState(String(parameter.choices[index] ?? 0))
  useEffect(() => { setText(String(parameter.choices[index] ?? 0)) }, [parameter.choices, index])
  if (parameter.type === "boolean") {
    return <Select value={String(parameter.choices[index])} disabled={disabled} onValueChange={value => onChange(value === "true")}>
      <SelectTrigger id={id}><SelectValue /></SelectTrigger>
      <SelectContent><SelectItem value="true">true</SelectItem><SelectItem value="false">false</SelectItem></SelectContent>
    </Select>
  }
  if (parameter.type === "integer") {
    return <Input id={id} inputMode="numeric" disabled={disabled} value={text}
      onChange={event => {
        setText(event.target.value)
        const next = parseParameterInteger(event.target.value)
        if (next !== null) onChange(next)
      }} />
  }
  return <Input id={id} maxLength={maxParameterStringLength} disabled={disabled}
    value={String(parameter.choices[index] ?? "")} onChange={event => onChange(event.target.value)} />
}

function ParameterRow({ parameter, parameters, definition, disabled, onChange, onRemove }: {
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
    <label className="agent-graph-check"><Checkbox checked={parameter.default !== null} onChange={event => onChange(setParameterDefault(parameter, event.target.checked))} /><span>{t("parameters.useDefault")}</span></label>
    {parameter.default !== null && <DefaultValue parameter={parameter} disabled={disabled} onChange={value => onChange(setParameterDefaultValue(parameter, value))} />}
    <section className="agent-graph-node-fields">
      <h3>{t("parameters.choices")}</h3>
      <p className="ns-muted">{parameter.choices.length ? t("parameters.choicesHelp") : t("parameters.noChoices")}</p>
      {parameter.choices.map((_, index) => <div className="agent-graph-output-row" key={index}>
        <ChoiceValue parameter={parameter} index={index} disabled={disabled} onChange={value => onChange(updateParameterChoice(parameter, index, value))} />
        <Button type="button" variant="outline" onClick={() => onChange(removeParameterChoice(parameter, index))}>{t("parameters.removeChoice")}</Button>
      </div>)}
      <Button type="button" variant="outline" disabled={parameter.choices.length >= maxParameterChoices}
        onClick={() => onChange(addParameterChoice(parameter))}>{t("parameters.addChoice")}</Button>
    </section>
    {issues.length > 0 && <div role="alert">{issues.map(issue => <p key={issue}>{t(graphParameterIssueKeys[issue])}</p>)}</div>}
    <Button type="button" variant="outline" onClick={onRemove}>{t("parameters.remove")}</Button>
  </fieldset>
}

export function GraphParametersPanel({ definition, onChange, disabled }: {
  definition: AgentGraphDefinitionOutput
  onChange: (definition: AgentGraphDefinitionOutput) => void
  disabled: boolean
}) {
  const { t } = useI18n()
  const parameters = authoredParameters(definition)
  return <div className="agent-graph-parameters">
    <p className="ns-muted">{t("parameters.help")}</p>
    {parameters.length === 0 && <p className="agent-graph-wiring-empty">{t("parameters.empty")}</p>}
    {parameters.map((parameter, index) => <ParameterRow key={index} parameter={parameter} parameters={parameters} definition={definition}
      disabled={disabled}
      onChange={patch => onChange(updateGraphParameter(definition, index, patch))}
      onRemove={() => onChange(removeGraphParameter(definition, index))} />)}
    <Button type="button" variant="outline" disabled={disabled || parameters.length >= maxGraphParameters}
      onClick={() => onChange(addGraphParameter(definition, t("parameters.newLabel")))}>{t("parameters.add")}</Button>
  </div>
}
