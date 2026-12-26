import React, { useEffect, useId, useRef, useState } from "react"
import { useFieldErrorFocus } from "@/components/ui/field"
import { AlertTriangle, Pencil, Plus, Trash2 } from "lucide-react"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Button, Checkbox, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Field, TextField } from "@/components/ui"
import { useI18n } from "./i18n"
import { focusUnclaimed } from "./disclosure"
import { ProductListSearch, useListSearch } from "./product-list"
import { outcomeHintKey } from "./agent-graph-editor-state"
import { AgentGraphIncomingTransitions } from "./agent-graph-fields-transitions"
import { graphIdentifierPattern } from "./agent-graph-fields-model"
import { usePendingField, usePendingFieldReport, type PendingChange } from "./agent-graph-pending-fields"
import {
  addNodeOutcome, artifactById, artifactConsumers, artifactIdFor, artifactIsUsed, artifactNameTaken, artifactsOf,
  artifactOutputWouldViolateCycle, connectArtifactOutput, findGraphCycle, introducesCycleViolation, isGraphId, linkErrorKeys, protectedEndReason,
  maxGraphEdges, needWouldViolateCycle, needsOf, outcomeEdges,
  outcomeIsMapped, outcomeTargets, outcomeTargetWouldViolateCycle, outcomeTransitionState, readGraphHandoff,
  removeArtifactOutput, removeNeed, removeNodeOutcome, renameNodeOutcome, setOutcomeTargets, upsertNeed,
  type ArtifactType, type GraphArtifactOutput, type GraphHandoff, type GraphNeed,
} from "./agent-graph-node-wiring-model"
import type { AgentGraphDefinitionOutput } from "./generated/api"

type Node = AgentGraphDefinitionOutput["nodes"][number]

export type AgentGraphNodeWiringProps = {
  definition: AgentGraphDefinitionOutput
  nodeId: string
  onChange: (definition: AgentGraphDefinitionOutput) => void
  disabled?: boolean
}

const artifactTypeLabel = {
  file: "graphFields.artifactFile", json: "graphFields.artifactJson", text: "graphFields.artifactText",
} as const

const nodeName = (nodes: readonly Node[], nodeId: string) => nodes.find(node => node.id === nodeId)?.label ?? nodeId
const namesOf = (nodes: readonly Node[], ids: readonly string[]) => ids.map(id => nodeName(nodes, id)).join(", ")

function formatRecipients(nodes: readonly Node[], ids: readonly string[], moreLabel: (count: number) => string) {
  if (!ids.length) return null
  const names = ids.map(id => nodeName(nodes, id))
  if (names.length <= 2) return { text: `→ ${names.join(", ")}`, title: undefined }
  return { text: `→ ${names.slice(0, 2).join(", ")} ${moreLabel(names.length - 2)}`, title: names.join(", ") }
}

