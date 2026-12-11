import React, { useId, useState } from "react"
import { Button } from "@piping-space/ui"
import type { AgentGraphDefinitionOutput, ConnectionView, ModelDescriptor } from "./generated/api"
import { graphToolLabel, toolRefKey } from "./agent-graph-fields-model"
import { formatNumber, useI18n } from "./i18n"
import { effortLabel } from "./model-selection"

type Step = AgentGraphDefinitionOutput["nodes"][number]
type Binding = Step["inputs"][string]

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

function InputSource({ binding, definition, name }: { binding: Binding; definition: AgentGraphDefinitionOutput; name: string }) {
  const { t } = useI18n()
  switch (binding.kind) {
    case "literal":
      return <SavedText value={JSON.stringify(binding.value, null, 2) ?? "null"} label={name} code />
    case "reference": {
      const step = definition.nodes.find(item => item.id === binding.node_id)
      return <>{step?.label ?? binding.node_id} · <code>{binding.field}</code></>
    }
    case "input": {
      const parameter = definition.parameters.find(item => item.key === binding.key)
      if (parameter) return <>{t("graphs.stepInputParameter", { label: parameter.label })} · <code>{binding.key}</code></>
      if (binding.key === "prompt") return <>{t("graphs.stepRunPrompt")}</>
      return <>{t("graphFields.context")} · <code>{binding.key}</code></>
    }
  }
}

export function GraphStepSettings({ step, definition, models, grants }: {
  step: Step
  definition: AgentGraphDefinitionOutput
  models: readonly ModelDescriptor[]
  grants: readonly ConnectionView[]
}) {
  const { t } = useI18n()
  const inputs = Object.entries(step.inputs)
  const instructions = "instructions" in step ? step.instructions : null
  const nameOf = (id: string) => definition.nodes.find(item => item.id === id)?.label ?? id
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
        <dd>{models.find(item => item.alias === step.fallback_model)?.label ?? t("graphFields.fallbackUnavailable", { alias: step.fallback_model })}</dd>
      </div>}
      {step.kind === "agent" && <div>
        <dt>{t("graphFields.tools")}</dt>
        <dd>
          {step.tools.length > 0 && <ul aria-label={t("graphFields.tools")}>
            {step.tools.map(tool => {
              const account = tool.kind === "connector" ? accountName(tool.grant_id) : undefined
              return <li key={toolRefKey(tool)}>{graphToolLabel(tool)}
                {account && <span className="agent-graph-step-secondary"> · {account}</span>}
              </li>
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
        <dd>{inputs.length > 0 ? <dl className="agent-graph-step-inputs">
          {inputs.map(([name, binding]) => <div key={name}>
            <dt><code>{name}</code></dt>
            <dd><InputSource binding={binding} definition={definition} name={name} /></dd>
          </div>)}
        </dl> : <p className="agent-graph-step-secondary">{t("graphs.stepNoInputs")}</p>}</dd>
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
