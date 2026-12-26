import React, { useEffect, useId, useLayoutEffect, useRef, useState } from "react"
import { ChevronDown, Pencil, Plus } from "lucide-react"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Button, Checkbox, Input, Textarea } from "@/components/ui"
import type { AgentGraphDefinitionOutput, AgentNodeOutput, ConnectionView, GraphLimitsOutput, GraphPublication, ModelDescriptor } from "./generated/api"
import { FallbackModelControl, ModelSelectionControl } from "./model-selection"
import { useI18n } from "./i18n"
import { ProductListSearch, useListSearch } from "./product-list"
import type { useMcpCatalogs } from "./agent-graph-retry"
import { connectionCaption, connectionProviderLabel } from "./connection-instances"
import { compoundLiteralError, connectorInstances, declaredTerminalMap, deliveryDraftValue, eligibleDeliveryRevision, embeddedDeliveryDraftValue, exclusiveReferenceOptions, graphToolLabel, graphToolRows, newExclusiveSources, parseGraphNumber, renameGraphInput, setAgentPrimarySelection, setConnectorSelection, setNodeToolGrant, setSubworkflowMaxAttempts, setSubworkflowTerminalRework, toggleConnectorRow, toggleNodeTool, toolRefKey } from "./agent-graph-fields-model"
import { authoredParameters, type GraphParameter } from "./agent-graph-parameters-model"
import { setGateDeciders, setGateSubject } from "./agent-graph-node-wiring-model"
import { exclusiveBindingFieldId, externalEventWaitDraft, externalEventWaitIssues, waitReasonFieldId } from "./agent-graph-editor-state"
import { usePendingField, usePendingFieldReport, type PendingChange } from "./agent-graph-pending-fields"
import { ConnectorRetryEditor } from "./agent-graph-connector-retry"
import { GraphNumberField } from "./graph-number-field"
import { NodeDataPanel, OutcomeDestination } from "./agent-graph-node-wiring"
import { GateRules } from "./agent-graph-decision"
import { Choice } from "./agent-graph-choice"
import { defaultEvent, externalWaitChoices, graphEvent, type GraphEventChoices } from "./agent-graph-inputs-model"
import { automationSourceLabel } from "./automation-helpers.js"
import { isAutomationProvider } from "./product-automation-data"
import { EventFields } from "./automation-trigger-fields"
import { ConditionFields } from "./agent-graph-condition"
import { conditionName, readRule, renameConditionInput } from "./agent-graph-condition-model"
import { ExternalDecisionFields } from "./goal-policy-fields"
export { createGraphNode, supportedGraphNodeKinds } from "./agent-graph-fields-model"

type Node = AgentGraphDefinitionOutput["nodes"][number]
type Agent = Extract<Node, { kind: "agent" }>
type EvidenceGate = Extract<Node, { kind: "evidence_gate" }>
type Tool = AgentNodeOutput["tools"][number]
type ConnectorTool = Extract<Tool, { kind: "connector" }>
type Binding = Node["inputs"][string]

function TextField({ id: givenId, label, value, onChange, maxLength, readOnly = false, required = false }: { id?: string; label: string; value: string; onChange?: (value: string) => void; maxLength?: number; readOnly?: boolean; required?: boolean }) {
  const generatedId = useId()
  const id = givenId ?? generatedId
  return <div className="ns-field"><Label htmlFor={id}><span>{label}{required && <span className="ns-required" aria-hidden="true"> *</span>}</span></Label><Input id={id} value={value} readOnly={readOnly} required={required} maxLength={maxLength} onChange={event => onChange?.(event.target.value)} /></div>
}

/**
 * One named grant selector for agent connector refs, deterministic steps and
 * read predicates. The server's available_operations is the only authority for
 * which grants may run an operation; the selector never guesses by provider.
 * A saved ID stays visible when it is missing or no longer authorized, so the
 * operator chooses the change instead of the UI selecting a sibling.
 */