export function NodeDataPanel({ definition, nodeId, onChange, disabled = false, section = "both", title, extraAction, empty, children }: AgentGraphNodeWiringProps & {
  section?: "inputs" | "outputs" | "both"
  title?: string
  extraAction?: React.ReactNode
  empty?: React.ReactNode
  children?: React.ReactNode
}) {
  const { t } = useI18n()
  const node = definition.nodes.find(item => item.id === nodeId)
  const [editing, setEditing] = useState<{ kind: "artifact"; id: string } | { kind: "need"; sourceId: string } | null>(null)
  const dependencies = useRef<HTMLElement>(null)
  const outputs = useRef<HTMLElement>(null)
  if (!node) return null
  if (node.kind === "evidence_gate") return <div className="agent-graph-wiring">
    <p className="ns-muted">{t("graphFields.gateDataHelp")}</p>
  </div>
  const handoff = readGraphHandoff(definition)
  const artifacts = artifactsOf(handoff, node.id)
  const needs = needsOf(handoff, node.id)
  const canAddArtifact = !disabled && artifacts.length < 512
  const canAddNeed = !disabled && needs.length < 512
  const sourceOptions = section === "outputs" ? [] : definition.nodes.filter(item => item.id !== node.id &&
    (!needs.some(need => need.source_node_id === item.id) || (editing?.kind === "need" && editing.sourceId === item.id)) &&
    !needWouldViolateCycle(definition, { node_id: node.id, source_node_id: item.id, artifact_ids: [] }))
  const cycle = section !== "outputs" && !sourceOptions.length && definition.nodes.length > 1 ? findGraphCycle(definition) : null
  const unavailableReason = sourceOptions.length > 0 ? null
    : definition.nodes.length === 1 ? t("graphFields.needNoBlocks")
    : cycle ? t("graphFields.needExistingCycle", { path: cycle.map(id => nodeName(definition.nodes, id)).join(" → ") })
    : t("graphFields.needNoSource")
  const hasChildren = React.Children.count(children) > 0
  return <>
    <div className="agent-graph-wiring">
      {section !== "outputs" && <section ref={dependencies} className="agent-graph-wiring-section" aria-label={title ?? t("graphFields.dependsOn")}>
        <div className="agent-graph-wiring-head">
          <h3>{title ?? t("graphFields.dependsOn")}</h3>
          <div className="agent-graph-wiring-head-actions">
            {extraAction}
            {!unavailableReason && <Button type="button" variant="outline" size="sm" disabled={!canAddNeed} onClick={() => setEditing({ kind: "need", sourceId: "" })}>
              <Plus />{t("graphFields.linkBlock")}
            </Button>}
          </div>
        </div>
        {children}
        {needs.length > 0
          ? <ul className="agent-graph-wiring-list">{needs.map(need => {
            const names = need.artifact_ids.map(id => artifactById(handoff, id)?.name ?? id)
            return <li key={need.source_node_id}>
              <div className="agent-graph-wiring-record">
                <div className="agent-graph-wiring-name"><strong>{nodeName(definition.nodes, need.source_node_id)}</strong></div>
                <p className="agent-graph-wiring-meta">{names.length ? names.join(" · ") : t("graphFields.waitOnly")}</p>
              </div>
              <Button type="button" variant="ghost" size="icon-sm" className="agent-graph-wiring-edit"
                data-record={need.source_node_id} aria-label={t("graphFields.editDependency", { name: nodeName(definition.nodes, need.source_node_id) })}
                disabled={disabled} onClick={() => setEditing({ kind: "need", sourceId: need.source_node_id })}><Pencil /></Button>
            </li>
          })}</ul>
          : !hasChildren && (section === "both"
            ? <p className="agent-graph-wiring-empty">{unavailableReason ?? t("graphFields.noDependencies")}</p>
            : empty)}
      </section>}
      {section !== "inputs" && <section ref={outputs} className="agent-graph-wiring-section" aria-label={title ?? t("graphFields.outputArtifacts")}>
        <div className="agent-graph-wiring-head">
          <h3>{title ?? t("graphFields.outputArtifacts")}</h3>
          <div className="agent-graph-wiring-head-actions">
            <Button type="button" variant="outline" size="sm" disabled={!canAddArtifact} onClick={() => setEditing({ kind: "artifact", id: "" })}>
              <Plus />{section === "outputs" ? t("task.artifactShort") : t("graphFields.addArtifact")}
            </Button>
            {extraAction}
          </div>
        </div>
        {artifacts.length > 0 && <ul className="agent-graph-wiring-list">{artifacts.map(artifact => {
          const consumers = artifactConsumers(handoff, artifact.id)
          const recipients = formatRecipients(definition.nodes, consumers, count => t("task.moreRecipients", { count }))
          return <li key={artifact.id}>
            <div className="agent-graph-wiring-record">
              <div className="agent-graph-wiring-name">
                <strong>{artifact.name}</strong>
                <span className="agent-graph-chip">{t(artifactTypeLabel[artifact.type])}</span>
                {node.outputs.includes(artifact.id) && <span className="agent-graph-chip agent-graph-chip-required">{t("task.required")}</span>}
              </div>
              {recipients
                ? <p className="agent-graph-wiring-meta" title={recipients.title}>{recipients.text}</p>
                : section === "both" && <p className="agent-graph-wiring-meta">{t("graphFields.staysWithBlock")}</p>}
            </div>
            <Button type="button" variant="ghost" size="icon-sm" className="agent-graph-wiring-edit"
              data-record={artifact.id} aria-label={t("graphFields.editArtifact", { name: artifact.name })}
              disabled={disabled} onClick={() => setEditing({ kind: "artifact", id: artifact.id })}><Pencil /></Button>
          </li>
        })}</ul>}
        {children}
        {!artifacts.length && !hasChildren && (section === "both"
          ? <p className="agent-graph-wiring-empty">{t("graphFields.noArtifacts")}</p>
          : empty)}
      </section>}
    </div>
    {editing?.kind === "artifact" && <ArtifactDialog key={`artifact:${editing.id}`} definition={definition} node={node} section={outputs}
      handoff={handoff} artifact={artifactById(handoff, editing.id) ?? null} disabled={disabled}
      onClose={() => setEditing(null)} onChange={onChange} />}
    {editing?.kind === "need" && <NeedDialog key={`need:${editing.sourceId}`} definition={definition} node={node} section={dependencies}
      handoff={handoff} need={handoff.needs.find(item => item.node_id === node.id && item.source_node_id === editing.sourceId) ?? null}
      sourceOptions={sourceOptions} unavailableReason={unavailableReason} disabled={disabled}
      onClose={() => setEditing(null)} onChange={onChange} />}
  </>
}

