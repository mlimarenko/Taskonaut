import React, { useEffect, useId, useRef, useState } from "react"
import { Pencil, Plus, Trash2 } from "lucide-react"
import { Button, Checkbox, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Textarea, TextField } from "@/components/ui"
import { Label } from "@/components/ui/label"
import type { AgentGraphDefinitionOutput, EvidenceVerdict } from "./generated/api"
import { Choice } from "./agent-graph-choice"
import { choiceIssue, removeDecisionChoice, saveDecisionChoice, type DecisionChoiceError } from "./agent-graph-decision-model"
import { outcomeTargets, outcomeTransitionState, protectedEndReason } from "./agent-graph-node-wiring-model"
import { useI18n } from "./i18n"
import { ProductListSearch, useListSearch } from "./product-list"

type Definition = AgentGraphDefinitionOutput
type Decision = Extract<Definition["nodes"][number], { kind: "decision" }>
type Gate = Extract<Definition["nodes"][number], { kind: "evidence_gate" }>
type Props = {
  definition: Definition
  node: Decision
  disabled?: boolean
  onChange: (next: Definition) => void
}

export function DecisionChoices({ definition, node, disabled, onChange, requested, onClose }: Props & {
  requested?: { outcome: string; nonce: number } | null
  onClose?: () => void
}) {
  const { t } = useI18n()
  const [editing, setEditing] = useState<string | null>(null)
  const section = useRef<HTMLElement>(null)
  const focus = useRef("")
  const gate = definition.nodes.find((item): item is Gate => item.kind === "evidence_gate" && item.deciders.includes(node.id))
  useEffect(() => {
    if (requested && !disabled && node.outcomes.includes(requested.outcome)) setEditing(requested.outcome)
  }, [requested?.nonce, requested?.outcome])
  const label = (id: string) => definition.nodes.find(item => item.id === id)?.label ?? id
  return <section className="agent-graph-wiring-section" ref={section}>
    <div className="agent-graph-wiring-head">
      <h3>{t("task.choices")}</h3>
      <Button type="button" variant="outline" size="sm" data-choice="" disabled={disabled || node.outcomes.length >= 32}
        onClick={() => setEditing("")}><Plus />{t("task.addChoice")}</Button>
    </div>
    <p className="agent-graph-wiring-meta">{gate ? t("task.pickGate", { name: gate.label }) : t("task.pick")}</p>
    {node.outcomes.map(key => {
      const verdict = gate?.verdicts?.find(item => item.decider === node.id && item.choice === key)
      const targets = outcomeTargets(definition, node.id, key)
      const destination = targets.length ? targets.map(label).join(", ")
        : outcomeTransitionState(definition, node.id, key) === "end" ? t("editor.endBranch") : t("editor.unconfiguredTransition")
      return <button type="button" className="graph-choice-row" key={key} data-choice={key} disabled={disabled}
        onClick={() => setEditing(key)}>
        <strong>{key.replaceAll(/[_-]+/g, " ")}</strong><Pencil size={15} aria-hidden="true" />
        <span>{node.choices[key]}</span>
        <small>{verdict && `${t(verdict.outcome === "accepted" ? "task.accept" : "task.revise")} · `}
          {verdict?.step ? `${t("task.repair")}: ${label(verdict.step)}` : `→ ${destination}`}</small>
      </button>
    })}
    {editing !== null && <ChoiceDialog key={editing} definition={definition} node={node} gate={gate} original={editing}
      disabled={disabled} onChange={onChange} close={key => {
        focus.current = key
        setEditing(null)
        if (requested && onClose) onClose()
      }} restore={() => {
        if (!requested || !onClose) section.current?.querySelector<HTMLButtonElement>(`[data-choice="${CSS.escape(focus.current)}"]`)?.focus()
      }} />}
  </section>
}

