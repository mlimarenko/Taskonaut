import React, { useId, useRef, useState } from "react"
import { ArrowRight, CodeXml, ListChecks, Pencil, Plus } from "lucide-react"
import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Input, Textarea, useDialogFocusReturn } from "@/components/ui"
import { Label } from "@/components/ui/label"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { useI18n } from "./i18n"
import { Choice } from "./agent-graph-choice"
import { OutcomeDestination } from "./agent-graph-node-wiring"
import {
  assignOutcome, comparisons, conditionBranches, conditionNumber, conditionSources, operand, ruleLimit, writeRule,
  type Branch, type Check, type Comparison, type Condition, type Rule,
} from "./agent-graph-condition-model"

type Props = {
  node: Condition
  rule: Rule | null
  definition: AgentGraphDefinitionOutput
  pending: boolean
  onChange: (node: Condition) => void
  onOpenTransition?: (outcome: string, opener: HTMLButtonElement) => void
  children: React.ReactNode
}

type Source = ReturnType<typeof conditionSources>[number] & { label: string }

function CheckDialog({ rule, index, sources, onApply, onClose, opener }: {
  rule: Rule; index: number; sources: Source[]
  onApply: (check: Check | null) => void; onClose: () => void; opener: React.RefObject<HTMLButtonElement | null>
}) {
  const { t } = useI18n()
  const id = useId()
  const existing = rule.checks[index]
  const first = sources.find(item => !rule.checks.some(check => check.input === item.value)) ?? sources[0]
  const [check, setCheck] = useState<Check>(existing ?? { input: first.value, op: first.initial, value: "" })
  const [removing, setRemoving] = useState(false)
  const type = operand(check.op)
  const source = sources.find(item => item.value === check.input)
  const [parent, setParent] = useState(() => Boolean(existing && source && !source.direct.includes(existing.op)))
  const options = (parent ? source?.ops : source?.direct) ?? []
  const compatible = options.includes(check.op)
  const checks = rule.checks.slice()
  if (removing) checks.splice(index, 1)
  else checks[index] = check
  const limit = ruleLimit({ ...rule, checks })
  const error = removing ? (limit && t(limit))
    : !source ? t("condition.missingInput") : !compatible ? t("condition.incompatible")
    : type === "text" && !check.value ? t("condition.emptyText")
    : type === "number" && !conditionNumber(check.value) ? t("condition.invalidNumber")
    : limit ? t(limit) : null
  const focus = useDialogFocusReturn(opener)
  return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent className="agent-graph-wiring-dialog" closeLabel={t("common.close")} {...focus}>
      <DialogHeader>
        <DialogTitle>{t(existing ? "condition.edit" : "condition.add")}</DialogTitle>
        <DialogDescription>{t("condition.sourceHelp")}</DialogDescription>
      </DialogHeader>
      <form className="agent-graph-wiring-fields" onSubmit={event => {
        event.preventDefault()
        event.stopPropagation()
        if (!error && !removing) onApply(check)
      }}>
        <Choice label={t("condition.source")} value={check.input} options={sources}
          hint={source?.parentPrompt ? t("graphFields.contextHelp") : undefined}
          onChange={input => {
            const next = sources.find(item => item.value === input)
            setParent(false)
            if (next) setCheck(next.direct.includes(check.op) ? { ...check, input } : { input, op: next.initial, value: "" })
          }} />
        {source?.parentPrompt && <Choice label={t("condition.compareAs")}
          value={parent ? "parent" : "text"}
          options={[{ value: "text", label: t("graphFields.text") }, { value: "parent", label: t("graphs.parentInput") }]}
          onChange={value => {
            setParent(value === "parent")
            if (value === "text" && !source.direct.includes(check.op)) setCheck({ input: check.input, op: source.initial, value: "" })
          }} />}
        <Choice label={t("condition.compare")} value={check.op}
          options={(compatible ? options : [check.op, ...options]).map(value => ({ value, label: t(comparisons[value]) }))}
          onChange={value => {
            const op = value as Comparison
            setCheck({ ...check, op, value: operand(op) === type ? check.value : "" })
          }} />
        {type && <div className="ns-field">
          <Label htmlFor={id}>{t(type === "number" ? "graphFields.number" : "graphFields.text")}</Label>
          <Input id={id} value={check.value} inputMode={type === "number" ? "decimal" : "text"}
            aria-invalid={Boolean(error)} aria-describedby={error ? `${id}-error` : undefined}
            onChange={event => setCheck({ ...check, value: event.target.value })} />
        </div>}
        {error && <p className="agent-graph-wiring-error" id={`${id}-error`} role="alert">{error}</p>}
        {removing ? <div className="agent-graph-wiring-confirm">
          <p>{t("condition.confirmRemove")}</p>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setRemoving(false)}>{t("editor.cancel")}</Button>
            <Button type="button" variant="destructive" disabled={Boolean(limit)} onClick={() => onApply(null)}>{t("graphFields.remove")}</Button>
          </DialogFooter>
        </div> : <DialogFooter className="agent-graph-wiring-actions">
          <Button type="submit" disabled={Boolean(error)}>{t("condition.apply")}</Button>
          <Button type="button" variant="ghost" onClick={onClose}>{t("editor.cancel")}</Button>
          {existing && <Button type="button" variant="ghost" className="agent-graph-wiring-danger" onClick={() => setRemoving(true)}>{t("condition.remove")}</Button>}
        </DialogFooter>}
      </form>
    </DialogContent>
  </Dialog>
}

