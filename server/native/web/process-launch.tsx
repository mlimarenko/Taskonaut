import React, { useEffect, useId, useRef, useState } from "react"
import { Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger, Input, Textarea } from "@/components/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Settings2 } from "lucide-react"
import type { GraphParameterOutput } from "./generated/api"
import type { Session } from "./conversation-state"
import { AgentGraphSelectionControl, type useAgentGraphSelection } from "./agent-graph-selection"
import { visibleGraphChoices } from "./agent-graph-selection-state"
import { FixedModelLabel, ModelSelectionControl } from "./model-selection"
import { catalogs, useI18n } from "./i18n"
import {
  launchBlocker, launchBlockerMessage, parameterValue, parseLaunchParameters,
  type LaunchBlocker,
} from "./process-launch-state"
import { TaskConnectionsNotice, TaskConnectionsSettings, type useTaskConnections } from "./task-connections"

type GraphState = ReturnType<typeof useAgentGraphSelection>
export type LaunchFocusTarget = { field: string; seq: number }

export type LaunchParametersPersistence = {
  initial?: { graphKey: string; values: Record<string, string> } | null
  onChange?: (next: { graphKey: string; values: Record<string, string> } | null) => void
}

export function useLaunchParameters(graph: GraphState, scope: string, options?: {
  persistence?: LaunchParametersPersistence
  session?: Session
  userId?: string
}) {
  const { persistence, session, userId } = options ?? {}
  const graphKey = graph.reference ? `${graph.reference.id}:${graph.reference.revision}` : ""
  const identity = graph.reference ? JSON.stringify([scope, graph.reference.id, graph.reference.revision]) : ""
  const [draft, setDraft] = useState<{ identity: string; values: Record<string, string> }>({ identity: "", values: {} })
  const hydrated = useRef(false)
  const previousGraphKey = useRef("")
  const onChangeRef = useRef(persistence?.onChange)
  onChangeRef.current = persistence?.onChange

  useEffect(() => {
    if (!graphKey) return
    if (!hydrated.current) {
      hydrated.current = true
      previousGraphKey.current = graphKey
      if (persistence?.initial && persistence.initial.graphKey === graphKey) {
        setDraft({ identity, values: { ...persistence.initial.values } })
      }
      return
    }
    if (previousGraphKey.current && previousGraphKey.current !== graphKey) {
      previousGraphKey.current = graphKey
      setDraft({ identity, values: {} })
      onChangeRef.current?.(null)
    }
  }, [graphKey, identity, persistence?.initial])

  const authored = graph.publication?.definition.parameters ?? []
  const folder = !graph.catalog.data?.instance && session?.visibility === "private" && session.surface === "web"
    && session.owner_id === userId && !session.swarm_id && !session.parent_session_id ? session.folder : undefined
  // Preview only: send explicit edits, not defaults. Admission reads the saved folder.
  const declarations = folder ? authored.map(parameter => {
    const value = parameter.folder_defaults && parameterValue(parameter.folder_defaults, folder)
    return value === undefined ? parameter : { ...parameter, default: value }
  }) : authored
  const restored = !hydrated.current && persistence?.initial && persistence.initial.graphKey === graphKey
    ? persistence.initial.values
    : {}
  const raw = draft.identity === identity ? draft.values : restored
  const { values, valid, issues } = parseLaunchParameters(declarations, raw)
  const setValue = (key: string, value: string | undefined) => setDraft(previous => {
    const base = previous.identity === identity ? previous.values : restored
    const nextValues = { ...base }
    if (value === undefined) delete nextValues[key]
    else nextValues[key] = value
    if (graphKey) {
      onChangeRef.current?.(Object.keys(nextValues).length ? { graphKey, values: nextValues } : null)
    }
    return { identity, values: nextValues }
  })
  return { declarations, raw, values, valid, issues, setValue }
}

export function useLaunchBlocker(
  parameters: ReturnType<typeof useLaunchParameters>,
  connections: ReturnType<typeof useTaskConnections>,
): LaunchBlocker | null {
  const { preview } = connections
  return launchBlocker(parameters.issues, {
    loading: preview.loading,
    error: Boolean(preview.error),
    hasData: Boolean(preview.data),
    missingRequired: preview.data?.missing_required ?? 0,
    issueRequired: preview.data?.issue_required ?? false,
    hasGrant: Boolean(connections.grant),
    issueValid: connections.issueValid,
    hasIssue: Boolean(connections.issue),
  })
}