function useRecordFocus(section: React.RefObject<HTMLElement | null>, initialId?: string) {
  const record = useRef(initialId)
  function onCloseAutoFocus(event: Event) {
    event.preventDefault()
    if (!focusUnclaimed() || !section.current) return
    const buttons = Array.from(section.current.querySelectorAll<HTMLButtonElement>("button:enabled"))
    const target = buttons.find(button => button.dataset.record === record.current) ?? buttons[0]
    target?.focus()
  }
  return { record, onCloseAutoFocus }
}

function useRemovalConfirmation() {
  const [confirming, setConfirming] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const restore = useRef(false)
  useEffect(() => {
    if (!confirming && restore.current) {
      restore.current = false
      trigger.current?.focus()
    }
  }, [confirming])
  const cancel = () => {
    restore.current = true
    setConfirming(false)
  }
  return {
    confirming, cancel,
    trigger: { ref: trigger, onClick: () => setConfirming(true) },
    onEscapeKeyDown: confirming ? (event: KeyboardEvent) => { event.preventDefault(); cancel() } : undefined,
  }
}

function RemovalConfirmation({ message, disabled, onCancel, onRemove }: {
  message: string; disabled: boolean; onCancel: () => void; onRemove: () => void
}) {
  const { t } = useI18n()
  const description = useId()
  return <div className="agent-graph-wiring-confirm">
    <p id={description}>{message}</p>
    <div className="agent-graph-wiring-actions">
      <Button autoFocus type="button" variant="outline" aria-describedby={description} onClick={onCancel}>{t("editor.cancel")}</Button>
      <Button type="button" variant="ghost" className="agent-graph-wiring-danger" aria-describedby={description}
        disabled={disabled} onClick={onRemove}>{t("graphFields.remove")}</Button>
    </div>
  </div>
}

