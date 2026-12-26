import React, { useId, useState } from "react"
import { Button } from "@/components/ui"
import type { AgentGraphDefinitionOutput, ConnectionView, GraphStep, ModelDescriptor, ReasoningEffort } from "./generated/api"
import { graphToolLabel, toolRefKey } from "./agent-graph-fields-model"
import { formatNumber, useI18n } from "./i18n"
import { effortLabel } from "./model-selection"
import { inputSources } from "./agent-graph-run-presentation"
import { toolAccountCaption } from "./connection-instances"

type Step = AgentGraphDefinitionOutput["nodes"][number]
type Binding = Step["inputs"][string]

export type AgentEscalationFields = {
  escalation_model?: string | null
  escalation_effort?: ReasoningEffort | null
  escalate_after_failures?: number | null
}

function SavedText({ value, label, code = false }: { value: string; label: string; code?: boolean }) {
  const { t } = useI18n()
  const id = useId()
  const [expanded, setExpanded] = useState(false)
  const content = value.trimStart()
  const preview = content.split("\n", 4).join("\n").slice(0, 320)
  const shortened = preview.length < content.length
  const action = t(expanded ? "graphs.collapseStepText" : "graphs.expandStepText")
  return <div className="agent-graph-saved-text">
    <pre id={id} className={code ? "agent-graph-saved-code" : undefined}>
      {shortened && !expanded ? `${preview.trimEnd()}…` : value}
    </pre>
    {shortened && <Button type="button" className="agent-graph-saved-more" variant="ghost" size="sm"
      aria-controls={id} aria-expanded={expanded} aria-label={`${action}: ${label}`} onClick={() => setExpanded(!expanded)}>
      {action}
    </Button>}
  </div>
}

function OutputSource({ source, field, name, label }: {
  source?: GraphStep; field: string; name: string; label?: string
}) {
  const { t } = useI18n()
  const data = source?.output_data
  return <>
    {source && t("graphRun.fallbackStepName", { number: formatNumber(source.ordinal) })}
    {label && <>{source && " · "}{label} · <code>{field}</code></>}
    {data && Object.hasOwn(data, field)
      ? <SavedText value={JSON.stringify(data[field], null, 2)} label={name} code />
      : (source || !label) && <span className="muted">{source && " · "}{t("workspace.notRecorded")}</span>}
  </>
}

function InputSource({ binding, definition, name, source, delegated, sources }: {
  binding: Binding; definition: AgentGraphDefinitionOutput; name: string; source?: GraphStep; delegated?: boolean; sources?: Map<string, GraphStep>
}) {
  const { t } = useI18n()
  const stepLabel = (nodeId: string) =>
    definition.nodes.find(item => item.id === nodeId)?.label?.trim() || t("graphRun.unknownStep")
  switch (binding.kind) {
    case "literal":
      return <SavedText value={JSON.stringify(binding.value, null, 2) ?? "null"} label={name} code />
    case "reference":
      return <OutputSource source={source} name={name} field={binding.field} label={stepLabel(binding.node_id)} />
    case "exclusive_reference": {
      const visited = binding.sources.filter(ref => sources?.has(ref.node_id))
      if (visited.length === 1) {
        const ref = visited[0]
        return <OutputSource source={sources?.get(ref.node_id)} name={name} field={ref.field} label={stepLabel(ref.node_id)} />
      }
      return <>{t("graphFields.exclusiveReference")} · {binding.sources.map(ref => `${stepLabel(ref.node_id)} · ${ref.field}`).join(", ")}</>
    }
    case "input": {
      if (delegated) return <>{t("graphs.parentInput")} · <code>{binding.key}</code></>
      const parameter = definition.parameters.find(item => item.key === binding.key)
      if (parameter) return <>{t("graphs.stepInputParameter", { label: parameter.label })} · <code>{binding.key}</code></>
      if (binding.key === "prompt") return <>{t("graphs.stepRunPrompt")}</>
      return <>{t("graphFields.context")} · <code>{binding.key}</code></>
    }
  }
}

export function StepInputs({ step, definition, visit, steps = [] }: {
  step?: Step; definition?: AgentGraphDefinitionOutput; visit?: GraphStep; steps?: readonly GraphStep[]
}) {
  const { t } = useI18n()
  const inputs = Object.entries(step?.inputs ?? {})
  const handoffs = Object.entries(visit?.handoffs ?? {})
  const sources = visit && inputSources(steps, visit)
  function producer(key: string) {
    const ordinal = visit?.handoffs[key]
    return visit && ordinal != null && ordinal < visit.ordinal
      ? steps.find(item => item.ordinal === ordinal && item.delegated === visit.delegated) : undefined
  }
  function sourceFor(binding: Binding) {
    if (binding.kind !== "reference") return
    const source = producer(binding.field)
    if (source?.node_id === binding.node_id) return source
    return sources?.get(binding.node_id)
  }
  return inputs.length || handoffs.length ? <dl className="agent-graph-step-inputs">
    {inputs.map(([name, binding]) => <div key={name}>
      <dt><code>{name}</code></dt>
      <dd>{definition && <InputSource binding={binding} definition={definition} name={name} source={sourceFor(binding)} sources={sources} delegated={visit?.delegated} />}</dd>
    </div>)}
    {handoffs.map(([field]) => <div key={`graph_outputs.${field}`}>
      <dt><code>graph_outputs.{field}</code></dt>
      <dd><OutputSource source={producer(field)} name={field} field={field} /></dd>
    </div>)}
  </dl> : <p className="agent-graph-step-secondary">{t("graphs.stepNoInputs")}</p>
}

