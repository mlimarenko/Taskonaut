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
  return selectableModels(models).filter(model => supportsStep(model, "agent"))
}

export function supportsStep(model: ModelDescriptor, kind: "agent" | "decision"): boolean {
  return kind === "decision"
    ? model.transport === "litellm" && model.protocol === "decisions" && model.decision_bound_configured
    : model.protocol === "responses"
}

/** The model a new graph and a new agent step start from. */
export function defaultAgentModel(models: readonly ModelDescriptor[]): string {
  return agentModelOptions(models)[0]?.alias ?? ""
}

/** A reserve route offers the same callable agent routes, never the current primary. */
export function fallbackModelOptions(models: readonly ModelDescriptor[], primary: string): ModelDescriptor[] {
  return agentModelOptions(models).filter(model => model.alias !== primary)
}

function ModelOption({ model }: { model: ModelDescriptor }) {
  return <SelectItem value={model.alias}>
    <span className="model-selection-option"><span>{model.label}</span><small>{model.provider} · {model.model_id}</small></span>
  </SelectItem>
}

function ReasoningControl({ model, effort, disabled, compact, label, onChange }: {
  model?: ModelDescriptor
  effort: ReasoningEffort | null
  disabled?: boolean
  compact?: boolean
  label: string
  onChange: (value: ReasoningEffort | null) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const efforts = model?.supported_efforts ?? []
  if (!efforts.length && effort === null) return null
  const supported = effort === null || efforts.includes(effort)
  return <div className="model-selection-field">
    <Label htmlFor={id} className={compact ? "sr-only" : undefined}>{label}</Label>
    <Select value={effort ?? "provider-default"} disabled={disabled || !model?.selectable} onValueChange={next => {
      const selected = efforts.find(item => item === next)
      if (next === "provider-default" || selected) onChange(selected ?? null)
    }}>
      <SelectTrigger id={id} aria-label={label} aria-invalid={!supported}>
        <SelectValue>{effort === null ? t('chat.providerDefault') : supported ? effortLabel(effort) : t('chat.effortUnavailable')}</SelectValue>
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="provider-default">{t('chat.providerDefault')}{model?.default_effort ? ` (${effortLabel(model.default_effort)})` : ""}</SelectItem>
        {efforts.map(item => <SelectItem key={item} value={item}>{effortLabel(item)}</SelectItem>)}
      </SelectContent>
    </Select>
    {model && !supported && <p className="error" role="alert">{t('chat.effortUnavailableError')}</p>}
  </div>
}

export function ModelSelectionControl({ models, value, onChange, disabled = false, compact = false, label, kind = "agent" }: {
  kind?: "agent" | "decision"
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
  const compatible = models.filter(model => supportsStep(model, kind))
  const options = selectableModels(compatible)
  const selected = compatible.find(model => model.alias === value.model)
  const available = selected !== undefined
  return <div className={`model-selection${compact ? " model-selection-compact" : ""}`}>
    <div className="model-selection-field">
      <Label htmlFor={`${id}-model`} className={compact ? "sr-only" : undefined}>{label}</Label>
      <Select value={value.model} disabled={disabled || !options.length} onValueChange={model => {
        if (options.some(item => item.alias === model)) onChange({ model, effort: null })
      }}>
        <SelectTrigger id={`${id}-model`} aria-label={label} aria-invalid={!available}>
          <SelectValue placeholder={t('chat.chooseModel')}>{selected ? selected.label : `${t('chat.modelUnavailable')} · ${value.model}`}</SelectValue>
        </SelectTrigger>
        <SelectContent>{options.map(model => <ModelOption model={model} key={model.alias} />)}</SelectContent>
      </Select>
    </div>
    {kind === "agent" && <ReasoningControl label={t('chat.reasoningEffort')} model={selected} effort={value.effort ?? null}
      compact={compact} disabled={disabled} onChange={effort => onChange({ model: value.model, effort })} />}
    {!available && <p className="error" role="alert">{kind === "decision" && !options.length
      ? t("graphFields.noDecisionModels") : t('chat.modelUnavailableError')}</p>}
  </div>
}

export function FallbackModelControl({ models, primary, value, effort, onChange }: {
  models: readonly ModelDescriptor[]
  primary: string
  value: string | null
  effort?: ReasoningEffort | null
  onChange: (value: string | null, effort: ReasoningEffort | null) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const noReserve = "no reserve"
  const label = t('graphFields.fallback')
  const options = fallbackModelOptions(models, primary)
  const selected = value === null ? undefined : models.find(model => model.alias === value)
  const duplicate = value !== null && value === primary
  // A hidden saved Responses route stays valid; only a missing or decision-only
  // route cannot serve a reserve attempt.
  const unavailable = value !== null && !duplicate && (selected === undefined || selected.protocol !== "responses")
  const unavailableLabel = t('graphFields.fallbackUnavailable', { alias: selected?.label ?? value ?? "" })
  const selectedLabel = value === null ? t('graphFields.fallbackNone')
    : duplicate ? t('graphFields.fallbackDuplicateValue', { alias: value })
      : unavailable ? unavailableLabel
        : selected?.label ?? value
  return <>
    <div className="model-selection">
      <div className="model-selection-field">
        <Label htmlFor={`${id}-fallback`}>{label}</Label>
        <Select value={value ?? noReserve} onValueChange={next => onChange(next === noReserve ? null : next, null)}>
          <SelectTrigger id={`${id}-fallback`} aria-label={label} aria-invalid={duplicate || unavailable}
            aria-describedby={value === null ? undefined : `${id}-hint${duplicate || unavailable ? ` ${id}-error` : ""}`}>
            <SelectValue placeholder={t('graphFields.fallbackNone')}>{selectedLabel}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={noReserve}>{t('graphFields.fallbackNone')}</SelectItem>
            {duplicate && <SelectItem value={value}>{t('graphFields.fallbackDuplicateValue', { alias: value })}</SelectItem>}
            {unavailable && <SelectItem value={value}>{unavailableLabel}</SelectItem>}
            {options.map(model => <ModelOption model={model} key={model.alias} />)}
          </SelectContent>
        </Select>
      </div>
      {value && !duplicate && !unavailable && <ReasoningControl label={t("graphFields.fallbackEffort")}
        model={selected} effort={effort ?? null} onChange={next => onChange(value, next)} />}
    </div>
    {value !== null && <p id={`${id}-hint`} className="ns-muted">{t('graphFields.fallbackHelp')}</p>}
    {duplicate && <p id={`${id}-error`} className="error" role="alert">{t('graphFields.fallbackDuplicate')}</p>}
    {unavailable && <p id={`${id}-error`} className="error" role="alert">{t('graphFields.fallbackUnavailableError', { alias: selected?.label ?? value ?? "" })}</p>}
  </>
}

/**
 * A model the graph defines is not an input: show its display name and effort as
 * plain text so the fixed case cannot be mistaken for an editable choice.
 */
export function FixedModelLabel({ models, value }: { models: readonly ModelDescriptor[]; value: ModelSelectionInput }) {
  const { t } = useI18n()
  return <span className="model-selection-fixed" data-model-source="graph">{t('graphs.model')} · {models.find(item => item.alias === value.model)?.label ?? t('graphs.modelUnavailable')}{value.effort ? ` · ${effortLabel(value.effort)}` : ""}</span>
}