function ArtifactDialog({ definition, node, handoff, artifact, onChange, onClose, disabled, section }: {
  section: React.RefObject<HTMLElement | null>
  definition: AgentGraphDefinitionOutput
  node: Node
  handoff: GraphHandoff
  artifact: GraphArtifactOutput | null
  onChange: (definition: AgentGraphDefinitionOutput) => void
  onClose: () => void
  disabled: boolean
}) {
  const { t } = useI18n()
  const nameField = useRef<HTMLInputElement>(null)
  const focus = useRecordFocus(section, artifact?.id)
  const idField = useRef<HTMLInputElement>(null)
  const [name, setName] = useState(artifact?.name ?? "")
  const [type, setType] = useState<ArtifactType>(artifact?.type ?? "file")
  const [handoffId, setHandoffId] = useState(artifact?.id ?? "")
  const [editedId, setEditedId] = useState(artifact !== null)
  const [required, setRequired] = useState(artifact ? node.outputs.includes(artifact.id) : node.outputs.length < 64)
  const [recipients, setRecipients] = useState<string[]>(() => artifact ? artifactConsumers(handoff, artifact.id) : [])
  const [error, setError] = useState<{ field: "name" | "id" | "recipients"; message: string } | null>(null)
  useFieldErrorFocus(error?.field === "name" ? nameField : error?.field === "id" ? idField : null, error)
  const removal = useRemovalConfirmation()
  const consumers = artifact ? artifactConsumers(handoff, artifact.id) : []
  const targetId = artifact?.id ?? (editedId ? handoffId : artifactIdFor(handoff, name))
  const candidates = definition.nodes.filter(item => item.id !== node.id)

  const recipientBlocked = (recipientId: string) => {
    if (recipients.includes(recipientId)) return false
    const existing = handoff.needs.find(need => need.node_id === recipientId && need.source_node_id === node.id)
    const artifactIds = [...new Set([...(existing?.artifact_ids ?? []), targetId || "artifact"])]
    return needWouldViolateCycle(definition, { node_id: recipientId, source_node_id: node.id, artifact_ids: artifactIds })
  }

  const submit = (event: React.FormEvent) => {
    event.preventDefault()
    event.stopPropagation()
    if (disabled || removal.confirming) return
    const trimmed = name.trim()
    if (!trimmed) return setError({ field: "name", message: t("graphFields.artifactNameRequired") })
    if (artifactNameTaken(handoff, node.id, trimmed, artifact?.id)) return setError({ field: "name", message: t("graphFields.artifactDuplicateName") })
    if (!isGraphId(targetId)) return setError({ field: "id", message: t("graphFields.invalidIdentifier") })
    if (!artifact && (node.outputs.includes(targetId) || handoff.artifact_outputs.some(item => item.id === targetId))) return setError({ field: "id", message: t("graphFields.artifactIdTaken") })
    const next = { id: targetId, node_id: node.id, name: trimmed, type }
    if (artifactOutputWouldViolateCycle(definition, next, recipients)) return setError({ field: "recipients", message: t("graphFields.artifactCycle") })
    focus.record.current = targetId
    onChange(connectArtifactOutput(definition, next, recipients, node.kind === "agent" ? required : undefined))
    onClose()
  }

  return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent className="agent-graph-wiring-dialog" closeLabel={t("common.close")} onEscapeKeyDown={removal.onEscapeKeyDown} onCloseAutoFocus={focus.onCloseAutoFocus}>
      <DialogHeader>
        <DialogTitle>{artifact ? t("graphFields.artifactTitle") : t("graphFields.newArtifact")}</DialogTitle>
        <DialogDescription>{t("graphFields.artifactHelp")}</DialogDescription>
      </DialogHeader>
      <form className="agent-graph-wiring-fields" onSubmit={submit} noValidate>
        <div className="agent-graph-wiring-grid">
          <TextField ref={nameField} label={t("graphFields.artifactName")} value={name} required maxLength={200} disabled={disabled}
            placeholder={t("graphFields.artifactNamePlaceholder")} error={error?.field === "name" && error.message}
            onChange={event => { setName(event.target.value); if (error?.field === "name") setError(null) }} />
          <Field label={t("graphFields.artifactFormat")}>{({ id }) =>
            <Select value={type} disabled={disabled} onValueChange={value => setType(value as ArtifactType)}>
              <SelectTrigger id={id} aria-label={t("graphFields.artifactFormat")}><SelectValue /></SelectTrigger>
              <SelectContent>{(Object.keys(artifactTypeLabel) as ArtifactType[]).map(value =>
                <SelectItem key={value} value={value}>{t(artifactTypeLabel[value])}</SelectItem>)}</SelectContent>
            </Select>
          }</Field>
        </div>
        {node.kind === "agent" && <label className="agent-graph-wiring-choice">
          <Checkbox checked={required} disabled={disabled || (node.outputs.length >= 64 && !node.outputs.includes(targetId))}
            onChange={event => setRequired(event.target.checked)} />
          {t("task.require")}
        </label>}
        <details className="agent-graph-disclosure" open={error?.field === "id" || undefined}>
          <summary>{t("graphFields.artifactHandoffId")} · {targetId}</summary>
          <TextField ref={idField} label={t("graphFields.artifactHandoffId")} value={targetId} required readOnly={artifact !== null}
          disabled={disabled} pattern={graphIdentifierPattern} maxLength={64} description={t("graphFields.artifactHandoffIdHelp")}
          error={error?.field === "id" && error.message}
          onChange={event => { setHandoffId(event.target.value); setEditedId(true); if (error?.field === "id") setError(null) }} />
        </details>
        <fieldset className="agent-graph-wiring-options" disabled={disabled}>
          <legend>{t("graphFields.artifactRecipients")}</legend>
          <p className="ns-field-hint">{t("graphFields.artifactRecipientsHelp")}</p>
          {candidates.length
            ? candidates.map(item => {
              const blocked = recipientBlocked(item.id)
              return <label className="agent-graph-wiring-choice" key={item.id} title={blocked ? t("graphFields.cycle") : undefined}>
                <Checkbox checked={recipients.includes(item.id)} disabled={disabled || blocked}
                  onChange={event => { const checked = event.target.checked; setRecipients(current => checked ? [...current, item.id] : current.filter(id => id !== item.id)); if (error?.field === "recipients") setError(null) }} />
                <span>{item.label}<small>{item.id}</small>{blocked && <small>{t("graphFields.cycle")}</small>}</span>
              </label>
            })
            : <p className="agent-graph-wiring-empty">{t("graphFields.needNoBlocks")}</p>}
        </fieldset>
        {consumers.length > 0 && <p className="ns-field-hint">
          {t("graphFields.artifactInUse", { names: namesOf(definition.nodes, consumers) })}
        </p>}
        {error?.field === "recipients" && <p className="agent-graph-wiring-error" role="alert">{error.message}</p>}
        {removal.confirming
          ? <RemovalConfirmation message={t("graphFields.removeArtifactConfirm")} disabled={disabled || consumers.length > 0}
            onCancel={removal.cancel} onRemove={() => { onChange(removeArtifactOutput(definition, targetId)); onClose() }} />
          : <DialogFooter className="agent-graph-wiring-actions">
            <Button type="submit" disabled={disabled}>{t("editor.saveShort")}</Button>
            <Button type="button" variant="ghost" onClick={onClose}>{t("editor.cancel")}</Button>
            {artifact && <Button type="button" variant="ghost" className="agent-graph-wiring-danger"
              disabled={disabled || artifactIsUsed(handoff, artifact.id)}
              title={artifactIsUsed(handoff, artifact.id) ? t("graphFields.artifactInUse", { names: namesOf(definition.nodes, consumers) }) : undefined}
              {...removal.trigger}>{t("graphFields.removeArtifact")}</Button>}
          </DialogFooter>}
      </form>
    </DialogContent>
  </Dialog>
}