function ChoiceDialog({ definition, node, gate, ruleOnly = false, original, disabled, onChange, close, restore }: Props & {
  ruleOnly?: boolean; gate?: Gate; original: string; close: (key: string) => void; restore: () => void
}) {
  const { t } = useI18n()
  const id = useId()
  const saved = gate?.verdicts?.find(item => item.decider === node.id && item.choice === original)
  const [key, setKey] = useState(original)
  const [description, setDescription] = useState(node.choices[original] ?? "")
  const [targets, setTargets] = useState(() => outcomeTargets(definition, node.id, original))
  const [end, setEnd] = useState(outcomeTransitionState(definition, node.id, original) === "end")
  const [result, setResult] = useState<EvidenceVerdict["outcome"] | "">(saved?.outcome ?? "")
  const [reason, setReason] = useState(saved?.explanation ?? "")
  const [step, setStep] = useState(saved?.step ?? "")
  const [error, setError] = useState<DecisionChoiceError | null>(null)
  const [rule, setRule] = useState(ruleOnly)
  const [removing, setRemoving] = useState(false)
  const search = useListSearch()
  const protectedEnd = protectedEndReason(definition, node, original)
  const candidates = definition.nodes.filter(item => item.id !== node.id)
  const submit = (event: React.FormEvent) => {
    event.preventDefault()
    event.stopPropagation()
    if (disabled) return
    if (!removing && gate && !rule && !saved) {
      const issue = choiceIssue(node, original || null, key, description)
      if (issue) return setError(issue)
      setError(null)
      setRule(true)
      return
    }
    if (!removing && !gate && !end && !targets.length) return setError("invalidTargets")
    const change = removing ? removeDecisionChoice(definition, node.id, original)
      : saveDecisionChoice(definition, node.id, original || null, {
        key, description, targets: gate ? [gate.id] : end ? [] : targets,
        verdict: result ? { outcome: result, explanation: reason, step: result === "changes_requested" && step ? step : null } : null,
      })
    if (!change.next) return setError(change.error)
    onChange(change.next)
    close(removing ? "" : key.trim())
  }
  const message = error === "conflict" ? "task.duplicate" : error === "gateTargets" ? "task.gateConflict"
    : error === "cycle" ? "editor.linkCycle" : error ? `task.${error}` as const : null
  return <Dialog open onOpenChange={open => { if (!open) close(original) }}>
    <DialogContent className="agent-graph-wiring-dialog" closeLabel={t("common.close")}
      onCloseAutoFocus={event => { event.preventDefault(); restore() }}>
      <DialogHeader>
        <DialogTitle>{rule && gate ? gate.label : t(original ? "task.editChoice" : "task.addChoice")}</DialogTitle>
        <DialogDescription>{removing ? t("task.confirm") : rule ? `${key} · ${description}` : node.label}</DialogDescription>
      </DialogHeader>
      <form className="agent-graph-wiring-fields" onSubmit={submit}>
        {removing ? <strong>{original}</strong> : <>
          {!rule && <>
            <TextField label={t("task.key")} value={key} required maxLength={64} placeholder="option_a"
              onChange={event => setKey(event.target.value)} />
            <div className="ns-field">
              <Label htmlFor={id}>{t("task.when")}</Label>
              <Textarea id={id} rows={3} value={description} required maxLength={500} onChange={event => setDescription(event.target.value)} />
            </div>
          </>}
          {gate ? rule ? <>
            <p className="agent-graph-wiring-meta">{t("task.ruleHelp", { name: gate.label })}</p>
            <Choice label={t("task.verdict")} value={result} options={[
              { value: "accepted", label: t("task.accept") }, { value: "changes_requested", label: t("task.revise") },
            ]} onChange={value => setResult(value === "accepted" ? value : "changes_requested")} />
            <TextField label={t("task.reason")} required maxLength={4000} value={reason} onChange={event => setReason(event.target.value)} />
            {result === "changes_requested" && gate.rework && <Choice label={t("task.repair")} value={step || "__default__"}
              options={[{ value: "__default__", label: t("task.default") }, ...gate.rework.from_nodes.map(value => ({
                value, label: definition.nodes.find(item => item.id === value)?.label ?? value,
              }))]} onChange={value => setStep(value === "__default__" ? "" : value)} />}
          </> : <div className="agent-graph-wiring-head">
            <span>{t("task.where")}: {gate.label}</span>
            {saved && <Button type="button" variant="outline" size="sm" onClick={() => { setError(null); setRule(true) }}>{t("task.rule")}</Button>}
          </div> : <fieldset className="agent-graph-wiring-options">
            <legend>{t("task.where")}</legend>
            <label className="agent-graph-wiring-choice">
              <Checkbox checked={end} disabled={Boolean(protectedEnd)} onChange={event => setEnd(event.target.checked)} />
              {t("editor.endBranchOption")}
            </label>
            {!end && <>
              {candidates.length > 8 && <ProductListSearch search={search} label={t("editor.searchBlock")} placeholder={t("editor.searchBlock")} />}
              {candidates.filter(item => `${item.label} ${item.id}`.toLowerCase().includes(search.value.trim().toLowerCase())).map(item =>
                <label key={item.id} className="agent-graph-wiring-choice">
                  <Checkbox checked={targets.includes(item.id)} onChange={event => setTargets(event.target.checked
                    ? [...targets, item.id] : targets.filter(target => target !== item.id))} />
                  <span>{item.label}</span>
                </label>)}
            </>}
          </fieldset>}
        </>}
        {message && <p className="agent-graph-wiring-error" role="alert">{t(message)}</p>}
        <DialogFooter className="agent-graph-wiring-actions">
          {original && !removing && !rule && <Button type="button" variant="ghost" className="agent-graph-wiring-danger"
            disabled={node.outcomes.length <= 2 || Boolean(protectedEnd)} title={node.outcomes.length <= 2 ? t("task.minimum") : undefined}
            onClick={() => { setError(null); setRemoving(true) }}><Trash2 />{t("task.remove")}</Button>}
          <Button type="button" variant="outline" onClick={() => { setError(null); if (rule && !ruleOnly) setRule(false); else if (removing) setRemoving(false); else close(original) }}>{t(rule && !ruleOnly ? "task.back" : "editor.cancel")}</Button>
          <Button type="submit" disabled={disabled} variant={removing ? "destructive" : "default"}>
            {t(removing ? "graphFields.remove" : gate && !rule && !saved ? "task.nextRule" : original ? "task.apply" : "task.addChoice")}
          </Button>
        </DialogFooter>
      </form>
    </DialogContent>
  </Dialog>
}

