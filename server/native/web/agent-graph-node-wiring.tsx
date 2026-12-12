import React, { useEffect, useId, useRef, useState } from "react"
import { AlertTriangle, Pencil, Plus, Trash2 } from "lucide-react"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Button, Checkbox, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Input } from "@/components/ui"
import { useI18n } from "./i18n"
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
import "./agent-graph-node-wiring.css"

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

export function NodeDataPanel({ definition, nodeId, onChange, disabled = false }: AgentGraphNodeWiringProps) {
  const { t } = useI18n()
  const node = definition.nodes.find(item => item.id === nodeId)
  const [editing, setEditing] = useState<{ kind: "artifact"; id: string } | { kind: "need"; sourceId: string } | null>(null)
  if (!node) return null
  if (node.kind === "evidence_gate") return <div className="agent-graph-wiring">
    <p className="ns-muted">{t("graphFields.gateDataHelp")}</p>
  </div>
  const handoff = readGraphHandoff(definition)
  const artifacts = artifactsOf(handoff, node.id)
  const needs = needsOf(handoff, node.id)
  const canAddArtifact = !disabled && artifacts.length < 512
  const canAddNeed = !disabled && needs.length < 512
  const sourceOptions = definition.nodes.filter(item => item.id !== node.id &&
    !needWouldViolateCycle(definition, { node_id: node.id, source_node_id: item.id, artifact_ids: [] }))
  const cycle = !sourceOptions.length && definition.nodes.length > 1 ? findGraphCycle(definition) : null
  const unavailableReason = sourceOptions.length > 0 ? null
    : definition.nodes.length === 1 ? t("graphFields.needNoBlocks")
    : cycle ? t("graphFields.needExistingCycle", { path: cycle.map(id => nodeName(definition.nodes, id)).join(" → ") })
    : t("graphFields.needNoSource")
  return <>
    <div className="agent-graph-wiring">
      <section className="agent-graph-wiring-section" aria-label={t("graphFields.dependsOn")}>
        <div className="agent-graph-wiring-head">
          <h3>{t("graphFields.dependsOn")}</h3>
          {!unavailableReason && <Button type="button" variant="outline" size="sm" disabled={!canAddNeed} onClick={() => setEditing({ kind: "need", sourceId: "" })}>
            <Plus />{t("graphFields.linkBlock")}
          </Button>}
        </div>
        {needs.length
          ? <ul className="agent-graph-wiring-list">{needs.map(need => {
            const names = need.artifact_ids.map(id => artifactById(handoff, id)?.name ?? id)
            return <li key={need.source_node_id}>
              <div className="agent-graph-wiring-record">
                <div className="agent-graph-wiring-name"><strong>{nodeName(definition.nodes, need.source_node_id)}</strong></div>
                <p className="agent-graph-wiring-meta">{names.length ? names.join(" · ") : t("graphFields.waitOnly")}</p>
              </div>
              <Button type="button" variant="ghost" size="icon-sm" className="agent-graph-wiring-edit"
                aria-label={t("graphFields.editDependency", { name: nodeName(definition.nodes, need.source_node_id) })}
                disabled={disabled} onClick={() => setEditing({ kind: "need", sourceId: need.source_node_id })}><Pencil /></Button>
            </li>
          })}</ul>
          : <p className="agent-graph-wiring-empty">{unavailableReason ?? t("graphFields.noDependencies")}</p>}
      </section>
      <section className="agent-graph-wiring-section" aria-label={t("graphFields.outputArtifacts")}>
        <div className="agent-graph-wiring-head">
          <h3>{t("graphFields.outputArtifacts")}</h3>
          <Button type="button" variant="outline" size="sm" disabled={!canAddArtifact} onClick={() => setEditing({ kind: "artifact", id: "" })}>
            <Plus />{t("graphFields.addArtifact")}
          </Button>
        </div>
        {artifacts.length
          ? <ul className="agent-graph-wiring-list">{artifacts.map(artifact => {
            const consumers = artifactConsumers(handoff, artifact.id)
            return <li key={artifact.id}>
              <div className="agent-graph-wiring-record">
                <div className="agent-graph-wiring-name">
                  <strong>{artifact.name}</strong>
                  <small>{t(artifactTypeLabel[artifact.type])}</small>
                  <code>{artifact.id}</code>
                </div>
                <p className="agent-graph-wiring-meta">{consumers.length
                  ? t("graphFields.receivedBy", { names: namesOf(definition.nodes, consumers) })
                  : t("graphFields.staysWithBlock")}</p>
              </div>
              <Button type="button" variant="ghost" size="icon-sm" className="agent-graph-wiring-edit"
                aria-label={t("graphFields.editArtifact", { name: artifact.name })}
                disabled={disabled} onClick={() => setEditing({ kind: "artifact", id: artifact.id })}><Pencil /></Button>
            </li>
          })}</ul>
          : <p className="agent-graph-wiring-empty">{t("graphFields.noArtifacts")}</p>}
      </section>
    </div>
    {editing?.kind === "artifact" && <ArtifactDialog key={`artifact:${editing.id}`} definition={definition} node={node}
      handoff={handoff} artifact={artifactById(handoff, editing.id) ?? null} disabled={disabled}
      onClose={() => setEditing(null)} onChange={onChange} />}
    {editing?.kind === "need" && <NeedDialog key={`need:${editing.sourceId}`} definition={definition} node={node}
      handoff={handoff} need={handoff.needs.find(item => item.node_id === node.id && item.source_node_id === editing.sourceId) ?? null}
      sourceOptions={sourceOptions} unavailableReason={unavailableReason} disabled={disabled}
      onClose={() => setEditing(null)} onChange={onChange} />}
  </>
}