function NeedDialog({ definition, node, handoff, need, sourceOptions, unavailableReason, onChange, onClose, disabled, section }: {
  section: React.RefObject<HTMLElement | null>
  definition: AgentGraphDefinitionOutput
  node: Node
  handoff: GraphHandoff
  need: GraphNeed | null
  sourceOptions: readonly Node[]
  unavailableReason: string | null
  onChange: (definition: AgentGraphDefinitionOutput) => void
  onClose: () => void
  disabled: boolean
}) {
  const { t } = useI18n()
  const sourceField = useId()
  const focus = useRecordFocus(section, need?.source_node_id)
  const [source, setSource] = useState(need?.source_node_id ?? sourceOptions[0]?.id ?? "")
  const [artifactIds, setArtifactIds] = useState<string[]>(need?.artifact_ids ?? [])
  const [error, setError] = useState<string | null>(null)
  const removal = useRemovalConfirmation()
  const sources = artifactsOf(handoff, source)
  const validSource = sourceOptions.some(item => item.id === source)

  const submit = (event: React.FormEvent) => {
    event.preventDefault()
    event.stopPropagation()
    if (disabled || removal.confirming) return
    if (!validSource) return setError(t("graphFields.needSourceRequired"))
    let next = definition
    if (need && need.source_node_id !== source) next = removeNeed(next, node.id, need.source_node_id)
    focus.record.current = source
    onChange(upsertNeed(next, { node_id: node.id, source_node_id: source, artifact_ids: artifactIds.filter(id => sources.some(item => item.id === id)) }))
    onClose()
  }

  return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent className="agent-graph-wiring-dialog" closeLabel={t("common.close")} onEscapeKeyDown={removal.onEscapeKeyDown} onCloseAutoFocus={focus.onCloseAutoFocus}>
      <DialogHeader>
        <DialogTitle>{need ? t("graphFields.needTitle") : t("graphFields.newNeed")}</DialogTitle>
        <DialogDescription>{t("graphFields.needHelp")}</DialogDescription>
      </DialogHeader>
      <form className="agent-graph-wiring-fields" onSubmit={submit} noValidate>
        {unavailableReason ? <p className="agent-graph-wiring-empty">{unavailableReason}</p> : <div className="ns-field">
          <Label htmlFor={sourceField}>{t("graphFields.needSource")}</Label>
          <Select value={validSource ? source : ""} disabled={disabled} onValueChange={value => { setSource(value); setArtifactIds([]); setError(null) }}>
            <SelectTrigger id={sourceField} aria-label={t("graphFields.needSource")}><SelectValue placeholder={t("graphFields.needSourcePlaceholder")} /></SelectTrigger>
            <SelectContent>{sourceOptions.map(item =>
              <SelectItem key={item.id} value={item.id}>{item.label} · {item.id}</SelectItem>)}</SelectContent>
          </Select>
        </div>}
        {validSource && <fieldset className="agent-graph-wiring-options" disabled={disabled}>
          <legend>{t("graphFields.needArtifacts")}</legend>
          <p className="ns-field-hint">{t("graphFields.needArtifactsHelp")}</p>
          {sources.length
            ? sources.map(item => <label className="agent-graph-wiring-choice" key={item.id}>
              <Checkbox checked={artifactIds.includes(item.id)}
                onChange={event => { const checked = event.target.checked; setArtifactIds(current => checked ? [...current, item.id] : current.filter(id => id !== item.id)); setError(null) }} />
              <span>{item.name}<small>{t(artifactTypeLabel[item.type])}</small></span>
            </label>)
            : <p className="agent-graph-wiring-empty">{t("graphFields.needNoArtifacts")}</p>}
        </fieldset>}
        {error && <p className="agent-graph-wiring-error" role="alert">{error}</p>}
        {removal.confirming
          ? <RemovalConfirmation message={t("graphFields.removeNeedConfirm")} disabled={disabled}
            onCancel={removal.cancel} onRemove={() => { onChange(removeNeed(definition, node.id, need?.source_node_id ?? source)); onClose() }} />
          : <DialogFooter className="agent-graph-wiring-actions">
            <Button type="submit" disabled={disabled || !validSource}>{t("editor.saveShort")}</Button>
            <Button type="button" variant="ghost" onClick={onClose}>{t("editor.cancel")}</Button>
            {need && <Button type="button" variant="ghost" className="agent-graph-wiring-danger" disabled={disabled}
              {...removal.trigger}>{t("graphFields.removeNeed")}</Button>}
          </DialogFooter>}
      </form>
    </DialogContent>
  </Dialog>
}