export function conditionNodeLabel(definition: AgentGraphDefinitionOutput, nodeId: string, fallback: string): string {
  return definition.nodes.find(item => item.id === nodeId)?.label?.trim() || fallback
}

export function ConditionFields({ node, definition, rule, pending, onChange, onOpenTransition, children }: Props) {
  const { t } = useI18n()
  const id = useId()
  const [advanced, setAdvanced] = useState(!rule)
  const [editing, setEditing] = useState<number | null>(null)
  const opener = useRef<HTMLButtonElement>(null)
  const add = useRef<HTMLButtonElement>(null)
  const names = Object.keys(node.inputs)
  const branches = Object.keys(conditionBranches) as Branch[]
  const expression = advanced || !rule
  const sources = conditionSources(node, definition).map(source => {
    const { binding, value } = source
    const parameter = binding.kind === "input" && definition.parameters.find(item => item.key === binding.key)
    const unknown = t("graphRun.unknownStep")
    const label = binding.kind === "literal" ? t("graphFields.literal")
      : binding.kind === "reference" ? `${conditionNodeLabel(definition, binding.node_id, unknown)} · ${binding.field}`
      : binding.kind === "exclusive_reference" ? `${t("graphFields.exclusiveReference")} · ${binding.sources.map(ref => `${conditionNodeLabel(definition, ref.node_id, unknown)} · ${ref.field}`).join(", ")}`
      : parameter ? t("graphs.stepInputParameter", { label: parameter.label })
      : binding.key === "prompt" ? t("graphs.stepRunPrompt") : `${t("graphFields.context")} · ${binding.key}`
    return { ...source, label: `${value} · ${label}` }
  })
  const joinLimit = rule && ruleLimit({ ...rule, join: rule.join === "or" ? "and" : "or" })
  const edit = (index: number, button: HTMLButtonElement) => {
    opener.current = button
    setEditing(index)
  }
  return <div className="graph-condition">
    <div className="agent-graph-panel-head">
      {!expression && rule.checks.length > 1 ? <Choice label={t("condition.rule")} value={rule.join}
        disabled={Boolean(joinLimit)} hint={joinLimit ? t(joinLimit) : undefined}
        options={[{ value: "and", label: t("condition.all") }, { value: "or", label: t("condition.any") }]}
        onChange={value => onChange({ ...node, predicate: writeRule({ ...rule, join: value === "or" ? "or" : "and" }) })} />
        : <h4>{t(expression ? "condition.expression" : "condition.rule")}</h4>}
      {rule && <Button type="button" variant="ghost" size="sm" onClick={() => setAdvanced(!expression)}>
        {expression ? <ListChecks /> : <CodeXml />}{t(expression ? "condition.builder" : "condition.expression")}
      </Button>}
    </div>
    {expression ? <div className="ns-field">
      <Label htmlFor={id}>{t("graphFields.conditionContext", { names: names.join(", ") || t("graphFields.none") })}</Label>
      <Textarea id={id} rows={3} value={node.predicate} maxLength={1000} required aria-describedby={`${id}-help`}
        onChange={event => { setAdvanced(true); onChange({ ...node, predicate: event.target.value }) }} />
      <p className="ns-muted" id={`${id}-help`}>{t("graphFields.predicateHelp")}</p>
    </div> : <>
      {!rule.checks.length && <p className="ns-muted">{t("condition.start")}</p>}
      <div className="graph-condition-checks">
        {rule.checks.map(({ input, op, value }, i) => {
          const source = sources.find(item => item.value === input)
          const issue = !Object.hasOwn(node.inputs, input) ? "condition.missingInput"
            : !source?.ops.includes(op) ? "condition.incompatible" : null
          return <Button key={i} type="button" variant="ghost" className="graph-condition-check"
            disabled={pending || !sources.length} onClick={e => edit(i, e.currentTarget)}>
            <span><code>{input}</code>{" "}
              {t(comparisons[op])}
              {value && <> <strong>{operand(op) === "text" ? JSON.stringify(value) : value}</strong></>}
              {issue && <span className="ns-error"> · {t(issue)}</span>}
              {!issue && source && !source.direct.includes(op) && <> · {t("graphs.parentInput")}</>}
            </span>
            <Pencil aria-hidden="true" />
          </Button>
        })}
      </div>
      <Button ref={add} type="button" variant="outline" size="sm" disabled={pending || !sources.length}
        onClick={e => edit(rule.checks.length, e.currentTarget)}><Plus />{t("condition.add")}</Button>
      {editing !== null && <CheckDialog rule={rule} index={editing} sources={sources} opener={opener}
        onClose={() => setEditing(null)} onApply={check => {
          const checks = rule.checks.slice()
          if (check) checks[editing] = check
          else { checks.splice(editing, 1); opener.current = add.current }
          const source = check && sources.find(item => item.value === check.input)
          const inputs = source && !Object.hasOwn(node.inputs, source.value)
            ? { ...node.inputs, [source.value]: source.binding } : node.inputs
          onChange({ ...node, inputs, predicate: writeRule({ ...rule, checks }) })
          setEditing(null)
        }} />}
    </>}
    <details className="agent-graph-disclosure">
      <summary>{t("condition.inputs", { count: names.length })}</summary>
      <p className="ns-muted">{t(rule ? "condition.inputsHelp" : "condition.customInputs")}</p>
      {children}
    </details>
    <section className="graph-condition-branches">
      <h4>{t("condition.next")}</h4>
      {branches.map(key => <Button key={key} type="button" variant="ghost" id={`${id}-${key}`}
        disabled={pending || !onOpenTransition || !node.outcomes.includes(node[key])}
        onClick={e => onOpenTransition?.(node[key], e.currentTarget)}>
        <span>{t(conditionBranches[key])}<code>{node[key]}</code></span>
        <ArrowRight aria-hidden="true" />
        <OutcomeDestination definition={definition} nodeId={node.id} outcome={node[key]} />
        <Pencil aria-hidden="true" />
      </Button>)}
      <details className="agent-graph-disclosure">
        <summary>{t("condition.map")}</summary>
        <p className="ns-muted">{t("condition.swap")}</p>
        <div className="agent-graph-form-grid">
          {branches.map(key => <Choice key={key} label={t(conditionBranches[key])} value={node[key]}
            options={node.outcomes.map(value => ({ value, label: value }))}
            onChange={value => onChange(assignOutcome(node, key, value))} />)}
        </div>
      </details>
    </section>
  </div>
}