function GrantSelect({ grants, operation, value, onChange, allowAny, disabled = false, active = true, label, ariaLabel, triggerRef, onCloseAutoFocus }: {
  grants: readonly ConnectionView[]
  operation: string
  value: string | null
  onChange: (value: string | null) => void
  allowAny: boolean
  disabled?: boolean
  active?: boolean
  label: string
  ariaLabel?: string
  triggerRef?: React.Ref<HTMLButtonElement>
  onCloseAutoFocus?: React.ComponentProps<typeof SelectContent>["onCloseAutoFocus"]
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
      <SelectTrigger ref={triggerRef} id={id} aria-label={ariaLabel ?? label}><SelectValue /></SelectTrigger>
      <SelectContent onCloseAutoFocus={onCloseAutoFocus}>
        {allowAny && <SelectItem value="__any__">{t("graphFields.grantAny")}</SelectItem>}
        {!allowAny && !value && <SelectItem value="__none__" disabled>{t("graphFields.grantChoose")}</SelectItem>}
        {value && missing && <SelectItem value={value}>{t("graphFields.grantUnavailable", { id: value })}</SelectItem>}
        {value && unauthorized && selected && <SelectItem value={value}>{t("graphFields.grantUnauthorized", { name: selected.name })}</SelectItem>}
        {compatible.map(grant => <SelectItem key={grant.id} value={grant.id}>
          {connectionCaption(grant.name, grant.kind)}{grant.read_only ? ` · ${t("settings.readOnly")}` : ""}
        </SelectItem>)}
      </SelectContent>
    </Select>
    {active && missing && <p role="alert">{t("graphFields.grantUnavailable", { id: value ?? "" })}</p>}
    {active && unauthorized && selected && <p role="alert">{t("graphFields.grantUnauthorized", { name: selected.name })}</p>}
    {active && compatible.length === 0 && <p role="alert">{t("graphFields.grantNoAccount")} <a className="ns-link" href="#settings/connections">{t("settings.connections")}</a></p>}
    {active && !value && allowAny && compatible.length > 1 && <p role="alert">{t("graphFields.grantAmbiguous")}</p>}
    {active && !value && allowAny && compatible.length === 1 && <p className="ns-muted">{t("graphFields.grantOnly", { name: compatible[0].name })}</p>}
  </div>
}

function TriStateCheckbox({ checked, mixed, disabled = false, label, onChange }: {
  checked: boolean; mixed: boolean; disabled?: boolean; label: string; onChange: (checked: boolean) => void
}) {
  const ref = useRef<HTMLInputElement>(null)
  useEffect(() => { if (ref.current) ref.current.indeterminate = mixed }, [mixed])
  return <Checkbox ref={ref} checked={checked} disabled={disabled} aria-label={label} title={label} onChange={event => onChange(event.target.checked)} />
}

/** The instance heading already names the provider; tool rows keep only the operation. */
function shortToolLabel(tool: Tool, kind: string): string {
  const full = graphToolLabel(tool)
  const prefix = `${connectionProviderLabel(kind)} · `
  return full.startsWith(prefix) && full.length > prefix.length ? full.slice(prefix.length) : full
}

function DeliveryFields({ gate, definition, grants, publications, onChange, report }: {
  gate: EvidenceGate; definition: AgentGraphDefinitionOutput; grants: readonly ConnectionView[]
  publications: readonly GraphPublication[]; onChange: (gate: EvidenceGate) => void; report: PendingChange
}) {
  const { t } = useI18n(), id = useId()
  const setPending = usePendingField(report, id)
  const embedded = Boolean(definition.executor)
  const [draft, setDraft] = useState(() => ({
    enabled: Boolean(gate.delivery), artifact: gate.delivery?.artifact_id ?? "",
    process: embedded ? "" : gate.delivery ? `${gate.delivery.process_id}:${gate.delivery.follow_latest ? publications.find(item => item.graph.id === gate.delivery?.process_id)?.graph.revision ?? 1 : gate.delivery.process_revision}` : "",
    followLatest: gate.delivery?.follow_latest ?? false,
    grant: gate.delivery?.grant_id ?? "", project: gate.delivery?.project_id ?? "",
    ref: gate.delivery?.target_ref ?? "", deadline: gate.delivery?.deadline ?? "",
    externalMarker: gate.delivery?.external_decision.marker ?? "taskonaut-decision",
    externalApprovers: gate.delivery?.external_decision.approvers.map(item => `${item.user_id} ${item.username}`).join("\n") ?? "",
  }))
  const eligibleGrants = grants.filter(grant => grant.source === "product" && grant.kind === "gitlab" && grant.enabled && !grant.read_only
    && grant.available_operations.includes("gitlab_create_commit") && grant.available_operations.includes("gitlab_create_merge_request"))
  const eligible = publications.filter(item => eligibleDeliveryRevision(item, draft.grant))
  const terminalEdges = definition.edges.filter(edge => edge.source_node_id === gate.id && edge.on_outcome === gate.success_outcome)
  const terminal = terminalEdges.length === 1 && terminalEdges[0].target_node_id === null
  const artifacts = definition.artifact_outputs.filter(item => item.type === "text" && gate.subject.includes(item.id))
  function valueOf(next: typeof draft): NonNullable<EvidenceGate["delivery"]> | null {
    if (embedded) return embeddedDeliveryDraftValue(next, terminal, artifacts.map(item => item.id), eligibleGrants.map(item => item.id), definition, Date.now())
    return deliveryDraftValue(next, terminal, artifacts.map(item => item.id), eligibleGrants.map(item => item.id), publications, Date.now())
  }
  useEffect(() => {
    setPending(draft.enabled && valueOf(draft) === null)
  })
  function change(patch: Partial<typeof draft>) {
    const next = { ...draft, ...patch }
    setDraft(next)
    const value = valueOf(next)
    setPending(next.enabled && value === null)
    if (!next.enabled || value) {
      const rework = !next.enabled && gate.rework?.return_process
        ? { ...gate.rework, return_process: null }
        : gate.rework
      onChange({ ...gate, delivery: value ?? undefined, rework })
    }
  }
  return <section className="agent-graph-node-fields">
    <h3>{t("graphFields.deliveryTitle")}</h3>
    <label className="agent-graph-check"><Checkbox id={id} checked={draft.enabled} onChange={event => change({ enabled: event.target.checked })} /><span>{t("graphFields.deliveryEnable")}</span></label>
    <p className="ns-muted">{t(embedded ? "graphFields.deliveryEmbeddedHint" : "graphFields.deliveryHint")}</p>
    {draft.enabled && <>
      {!terminal && <p role="alert">{t("graphFields.deliveryTerminal")}</p>}
      <Choice label={t("graphFields.deliveryArtifact")} value={draft.artifact} options={artifacts.map(item => ({ value: item.id, label: `${item.name} · ${item.id}` }))} onChange={artifact => change({ artifact })} hint={artifacts.length ? undefined : t("graphFields.deliveryNoArtifact")} />
      <GrantSelect grants={eligibleGrants} operation="gitlab_create_commit" value={draft.grant || null} allowAny={false} label={t("graphFields.deliveryGrant")} onChange={grant => change({ grant: grant ?? "", process: "" })} />
      {embedded ? <p className="ns-muted">{t("graphFields.deliveryEmbeddedProcess")}</p> : <>
        <Choice label={t("graphFields.deliveryProcess")} value={draft.process} options={eligible.map(item => ({ value: `${item.graph.id}:${item.graph.revision}`, label: `${item.definition.name} · ${item.graph.revision}` }))} onChange={process => change({ process })} hint={eligible.length ? undefined : t("graphFields.deliveryNoProcess")} />
        <label className="agent-graph-check"><Checkbox checked={draft.followLatest} onChange={event => change({ followLatest: event.target.checked })} />{t("editor.followLatest")}</label>
        <TextField label={t("graphFields.deliveryProject")} value={draft.project} onChange={project => change({ project })} required />
        <TextField label={t("graphFields.deliveryRef")} value={draft.ref} onChange={ref => change({ ref })} required />
      </>}
      <TextField label={t("graphFields.deliveryDeadline")} value={draft.deadline} onChange={deadline => change({ deadline })} required />
      <ExternalDecisionFields marker={draft.externalMarker} approvers={draft.externalApprovers}
        onMarkerChange={externalMarker => change({ externalMarker })} onApproversChange={externalApprovers => change({ externalApprovers })} />
      {valueOf(draft) === null && <p role="status">{t("graphFields.deliveryIncomplete")}</p>}
    </>}
  </section>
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

export function BindingFields({ binding, nodes, exclusiveNodes, parameters, onChange, report, pending, stringOnly = false, exclusiveAllowed, fieldId }: { binding: Binding; nodes: Node[]; exclusiveNodes: Node[]; parameters: readonly GraphParameter[]; onChange: (value: Binding) => void; report: PendingChange; pending: boolean; stringOnly?: boolean; exclusiveAllowed: boolean; fieldId?: string }) {
  const { t } = useI18n()
  const rows = useRef<HTMLDivElement>(null)
  const focusRow = useRef<number | null>(null)
  useLayoutEffect(() => {
    if (focusRow.current === null) return
    rows.current?.querySelectorAll<HTMLDivElement>("[data-exclusive-source]")[focusRow.current]?.querySelector<HTMLButtonElement>("button:not(:disabled)")?.focus()
    focusRow.current = null
  }, [binding])
  const literalType = binding.kind === "literal" ? binding.value === null ? "null" : typeof binding.value === "object" ? "compound" : typeof binding.value : "string"
  const source = binding.kind === "reference" ? nodes.find(item => item.id === binding.node_id) : undefined
  const parameter = binding.kind === "input" ? parameters.find(item => item.key === binding.key) : undefined
  const parameterUsable = parameter !== undefined && (!stringOnly || parameter.type === "string")
  const parameterOptions = (stringOnly ? parameters.filter(item => item.type === "string") : parameters)
    .map(item => ({ value: item.key, label: `${item.label} · ${item.key}` }))
  return <div className="agent-graph-binding">
    <Choice id={fieldId} label={t("graphFields.binding")} value={parameterUsable ? "parameter" : binding.kind === "input" && binding.key === "prompt" ? "prompt" : binding.kind} disabled={pending} options={[
      { value: "literal", label: t("graphFields.literal") },
      ...(nodes.length || binding.kind === "reference" ? [{ value: "reference", label: t("graphFields.reference") }] : []),
      ...((exclusiveAllowed && (binding.kind === "reference" ? exclusiveNodes.some(item => item.id !== binding.node_id) : exclusiveNodes.length >= 2)) || binding.kind === "exclusive_reference" ? [{ value: "exclusive_reference", label: t("graphFields.exclusiveReference") }] : []),
      ...(parameterOptions.length ? [{ value: "parameter", label: t("parameters.binding") }] : []),
      { value: "prompt", label: t("task.prompt") },
      { value: "input", label: t("graphFields.context") },
    ]} onChange={kind => {
      if (kind === "literal") onChange({ kind, value: "" })
      else if (kind === "parameter") onChange({ kind: "input", key: parameterOptions[0]?.value ?? "" })
      else if (kind === "prompt") onChange({ kind: "input", key: "prompt" })
      else if (kind === "input") onChange({ kind, key: "" })
      else if (kind === "reference") onChange({ kind, node_id: nodes[0]?.id ?? "", field: nodes[0]?.outputs[0] ?? "" })
      else if (kind === "exclusive_reference") {
        onChange({ kind, sources: newExclusiveSources(binding, exclusiveNodes) })
      }
    }} />
    {binding.kind === "input" && parameterUsable && <>
      <Choice label={t("parameters.binding")} value={binding.key} options={parameterOptions} onChange={key => onChange({ ...binding, key })} />
      <p className="ns-muted">{t("parameters.bindingHelp")}</p>
    </>}
    {binding.kind === "input" && !parameterUsable && binding.key !== "prompt" && <>
      <TextField label={t("graphFields.contextKey")} value={binding.key} maxLength={100} onChange={key => onChange({ ...binding, key })} />
      {parameter && <p role="alert">{t("parameters.workspaceStringOnly")}</p>}
      <p className="ns-muted">{t("graphFields.contextHelp")}</p>
    </>
    }
    {binding.kind === "reference" && <>
      <Choice label={t("graphFields.refNode")} value={binding.node_id} options={nodes.map(item => ({ value: item.id, label: `${item.label} · ${item.id}` }))} onChange={node_id => onChange({ ...binding, node_id, field: nodes.find(item => item.id === node_id)?.outputs.find(Boolean) ?? "" })} />
      <Choice label={t("graphFields.refOutput")} value={binding.field} options={(source?.outputs ?? []).filter(Boolean).map(value => ({ value, label: value }))} onChange={field => onChange({ ...binding, field })} />
      {(!source || !source.outputs.includes(binding.field)) && <p role="alert">{t("graphFields.missingReference", { name: `${binding.node_id}.${binding.field}` })}</p>}
    </>}
    {binding.kind === "exclusive_reference" && <div ref={rows}>
      <p className="ns-muted">{t("graphFields.exclusiveHelp")}</p>
      {!exclusiveAllowed && <p role="alert">{t("graphFields.exclusiveUnsupported")}</p>}
      {(binding.sources.length < 2 || binding.sources.length > 8 || new Set(binding.sources.map(item => item.node_id)).size !== binding.sources.length) && <p role="alert">{t("graphFields.exclusiveCount")}</p>}
      {binding.sources.map((ref, index) => {
        const source = nodes.find(item => item.id === ref.node_id)
        const update = (patch: Partial<typeof ref>) => onChange({ ...binding, sources: binding.sources.map((item, i) => i === index ? { ...item, ...patch } : item) })
        return <div className="agent-graph-binding" data-exclusive-source key={index}>
          <Choice label={t("graphFields.refNode")} value={ref.node_id} disabled={pending || !exclusiveAllowed} options={exclusiveNodes.filter(item => item.id === ref.node_id || !binding.sources.some(other => other.node_id === item.id)).map(item => ({ value: item.id, label: `${item.label} · ${item.id}` }))} onChange={node_id => update({ node_id, field: exclusiveNodes.find(item => item.id === node_id)?.outputs.find(Boolean) ?? "" })} />
          <Choice label={t("graphFields.refOutput")} value={ref.field} disabled={pending || !exclusiveAllowed} options={(source?.outputs ?? []).filter(Boolean).map(value => ({ value, label: value }))} onChange={field => update({ field })} />
          {(!source || !source.outputs.includes(ref.field)) && <p role="alert">{t("graphFields.missingReference", { name: `${ref.node_id}.${ref.field}` })}</p>}
          {source?.kind === "subworkflow" && source.fan_out !== null && <p role="alert">{t("graphFields.exclusiveFanOut")}</p>}
          <Button type="button" variant="outline" disabled={pending || !exclusiveAllowed || binding.sources.length <= 2} aria-label={`${t("graphFields.remove")} ${source?.label ?? ref.node_id}`} onClick={() => {
            focusRow.current = Math.min(index, binding.sources.length - 2)
            onChange({ ...binding, sources: binding.sources.filter((_, i) => i !== index) })
          }}>{t("graphFields.remove")}</Button>
        </div>
      })}
      <Button type="button" variant="outline" disabled={pending || !exclusiveAllowed || binding.sources.length >= 8 || exclusiveNodes.every(item => binding.sources.some(ref => ref.node_id === item.id))} onClick={() => {
        const next = exclusiveNodes.find(item => !binding.sources.some(ref => ref.node_id === item.id))
        if (next) {
          focusRow.current = binding.sources.length
          onChange({ ...binding, sources: [...binding.sources, { kind: "reference", node_id: next.id, field: next.outputs.find(Boolean) ?? "" }] })
        }
      }}>{t("graphFields.exclusiveAdd")}</Button>
    </div>}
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

function ExclusiveInputs({ node, definition, nodes, pending, report, onChange }: {
  node: Node; definition: AgentGraphDefinitionOutput; nodes: Node[]; pending: boolean; report: PendingChange; onChange: (node: Node) => void
}) {
  const exclusive = exclusiveReferenceOptions(definition, node)
  return <>{Object.entries(node.inputs).filter(([, binding]) => binding.kind === "exclusive_reference").map(([name, binding]) =>
    <section className="agent-graph-node-fields" key={name}>
      <h3>{name}</h3>
      <BindingFields binding={binding} nodes={nodes.filter(item => item.id !== node.id)} exclusiveNodes={exclusive.nodes}
        parameters={authoredParameters(definition)} report={report} pending={pending} exclusiveAllowed={exclusive.allowed}
        fieldId={exclusiveBindingFieldId(node.id, name)} onChange={value => onChange({ ...node, inputs: { ...node.inputs, [name]: value } })} />
    </section>)}</>
}

function Mapping({ label, value, outcomes, onChange, optional = false, hint }: { label: string; value: string | null; outcomes: string[]; onChange: (value: string | null) => void; optional?: boolean; hint?: string }) {
  const { t } = useI18n()
  return <Choice label={label} value={value ?? "__none__"} hint={hint} options={[
    ...(optional ? [{ value: "__none__", label: t("graphFields.none") }] : []),
    ...outcomes.filter(Boolean).map(value => ({ value, label: value })),
  ]} onChange={value => onChange(value === "__none__" ? null : value)} />
}

export function bindingSource(definition: AgentGraphDefinitionOutput, binding: Binding, t: ReturnType<typeof useI18n>["t"]): string {
  const reference = (ref: { node_id: string; field: string }) => `${definition.nodes.find(item => item.id === ref.node_id)?.label ?? ref.node_id} · ${ref.field}`
  switch (binding.kind) {
    case "reference": return reference(binding)
    case "exclusive_reference": return binding.sources.map(reference).join(", ")
    case "literal": return t("task.fixed")
    case "input": return binding.key === "prompt" ? t("task.prompt") : definition.parameters.find(item => item.key === binding.key)?.label ?? binding.key
  }
}

function InstanceTools({ instance, node, onChange, refresh }: {
  instance: ReturnType<typeof connectorInstances>[number]; node: Agent; onChange: (node: Agent) => void; refresh?: () => void
}) {
  const { t } = useI18n()
  const { grant, loading, failed, rows } = instance
  const search = useListSearch()
  const largeCatalog = rows.length > 20
  const [searchable, setSearchable] = useState(largeCatalog)
  useEffect(() => {
    if (largeCatalog) setSearchable(true)
  }, [largeCatalog])
  if (!loading && !failed && !rows.length) return <span className="ns-muted">{t("graphFields.emptyTools")}</span>
  const term = search.value.trim().toLowerCase()
  const searchLabel = t("graphFields.searchTools", { name: grant.name })
  const matches = term ? rows.filter(({ name, ref, library }) => `${name ?? graphToolLabel(ref)} ${library ?? ""}`.toLowerCase().includes(term)) : rows
  return <>
    {loading && <span role="status">{t("graphs.loading")}</span>}
    {failed && <Button type="button" variant="outline" size="sm" onClick={refresh}>{t("graphs.tryAgain")}</Button>}
    {grant.mcp_operation && rows.some(row => row.library) && <span className="ns-muted">{t("graphFields.mcpScope")}</span>}
    {searchable && <ProductListSearch search={search} label={searchLabel} placeholder={searchLabel} />}
    {term && !matches.length && <span role="status" className="ns-muted">{t("graphFields.noMatches")}</span>}
    {matches.map(({ ref, name, checked, library }) => <label className="agent-graph-tool-option" key={name === undefined ? toolRefKey(ref) : `mcp:${name}`} title={name ?? graphToolLabel(ref)}>
      <Checkbox checked={checked} disabled={node.connector_tools_default} onChange={event => onChange(toggleConnectorRow(node, ref, name, event.target.checked))} />
      <span>{name ?? shortToolLabel(ref, grant.kind)}{library ? ` · ${library}` : ""}</span>
    </label>)}
  </>
}

export function GraphNodeFields({ node, nodes, agentSettings = false, disabled = false, definition, graphLimits, models, tools, grants, catalogs, eventChoices = {}, deliveryGrants = [], publications = [], onChange, onDefinitionChange, onPendingChange, onOpenTransition }: {
  eventChoices?: GraphEventChoices
  node: Node
  nodes: Node[]
  definition: AgentGraphDefinitionOutput
  graphLimits: GraphLimitsOutput
  agentSettings?: boolean
  disabled?: boolean
  models: readonly ModelDescriptor[] | null
  tools: readonly Tool[]
  grants: readonly ConnectionView[]
  catalogs?: ReturnType<typeof useMcpCatalogs>
  deliveryGrants?: readonly ConnectionView[]
  publications?: readonly GraphPublication[]
  onChange: (node: Node) => void
  onDefinitionChange: (definition: AgentGraphDefinitionOutput) => void
  onOpenTransition?: (outcome: string, opener: HTMLButtonElement) => void
  /** Reports pending fields with the one control the operator has to finish. */
  onPendingChange?: (pending: boolean, fieldId: string | null) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const [clearedFallback, setClearedFallback] = useState<string | null>(null)
  const [expandedInstances, setExpandedInstances] = useState<Set<string>>(() => new Set())
  const pendingToolFocus = useRef<{ from: string; to: string } | null>(null)
  const toolControls = useRef(new Map<string, HTMLButtonElement>())
  const { pending, report: reportPending } = usePendingFieldReport(onPendingChange)
  const rowIds = useRef(new Map<string, number>())
  const nextRowId = useRef(0)
  if (node.kind === "subworkflow") {
    const failureMaps = Object.entries(node.terminal_maps).flatMap(([edgeId, value]) => {
      const map = declaredTerminalMap(value)
      return map?.outcome === "failure" ? [[edgeId, map] as const] : []
    })
    return <div className="agent-graph-node-fields">
      <p role="status">{t("graphFields.subworkflow")}</p>
      <TextField label={t("graphFields.id")} value={node.id} readOnly />
      <TextField label={t("graphFields.name")} value={node.label} readOnly />
      <TextField label={t("graphFields.childGraph")} value={node.graph_id} readOnly />
      <TextField label={t("graphFields.childRevision")} value={node.revision === null ? t("graphFields.none") : String(node.revision)} readOnly />
      <ExclusiveInputs node={node} definition={definition} nodes={nodes} pending={pending} report={reportPending} onChange={onChange} />
      <GraphNumberField report={reportPending} label={t("graphFields.attempts")} value={node.max_attempts} min={1} max={8}
        onChange={value => onChange(setSubworkflowMaxAttempts(node, value))}
        hint={t("graphFields.maxAttemptsHelp")} />
      <section className="agent-graph-tools"><h3>{t("graphFields.rework")}</h3>
        <p className="ns-muted">{t("graphFields.reworkHelp")}</p>
        {failureMaps.length === 0 && <p className="ns-muted">{t("graphFields.reworkNoFailure")}</p>}
        {failureMaps.map(([edgeId, map]) => <label className="agent-graph-check" key={edgeId}>
          <Checkbox checked={map.rework === true} disabled={node.max_attempts < 2}
            onChange={event => onChange(setSubworkflowTerminalRework(node, edgeId, event.target.checked))} />
          <span>{t("graphFields.reworkEdge", { edge: edgeId })}</span>
        </label>)}
        <p className="ns-muted" role="status">
          {node.max_attempts < 2 ? t("graphFields.reworkStopped") : t("graphFields.reworkStop", { attempts: node.max_attempts })}
        </p>
      </section>
    </div>
  }
  if (node.kind === "decision") return <div className="agent-graph-node-fields">
    <TextField label={t("graphFields.name")} value={node.label} maxLength={200} required onChange={label => onChange({ ...node, label })} />
    {models ? <ModelSelectionControl kind="decision" models={models} label={t("graphFields.decisionAlias")}
      value={node.selection} onChange={({ model }) => onChange({ ...node, selection: { model, effort: null } })} />
      : <p className="ns-muted">{t("graphFields.decisionAlias")} · {node.selection.model}</p>}
    <div className="ns-field">
      <Label htmlFor={`${id}-instructions`}>{t("graphs.nodeInstructions")}</Label>
      <Textarea id={`${id}-instructions`} value={node.instructions} rows={4} maxLength={8192}
        onChange={event => onChange({ ...node, instructions: event.target.value })} />
    </div>
  </div>
  if (node.kind === "evidence_gate") {
    const gate: EvidenceGate = node
    const update = (next: EvidenceGate) => onDefinitionChange({ ...definition, nodes: definition.nodes.map(item => item.id === gate.id ? next : item) })
    const producerLabel = (nodeId: string) => definition.nodes.find(item => item.id === nodeId)?.label ?? nodeId
    const taken = new Set(definition.nodes.flatMap(item => item.kind === "evidence_gate" && item.id !== gate.id ? item.deciders : []))
    const agents = definition.nodes.filter(item => item.kind === "agent" && item.id !== gate.id && item.id !== definition.entry_node_id)
    const requiredMax = Math.max(1, gate.deciders.length)
    const subjects = new Set(definition.artifact_outputs.filter(item => gate.subject.includes(item.id)).map(item => item.node_id))
    for (const consumer of subjects) {
      for (const need of definition.needs) if (need.node_id === consumer) subjects.add(need.source_node_id)
    }
    const rework = gate.rework
    const selected = rework?.from_nodes ?? []
    const retryOptions = definition.nodes.filter(item =>
      selected.includes(item.id) || (item.kind === "agent" && subjects.has(item.id) && !gate.deciders.includes(item.id)),
    )
    const processKey = ({ id, revision }: GraphPublication["graph"]) => `${id}@${revision}`
    const returnProcesses = publications.filter(({ definition: candidate }) =>
      candidate.entries.some(entry => entry.enabled && entry.kind === "api")
      && candidate.parameters.some(parameter => parameter.key === "return_to" && parameter.type === "string"
        && parameter.required && parameter.choices.length && parameter.choices.every(step => typeof step === "string" && selected.includes(step)))
      && candidate.nodes.some(item => item.kind === "evidence_gate")
      && !candidate.nodes.some(item => item.kind === "evidence_gate" && item.delivery),
    )
    return <div className="agent-graph-node-fields">
      <TextField label={t("graphFields.name")} value={gate.label} maxLength={200} onChange={label => update({ ...gate, label })} />
      <ExclusiveInputs node={gate} definition={definition} nodes={nodes} pending={pending} report={reportPending} onChange={next => { if (next.kind === "evidence_gate") update(next) }} />
      <section className="agent-graph-node-fields">
        <h3>{t("graphFields.gateSubject")}</h3>
        {definition.artifact_outputs.length > 0 && <p className="ns-muted">{t("graphFields.gateSubjectHelp")}</p>}
        {definition.artifact_outputs.length ? definition.artifact_outputs.map(artifact => <label className="agent-graph-check" key={artifact.id}>
          <Checkbox checked={gate.subject.includes(artifact.id)} onChange={event => onDefinitionChange(setGateSubject(
            definition, gate.id, event.target.checked ? [...gate.subject, artifact.id] : gate.subject.filter(id => id !== artifact.id),
          ))} />
          <span>{artifact.name}<small>{artifact.id} · {producerLabel(artifact.node_id)}</small></span>
        </label>) : <p className="agent-graph-wiring-empty">{t("graphFields.gateSubjectEmpty")}</p>}
      </section>
      <section className="agent-graph-node-fields">
        <h3>{t("graphFields.gateDeciders")}</h3>
        {agents.length > 0 && <p className="ns-muted">{t("graphFields.gateDecidersHelp")}</p>}
        {agents.length ? agents.map(agent => {
          const used = taken.has(agent.id) && !gate.deciders.includes(agent.id)
          return <label className="agent-graph-check" key={agent.id} title={used ? t("graphFields.gateDeciderTaken") : undefined}>
            <Checkbox checked={gate.deciders.includes(agent.id)} disabled={used} onChange={event => onDefinitionChange(setGateDeciders(
              definition, gate.id, event.target.checked ? [...gate.deciders, agent.id] : gate.deciders.filter(id => id !== agent.id),
            ))} />
            <span>{agent.label}<small>{agent.id}</small>{used && <small>{t("graphFields.gateDeciderTaken")}</small>}</span>
          </label>
        }) : !gate.deciders.length && <p className="agent-graph-wiring-empty">{t("graphFields.gateDecidersEmpty")}</p>}
      </section>
      <GateRules definition={definition} gate={gate} disabled={disabled || pending} onChange={onDefinitionChange} />
      <GraphNumberField report={reportPending} label={t("graphFields.gateRequired")} value={gate.required_decisions} min={1} max={requiredMax}
        hint={agents.length && !gate.deciders.length ? t("graphFields.gateRequiredHelp") : undefined}
        onChange={required_decisions => update({ ...gate, required_decisions })} />
      <label className="agent-graph-check"><Checkbox checked={gate.distinct_model} onChange={event => update({ ...gate, distinct_model: event.target.checked })} /><span>{t("graphFields.gateDistinctModel")}</span></label>
      <DeliveryFields gate={gate} definition={definition} grants={deliveryGrants} publications={publications} onChange={update} report={reportPending} />
      <section className="agent-graph-node-fields">
        <h3>{t("graphFields.gateRework")}</h3>
        {retryOptions.length ? <p className="ns-muted">{t("graphFields.gateReworkHelp")}</p>
          : <p className="agent-graph-wiring-empty">{t("graphFields.gateReworkEmpty")}</p>}
        {retryOptions.map(item => <label className="agent-graph-check" key={item.id}>
          <Checkbox checked={selected.includes(item.id)} disabled={!selected.includes(item.id) && selected.length >= 8}
            onChange={event => {
              const from_nodes = event.target.checked ? [...selected, item.id] : selected.filter(id => id !== item.id)
              update({ ...gate, rework: from_nodes.length ? { ...rework, from_nodes, max_attempts: rework?.max_attempts ?? 2 } : null })
            }} />
          <span>{item.label}{selected[0] === item.id && <small>{t("graphFields.gateReworkDefault")}</small>}</span>
        </label>)}
        {rework && <GraphNumberField report={reportPending} label={t("graphFields.gateReworkAttempts")} value={rework.max_attempts}
          min={2} max={8} onChange={max_attempts => update({ ...gate, rework: { ...rework, max_attempts } })} />}
        {rework && gate.delivery && <Choice label={t("graphFields.gateReturnProcess")}
          value={rework.return_process ? processKey(rework.return_process) : "__none__"}
          options={[{ value: "__none__", label: t("graphFields.none") }, ...returnProcesses.map(item => ({
            value: processKey(item.graph), label: `${item.definition.name} · ${t("graphs.revision", { number: item.graph.revision })}`,
          }))]} onChange={value => {
            const process = returnProcesses.find(item => processKey(item.graph) === value)?.graph
            if (value !== "__none__" && !process) return
            update({ ...gate, rework: { ...rework, return_process: process ?? null } })
          }}
          hint={t("graphFields.gateReturnProcessHelp")} />}
      </section>
    </div>
  }
  const usedTools = node.kind === "agent" ? node.tools : []
  const connected = connectorInstances(grants, nodes, usedTools, catalogs?.data ?? new Map())
  const connectorGroups = [...new Set(connected.map(({ grant }) => grant.kind))]
    .sort((left, right) => connectionProviderLabel(left).localeCompare(connectionProviderLabel(right)))
    .map(kind => ({ kind, instances: connected.filter(({ grant }) => grant.kind === kind)
      .sort((left, right) => left.grant.name.localeCompare(right.grant.name)) }))
  const connectedKeys = new Set(connected.flatMap(instance => instance.tools.map(toolRefKey)))
  const unavailableTools = usedTools.flatMap<{ tool: ConnectorTool; name?: string }>(tool => {
    if (tool.kind !== "connector") return []
    if (connected.some(instance => (instance.loading || instance.failed) && instance.grant.id === tool.grant_id
      && instance.grant.mcp_operation === tool.operation)) return []
    if (!tool.mcp_tools) return connectedKeys.has(toolRefKey(tool)) ? [] : [{ tool }]
    const names = catalogs?.data?.get(tool.grant_id ?? "")
    const available = new Set(names)
    return tool.mcp_tools.filter(name => !available.has(name)).map(name => ({ tool, name }))
  })
  const toolFocusRef = (key: string) => (control: HTMLButtonElement | null) => {
    if (control) toolControls.current.set(key, control)
    else toolControls.current.delete(key)
  }
  const builtinTools = graphToolRows(tools.filter(tool => tool.kind === "builtin"), usedTools.filter(tool => tool.kind === "builtin"))
  const connectedRows = connected.flatMap(instance => instance.rows)
  const connectedToolCount = connectedRows.length
  const selectedConnectorCount = connectedRows.filter(row => row.checked).length
  const incomplete = connected.some(instance => instance.failed || instance.loading)
  const toggleInstance = (key: string) => setExpandedInstances(previous => {
    const next = new Set(previous)
    if (next.has(key)) next.delete(key); else next.add(key)
    return next
  })
  const parameters = authoredParameters(definition)
  const changeInputs = (inputs: Node["inputs"]) => onChange({ ...node, inputs })
  const availableNodes = nodes.filter(item => item.id !== node.id && item.outputs.some(Boolean))
  const exclusive = exclusiveReferenceOptions(definition, node)
  const rule = node.kind === "condition" ? readRule(node.predicate) : null
  const addInput = <Button type="button" variant="outline" size="sm" disabled={node.kind === "workspace" && Object.keys(node.inputs).length > 0} onClick={() => {
      let name = node.kind === "workspace" ? "stdin" : "input"
      let n = 2
      while (Object.hasOwn(node.inputs, name) || rule?.checks.some(check => check.input === name)) name = `input${n++}`
      changeInputs({ ...node.inputs, [name]: { kind: "literal", value: "" } })
    }}><Plus />{node.kind === "agent" ? t("task.inputShort") : t("graphFields.addInput")}</Button>
  const inputRows = Object.entries(node.inputs).map(([name, binding]) => {
    const rowKey = `${node.id}:${name}`
    if (!rowIds.current.has(rowKey)) rowIds.current.set(rowKey, nextRowId.current++)
    const inUse = rule?.checks.some(check => check.input === name)
    const source = bindingSource(definition, binding, t)
    return <InputRow key={rowIds.current.get(rowKey)} expanded={node.kind !== "agent" || (binding.kind === "literal" && binding.value === "")}>
      <summary><strong>{name}</strong><span>{source}</span></summary>
      <div className="agent-graph-binding-row">
      <RenameInput name={name} report={reportPending} readOnly={node.kind === "workspace"} expression={node.kind === "condition" ? node.predicate : undefined} existing={Object.keys(node.inputs)} onRename={(next, predicate) => {
        const rowId = rowIds.current.get(rowKey)
        if (rowId !== undefined) rowIds.current.set(`${node.id}:${next}`, rowId)
        rowIds.current.delete(rowKey)
        const inputs = renameGraphInput(node.inputs, name, next)
        if (node.kind === "condition" && predicate !== undefined) onChange({ ...node, inputs, predicate })
        else changeInputs(inputs)
      }} />
      <BindingFields binding={binding} nodes={availableNodes} exclusiveNodes={exclusive.nodes} parameters={parameters} report={reportPending} pending={pending} stringOnly={node.kind === "workspace"} exclusiveAllowed={exclusive.allowed} fieldId={exclusiveBindingFieldId(node.id, name)} onChange={value => changeInputs({ ...node.inputs, [name]: value })} />
      {inUse ? <p className="ns-muted">{t("condition.used")}</p> :
        <Button type="button" variant="outline" onClick={() => { const inputs = { ...node.inputs }; delete inputs[name]; rowIds.current.delete(rowKey); changeInputs(inputs) }}>{t("graphFields.remove")}</Button>}
      </div>
    </InputRow>
  })
  const inputs = node.kind === "agent"
    ? <NodeDataPanel section="inputs" title={t("task.inputs")} extraAction={addInput}
        empty={<span className="agent-graph-default-note">{t("task.prompt")}</span>}
        definition={definition} nodeId={node.id} onChange={onDefinitionChange} disabled={disabled || pending}>
        {inputRows}
      </NodeDataPanel>
    : <section className="agent-graph-node-fields">
        {node.kind !== "condition" && <h3>{t("graphFields.inputs")}</h3>}
        {inputRows}
        {addInput}
      </section>
  const limits = <section className="agent-graph-node-fields"><h3>{t("graphFields.limits")}</h3><div className="agent-graph-form-grid">{(["visits", "inference_requests", "deadline_seconds"] as const).map(key => <div key={key}><GraphNumberField report={reportPending} label={key === "visits" ? t("graphFields.visits") : key === "inference_requests" ? t("graphFields.inference") : t("graphFields.deadline")} value={node.limits[key]} min={key === "inference_requests" ? 0 : 1} max={Math.min(graphLimits[key], key === "visits" ? 256 : key === "inference_requests" ? 1024 : 86400)} onChange={value => onChange({ ...node, limits: { ...node.limits, [key]: value } })} /><small>{t("graphFields.graphBound", { value: graphLimits[key] })}</small></div>)}</div></section>
  const addField = <Button type="button" size="sm" variant="outline" disabled={node.outputs.length >= 64} onClick={() => onChange({ ...node, outputs: [...node.outputs, ""] })}><Plus />{t("task.field")}</Button>
  const fieldRows = node.outputs.flatMap((output, index) => {
    if (node.kind === "agent" && definition.artifact_outputs.some(item => item.node_id === node.id && item.id === output)) return []
    const users = nodes.filter(item => Object.values(item.inputs).some(binding =>
      (binding.kind === "exclusive_reference" ? binding.sources : [binding]).some(ref => ref.kind === "reference" && ref.node_id === node.id && ref.field === output)))
    return [<div key={index}>
      <div className="agent-graph-output-row">
        <TextField label={t("task.outputKey")} value={output} readOnly={users.length > 0} required maxLength={100} onChange={value => onChange({ ...node, outputs: node.outputs.map((item, i) => i === index ? value : item) })} />
        <Button type="button" variant="outline" disabled={users.length > 0} onClick={() => onChange({ ...node, outputs: node.outputs.filter((_, i) => i !== index) })}>{t("graphFields.remove")}</Button>
      </div>
      {users.length > 0 && <p className="agent-graph-wiring-meta">{t("task.usedBy", { names: users.map(item => item.label).join(", ") })}</p>}
    </div>]
  })
  const outputs = node.kind === "agent"
    ? <NodeDataPanel section="outputs" title={t("task.result")} extraAction={addField}
        empty={<span className="agent-graph-default-note">{t("task.summary")}</span>}
        definition={definition} nodeId={node.id} onChange={onDefinitionChange} disabled={disabled || pending}>
        {fieldRows}
      </NodeDataPanel>
    : <section className="agent-graph-node-fields">
        <div className="agent-graph-wiring-head">
          <h3>{t("graphFields.outputs")}</h3>
          {addField}
        </div>
        {fieldRows}
      </section>
  if (node.kind === "agent" && !agentSettings) return <div className="agent-graph-node-fields">
    {models ? <ModelSelectionControl models={models} value={node.selection} onChange={selection => {
      const next = setAgentPrimarySelection(node, selection)
      setClearedFallback(next.clearedFallback)
      onChange(next.node)
    }} />
      : <p>{t("graphs.model")} · {node.selection.model}</p>}
    {clearedFallback && <p role="status" className="ns-muted">{t("graphFields.fallbackCleared", { alias: clearedFallback })}</p>}
    <div className="ns-field"><Label htmlFor={`${id}-instructions`}>{t("editor.agentTask")}</Label>
      <Textarea id={`${id}-instructions`} value={node.instructions} maxLength={32768} rows={6} onChange={event => onChange({ ...node, instructions: event.target.value })} />
    </div>
    {inputs}
    {outputs}
    <section className="agent-graph-wiring-section">
      <div className="agent-graph-wiring-head"><h3>{t("task.outcomes")}</h3></div>
      <div className="agent-graph-wiring-routes">
        {node.outcomes.map(outcome => <div className="agent-graph-wiring-route-item" key={outcome}>
          <button id={`${id}-route-${outcome}`} type="button" className="agent-graph-wiring-route" disabled={pending || disabled}
            onClick={event => onOpenTransition?.(outcome, event.currentTarget)}>
            <span className="agent-graph-route-outcome">{outcome}</span>
            <span className="agent-graph-wiring-arrow" aria-hidden="true">→</span>
            <OutcomeDestination definition={definition} nodeId={node.id} outcome={outcome} />
            <Pencil aria-hidden="true" />
          </button>
        </div>)}
      </div>
    </section>
  </div>
  const operations = tools.filter(tool => tool.kind === "connector").map(tool => ({ value: tool.operation, label: tool.operation }))
  return <div className="agent-graph-node-fields">
    <TextField label={t("graphFields.name")} value={node.label} maxLength={200} onChange={label => onChange({ ...node, label })} />
    {node.kind === "agent" && <>
      {models && <FallbackModelControl models={models} primary={node.selection.model} value={node.fallback_model ?? null}
        effort={node.fallback_effort} onChange={(fallback_model, fallback_effort) => onChange({ ...node, fallback_model, fallback_effort })} />}
      {limits}
      <p className="agent-graph-wiring-meta">{t("graphFields.id")}: {node.id}</p>
      <section className="agent-graph-tools">
        <header className="agent-graph-tools-head">
          <h3>{t("graphFields.tools")}</h3>
          <span className="agent-graph-tools-count">{node.connector_tools_default ? t("graphFields.allConnectedSelected") : t("graphFields.selectedToolsCount", { selected: selectedConnectorCount, total: connectedToolCount })}</span>
        </header>
        {node.connector_tools_default ? <div className="agent-graph-tools-notice">
          <p>{t(node.connector_reads_only ? "graphs.stepReadTools" : "graphs.stepConnectionTools")}</p>
          <Button type="button" variant="outline" size="sm" onClick={() => onChange(setConnectorSelection(node, [], false))}>{t("graphFields.customizeTools")}</Button>
        </div> : connectedToolCount > 0 && <label className="agent-graph-check agent-graph-all-tools">
          <TriStateCheckbox checked={selectedConnectorCount === connectedToolCount} mixed={selectedConnectorCount > 0 && selectedConnectorCount < connectedToolCount}
            disabled={incomplete} label={t("graphFields.selectConnected")} onChange={checked => onChange(setConnectorSelection(node, connected.flatMap(instance => instance.tools), checked))} />
          <span>{t("graphFields.selectConnected")}</span>
        </label>}
        {connectorGroups.length ? <div className="agent-graph-connector-groups">{connectorGroups.map(({ kind, instances }) => {
          const provider = connectionProviderLabel(kind)
          const kindRows = instances.flatMap(instance => instance.rows)
          const kindSelected = kindRows.filter(row => row.checked).length
          const kindAll = kindRows.length > 0 && kindSelected === kindRows.length
          return <section className="agent-graph-connector-group" key={kind}>
            <div className="agent-graph-connector-kind">
              {instances.length > 1 ? <label className="agent-graph-connector-label">
                <TriStateCheckbox checked={kindAll} mixed={kindSelected > 0 && !kindAll}
                  disabled={node.connector_tools_default || !kindRows.length || instances.some(item => item.loading || item.failed)}
                  label={t("graphFields.selectAllConnectorTools", { name: provider })}
                  onChange={checked => onChange(setConnectorSelection(node, instances.flatMap(instance => instance.tools), checked))} />
                <span>{provider}</span>
              </label> : <span>{provider}</span>}
            </div>
            {instances.map(instance => {
              const { grant, tools: toolsForGrant, rows, wholeToken, loading, failed } = instance
              const selected = rows.filter(row => row.checked).length
              const all = rows.length > 0 && selected === rows.length
              const mixed = selected > 0 && !all
              const key = `${kind}:${grant.id}`
              const expanded = expandedInstances.has(key)
              const panelId = `instance-tools-${encodeURIComponent(key)}`
              return <div className="agent-graph-instance" key={grant.id}>
                <div className="agent-graph-instance-head">
                  <label className="agent-graph-instance-check">
                    <TriStateCheckbox checked={all} mixed={mixed}
                      disabled={node.connector_tools_default || !rows.length || loading || failed} label={t("graphFields.selectAllInstanceTools", { name: grant.name })}
                      onChange={checked => onChange(setConnectorSelection(node, toolsForGrant, checked))} />
                  </label>
                  <button ref={toolFocusRef(`instance:${grant.id}`)} type="button" className="agent-graph-instance-toggle" aria-expanded={expanded} aria-controls={panelId} onClick={() => toggleInstance(key)}>
                    <span className="agent-graph-instance-name">{grant.name}</span>
                    <small>{loading ? t("graphs.loading") : failed ? t("graphFields.loadToolsFailed") : t("graphFields.toolCount", { count: rows.length })}{mixed ? ` · ${t("graphFields.selectedToolsShort", { count: selected })}` : ""}</small>
                    <ChevronDown className={expanded ? "" : "closed"} size={14} aria-hidden="true" />
                  </button>
                </div>
                {wholeToken && <div className="agent-graph-tools-notice">
                  <p>{t("graphFields.wholeToken")}</p>
                  <Button type="button" variant="outline" size="sm" aria-label={`${t("graphFields.pinCatalog")} · ${grant.name}`}
                    onClick={() => onChange(toggleNodeTool(node, wholeToken, true))}>{t("graphFields.pinCatalog")}</Button>
                </div>}
                {expanded && <div id={panelId} className="agent-graph-instance-tools">
                  <InstanceTools instance={instance} node={node} onChange={onChange} refresh={() => catalogs?.refresh(grant.id)} />
                </div>}
              </div>
            })}
          </section>
        })}</div> : <p className="agent-graph-wiring-empty">{t("graphFields.noConnectedTools")} <a className="ns-link" href="#settings/connections">{t("settings.connections")}</a></p>}
        {unavailableTools.length > 0 && <details className="agent-graph-builtin-tools agent-graph-unavailable-tools">
          <summary>{t("graphFields.unavailableTools", { count: unavailableTools.length })}</summary>
          <div className="agent-graph-builtin-list">{unavailableTools.map(({ tool, name }) => {
            const key = toolRefKey(tool)
            if (name !== undefined) return <label className="agent-graph-check" key={`${key}:${name}`}>
              <Checkbox checked onChange={() => onChange(toggleConnectorRow(node, tool, name, false))} />
              <span>{t("graphFields.toolUnavailable", { name })}</span>
            </label>
            const canRebind = grants.some(grant => grant.mcp_operation !== tool.operation && grant.agent_operations.includes(tool.operation))
            return <div className="agent-graph-tool" key={key}>
              <label className="agent-graph-check"><Checkbox checked onChange={event => onChange(toggleNodeTool(node, tool, event.target.checked))} /><span>{t("graphFields.toolUnavailable", { name: graphToolLabel(tool) })}</span></label>
              {canRebind && <GrantSelect grants={grants} operation={tool.operation} value={tool.grant_id ?? null} triggerRef={toolFocusRef(key)}
                onChange={grant_id => {
                  const next = setNodeToolGrant(node, tool, grant_id)
                  if (next === node) return
                  const nextKey = toolRefKey({ ...tool, grant_id })
                  pendingToolFocus.current = { from: key, to: grant_id && connectedKeys.has(nextKey) ? `instance:${grant_id}` : nextKey }
                  onChange(next)
                }}
                onCloseAutoFocus={event => {
                  const pending = pendingToolFocus.current
                  if (pending?.from !== key) return
                  pendingToolFocus.current = null
                  const control = toolControls.current.get(pending.to)
                  if (control?.isConnected) {
                    // The original trigger was replaced when the tool changed rows.
                    event.preventDefault()
                    control.focus()
                  }
                }} allowAny={false} label={t("graphFields.grantAccount")} ariaLabel={`${t("graphFields.grantAccount")} · ${tool.operation}`} />}
            </div>
          })}</div>
        </details>}
        {builtinTools.length > 0 && <details className="agent-graph-builtin-tools">
          <summary>{t("graphFields.builtinTools")}<small>{t("graphFields.builtinToolsCount", { selected: builtinTools.filter(tool => node.tools.some(item => toolRefKey(item) === toolRefKey(tool))).length, total: builtinTools.length })}</small></summary>
          <div className="agent-graph-builtin-list">{builtinTools.map(tool => {
            const key = toolRefKey(tool)
            return <label className="agent-graph-tool-option" key={key}><Checkbox checked={node.tools.some(item => toolRefKey(item) === key)} onChange={event => onChange(toggleNodeTool(node, tool, event.target.checked))} /><span>{graphToolLabel(tool)}</span></label>
          })}</div>
        </details>}
      </section>
    </>}
    {node.kind === "deterministic" && <>
      <Choice label={t("graphFields.operation")} value={node.operation} options={operations} onChange={operation => onChange({ ...node, operation })} />
      <GrantSelect grants={grants} operation={node.operation} value={node.grant_id || null}
        onChange={grant_id => { if (grant_id) onChange({ ...node, grant_id }) }} allowAny={false}
        label={t("graphFields.grantAccount")} ariaLabel={`${t("graphFields.grantAccount")} · ${node.operation}`} />
      <ConnectorRetryEditor label={t("retry.step")} value={node.retry} inherited={definition.connector_retry_overrides?.[node.grant_id] ?? definition.connector_retry} deadline={node.limits.deadline_seconds} report={reportPending} onChange={retry => onChange({ ...node, retry })} />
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
      <GraphNumberField report={reportPending} label={t("graphFields.timeout")} value={node.command.timeout_seconds} max={900} hint={t("graphFields.timeoutHelp")} onChange={timeout_seconds => onChange({ ...node, command: { ...node.command, timeout_seconds } })} />
      <GraphNumberField report={reportPending} label={t("graphFields.outputBytes")} value={node.command.max_output_bytes} max={65536} onChange={max_output_bytes => onChange({ ...node, command: { ...node.command, max_output_bytes } })} />
      <Mapping label={t("graphFields.success")} value={node.success_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, success_outcome: value }) }} />
      <Mapping label={t("graphFields.failure")} value={node.failure_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, failure_outcome: value }) }} />
      <Mapping label={t("graphFields.timeoutOutcome")} hint={t("graphFields.timeoutOutcomeHelp")} value={node.timeout_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, timeout_outcome: value }) }} />
      <Mapping label={t("graphFields.outputLimit")} value={node.output_limit_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, output_limit_outcome: value }) }} />
    </>}
    {node.kind === "condition" && <ConditionFields node={node} rule={rule} definition={definition} onChange={onChange}
      pending={pending} onOpenTransition={onOpenTransition}>{inputs}</ConditionFields>}
    {node.kind === "wait" && <WaitFields node={node} operations={operations} grants={grants} eventChoices={eventChoices} onChange={onChange} report={reportPending} />}
    {node.kind !== "agent" && <details className="agent-graph-panel agent-graph-disclosure agent-graph-step-details">
      <summary>{t("editor.stepDetails")}</summary>
      <div className="agent-graph-panel-body">
        <TextField label={t("graphFields.id")} value={node.id} readOnly />
        {node.kind !== "condition" && inputs}
        {outputs}
        {limits}
      </div>
    </details>}
  </div>
}

