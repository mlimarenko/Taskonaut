import type { AgentGraphDefinitionOutput } from "./generated/api"
import { useI18n } from "./i18n"

const deliveryStages = [
  { id: "execution", titleKey: "graphs.executorStage", descriptionKey: "graphs.executorStageDescription" },
  { id: "ci", titleKey: "graphs.executorCI", descriptionKey: "graphs.executorCIDescription" },
  { id: "technical", titleKey: "graphs.executorTechnical", descriptionKey: "graphs.executorTechnicalDescription" },
  { id: "product", titleKey: "graphs.executorProduct", descriptionKey: "graphs.executorProductDescription" },
  { id: "human", titleKey: "graphs.executorHuman", descriptionKey: "graphs.executorHumanDescription" },
] as const

/** The embedded executor turns preparation into one reviewed merge-request delivery. */
export function GraphExecutionStages({ definition }: { definition: AgentGraphDefinitionOutput }) {
  const { t } = useI18n()
  const executor = definition.executor
  if (!executor) return null
  const model = executor.selection?.model
  return <details className="agent-graph-panel agent-graph-execution">
    <summary>{t("graphs.executorTitle")}</summary>
    <p className="agent-graph-execution-node">
      <strong>{executor.label || executor.id}</strong> <code>{executor.id}</code>
      {model && <span> · <code>{model}</code></span>}
    </p>
    <ol className="agent-graph-execution-stages">
      {deliveryStages.map(stage => <li key={stage.id}>
        <strong>{t(stage.titleKey)}</strong>
        <p>{t(stage.descriptionKey)}</p>
      </li>)}
    </ol>
  </details>
}