function ArtifactDialog({ definition, node, handoff, artifact, onChange, onClose, disabled }: {
  definition: AgentGraphDefinitionOutput
  node: Node
  handoff: GraphHandoff
  artifact: GraphArtifactOutput | null
  onChange: (definition: AgentGraphDefinitionOutput) => void
  onClose: () => void
  disabled: boolean
}) {
  const { t } = useI18n()
  const nameField = useId()
  const idField = useId()
  const formatField = useId()
  const [name, setName] = useState(artifact?.name ?? "")
  const [type, setType] = useState<ArtifactType>(artifact?.type ?? "file")
  const [handoffId, setHandoffId] = useState(artifact?.id ?? "")
  const [editedId, setEditedId] = useState(artifact !== null)
  const [recipients, setRecipients] = useState<string[]>(() => artifact ? artifactConsumers(handoff, artifact.id) : [])
  const [error, setError] = useState<string | null>(null)
  const [confirming, setConfirming] = useState(false)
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
    if (disabled) return
    const trimmed = name.trim()
    if (!isGraphId(targetId)) return setError(t("graphFields.artifactIdInvalid"))
    if (!trimmed) return setError(t("graphFields.artifactNameRequired"))
    if (artifactNameTaken(handoff, node.id, trimmed, artifact?.id)) return setError(t("graphFields.artifactDuplicateName"))
    if (!artifact && handoff.artifact_outputs.some(item => item.id === targetId)) return setError(t("graphFields.artifactIdTaken"))
    const next = { id: targetId, node_id: node.id, name: trimmed, type }
    if (artifactOutputWouldViolateCycle(definition, next, recipients)) return setError(t("graphFields.artifactCycle"))
    onChange(connectArtifactOutput(definition, next, recipients))
    onClose()
  }

  return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent className="agent-graph-wiring-dialog" closeLabel={t("common.close")}>
      <DialogHeader>
        <DialogTitle>{artifact ? t("graphFields.artifactTitle") : t("graphFields.newArtifact")}</DialogTitle>
        <DialogDescription>{t("graphFields.artifactHelp")}</DialogDescription>
      </DialogHeader>
      <form className="agent-graph-wiring-fields" onSubmit={submit} noValidate>
        <div className="agent-graph-wiring-grid">
          <div className="ns-field">
            <Label htmlFor={nameField}>{t("graphFields.artifactName")}</Label>
            <Input id={nameField} value={name} required maxLength={200} disabled={disabled}
              placeholder={t("graphFields.artifactNamePlaceholder")}
              onChange={event => { setName(event.target.value); setError(null) }} />
          </div>
          <div className="ns-field">
            <Label htmlFor={formatField}>{t("graphFields.artifactFormat")}</Label>
            <Select value={type} disabled={disabled} onValueChange={value => setType(value as ArtifactType)}>
              <SelectTrigger id={formatField} aria-label={t("graphFields.artifactFormat")}><SelectValue /></SelectTrigger>
              <SelectContent>{(Object.keys(artifactTypeLabel) as ArtifactType[]).map(value =>
                <SelectItem key={value} value={value}>{t(artifactTypeLabel[value])}</SelectItem>)}</SelectContent>
            </Select>
          </div>
        </div>
        <div className="ns-field">
          <Label htmlFor={idField}>{t("graphFields.artifactHandoffId")}</Label>
          <Input id={idField} value={targetId} required readOnly={artifact !== null} disabled={disabled}
            pattern={graphIdentifierPattern} maxLength={64} aria-describedby={`${idField}-help`}
            onChange={event => { setHandoffId(event.target.value); setEditedId(true); setError(null) }} />
          <p id={`${idField}-help`} className="ns-field-hint">{t("graphFields.artifactHandoffIdHelp")}</p>
        </div>
        <fieldset className="agent-graph-wiring-options" disabled={disabled}>
          <legend>{t("graphFields.artifactRecipients")}</legend>
          <p className="ns-field-hint">{t("graphFields.artifactRecipientsHelp")}</p>
          {candidates.length
            ? candidates.map(item => {
              const blocked = recipientBlocked(item.id)
              return <label className="agent-graph-wiring-choice" key={item.id} title={blocked ? t("graphFields.cycle") : undefined}>
                <Checkbox checked={recipients.includes(item.id)} disabled={disabled || blocked}
                  onChange={event => { const checked = event.target.checked; setRecipients(current => checked ? [...current, item.id] : current.filter(id => id !== item.id)); setError(null) }} />
                <span>{item.label}<small>{item.id}</small>{blocked && <small>{t("graphFields.cycle")}</small>}</span>
              </label>
            })
            : <p className="agent-graph-wiring-empty">{t("graphFields.needNoBlocks")}</p>}
        </fieldset>
        {consumers.length > 0 && <p className="agent-graph-wiring-error" role="alert">
          {t("graphFields.artifactInUse", { names: namesOf(definition.nodes, consumers) })}
        </p>}
        {error && <p className="agent-graph-wiring-error" role="alert">{error}</p>}
        {confirming
          ? <div className="agent-graph-wiring-confirm">
            <p>{t("graphFields.removeArtifactConfirm")}</p>
            <div className="agent-graph-wiring-actions">
              <Button type="button" variant="outline" onClick={() => setConfirming(false)}>{t("editor.cancel")}</Button>
              <Button type="button" variant="ghost" className="agent-graph-wiring-danger"
                onClick={() => { onChange(removeArtifactOutput(definition, targetId)); onClose() }}>{t("graphFields.remove")}</Button>
            </div>
          </div>
          : <DialogFooter className="agent-graph-wiring-actions">
            <Button type="submit" disabled={disabled}>{t("editor.saveShort")}</Button>
            <Button type="button" variant="ghost" onClick={onClose}>{t("editor.cancel")}</Button>
            {artifact && <Button type="button" variant="ghost" className="agent-graph-wiring-danger"
              disabled={disabled || artifactIsUsed(handoff, artifact.id)}
              title={artifactIsUsed(handoff, artifact.id) ? t("graphFields.artifactInUse", { names: namesOf(definition.nodes, consumers) }) : undefined}
              onClick={() => setConfirming(true)}>{t("graphFields.removeArtifact")}</Button>}
          </DialogFooter>}
      </form>
    </DialogContent>
  </Dialog>
}