function InputRow({ expanded, children }: { expanded: boolean; children: React.ReactNode }) {
  const initiallyOpen = useRef(expanded)
  return <details className="graph-input-row" open={initiallyOpen.current}>{children}</details>
}

function RenameInput({ name, existing, onRename, readOnly, report, expression }: {
  name: string; existing: string[]; onRename: (name: string, predicate?: string) => void
  readOnly: boolean; report: PendingChange; expression?: string
}) {
  const { t } = useI18n()
  const id = useId()
  const [value, setValue] = useState(name)
  const input = useRef<HTMLInputElement>(null)
  const setPending = usePendingField(report, id)
  const changed = value !== name
  const predicate = expression === undefined ? undefined : renameConditionInput(expression, name, value)
  const issue = !value || (changed && existing.includes(value)) ? "graphFields.invalidName"
    : expression !== undefined && !conditionName(value) ? "condition.badName"
    : predicate === null ? "condition.renameBlocked" : null
  return <div className="ns-field"><Label htmlFor={id}>{t("graphFields.inputName")}</Label><Input id={id} value={value} maxLength={100} required readOnly={readOnly} onChange={event => {
    const next = event.target.value
    setValue(next)
    const changed = next !== name
    event.target.setCustomValidity(changed ? (next && !existing.includes(next) ? t("graphFields.applyNameFirst") : t("graphFields.invalidName")) : "")
    setPending(changed)
  }} ref={input} onKeyDown={event => { if (event.key === "Enter" && changed) event.preventDefault() }} />
    {issue && <p className="ns-error" role="alert">{t(issue)}</p>}
    {!readOnly && changed && <Button type="button" variant="outline" disabled={Boolean(issue)} onClick={() => {
      if (issue || predicate === null) return
      input.current?.setCustomValidity("")
      setPending(false)
      onRename(value, predicate)
    }}>{t("graphFields.applyName")}</Button>}
  </div>
}