export function GateRules({ definition, gate, onChange, disabled }: {
  definition: Definition; gate: Gate; onChange: Props["onChange"]; disabled: boolean
}) {
  const { t } = useI18n()
  const [editing, setEditing] = useState<{ node: Decision; key: string } | null>(null)
  const opener = useRef<HTMLButtonElement>(null)
  const decisions = definition.nodes.filter((item): item is Decision => item.kind === "decision" && gate.deciders.includes(item.id))
  if (!decisions.length) return null
  return <section className="agent-graph-wiring-section">
    <h3>{t("task.rules")}</h3>
    {decisions.map(node => <React.Fragment key={node.id}>
      <p className="agent-graph-wiring-meta">{node.label}</p>
      {node.outcomes.map(key => {
        const verdict = gate.verdicts?.find(item => item.decider === node.id && item.choice === key)
        return <button type="button" key={key} className="graph-choice-row" disabled={disabled}
          onClick={event => { opener.current = event.currentTarget; setEditing({ node, key }) }}>
          <strong>{key.replaceAll(/[_-]+/g, " ")}</strong><Pencil size={15} aria-hidden="true" />
          <span>{verdict ? t(verdict.outcome === "accepted" ? "task.accept" : "task.revise") : t("task.rule")}</span>
          <small>{verdict?.explanation}</small>
        </button>
      })}
    </React.Fragment>)}
    {editing && <ChoiceDialog ruleOnly node={editing.node} original={editing.key} definition={definition} gate={gate}
      onChange={onChange} disabled={disabled} close={() => setEditing(null)} restore={() => opener.current?.focus()} />}
  </section>
}