export function OutcomeDestination({ definition, nodeId, outcome }: {
  definition: AgentGraphDefinitionOutput; nodeId: string; outcome: string
}) {
  const { t } = useI18n()
  const targets = outcomeTargets(definition, nodeId, outcome)
  const unconfigured = outcomeTransitionState(definition, nodeId, outcome) === "unconfigured"
  return <span className={`agent-graph-wiring-targets${unconfigured ? " agent-graph-wiring-unconfigured" : ""}`}>
    {unconfigured
      ? <><AlertTriangle size={14} aria-hidden="true" /><span>{t("editor.unconfiguredTransition")}</span></>
      : targets.length ? namesOf(definition.nodes, targets) : t("editor.endBranch")}
  </span>
}

export function NodeTransitionsPanel({ definition, nodeId, onChange, disabled = false, onOpenTransition, requestedOutcome, onEscapeRoute, onCloseRoute, onPending }: AgentGraphNodeWiringProps & {
  onPending: (field: string | null) => void
  /** Opens the incoming source route in the editor; the list stays readable without it. */
  onOpenTransition?: (sourceId: string, outcome: string) => void
  /** Opens and focuses a specific outcome's target control when clicked on the graph. */
  requestedOutcome?: { outcome: string; nonce: number } | null
  /** Called when Escape closes an opened route editor without saving, to return focus to the graph edge. */
  onEscapeRoute?: () => void
  onCloseRoute?: () => void
}) {
  const { t } = useI18n()
  const node = definition.nodes.find(item => item.id === nodeId)
  const [editing, setEditing] = useState<string | null>(null)
  const [focusTargetNonce, setFocusTargetNonce] = useState(0)
  const { pending, report } = usePendingFieldReport((_, field) => onPending(field))
  const routes = useRef<HTMLDivElement>(null)
  const returnIndex = useRef<number | null>(null)

  useEffect(() => {
    if (editing !== null || pending || returnIndex.current === null) return
    const rows = routes.current?.querySelectorAll<HTMLButtonElement>("[data-outcome-row]")
    if (rows?.length) rows[Math.min(returnIndex.current, rows.length - 1)].focus()
    returnIndex.current = null
  }, [editing, pending])

  useEffect(() => {
    if (!requestedOutcome || !node) return
    if (node.outcomes.includes(requestedOutcome.outcome)) {
      setEditing(requestedOutcome.outcome)
      setFocusTargetNonce(requestedOutcome.nonce)
    }
  }, [requestedOutcome?.nonce, requestedOutcome?.outcome])

  if (!node) return null
  const add = () => {
    const next = addNodeOutcome(definition, node.id)
    if (next === definition) return
    onChange(next)
    setEditing(next.nodes.find(item => item.id === node.id)?.outcomes.at(-1) ?? null)
  }
  return <div className="agent-graph-wiring">
    <h3>{t("task.where")}</h3>
    <div className="agent-graph-wiring-routes" ref={routes}>
      {node.outcomes.map((outcome, index) => {
        const state = outcomeTransitionState(definition, node.id, outcome)
        const targets = outcomeTargets(definition, node.id, outcome)
        const open = editing === outcome
        const hintKey = outcomeHintKey(node, outcome)
        const unconfigured = state === "unconfigured"
        const requested = requestedOutcome?.outcome === outcome && focusTargetNonce > 0
        const close = (returnToOrigin?: () => void) => {
          setEditing(null)
          if (requested && returnToOrigin) returnToOrigin()
          else returnIndex.current = index
        }
        return <div className={`agent-graph-wiring-route-item${open ? " agent-graph-wiring-route-open" : ""}${unconfigured ? " agent-graph-wiring-route-unconfigured" : ""}`} key={outcome}>
          <button type="button" className="agent-graph-wiring-route" aria-expanded={open}
            data-outcome-row={outcome} disabled={disabled || pending}
            onClick={() => { setFocusTargetNonce(0); setEditing(open ? null : outcome) }}>
            <span className="agent-graph-route-outcome">{outcome}</span>
            <span className="agent-graph-wiring-arrow" aria-hidden="true">→</span>
            <OutcomeDestination definition={definition} nodeId={node.id} outcome={outcome} />
            {unconfigured && !open
              ? <span className="agent-graph-wiring-configure-cta">{t("editor.configureTransition")}</span>
              : <Pencil aria-hidden="true" />}
          </button>
          {hintKey && <p className="ns-field-hint agent-graph-wiring-hint">{t(hintKey)}</p>}
          {open && <RouteEditor key={`${node.id}:${outcome}:${focusTargetNonce}:${state}:${targets.join(",")}`} definition={definition} node={node} report={report}
            outcome={outcome} disabled={disabled} focusTarget={requested}
            onChange={onChange} onClose={() => close(onCloseRoute)} onEscape={() => close(onEscapeRoute)} />}
        </div>
      })}
    </div>
    <Button type="button" variant="outline" size="sm" disabled={disabled || pending || node.outcomes.length >= 32 || definition.edges.length >= maxGraphEdges}
      className="agent-graph-wiring-add" onClick={add}><Plus />{t("editor.addTransition")}</Button>
    <AgentGraphIncomingTransitions node={node} nodes={definition.nodes} edges={definition.edges}
      onOpen={onOpenTransition} disabled={disabled || pending} />
  </div>
}

