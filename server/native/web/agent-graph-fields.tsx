import React, { useCallback, useEffect, useId, useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { AgentGraphDefinitionOutput, AgentNodeOutput, ConnectionView, GraphLimitsOutput, ModelDescriptor } from "./generated/api"
import { ModelSelectionControl } from "./model-selection"
import { useI18n } from "./i18n"
import { toolLabel } from "./tool-labels"
import { connectionProviderLabel } from "./connection-instances"
import { compoundLiteralError, graphToolRows, parseGraphNumber, renameGraphInput, setConnectorToolsDefault, setNodeToolGrant, toggleNodeTool, toolRefKey, updatePendingFields } from "./agent-graph-fields-model"
import { externalEventWaitDraft, externalEventWaitIssues } from "./agent-graph-editor-state"
export { createGraphNode, supportedGraphNodeKinds } from "./agent-graph-fields-model"

type Node = AgentGraphDefinitionOutput["nodes"][number]
type Tool = AgentNodeOutput["tools"][number]
type Binding = Node["inputs"][string]
const toolKey = toolRefKey
const displayTool = (tool: Tool) => tool.kind === "builtin" ? toolLabel(tool.name) : tool.operation

function TextField({ label, value, onChange, maxLength, readOnly = false, required = false }: { label: string; value: string; onChange?: (value: string) => void; maxLength?: number; readOnly?: boolean; required?: boolean }) {
  const id = useId()
  return <div className="ns-field"><Label htmlFor={id}>{label}</Label><Input id={id} value={value} readOnly={readOnly} required={required} maxLength={maxLength} onChange={event => onChange?.(event.target.value)} /></div>
}
function NumberField({ label, value, onChange, min = 1, max, hint }: { label: string; value: number; onChange: (value: number) => void; min?: number; max: number; hint?: string }) {
  const id = useId()
  return <div className="ns-field"><Label htmlFor={id}>{label}</Label><Input id={id} type="number" required min={min} max={max} step={1} value={value} onChange={event => { if (event.target.value !== "") onChange(event.target.valueAsNumber) }} />{hint && <p className="ns-muted">{hint}</p>}</div>
}
function Choice({ label, value, options, onChange, disabled = false, hint }: { label: string; value: string; options: readonly { value: string; label: string }[]; onChange: (value: string) => void; disabled?: boolean; hint?: string }) {
  const id = useId()
  return <div className="ns-field"><Label htmlFor={id}>{label}</Label><Select value={value} onValueChange={onChange} disabled={disabled}><SelectTrigger id={id}><SelectValue /></SelectTrigger><SelectContent>{!options.some(option => option.value === value) && value && <SelectItem value={value}>{value}</SelectItem>}{options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent></Select>{hint && <p className="ns-muted">{hint}</p>}</div>
}

/**
 * One named grant selector for agent connector refs, deterministic steps and
 * read predicates. The server's available_operations is the only authority for
 * which grants may run an operation; the selector never guesses by provider.
 * A saved ID stays visible when it is missing or no longer authorized, so the
 * operator chooses the change instead of the UI selecting a sibling.
 */
function GrantSelect({ grants, operation, value, onChange, allowAny, disabled = false, active = true, label, ariaLabel }: {
  grants: readonly ConnectionView[]
  operation: string
  value: string | null
  onChange: (value: string | null) => void
  allowAny: boolean
  disabled?: boolean
  active?: boolean
  label: string
  ariaLabel?: string
}) {
  const { t } = useI18n()
  const id = useId()
  const compatible = grants.filter(grant => grant.available_operations.includes(operation))
  const selected = value ? grants.find(grant => grant.id === value) : undefined
  const missing = Boolean(value && !selected)
  const unauthorized = Boolean(selected && !compatible.some(grant => grant.id === selected.id))
  const selectValue = value ?? (allowAny ? "__any__" : "__none__")
  return <div className="ns-field">
    <Label htmlFor={id}>{label}</Label>
    <Select value={selectValue} disabled={disabled} onValueChange={next => {
      if (next === "__none__") return
      onChange(next === "__any__" ? null : next)
    }}>
      <SelectTrigger id={id} aria-label={ariaLabel ?? label}><SelectValue /></SelectTrigger>
      <SelectContent>
        {allowAny && <SelectItem value="__any__">{t("graphFields.grantAny")}</SelectItem>}
        {!allowAny && !value && <SelectItem value="__none__" disabled>{t("graphFields.grantChoose")}</SelectItem>}
        {value && missing && <SelectItem value={value}>{t("graphFields.grantUnavailable", { id: value })}</SelectItem>}
        {value && unauthorized && selected && <SelectItem value={value}>{t("graphFields.grantUnauthorized", { name: selected.name })}</SelectItem>}
        {compatible.map(grant => <SelectItem key={grant.id} value={grant.id}>{grant.name} · {connectionProviderLabel(grant.kind)}</SelectItem>)}
      </SelectContent>
    </Select>
    {active && missing && <p role="alert">{t("graphFields.grantUnavailable", { id: value ?? "" })}</p>}
    {active && unauthorized && selected && <p role="alert">{t("graphFields.grantUnauthorized", { name: selected.name })}</p>}
    {active && compatible.length === 0 && <p role="alert">{t("graphFields.grantNoAccount")} <a className="ns-link" href="#settings/connections">{t("settings.connections")}</a></p>}
    {active && !value && allowAny && compatible.length > 1 && <p role="alert">{t("graphFields.grantAmbiguous")}</p>}
    {active && !value && allowAny && compatible.length === 1 && <p className="ns-muted">{t("graphFields.grantOnly", { name: compatible[0].name })}</p>}
  </div>
}

type PendingChange = (key: string, fieldId: string, pending: boolean) => void
function usePendingField(report: PendingChange, fieldId: string) {
  const id = useId()
  useEffect(() => () => report(id, fieldId, false), [id, fieldId, report])
  return (pending: boolean) => report(id, fieldId, pending)
}

function CompoundValue({ value, onChange, report }: { value: unknown; onChange: (value: unknown) => void; report: PendingChange }) {
  const { t } = useI18n()
  const [text, setText] = useState(() => JSON.stringify(value, null, 2))
  const [error, setError] = useState<"invalid" | "precision" | null>(null)
  const id = useId()
  const setPending = usePendingField(report, id)
  return <div className="ns-field"><Label htmlFor={id}>{t("graphFields.compound")}</Label><Textarea id={id} maxLength={65536} value={text} onChange={event => {
    const text = event.target.value
    setText(text)
    try {
      const parsed: unknown = JSON.parse(text)
      const error = compoundLiteralError(parsed)
      setError(error)
      event.target.setCustomValidity(error === "precision" ? t("graphFields.preciseNumber") : error ? t("graphFields.invalidJson") : "")
      setPending(error !== null)
      if (!error) onChange(parsed)
    } catch { setError("invalid"); event.target.setCustomValidity(t("graphFields.invalidJson")); setPending(true) }
  }} />{error && <p role="alert">{t(error === "precision" ? "graphFields.preciseNumber" : "graphFields.invalidJson")}</p>}</div>
}

function BindingFields({ binding, nodes, onChange, report, pending, stringOnly = false }: { binding: Binding; nodes: Node[]; onChange: (value: Binding) => void; report: PendingChange; pending: boolean; stringOnly?: boolean }) {
  const { t } = useI18n()
  const literalType = binding.kind === "literal" ? binding.value === null ? "null" : typeof binding.value === "object" ? "compound" : typeof binding.value : "string"
  const source = binding.kind === "reference" ? nodes.find(item => item.id === binding.node_id) : undefined
  return <div className="agent-graph-binding">
    <Choice label={t("graphFields.binding")} value={binding.kind} disabled={pending} options={[{ value: "literal", label: t("graphFields.literal") }, { value: "reference", label: t("graphFields.reference") }, { value: "input", label: t("graphFields.context") }]} onChange={kind => {
      if (kind === "literal") onChange({ kind, value: "" })
      else if (kind === "input") onChange({ kind, key: "" })
      else if (kind === "reference") onChange({ kind, node_id: nodes[0]?.id ?? "", field: nodes[0]?.outputs[0] ?? "" })
    }} />
    {binding.kind === "input" && <><TextField label={t("graphFields.contextKey")} value={binding.key} maxLength={100} onChange={key => onChange({ ...binding, key })} /><p className="ns-muted">{t("graphFields.contextHelp")}</p></>}
    {binding.kind === "reference" && <>
      <Choice label={t("graphFields.refNode")} value={binding.node_id} options={nodes.map(item => ({ value: item.id, label: `${item.label} · ${item.id}` }))} onChange={node_id => onChange({ ...binding, node_id })} />
      <Choice label={t("graphFields.refOutput")} value={binding.field} options={(source?.outputs ?? []).filter(Boolean).map(value => ({ value, label: value }))} onChange={field => onChange({ ...binding, field })} />
      {(!source || !source.outputs.includes(binding.field)) && <p role="alert">{t("graphFields.missingReference", { name: `${binding.node_id}.${binding.field}` })}</p>}
    </>}
    {binding.kind === "literal" && <><Choice label={t("graphFields.valueType")} value={literalType} disabled={pending} options={[{ value: "string", label: t("graphFields.text") }, ...(!stringOnly ? [{ value: "number", label: t("graphFields.number") }, { value: "boolean", label: t("graphFields.boolean") }, { value: "null", label: t("graphFields.null") }, { value: "compound", label: t("graphFields.compound") }] : [])]} onChange={type => onChange({ ...binding, value: type === "string" ? "" : type === "number" ? 0 : type === "boolean" ? false : type === "null" ? null : {} })} />
      {literalType === "string" && <TextField label={t("graphFields.value")} value={typeof binding.value === "string" ? binding.value : ""} maxLength={65536} onChange={value => onChange({ ...binding, value })} />}
      {literalType === "number" && typeof binding.value === "number" && <LiteralNumber value={binding.value} report={report} onChange={value => onChange({ ...binding, value })} />}
      {literalType === "boolean" && <Choice label={t("graphFields.value")} value={String(binding.value)} options={[{ value: "true", label: "true" }, { value: "false", label: "false" }]} onChange={value => onChange({ ...binding, value: value === "true" })} />}
      {literalType === "compound" && <CompoundValue value={binding.value} report={report} onChange={value => onChange({ ...binding, value })} />}
    </>}
  </div>
}

function LiteralNumber({ value, onChange, report }: { value: number; onChange: (value: number) => void; report: PendingChange }) {
  const { t } = useI18n()
  const [text, setText] = useState(String(value))
  const [error, setError] = useState<"invalid" | "precision" | null>(null)
  const id = useId()
  const setPending = usePendingField(report, id)
  return <div className="ns-field"><Label htmlFor={id}>{t("graphFields.value")}</Label><Input id={id} type="text" inputMode="decimal" value={text} onChange={event => {
    setText(event.target.value)
    const { value, error } = parseGraphNumber(event.target.value)
    setError(error)
    event.target.setCustomValidity(error === "precision" ? t("graphFields.preciseNumber") : error ? t("graphFields.numberInvalid") : "")
    setPending(error !== null)
    if (value !== null) onChange(value)
  }} />{error && <p role="alert">{t(error === "precision" ? "graphFields.preciseNumber" : "graphFields.numberInvalid")}</p>}</div>
}

function Mapping({ label, value, outcomes, onChange, optional = false, hint }: { label: string; value: string | null; outcomes: string[]; onChange: (value: string | null) => void; optional?: boolean; hint?: string }) {
  const { t } = useI18n()
  return <Choice label={label} value={value ?? "__none__"} hint={hint} options={[
    ...(optional ? [{ value: "__none__", label: t("graphFields.none") }] : []),
    ...outcomes.filter(Boolean).map(value => ({ value, label: value })),
  ]} onChange={value => onChange(value === "__none__" ? null : value)} />
}

export function GraphNodeFields({ node, nodes, graphLimits, models, tools, grants, onChange, onPendingChange }: {
  node: Node
  nodes: Node[]
  graphLimits: GraphLimitsOutput
  models: readonly ModelDescriptor[]
  tools: readonly Tool[]
  grants: readonly ConnectionView[]
  onChange: (node: Node) => void
  /** Reports pending fields with the one control the operator has to finish. */
  onPendingChange?: (pending: boolean, fieldId: string | null) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const pendingFields = useRef<ReadonlyMap<string, string>>(new Map())
  const pendingCallback = useRef(onPendingChange)
  pendingCallback.current = onPendingChange
  const reported = useRef<string | null | undefined>(undefined)
  const [pending, setPending] = useState(false)
  const reportPending = useCallback<PendingChange>((key, fieldId, value) => {
    pendingFields.current = updatePendingFields(pendingFields.current, key, fieldId, value)
    const remaining = [...pendingFields.current.values()]
    const last = remaining.at(-1) ?? null
    // The notice route points at a control that is still unfinished.
    if (reported.current === last) return
    reported.current = last
    setPending(remaining.length > 0)
    pendingCallback.current?.(remaining.length > 0, last)
  }, [])
  const rowIds = useRef(new Map<string, number>())
  const nextRowId = useRef(0)
  useEffect(() => () => { if (pendingFields.current.size) pendingCallback.current?.(false, null) }, [])
  if (node.kind === "subworkflow") return <div className="agent-graph-node-fields"><p role="status">{t("graphFields.subworkflow")}</p><TextField label={t("graphFields.id")} value={node.id} readOnly /><TextField label={t("graphFields.name")} value={node.label} readOnly /><TextField label={t("graphFields.childGraph")} value={node.graph_id} readOnly /><TextField label={t("graphFields.childRevision")} value={node.revision === null ? t("graphFields.none") : String(node.revision)} readOnly /></div>
  const usedTools = node.kind === "agent" ? node.tools : []
  const allTools = graphToolRows(tools, usedTools)
  const changeInputs = (inputs: Node["inputs"]) => onChange({ ...node, inputs })
  const availableNodes = nodes.filter(item => item.id !== node.id)
  const operations = tools.filter(tool => tool.kind === "connector").map(tool => ({ value: tool.operation, label: tool.operation }))
  return <div className="agent-graph-node-fields">
    <TextField label={t("graphFields.name")} value={node.label} maxLength={200} onChange={label => onChange({ ...node, label })} />
    {node.kind === "agent" && <>
      <ModelSelectionControl models={models} value={node.selection} onChange={selection => onChange({ ...node, selection: { ...node.selection, ...selection, effort: selection.effort ?? null } })} />
      <div className="ns-field"><Label htmlFor={`${id}-instructions`}>{t("editor.agentTask")}</Label>
        <Textarea id={`${id}-instructions`} aria-describedby={`${id}-instructions-help`} value={node.instructions} maxLength={32768} rows={4} onChange={event => onChange({ ...node, instructions: event.target.value })} />
        <p id={`${id}-instructions-help`} className="ns-field-hint">{t("editor.agentTaskHelp")}</p>
      </div>
      <section className="agent-graph-tools"><h3>{t("graphFields.tools")}</h3>
        <label className="agent-graph-check"><Checkbox checked={node.connector_tools_default === true} onCheckedChange={value => onChange(setConnectorToolsDefault(node, value === true))} /><span>{t("graphFields.allConnectorTools")}</span></label>
        <p className="ns-muted">{t("graphFields.allConnectorToolsHelp")}</p>
        {node.connector_tools_default === true && <p className="ns-muted">{t("graphFields.connectorToolsLocked")}</p>}
        <div className="agent-graph-tool-list">{allTools.map(tool => {
        const key = toolKey(tool)
        const checked = node.tools.some(item => toolKey(item) === key)
        const unavailable = tool.kind === "connector"
          ? !tools.some(item => item.kind === "connector" && item.operation === tool.operation)
          : !tools.some(item => toolKey(item) === key)
        const grantedByDefault = node.connector_tools_default === true && tool.kind === "connector"
        return <div className="agent-graph-tool" key={key}>
          <label className="agent-graph-check"><Checkbox checked={grantedByDefault || checked} disabled={grantedByDefault} onCheckedChange={value => onChange(toggleNodeTool(node, tool, value === true))} /><span>{unavailable ? t("graphFields.toolUnavailable", { name: displayTool(tool) }) : displayTool(tool)}</span></label>
          {tool.kind === "connector" && <GrantSelect grants={grants} operation={tool.operation} value={tool.grant_id ?? null}
            onChange={grant_id => onChange(setNodeToolGrant(node, tool, grant_id))} allowAny disabled={grantedByDefault || !checked} active={checked && !unavailable}
            label={t("graphFields.grantAccount")} ariaLabel={`${t("graphFields.grantAccount")} · ${tool.operation}`} />}
        </div>
      })}</div></section>
    </>}
    {node.kind === "deterministic" && <>
      <Choice label={t("graphFields.operation")} value={node.operation} options={operations} onChange={operation => onChange({ ...node, operation })} /><p className="ns-muted">{t("graphFields.operationHelp")}</p>
      <GrantSelect grants={grants} operation={node.operation} value={node.grant_id || null}
        onChange={grant_id => { if (grant_id) onChange({ ...node, grant_id }) }} allowAny={false}
        label={t("graphFields.grantAccount")} ariaLabel={`${t("graphFields.grantAccount")} · ${node.operation}`} />
      <Mapping label={t("graphFields.success")} value={node.success_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, success_outcome: value }) }} />
      <Mapping label={t("graphFields.error")} value={node.error_outcome} outcomes={node.outcomes} optional onChange={error_outcome => onChange({ ...node, error_outcome })} />
    </>}
    {node.kind === "workspace" && <>
      <p>{t("graphFields.remoteOff")}</p>
      <div className="agent-graph-form-grid">
        <TextField label={t("graphFields.runner")} value={node.workspace.runner_id} onChange={runner_id => onChange({ ...node, workspace: { ...node.workspace, runner_id } })} />
        <TextField label={t("graphFields.storage")} value={node.workspace.storage_id} onChange={storage_id => onChange({ ...node, workspace: { ...node.workspace, storage_id } })} />
        <TextField label={t("graphFields.image")} value={node.workspace.image} onChange={image => onChange({ ...node, workspace: { ...node.workspace, image } })} />
        <TextField label={t("graphFields.sourceSha")} value={node.workspace.source_sha} onChange={source_sha => onChange({ ...node, workspace: { ...node.workspace, source_sha } })} />
        <TextField label={t("graphFields.helpersSha")} value={node.workspace.helpers_sha256} onChange={helpers_sha256 => onChange({ ...node, workspace: { ...node.workspace, helpers_sha256 } })} />
        <TextField label={t("graphFields.actor")} value={node.workspace.scope.actor_id} onChange={actor_id => onChange({ ...node, workspace: { ...node.workspace, scope: { ...node.workspace.scope, actor_id } } })} />
        <TextField label={t("graphFields.workspace")} value={node.workspace.scope.workspace_key} onChange={workspace_key => onChange({ ...node, workspace: { ...node.workspace, scope: { ...node.workspace.scope, workspace_key } } })} />
      </div>
      {node.command.argv.map((arg, index) => <div className="agent-graph-output-row" key={index}><div className="ns-field"><Label htmlFor={`${id}-arg-${index}`}>{t("graphFields.argument", { number: index + 1 })}</Label><Textarea id={`${id}-arg-${index}`} value={arg} maxLength={4096} required onChange={event => onChange({ ...node, command: { ...node.command, argv: node.command.argv.map((value, i) => i === index ? event.target.value : value) } })} /></div><Button type="button" variant="outline" disabled={node.command.argv.length <= 1} onClick={() => onChange({ ...node, command: { ...node.command, argv: node.command.argv.filter((_, i) => i !== index) } })}>{t("graphFields.remove")}</Button></div>)}
      <Button type="button" variant="outline" disabled={node.command.argv.length >= 128} onClick={() => onChange({ ...node, command: { ...node.command, argv: [...node.command.argv, ""] } })}>{t("graphFields.addArgument")}</Button>
      <TextField label={t("graphFields.cwd")} value={node.command.cwd} maxLength={1024} onChange={cwd => onChange({ ...node, command: { ...node.command, cwd } })} />
      <NumberField label={t("graphFields.timeout")} value={node.command.timeout_seconds} max={900} hint={t("graphFields.timeoutHelp")} onChange={timeout_seconds => onChange({ ...node, command: { ...node.command, timeout_seconds } })} />
      <NumberField label={t("graphFields.outputBytes")} value={node.command.max_output_bytes} max={65536} onChange={max_output_bytes => onChange({ ...node, command: { ...node.command, max_output_bytes } })} />
      <Mapping label={t("graphFields.success")} value={node.success_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, success_outcome: value }) }} />
      <Mapping label={t("graphFields.failure")} value={node.failure_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, failure_outcome: value }) }} />
      <Mapping label={t("graphFields.timeoutOutcome")} hint={t("graphFields.timeoutOutcomeHelp")} value={node.timeout_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, timeout_outcome: value }) }} />
      <Mapping label={t("graphFields.outputLimit")} value={node.output_limit_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, output_limit_outcome: value }) }} />
    </>}
    {node.kind === "condition" && <>
      <TextField label={t("graphFields.predicate")} value={node.predicate} maxLength={1000} onChange={predicate => onChange({ ...node, predicate })} />
      <p className="ns-muted">{t("graphFields.predicateHelp")} {t("graphFields.conditionContext", { names: Object.keys(node.inputs).join(", ") || t("graphFields.none") })}</p>
      <Mapping label={t("graphFields.true")} value={node.true_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, true_outcome: value }) }} />
      <Mapping label={t("graphFields.false")} value={node.false_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, false_outcome: value }) }} />
      <Mapping label={t("graphFields.missing")} value={node.missing_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, missing_outcome: value }) }} />
      <Mapping label={t("graphFields.error")} value={node.error_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, error_outcome: value }) }} />
    </>}
    {node.kind === "wait" && <WaitFields node={node} operations={operations} grants={grants} onChange={onChange} />}
    <details className="agent-graph-panel agent-graph-disclosure agent-graph-step-details">
      <summary>{t("editor.stepDetails")}</summary>
      <div className="agent-graph-panel-body">
        <TextField label={t("graphFields.id")} value={node.id} readOnly />
        <section className="agent-graph-node-fields"><h3>{t("graphFields.inputs")}</h3><p className="ns-muted">{t("graphFields.unsupported")}</p>
          {Object.entries(node.inputs).map(([name, binding]) => {
            const rowKey = `${node.id}:${name}`
            if (!rowIds.current.has(rowKey)) rowIds.current.set(rowKey, nextRowId.current++)
            return <div className="agent-graph-binding-row" key={rowIds.current.get(rowKey)}>
              <RenameInput name={name} report={reportPending} readOnly={node.kind === "workspace"} existing={Object.keys(node.inputs)} onRename={next => {
                const rowId = rowIds.current.get(rowKey)
                if (rowId !== undefined) rowIds.current.set(`${node.id}:${next}`, rowId)
                rowIds.current.delete(rowKey)
                changeInputs(renameGraphInput(node.inputs, name, next))
              }} />
              <BindingFields binding={binding} nodes={availableNodes} report={reportPending} pending={pending} stringOnly={node.kind === "workspace"} onChange={value => changeInputs({ ...node.inputs, [name]: value })} />
              <Button type="button" variant="outline" onClick={() => { const inputs = { ...node.inputs }; delete inputs[name]; rowIds.current.delete(rowKey); changeInputs(inputs) }}>{t("graphFields.remove")}</Button>
            </div>
          })}
          <Button type="button" variant="outline" disabled={node.kind === "workspace" && Object.keys(node.inputs).length > 0} onClick={() => {
            let name = node.kind === "workspace" ? "stdin" : "input"
            let n = 2
            while (Object.hasOwn(node.inputs, name)) name = `input${n++}`
            changeInputs({ ...node.inputs, [name]: { kind: "literal", value: "" } })
          }}>{t("graphFields.addInput")}</Button>
        </section>
        <section className="agent-graph-node-fields"><h3>{t("graphFields.outputs")}</h3>{node.outputs.map((output, index) => <div className="agent-graph-output-row" key={index}><TextField label={t("graphFields.output")} value={output} maxLength={100} onChange={value => onChange({ ...node, outputs: node.outputs.map((item, i) => i === index ? value : item) })} /><Button type="button" variant="outline" onClick={() => onChange({ ...node, outputs: node.outputs.filter((_, i) => i !== index) })}>{t("graphFields.remove")}</Button></div>)}
          <Button type="button" variant="outline" disabled={node.outputs.length >= 64} onClick={() => onChange({ ...node, outputs: [...node.outputs, ""] })}>{t("graphFields.addOutput")}</Button></section>
        <section className="agent-graph-node-fields"><h3>{t("graphFields.limits")}</h3><div className="agent-graph-form-grid">{(["visits", "inference_requests", "deadline_seconds"] as const).map(key => <div key={key}><NumberField label={key === "visits" ? t("graphFields.visits") : key === "inference_requests" ? t("graphFields.inference") : t("graphFields.deadline")} value={node.limits[key]} min={key === "inference_requests" ? 0 : 1} max={Math.min(graphLimits[key], key === "visits" ? 256 : key === "inference_requests" ? 1024 : 86400)} onChange={value => onChange({ ...node, limits: { ...node.limits, [key]: value } })} /><small>{t("graphFields.graphBound", { value: graphLimits[key] })}</small></div>)}</div></section>
      </div>
    </details>
  </div>
}