export function LaunchBlockerNotice({ blocker, connections, onOpenSettings }: {
  blocker: LaunchBlocker | null
  connections: ReturnType<typeof useTaskConnections>
  onOpenSettings: (focusField?: string) => void
}) {
  const { t } = useI18n()
  if (blocker && "focusField" in blocker) {
    const { key, values } = launchBlockerMessage(blocker)
    return <div className="launch-blocker-notice" role="status">
      <span>{t(key, { ...values, defaultValue: catalogs.en[key] })}</span>
      <Button type="button" size="sm" variant="outline" onClick={() => onOpenSettings(blocker.focusField)}>
        {t("graphs.openLaunchSettings")}
      </Button>
    </div>
  }
  return <TaskConnectionsNotice state={connections} />
}

export function ProcessLaunchSettingsBody({ graph, parameters, connections, disabled = false, hiddenGraphIds = [] }: {
  graph: GraphState; parameters: ReturnType<typeof useLaunchParameters>; connections: ReturnType<typeof useTaskConnections>
  disabled?: boolean; hiddenGraphIds?: readonly string[]
}) {
  const { t } = useI18n()
  const pinned = graph.catalog.data?.instance ?? false
  const reference = graph.reference
  if (!graph.catalog.data) return null
  const name = graph.publication?.definition.name ?? graph.pin?.name ?? reference?.id ?? t("graphs.choose")
  const values = pinned ? graph.catalog.data.parameters : parameters.raw
  const processKey = reference ? `${reference.id}:${reference.revision}` : "none"
  return <>
    <div className="process-launch-field">
      <span className="process-launch-field-label">{t("graphs.process")}</span>
      {pinned
        ? <p className="process-launch-readonly">{name}</p>
        : <AgentGraphSelectionControl state={graph} disabled={disabled} hiddenGraphIds={hiddenGraphIds} compact />}
    </div>
    {graph.effective && (graph.canOverride && !pinned
      ? <ModelSelectionControl models={graph.catalog.data.models} value={graph.effective} onChange={graph.chooseModel} />
      : <FixedModelLabel models={graph.catalog.data.models} value={graph.effective} />)}
    {pinned && graph.catalog.data.youtrackIssue && <p>{t("connections.onlyIssue")}: {graph.catalog.data.youtrackIssue.issue_id}</p>}
    <LaunchParameterFields declarations={parameters.declarations} values={values} disabled={disabled || pinned}
      scope={processKey} legend={t("parameters.title")} onChange={parameters.setValue} />
    {graph.connectionGraph && <TaskConnectionsSettings state={connections} pinned={pinned} pinnedIssue={graph.catalog.data.youtrackIssue}
      issueScoped={Boolean(graph.publication?.definition.require_youtrack_issue)} />}
    {reference && <details className="process-launch-details">
      <summary>{t("graphs.launchDetails")}</summary>
      <dl className="process-launch-details-list">
        <div><dt>{t("graphs.revisionLabel")}</dt><dd>r{reference.revision}</dd></div>
        <div><dt>{t("graphs.processId")}</dt><dd>{reference.id}</dd></div>
      </dl>
    </details>}
  </>
}