function WaitFields({ node, onChange, operations, grants, eventChoices, report: reportPending }: { node: Extract<Node, { kind: "wait" }>; onChange: (node: Node) => void; operations: readonly { value: string; label: string }[]; grants: readonly ConnectionView[]; eventChoices: GraphEventChoices; report: PendingChange }) {
  const { t } = useI18n()
  const wait = node.wait
  const sources = wait.kind === "external_event" ? externalWaitChoices(eventChoices) : {}
  const repositoryId = useId()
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
    {wait.kind === "timer" && <GraphNumberField report={reportPending} label={t("graphFields.duration")} value={wait.duration_seconds} max={86400} onChange={duration_seconds => onChange({ ...node, wait: { ...wait, duration_seconds } })} />}
    {wait.kind === "read_predicate" && <>
      <Choice label={t("graphFields.operation")} value={wait.operation} options={operations} onChange={operation => onChange({ ...node, wait: { ...wait, operation } })} /><p className="ns-muted">{t("graphFields.readOperationHelp")}</p>
      <GrantSelect grants={grants} operation={wait.operation} value={wait.grant_id || null}
        onChange={grant_id => { if (grant_id) onChange({ ...node, wait: { ...wait, grant_id } }) }} allowAny={false}
        label={t("graphFields.grantAccount")} ariaLabel={`${t("graphFields.grantAccount")} · ${wait.operation}`} />
      <TextField label={t("graphFields.predicate")} value={wait.predicate} maxLength={1000} onChange={predicate => onChange({ ...node, wait: { ...wait, predicate } })} />
      <p className="ns-muted">{t("graphFields.predicateHelp")} {t("graphFields.waitContext")}</p>
      <GraphNumberField report={reportPending} label={t("graphFields.interval")} value={wait.interval_seconds} max={3600} onChange={interval_seconds => onChange({ ...node, wait: { ...wait, interval_seconds } })} />
      <GraphNumberField report={reportPending} label={t("graphFields.attempts")} value={wait.max_attempts} max={256} onChange={max_attempts => onChange({ ...node, wait: { ...wait, max_attempts } })} />
    </>}
    {wait.kind === "question" && <TextField label={t("graphFields.question")} value={wait.question} maxLength={500} onChange={question => onChange({ ...node, wait: { ...wait, question } })} />}
    {wait.kind === "approval" && <TextField label={t("graphFields.message")} value={wait.message} maxLength={4000} onChange={message => onChange({ ...node, wait: { ...wait, message } })} />}
    {wait.kind === "external_event" && <>
      <Choice label={t("graphFields.eventProvider")} value={wait.trigger.provider}
        options={Object.keys(sources).map(value => ({ value, label: automationSourceLabel(value) }))}
        disabled={!Object.keys(sources).length} onChange={provider => {
          if (!isAutomationProvider(provider, sources) || provider === wait.trigger.provider) return
          onChange({ ...node, wait: { ...wait, trigger: defaultEvent(provider, sources[provider][0][0]), resource: "", version: "" } })
        }} />
      {sources[wait.trigger.provider] ? <>
        <EventFields event={wait.trigger} choices={sources[wait.trigger.provider]} disabled={false}
          onChange={event => onChange({ ...node, wait: { ...wait, trigger: graphEvent(event) } })} />
        {wait.trigger.provider === "github" && <div className="ns-field">
          <Label htmlFor={repositoryId}>{t("graphFields.githubId")}</Label>
          <Input id={repositoryId} type="number" min={1} max={Number.MAX_SAFE_INTEGER} required
            value={wait.trigger.repository_id ?? ""} onChange={event => {
              const value = event.target.valueAsNumber
              onChange({ ...node, wait: { ...wait, trigger: { ...wait.trigger, repository_id: Number.isSafeInteger(value) ? value : null } } })
            }} />
        </div>}
      </> : !Object.keys(sources).length || wait.trigger.provider ? <p className="ns-muted" role="status">
        {t("graphFields.noWaitEvents")} {wait.trigger.event}
      </p> : null}
      <TextField label={t("graphFields.eventResource")} value={wait.resource} required maxLength={200} onChange={resource => onChange({ ...node, wait: { ...wait, resource } })} />
      <p className="ns-muted">{t("graphFields.eventResourceHelp")}</p>
      <TextField label={t("graphFields.eventVersion")} value={wait.version} maxLength={80} onChange={version => onChange({ ...node, wait: { ...wait, version } })} />
      <p className="ns-muted">{t("graphFields.eventVersionHelp")}</p>
      <label className="agent-graph-check"><Checkbox checked={wait.include_body} onChange={event => onChange({ ...node, wait: { ...wait, include_body: event.target.checked } })} /><span>{t("graphFields.eventIncludeBody")}<small>{t("graphFields.eventIncludeBodyHelp")}</small></span></label>
      <GraphNumberField report={reportPending} label={t("graphFields.eventMaxCycles")} value={wait.max_cycles} max={256} onChange={max_cycles => onChange({ ...node, wait: { ...wait, max_cycles } })} />
      <p className="ns-muted">{t("graphFields.eventMaxCyclesHelp")}</p>
      {externalIssues.length > 0 && <p role="alert">{t("graphFields.eventWaitIncomplete", {
        fields: externalIssues.map(field => externalIssueLabels[field]).join(", "),
      })}</p>}
    </>}
    <TextField id={waitReasonFieldId(node.id)} label={t("graphFields.reason")} value={node.reason} required maxLength={500} onChange={reason => onChange({ ...node, reason })} />
    <GraphNumberField report={reportPending} label={t("graphFields.timeout")} value={node.timeout_seconds} max={86400} hint={t("graphFields.timeoutHelp")} onChange={timeout_seconds => onChange({ ...node, timeout_seconds })} />
    <Mapping label={t("graphFields.satisfied")} value={node.satisfied_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, satisfied_outcome: value }) }} />
    <Mapping label={t("graphFields.timeoutOutcome")} hint={t("graphFields.timeoutOutcomeHelp")} value={node.timeout_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, timeout_outcome: value }) }} />
    <Mapping label={t("graphFields.unavailable")} value={node.unavailable_outcome} outcomes={node.outcomes} onChange={value => { if (value !== null) onChange({ ...node, unavailable_outcome: value }) }} />
  </>
}