function RenameInput({ name, existing, onRename, readOnly, report }: { name: string; existing: string[]; onRename: (name: string) => void; readOnly: boolean; report: PendingChange }) {
  const { t } = useI18n()
  const id = useId()
  const [value, setValue] = useState(name)
  const input = useRef<HTMLInputElement>(null)
  const setPending = usePendingField(report, id)
  const valid = value.length > 0 && (value === name || !existing.includes(value))
  const changed = value !== name
  return <div className="ns-field"><Label htmlFor={id}>{t("graphFields.inputName")}</Label><Input id={id} value={value} maxLength={100} required readOnly={readOnly} onChange={event => {
    const next = event.target.value
    setValue(next)
    const changed = next !== name
    event.target.setCustomValidity(changed ? (next && !existing.includes(next) ? t("graphFields.applyNameFirst") : t("graphFields.invalidName")) : "")
    setPending(changed)
  }} ref={input} onKeyDown={event => { if (event.key === "Enter" && changed) event.preventDefault() }} />
    {!readOnly && <Button type="button" variant="outline" disabled={!changed || !valid} onClick={() => {
      input.current?.setCustomValidity("")
      setPending(false)
      onRename(value)
    }}>{t("graphFields.applyName")}</Button>}
  </div>
}

function WaitFields({ node, onChange, operations, grants }: { node: Extract<Node, { kind: "wait" }>; onChange: (node: Node) => void; operations: readonly { value: string; label: string }[]; grants: readonly ConnectionView[] }) {
  const { t } = useI18n()
  const wait = node.wait
  const externalIssues = wait.kind === "external_event" ? externalEventWaitIssues(wait) : []
  const externalIssueLabels = {
    provider: t("graphFields.eventProvider"), event: t("graphFields.eventType"), resource: t("graphFields.eventResource"),
  }
  return <>
    <Choice label={t("graphFields.waitKind")} value={wait.kind} options={[
      { value: "timer", label: t("graphFields.timer") }, { value: "read_predicate", label: t("graphFields.readPredicate") },
      { value: "question", label: t("graphFields.question") }, { value: "approval", label: t("graphFields.approval") },
      { value: "external_event", label: t("graphFields.externalEvent") },
    ]} onChange={kind => {
      if (kind === "timer") onChange({ ...node, wait: { kind, duration_seconds: 1 } })
      else if (kind === "read_predicate") onChange({ ...node, wait: { kind, operation: "", grant_id: "", predicate: "", interval_seconds: 1, max_attempts: 1 } })
      else if (kind === "question") onChange({ ...node, wait: { kind, question: "" } })
      else if (kind === "approval") onChange({ ...node, wait: { kind, message: "" } })
      else if (kind === "external_event") onChange({ ...node, wait: externalEventWaitDraft() })
    }} />
    {wait.kind === "timer" && <NumberField label={t("graphFields.duration")} value={wait.duration_seconds} max={86400} onChange={duration_seconds => onChange({ ...node, wait: { ...wait, duration_seconds } })} />}
    {wait.kind === "read_predicate" && <>
      <Choice label={t("graphFields.operation")} value={wait.operation} options={operations} onChange={operation => onChange({ ...node, wait: { ...wait, operation } })} /><p className="ns-muted">{t("graphFields.readOperationHelp")}</p>
      <GrantSelect grants={grants} operation={wait.operation} value={wait.grant_id || null}
        onChange={grant_id => { if (grant_id) onChange({ ...node, wait: { ...wait, grant_id } }) }} allowAny={false}
        label={t("graphFields.grantAccount")} ariaLabel={`${t("graphFields.grantAccount")} · ${wait.operation}`} />
      <TextField label={t("graphFields.predicate")} value={wait.predicate} maxLength={1000} onChange={predicate => onChange({ ...node, wait: { ...wait, predicate } })} />
      <p className="ns-muted">{t("graphFields.predicateHelp")} {t("graphFields.waitContext")}</p>
      <NumberField label={t("graphFields.interval")} value={wait.interval_seconds} max={3600} onChange={interval_seconds => onChange({ ...node, wait: { ...wait, interval_seconds } })} />
      <NumberField label={t("graphFields.attempts")} value={wait.max_attempts} max={256} onChange={max_attempts => onChange({ ...node, wait: { ...wait, max_attempts } })} />
    </>}
    {wait.kind === "question" && <TextField label={t("graphFields.question")} value={wait.question} maxLength={500} onChange={question => onChange({ ...node, wait: { ...wait, question } })} />}
    {wait.kind === "approval" && <TextField label={t("graphFields.message")} value={wait.message} maxLength={4000} onChange={message => onChange({ ...node, wait: { ...wait, message } })} />}
    {wait.kind === "external_event" && <>
      <TextField label={t("graphFields.eventProvider")} value={wait.trigger.provider} required maxLength={40} onChange={provider => onChange({ ...node, wait: { ...wait, trigger: { ...wait.trigger, provider: provider as typeof wait.trigger.provider } } })} />
      <p className="ns-muted">{t("graphFields.eventProviderHelp")}</p>
      <TextField label={t("graphFields.eventType")} value={wait.trigger.event} required maxLength={80} onChange={event => onChange({ ...node, wait: { ...wait, trigger: { ...wait.trigger, event } } })} />
      <TextField label={t("graphFields.eventResource")} value={wait.resource} required maxLength={200} onChange={resource => onChange({ ...node, wait: { ...wait, resource } })} />
      <p className="ns-muted">{t("graphFields.eventResourceHelp")}</p>
      <TextField label={t("graphFields.eventVersion")} value={wait.version} maxLength={80} onChange={version => onChange({ ...node, wait: { ...wait, version } })} />
      <p className="ns-muted">{t("graphFields.eventVersionHelp")}</p>
      <label className="agent-graph-check"><Checkbox checked={wait.include_body} onCheckedChange={value => onChange({ ...node, wait: { ...wait, include_body: value === true } })} /><span>{t("graphFields.eventIncludeBody")}<small>{t("graphFields.eventIncludeBodyHelp")}</small></span></label>
      <NumberField label={t("graphFields.eventMaxCycles")} value={wait.max_cycles} max={256} onChange={max_cycles => onChange({ ...node, wait: { ...wait, max_cycles } })} />
      <p className="ns-muted">{t("graphFields.eventMaxCyclesHelp")}</p>
      {externalIssues.length > 0 && <p role="alert">{t("graphFields.eventWaitIncomplete", {
        fields: externalIssues.map(field => externalIssueLabels[field]).join(", "),
      })}</p>}
    </>}
    <TextField label={t("graphFields.reason")} value={node.reason} maxLength={500} onChange={reason => onChange({ ...node, reason })} />
    <NumberField label={t("graphFields.timeout")} value={node.timeout_seconds} max={86400} hint={t("graphFields.timeoutHelp")} onChange={timeout_seconds => onChange({ ...node, timeout_seconds })} />
    <Mapping label={t("graphFields.satisfied")} value={node.satisfied_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, satisfied_outcome: value }) }} />
    <Mapping label={t("graphFields.timeoutOutcome")} hint={t("graphFields.timeoutOutcomeHelp")} value={node.timeout_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, timeout_outcome: value }) }} />
    <Mapping label={t("graphFields.unavailable")} value={node.unavailable_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, unavailable_outcome: value }) }} />
  </>
}