function RouteEditor({ definition, node, outcome, onChange, onClose, onEscape, disabled, report, focusTarget = false }: {
  definition: AgentGraphDefinitionOutput
  node: Node
  outcome: string
  onChange: (definition: AgentGraphDefinitionOutput) => void
  onClose: () => void
  onEscape?: () => void
  disabled: boolean
  report: PendingChange
  focusTarget?: boolean
}) {
  const { t } = useI18n()
  const keyField = useId()
  const keyInput = useRef<HTMLInputElement>(null)
  const [keyError, setKeyError] = useState<{ message: string } | null>(null)
  useFieldErrorFocus(keyInput, keyError)
  const directionName = useId()
  const stepsRadioRef = useRef<HTMLInputElement>(null)
  const endRadioRef = useRef<HTMLInputElement>(null)
  const transitionState = outcomeTransitionState(definition, node.id, outcome)
  const initialTargets = outcomeTargets(definition, node.id, outcome)
  const [key, setKey] = useState(outcome)
  const initialDirection = transitionState === "unconfigured" ? "" : transitionState === "end" ? "end" : "steps"
  const [direction, setDirection] = useState<"steps" | "end" | "">(initialDirection)
  const [targets, setTargets] = useState<string[]>(initialTargets)
  const search = useListSearch()
  const [error, setError] = useState<string | null>(null)
  const removal = useRemovalConfirmation()
  const candidates = definition.nodes.filter(item => item.id !== node.id || initialTargets.includes(item.id))
  const filter = search.value.trim().toLocaleLowerCase()
  const shown = candidates.filter(item => `${item.label} ${item.id}`.toLocaleLowerCase().includes(filter))
  const mapped = outcomeIsMapped(node, outcome)
  const protectedEnd = protectedEndReason(definition, node, outcome)
  const blockedDelete = node.outcomes.length <= 1 || mapped || Boolean(protectedEnd)
  const pending = usePendingField(report, keyField)
  const edited = key !== outcome || direction !== initialDirection || targets.join(",") !== initialTargets.join(",")
  useEffect(() => { pending(edited) }, [pending, edited])

  useEffect(() => {
    if (!focusTarget) return
    const targetControl = direction === "end" ? endRadioRef.current : stepsRadioRef.current
    if (!targetControl) return
    targetControl.focus()
    if (typeof targetControl.scrollIntoView === "function") {
      targetControl.scrollIntoView({ block: "nearest", inline: "nearest" })
    }
  }, [focusTarget])

  const toggle = (targetId: string, checked: boolean) => {
    setTargets(current => checked ? [...current, targetId] : current.filter(id => id !== targetId))
    setError(null)
  }

  const apply = () => {
    if (disabled || removal.confirming) return
    const nextKey = key.trim()
    if (!isGraphId(nextKey)) return setKeyError({ message: t("graphFields.invalidIdentifier") })
    if (nextKey !== outcome && node.outcomes.includes(nextKey)) return setKeyError({ message: t("editor.outcomeTaken") })
    if (!direction) return setError(t("editor.chooseDirection"))
    if (direction === "steps" && targets.length === 0) return setError(t("editor.noTargets"))
    const renamed = nextKey === outcome ? definition : renameNodeOutcome(definition, node.id, outcome, nextKey)
    if (protectedEnd && direction !== "end") return setError(t(linkErrorKeys[protectedEnd]))
    const next = setOutcomeTargets(renamed, node.id, nextKey, direction === "end" ? [] : targets)
    if (next.edges.length > maxGraphEdges) return setError(t("editor.linkLimit"))
    if (introducesCycleViolation(definition, next)) return setError(t("editor.linkCycle"))
    onChange(next)
    onClose()
  }

  return <div className="agent-graph-wiring-route-form" role="group" aria-label={`${t("editor.transitions")}: ${outcome}`}
    onKeyDown={event => {
      if (event.key === "Escape" && !event.nativeEvent.isComposing) {
        event.preventDefault()
        event.stopPropagation()
        if (removal.confirming) return removal.cancel()
        if (onEscape) onEscape()
        else onClose()
      }
    }}>
    <TextField ref={keyInput} id={keyField} label={t("editor.outcomeLabel")} value={key} required disabled={disabled}
      pattern={graphIdentifierPattern} maxLength={64} placeholder="success" error={keyError?.message}
      onChange={event => { setKey(event.target.value); setKeyError(null); setError(null) }}
      onKeyDown={event => { if (event.key === "Enter" && !event.nativeEvent.isComposing) { event.preventDefault(); apply() } }} />
    <fieldset className="agent-graph-wiring-options" disabled={disabled}>
      <legend>{t("graphs.destination")}</legend>
      <label className="agent-graph-wiring-choice">
        <input ref={stepsRadioRef} type="radio" name={directionName} value="steps" checked={direction === "steps"} disabled={Boolean(protectedEnd)}
          onChange={() => { setDirection("steps"); setError(null) }} />
        <span>{t("editor.continueToBlocks")}</span>
      </label>
      <label className="agent-graph-wiring-choice">
        <input ref={endRadioRef} type="radio" name={directionName} value="end" checked={direction === "end"}
          onChange={() => { setDirection("end"); setError(null) }} />
        <span>{t("editor.endBranchOption")}</span>
      </label>
    </fieldset>
    {protectedEnd && <p className="ns-field-hint">{t(linkErrorKeys[protectedEnd])}</p>}
    {direction === "steps" && <fieldset className="agent-graph-wiring-options" disabled={disabled}>
      <legend>{t("editor.nextBlocks")}</legend>
      {candidates.length > 8 && <ProductListSearch search={search} label={t("editor.searchBlock")}
        placeholder={t("editor.searchBlock")} inputProps={{ disabled: disabled || removal.confirming }} />}
      {shown.map(item => {
        const selected = targets.includes(item.id)
        const blocked = !selected && outcomeTargetWouldViolateCycle(definition, node.id, outcome, [...targets, item.id])
        return <label className="agent-graph-wiring-choice" key={item.id} title={blocked ? t("editor.outcomeCycle") : undefined}>
          <Checkbox checked={selected} disabled={disabled || blocked} onChange={event => toggle(item.id, event.target.checked)} />
          <span>{item.label || item.id}{blocked && <small>{t("editor.outcomeCycle")}</small>}</span>
        </label>
      })}
      {shown.length === 0 && <p className="agent-graph-wiring-empty" role="status">{t("editor.noBlockMatch")}</p>}
    </fieldset>}
    {error && <p className="agent-graph-wiring-error" role="alert">{error}</p>}
    {removal.confirming
      ? <RemovalConfirmation message={t("editor.deleteTransitionConfirm")} disabled={disabled || blockedDelete}
        onCancel={removal.cancel} onRemove={() => { onChange(removeNodeOutcome(definition, node.id, outcome)); onClose() }} />
      : <div className="agent-graph-wiring-actions">
        <Button type="button" disabled={disabled} onClick={apply}>{t("editor.saveShort")}</Button>
        <Button type="button" variant="ghost" onClick={onClose}>{t("editor.cancel")}</Button>
        <Button type="button" variant="ghost" className="agent-graph-wiring-danger" disabled={disabled || blockedDelete}
          title={mapped ? t("editor.outcomeMapped") : undefined}
          {...removal.trigger}><Trash2 />{t("editor.deleteTransition")}</Button>
      </div>}
  </div>
}