function focusLaunchField(container: HTMLElement | null, field: string | undefined): boolean {
  if (!container || !field) return false
  const escaped = typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(field) : field.replace(/["\\]/g, "\\$&")
  const target = container.querySelector<HTMLElement>(`[data-launch-field="${escaped}"]`)
  if (!target || (target as HTMLInputElement).disabled) return false
  let node: HTMLElement | null = target.parentElement
  while (node && node !== container) {
    if (node instanceof HTMLDetailsElement && !node.open) node.open = true
    node = node.parentElement
  }
  target.focus({ preventScroll: true })
  target.scrollIntoView?.({ block: "nearest" })
  return true
}

export function ProcessLaunchControl({ graph, parameters, connections, disabled = false, hiddenGraphIds = [], open, onOpenChange, focusTarget }: {
  graph: GraphState; parameters: ReturnType<typeof useLaunchParameters>; connections: ReturnType<typeof useTaskConnections>
  disabled?: boolean; hiddenGraphIds?: readonly string[]
  open?: boolean; onOpenChange?: (open: boolean) => void; focusTarget?: LaunchFocusTarget | null
}) {
  const { t } = useI18n()
  const triggerRef = graph.controlRef
  const contentRef = useRef<HTMLDivElement>(null)
  const appliedFocus = useRef(0)
  const pinned = graph.catalog.data?.instance ?? false
  const reference = graph.reference
  useEffect(() => {
    if (!open || !focusTarget || focusTarget.seq === appliedFocus.current) return
    if (focusLaunchField(contentRef.current, focusTarget.field)) appliedFocus.current = focusTarget.seq
  }, [open, focusTarget])
  if (!graph.catalog.data || (!reference && !visibleGraphChoices(graph.choices, hiddenGraphIds, reference).length)) return null
  const action = t(reference ? "graphs.launchSettings" : "graphs.choose")
  return <div className="process-launch">
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogTrigger asChild>
        <Button ref={triggerRef} type="button" variant="ghost" size="sm" className="process-launch-trigger" disabled={disabled}>
          <Settings2 size={16} aria-hidden="true" />
          <span className="process-launch-trigger-label">{action}</span>
        </Button>
      </DialogTrigger>
      <DialogContent ref={contentRef} className="process-launch-dialog" closeLabel={t("common.close")}
        onOpenAutoFocus={event => {
          if (!focusTarget || focusTarget.seq === appliedFocus.current) return
          const container = event.currentTarget instanceof HTMLElement ? event.currentTarget : contentRef.current
          if (focusLaunchField(container, focusTarget.field)) {
            appliedFocus.current = focusTarget.seq
            event.preventDefault()
          }
        }}
        onCloseAutoFocus={event => {
          if (triggerRef.current && !triggerRef.current.disabled) {
            event.preventDefault()
            triggerRef.current.focus({ preventScroll: true })
          }
        }}>
        <DialogHeader>
          <DialogTitle>{t("graphs.launchSettings")}</DialogTitle>
          <DialogDescription>{t(pinned ? "graphs.launchSettingsReadOnly" : "graphs.launchSettingsDescription")}</DialogDescription>
        </DialogHeader>
        <ProcessLaunchSettingsBody graph={graph} parameters={parameters} connections={connections} disabled={disabled} hiddenGraphIds={hiddenGraphIds} />
      </DialogContent>
    </Dialog>
  </div>
}

function isPrimaryLaunchParameter(parameter: GraphParameterOutput, values: Record<string, unknown>): boolean {
  if (parameter.required && parameter.default === null) return true
  const raw = parameterValue(values, parameter.key)
  if (raw === undefined || raw === null) return false
  return String(raw) !== (parameter.default === null || parameter.default === undefined ? "" : String(parameter.default))
}

/** Typed launch fields shared by chat and canonical automation launches. */
export function LaunchParameterFields({ declarations, values, disabled = false, scope = "", legend, onChange }: {
  declarations: readonly GraphParameterOutput[]; values: Record<string, unknown>; disabled?: boolean
  scope?: string; legend: string; onChange: (key: string, value: string | undefined) => void
}) {
  const { t } = useI18n()
  if (!declarations.length) return null
  const primary: GraphParameterOutput[] = []
  const optional: GraphParameterOutput[] = []
  for (const parameter of declarations) {
    if (isPrimaryLaunchParameter(parameter, values)) primary.push(parameter)
    else optional.push(parameter)
  }
  const collapseOptional = optional.length > 4
  const renderField = (parameter: GraphParameterOutput) => (
    <ParameterField key={`${scope}:${parameter.key}`} parameter={parameter}
      value={parameterValue(values, parameter.key)} disabled={disabled} onChange={value => onChange(parameter.key, value)} />
  )
  return <fieldset className="process-launch-fields">
    <legend>{legend}</legend>
    {primary.map(renderField)}
    {collapseOptional
      ? <details className="process-launch-advanced">
          <summary>{t("graphs.advancedParameters", { count: optional.length })}</summary>
          <div className="process-launch-advanced-fields">{optional.map(renderField)}</div>
        </details>
      : optional.map(renderField)}
  </fieldset>
}

function ParameterField({ parameter, value, disabled, onChange }: {
  parameter: GraphParameterOutput; value: unknown; disabled: boolean; onChange: (value: string | undefined) => void
}) {
  const { t } = useI18n()
  const hintId = useId()
  const fieldId = useId()
  const [touched, setTouched] = useState(false)
  const resolved = value === undefined || value === null ? parameter.default : value
  const text = resolved === null || resolved === undefined ? "" : String(resolved)
  const choices = parameter.choices.length ? parameter.choices : parameter.type === "boolean" ? [true, false] : []
  const choiceValue = parameter.type === "boolean" ? text === "true" : parameter.type === "integer" ? Number(text) : text
  const blank = parameter.type === "string"
    ? !text.trim() && !parameter.choices.some(choice => choice === text)
    : text === ""
  const missing = parameter.required && parameter.default === null && (resolved == null || blank)
  const invalidInteger = parameter.type === "integer" && Boolean(text) && (!/^-?\d+$/.test(text) || !Number.isSafeInteger(Number(text)))
  const invalid = touched && (missing || invalidInteger)
  // The process picker restores focus to its trigger after closing. When the
  // settings dialog opens in that window, that programmatic focus move blurs the
  // auto-focused field; it is not user interaction and must not reveal an error.
  const blur = (event: React.FocusEvent<HTMLElement>) => {
    const next = event.relatedTarget, dialog = event.currentTarget.closest('[role="dialog"]')
    if (next instanceof Node && dialog?.contains(next)) setTouched(true)
    else if (!next) setTouched(true)
  }
  const multiline = parameter.type === "string" && !choices.length && (Boolean((parameter as { multiline?: boolean }).multiline) || text.includes("\n"))
  return <div className="process-launch-field">
    <label htmlFor={fieldId}>{parameter.label}{parameter.required ? " *" : ""}</label>
    {choices.length ? <Select value={resolved === undefined || resolved === null ? "__unset__" : JSON.stringify(choiceValue)} disabled={disabled} required={parameter.required}
      onValueChange={next => onChange(next === "__unset__" ? undefined : String(JSON.parse(next)))}>
      <SelectTrigger id={fieldId} data-launch-field={`param:${parameter.key}`} aria-required={parameter.required || undefined}
        aria-invalid={invalid || undefined} aria-describedby={invalid ? hintId : undefined} onBlur={blur}><SelectValue /></SelectTrigger>
      <SelectContent>
        {parameter.default === null && <SelectItem value="__unset__">{t("parameters.noValue")}</SelectItem>}
        {choices.map(choice => <SelectItem key={JSON.stringify(choice)} value={JSON.stringify(choice)}>{typeof choice === "boolean" ? t(choice ? "graphs.valueTrue" : "graphs.valueFalse") : typeof choice === "string" ? choice === "" ? t("parameters.emptyString") : t("parameters.stringValue", { value: choice }) : String(choice)}</SelectItem>)}
      </SelectContent>
    </Select> : multiline ? <Textarea id={fieldId} data-launch-field={`param:${parameter.key}`} value={text} disabled={disabled} required={parameter.required}
      rows={3} aria-invalid={invalid || undefined} aria-describedby={invalid ? hintId : undefined} onBlur={blur}
      onChange={event => onChange(event.target.value)} /> : <Input id={fieldId} data-launch-field={`param:${parameter.key}`} value={text} disabled={disabled} required={parameter.required}
      inputMode={parameter.type === "integer" ? "numeric" : undefined}
      aria-invalid={invalid || undefined} aria-describedby={invalid ? hintId : undefined} onBlur={blur}
      onChange={event => onChange(event.target.value)} />}
    {invalid && <span id={hintId} className="error">{t(missing ? (choices.length ? "graphs.parameterRequired" : "graphs.parameterNonblank") : "parameters.invalidInteger")}</span>}
  </div>
}