export function GraphStepSettings({ step, definition, models, grants }: {
  step: Step
  definition: AgentGraphDefinitionOutput
  models: readonly ModelDescriptor[]
  grants: readonly ConnectionView[]
}) {
  const { t } = useI18n()
  const instructions = "instructions" in step ? step.instructions : null
  const nameOf = (id: string) => definition.nodes.find(item => item.id === id)?.label?.trim() || t("graphRun.unknownStep")
  const accountName = (id?: string | null) => id ? grants.find(grant => grant.id === id)?.name : undefined
  const model = "selection" in step ? step.selection : null
  const operationAccount = step.kind === "deterministic" ? accountName(step.grant_id) : undefined
  const commandLabel = t("graphs.stepCommand")
  const conditionLabel = t("graphs.kindCondition")
  return <section className="agent-graph-panel" aria-label={t("graphs.stepSettings")}>
    <h3>{t("graphs.stepSettings")}</h3>
    <dl className="agent-graph-step-settings">
      {model && <div>
        <dt>{t("graphs.model")}</dt>
        <dd>{models.find(item => item.alias === model.model)?.label ?? model.model}
          {model.effort && <span className="agent-graph-step-secondary"> · {effortLabel(model.effort)}</span>}
        </dd>
      </div>}
      {step.kind === "agent" && step.fallback_model && <div>
        <dt>{t("graphFields.fallback")}</dt>
        <dd>{models.find(item => item.alias === step.fallback_model)?.label ?? t("graphFields.fallbackUnavailable", { alias: step.fallback_model })}
          {step.fallback_effort && <span className="agent-graph-step-secondary"> · {effortLabel(step.fallback_effort)}</span>}
        </dd>
      </div>}
      {step.kind === "agent" && (() => {
        const escalation = step as Step & AgentEscalationFields
        if (!escalation.escalation_model && escalation.escalate_after_failures == null) return null
        return <>
          {escalation.escalation_model && <div>
            <dt>{t("graphFields.escalation")}</dt>
            <dd>{models.find(item => item.alias === escalation.escalation_model)?.label ?? t("graphFields.escalationUnavailable", { alias: escalation.escalation_model })}
              {escalation.escalation_effort && <span className="agent-graph-step-secondary"> · {effortLabel(escalation.escalation_effort)}</span>}
            </dd>
          </div>}
          {escalation.escalate_after_failures != null && <div>
            <dt>{t("graphFields.escalationAfterFailures")}</dt>
            <dd>{formatNumber(escalation.escalate_after_failures)}</dd>
          </div>}
        </>
      })()}
      {step.kind === "agent" && <div>
        <dt>{t("graphFields.tools")}</dt>
        <dd>
          {step.tools.length > 0 && <ul aria-label={t("graphFields.tools")}>
            {step.tools.map(tool => {
              const explicit = tool.kind === "connector" ? tool.mcp_tools : undefined
              const label = explicit ? explicit.join(", ") : graphToolLabel(tool)
              const name = tool.kind === "connector" ? accountName(tool.grant_id) : undefined
              const account = explicit ? name : toolAccountCaption(label, name)
              return <li key={toolRefKey(tool)}>{label}{account && <span className="agent-graph-step-secondary"> · {account}</span>}</li>
            })}
          </ul>}
          {step.connector_tools_default
            ? <p>{t(step.connector_reads_only ? "graphs.stepReadTools" : "graphs.stepConnectionTools")}</p>
            : step.tools.length === 0 && <p className="agent-graph-step-secondary">{t("graphs.stepNoTools")}</p>}
        </dd>
      </div>}
      {step.kind === "deterministic" && <div>
        <dt>{t("graphFields.operation")}</dt>
        <dd><code>{step.operation}</code>{operationAccount && <span className="agent-graph-step-secondary"> · {operationAccount}</span>}</dd>
      </div>}
      {step.kind === "workspace" && <div>
        <dt>{commandLabel}</dt>
        <dd><SavedText value={step.command.argv.map(arg => JSON.stringify(arg)).join(" ")} label={commandLabel} code /></dd>
      </div>}
      {step.kind === "condition" && <div>
        <dt>{conditionLabel}</dt>
        <dd><SavedText value={step.predicate} label={conditionLabel} code /></dd>
      </div>}
      {step.kind === "wait" && <>
        <div><dt>{t("graphFields.timeout")}</dt><dd>{formatNumber(step.timeout_seconds)}</dd></div>
        {step.reason.trim() && <div>
          <dt>{t("graphFields.reason")}</dt>
          <dd><SavedText value={step.reason} label={t("graphFields.reason")} /></dd>
        </div>}
      </>}
      {step.kind === "subworkflow" && <div>
        <dt>{t("graphs.kindSubworkflow")}</dt>
        <dd><code>{step.graph_id}</code>{step.revision !== null && <> · {t("graphs.revision", { number: formatNumber(step.revision) })}</>}</dd>
      </div>}
      {step.kind === "evidence_gate" && <>
        <div><dt>{t("graphFields.gateRequired")}</dt><dd>{formatNumber(step.required_decisions)}</dd></div>
        <div><dt>{t("graphFields.gateDeciders")}</dt><dd>{step.deciders.map(nameOf).join(", ")}</dd></div>
      </>}
      <div>
        <dt>{t("graphFields.inputs")}</dt>
        <dd><StepInputs step={step} definition={definition} /></dd>
      </div>
      {instructions !== null && <div>
        <dt>{t("graphFields.instructions")}</dt>
        <dd>{instructions.trim()
          ? <SavedText value={instructions} label={t("graphFields.instructions")} />
          : <p className="agent-graph-step-secondary">{t("graphs.stepNoInstructions")}</p>}</dd>
      </div>}
    </dl>
  </section>
}