function NeedDialog({ definition, node, handoff, need, sourceOptions, unavailableReason, onChange, onClose, disabled }: {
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
  const [source, setSource] = useState(need?.source_node_id ?? sourceOptions[0]?.id ?? "")
  const [artifactIds, setArtifactIds] = useState<string[]>(need?.artifact_ids ?? [])
  const [error, setError] = useState<string | null>(null)
  const [confirming, setConfirming] = useState(false)
  const sources = artifactsOf(handoff, source)
  const validSource = sourceOptions.some(item => item.id === source)

  const submit = (event: React.FormEvent) => {
    event.preventDefault()
    event.stopPropagation()
    if (disabled) return
    if (!validSource) return setError(t("graphFields.needSourceRequired"))
    let next = definition
    if (need && need.source_node_id !== source) next = removeNeed(next, node.id, need.source_node_id)
    onChange(upsertNeed(next, { node_id: node.id, source_node_id: source, artifact_ids: artifactIds.filter(id => sources.some(item => item.id === id)) }))
    onClose()
  }

  return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent className="agent-graph-wiring-dialog" closeLabel={t("common.close")}>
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
        {confirming
          ? <div className="agent-graph-wiring-confirm">
            <p>{t("graphFields.removeNeedConfirm")}</p>
            <div className="agent-graph-wiring-actions">
              <Button type="button" variant="outline" onClick={() => setConfirming(false)}>{t("editor.cancel")}</Button>
              <Button type="button" variant="ghost" className="agent-graph-wiring-danger"
                onClick={() => { onChange(removeNeed(definition, node.id, need?.source_node_id ?? source)); onClose() }}>{t("graphFields.remove")}</Button>
            </div>
          </div>
          : <DialogFooter className="agent-graph-wiring-actions">
            <Button type="submit" disabled={disabled || !validSource}>{t("editor.saveShort")}</Button>
            <Button type="button" variant="ghost" onClick={onClose}>{t("editor.cancel")}</Button>
            {need && <Button type="button" variant="ghost" className="agent-graph-wiring-danger" disabled={disabled}
              onClick={() => setConfirming(true)}>{t("graphFields.removeNeed")}</Button>}
          </DialogFooter>}
      </form>
    </DialogContent>
  </Dialog>
}

export function NodeTransitionsPanel({ definition, nodeId, onChange, disabled = false, onOpenTransition, requestedOutcome, onEscapeRoute, onPending }: AgentGraphNodeWiringProps & {
  onPending: (field: string | null) => void
  /** Opens the incoming source route in the editor; the list stays readable without it. */
  onOpenTransition?: (sourceId: string, outcome: string) => void
  /** Opens and focuses a specific outcome's target control when clicked on the graph. */
  requestedOutcome?: { outcome: string; nonce: number } | null
  /** Called when Escape closes an opened route editor without saving, to return focus to the graph edge. */
  onEscapeRoute?: () => void
}) {
  const { t } = useI18n()
  const node = definition.nodes.find(item => item.id === nodeId)
  const [editing, setEditing] = useState<string | null>(null)
  const [focusTargetNonce, setFocusTargetNonce] = useState(0)
  const { pending, report } = usePendingFieldReport((_, field) => onPending(field))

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
    <p className="ns-muted">{t("editor.transitionsHelp")}</p>
    <div className="agent-graph-wiring-routes">
      {node.outcomes.map(outcome => {
        const state = outcomeTransitionState(definition, node.id, outcome)
        const targets = outcomeTargets(definition, node.id, outcome)
        const open = editing === outcome
        const hintKey = outcomeHintKey(node, outcome)
        const unconfigured = state === "unconfigured"
        return <div className={`agent-graph-wiring-route-item${open ? " agent-graph-wiring-route-open" : ""}${unconfigured ? " agent-graph-wiring-route-unconfigured" : ""}`} key={outcome}>
          <button type="button" className="agent-graph-wiring-route" aria-expanded={open}
            data-outcome-row={outcome} disabled={disabled || pending}
            onClick={() => setEditing(open ? null : outcome)}>
            <code>{outcome}</code>
            <span className="agent-graph-wiring-arrow" aria-hidden="true">→</span>
            <span className={`agent-graph-wiring-targets${unconfigured ? " agent-graph-wiring-unconfigured" : ""}`}>
              {unconfigured
                ? <><AlertTriangle size={14} aria-hidden="true" /><span>{t("editor.unconfiguredTransition")}</span></>
                : targets.length ? namesOf(definition.nodes, targets) : t("editor.endBranch")}
            </span>
            {unconfigured && !open
              ? <span className="agent-graph-wiring-configure-cta">{t("editor.configureTransition")}</span>
              : <Pencil aria-hidden="true" />}
          </button>
          {hintKey && <p className="ns-field-hint agent-graph-wiring-hint">{t(hintKey)}</p>}
          {open && <RouteEditor key={`${node.id}:${outcome}:${focusTargetNonce}:${state}:${targets.join(",")}`} definition={definition} node={node} report={report}
            outcome={outcome} disabled={disabled} focusTarget={requestedOutcome?.outcome === outcome && focusTargetNonce > 0}
            onChange={onChange} onClose={() => setEditing(null)}
            onEscape={() => { setEditing(null); onEscapeRoute?.() }} />}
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
  const directionName = useId()
  const stepsRadioRef = useRef<HTMLInputElement>(null)
  const endRadioRef = useRef<HTMLInputElement>(null)
  const transitionState = outcomeTransitionState(definition, node.id, outcome)
  const initialTargets = outcomeTargets(definition, node.id, outcome)
  const [key, setKey] = useState(outcome)
  const initialDirection = transitionState === "unconfigured" ? "" : transitionState === "end" ? "end" : "steps"
  const [direction, setDirection] = useState<"steps" | "end" | "">(initialDirection)
  const [targets, setTargets] = useState<string[]>(initialTargets)
  const [query, setQuery] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [confirming, setConfirming] = useState(false)
  const candidates = definition.nodes.filter(item => item.id !== node.id || initialTargets.includes(item.id))
  const filter = query.trim().toLocaleLowerCase()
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
    if (disabled) return
    const nextKey = key.trim()
    if (!isGraphId(nextKey)) return setError(t("editor.outcomeNameInvalid"))
    if (nextKey !== outcome && node.outcomes.includes(nextKey)) return setError(t("editor.outcomeTaken"))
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
      if (event.key === "Escape") {
        event.preventDefault()
        event.stopPropagation()
        if (onEscape) onEscape()
        else onClose()
      }
    }}>
    <div className="ns-field">
      <Label htmlFor={keyField}>{t("editor.outcomeLabel")}</Label>
      <Input id={keyField} value={key} required disabled={disabled} pattern={graphIdentifierPattern} maxLength={64}
        placeholder="success" onChange={event => { setKey(event.target.value); setError(null) }}
        onKeyDown={event => { if (event.key === "Enter") { event.preventDefault(); apply() } }} />
    </div>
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
      <p className="ns-field-hint">{t("editor.nextBlocksHelp")}</p>
      {candidates.length > 8 && <Input type="search" className="agent-graph-wiring-search" aria-label={t("editor.searchBlock")}
        placeholder={t("editor.searchBlock")} value={query} onChange={event => setQuery(event.target.value)} />}
      {shown.map(item => {
        const selected = targets.includes(item.id)
        const blocked = !selected && outcomeTargetWouldViolateCycle(definition, node.id, outcome, [...targets, item.id])
        return <label className="agent-graph-wiring-choice" key={item.id} title={blocked ? t("editor.outcomeCycle") : undefined}>
          <Checkbox checked={selected} disabled={disabled || blocked} onChange={event => toggle(item.id, event.target.checked)} />
          <span>{item.label}<small>{item.id}</small>{blocked && <small>{t("editor.outcomeCycle")}</small>}</span>
        </label>
      })}
      {shown.length === 0 && <p className="agent-graph-wiring-empty">{t("editor.noBlockMatch")}</p>}
    </fieldset>}
    {error && <p className="agent-graph-wiring-error" role="alert">{error}</p>}
    {confirming
      ? <div className="agent-graph-wiring-confirm">
        <p>{t("editor.deleteTransitionConfirm")}</p>
        <div className="agent-graph-wiring-actions">
          <Button type="button" variant="outline" onClick={() => setConfirming(false)}>{t("editor.cancel")}</Button>
          <Button type="button" variant="ghost" className="agent-graph-wiring-danger"
            onClick={() => { onChange(removeNodeOutcome(definition, node.id, outcome)); onClose() }}>{t("graphFields.remove")}</Button>
        </div>
      </div>
      : <div className="agent-graph-wiring-actions">
        <Button type="button" disabled={disabled} onClick={apply}>{t("editor.saveShort")}</Button>
        <Button type="button" variant="ghost" onClick={onClose}>{t("editor.cancel")}</Button>
        <Button type="button" variant="ghost" className="agent-graph-wiring-danger" disabled={disabled || blockedDelete}
          title={mapped ? t("editor.outcomeMapped") : undefined}
          onClick={() => setConfirming(true)}><Trash2 />{t("editor.deleteTransition")}</Button>
      </div>}
  </div>
}
