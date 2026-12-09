import React, { useId } from "react"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { ModelDescriptor, ModelSelectionInput, ReasoningEffort } from "./generated/api"
import { useI18n, t } from "./i18n"

export function effortLabel(effort: ReasoningEffort): string {
  return effort === 'none' ? t('chat.effortNone') : effort === 'minimal' ? t('chat.effortMinimal')
    : effort === 'low' ? t('chat.effortLow') : effort === 'medium' ? t('chat.effortMedium')
      : effort === 'high' ? t('chat.effortHigh') : effort === 'xhigh' ? t('chat.effortExtraHigh') : effort === 'max' ? t('chat.effortMaximum') : effort
}

/**
 * New model choices offer only routes the catalog marks selectable. A hidden
 * descriptor stays in the full catalog so a saved pin or fixed graph selection
 * keeps its label and readiness.
 */
export function selectableModels(models: readonly ModelDescriptor[]): ModelDescriptor[] {
  return models.filter(model => model.selectable)
}

/** Editable agent steps and launch overrides never offer a decision-only route. */
export function agentModelOptions(models: readonly ModelDescriptor[]): ModelDescriptor[] {
  return selectableModels(models).filter(model => model.protocol !== "decisions")
}

/** The model a new graph and a new agent step start from. */
export function defaultAgentModel(models: readonly ModelDescriptor[]): string {
  return agentModelOptions(models)[0]?.alias ?? ""
}

export function ModelSelectionControl({ models, value, onChange, disabled = false, compact = false, label }: {
  models: readonly ModelDescriptor[]
  value: ModelSelectionInput
  onChange: (selection: ModelSelectionInput) => void
  disabled?: boolean
  compact?: boolean
  label?: string
}) {
  const { t } = useI18n()
  label = label ?? t('chat.model')
  const id = useId()
  const agentModels = agentModelOptions(models)
  // The full catalog resolves a saved hidden agent route for the label, effort
  // list and availability error; only the option list stays limited to new choices.
  const selected = models.find(model => model.alias === value.model && model.protocol !== "decisions")
  const available = selected !== undefined
  const efforts = selected?.supported_efforts ?? []
  const effort = value.effort ?? null
  const supported = effort === null || efforts.includes(effort)
  return <div className={`model-selection${compact ? " model-selection-compact" : ""}`}>
    <div className="model-selection-field">
      <Label htmlFor={`${id}-model`} className={compact ? "sr-only" : undefined}>{label}</Label>
      <Select value={value.model} disabled={disabled || agentModels.length === 0} onValueChange={model => onChange({ model, effort: null })}>
        <SelectTrigger id={`${id}-model`} aria-label={label} aria-invalid={!available}>
          <SelectValue placeholder={t('chat.chooseModel')}>{selected ? selected.label : t('chat.modelUnavailable')}</SelectValue>
        </SelectTrigger>
        <SelectContent>{agentModels.map(model => <SelectItem value={model.alias} key={model.alias}>
          <span className="model-selection-option"><span>{model.label}</span><small>{model.provider} · {model.model_id}</small></span>
        </SelectItem>)}</SelectContent>
      </Select>
    </div>
    {efforts.length > 0 || effort !== null ? <div className="model-selection-field">
      <Label htmlFor={`${id}-effort`} className={compact ? "sr-only" : undefined}>{t('chat.reasoningEffort')}</Label>
      {/* A changed effort is a new selection, so a hidden saved route keeps its
          effort read-only until the operator moves to a selectable model. */}
      <Select value={effort ?? "provider-default"} disabled={disabled || !available || selected?.selectable !== true} onValueChange={next => {
        const supportedEffort = efforts.find(item => item === next)
        if (next === "provider-default" || supportedEffort) onChange({ model: value.model, effort: supportedEffort ?? null })
      }}>
        <SelectTrigger id={`${id}-effort`} aria-label={t('chat.reasoningEffort')} aria-invalid={!supported}>
          <SelectValue placeholder={t('chat.providerDefault')}>{effort === null ? t('chat.providerDefault') : supported ? effortLabel(effort) : t('chat.effortUnavailable')}</SelectValue>
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="provider-default">{t('chat.providerDefault')}{selected?.default_effort ? ` (${effortLabel(selected.default_effort)})` : ""}</SelectItem>
          {efforts.map(item => <SelectItem key={item} value={item}>{effortLabel(item)}</SelectItem>)}
        </SelectContent>
      </Select>
    </div> : null}
    {!available || !supported ? <p className="error" role="alert">{!available
      ? t('chat.modelUnavailableError')
      : t('chat.effortUnavailableError')}</p> : null}
  </div>
}

/**
 * A model the graph defines is not an input: show its display name and effort as
 * plain text so the fixed case cannot be mistaken for an editable choice.
 */
export function FixedModelLabel({ models, value }: { models: readonly ModelDescriptor[]; value: ModelSelectionInput }) {
  const { t } = useI18n()
  return <span className="model-selection-fixed" data-model-source="graph">{t('graphs.model')} · {models.find(item => item.alias === value.model)?.label ?? t('graphs.modelUnavailable')}{value.effort ? ` · ${effortLabel(value.effort)}` : ""}</span>
}
