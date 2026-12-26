import React from "react"
import { Eye } from "lucide-react"
import { Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui"
import type { AgentGraphDefinitionOutput, AgentNodeOutput } from "./generated/api"
import { useI18n } from "./i18n"
import { bindingSource } from "./agent-graph-fields"
import { graphToolLabel } from "./agent-graph-fields-model"
import { artifactsOf, needsOf, readGraphHandoff, artifactById } from "./agent-graph-node-wiring-model"

type Props = { definition: AgentGraphDefinitionOutput; node: AgentNodeOutput; compact?: boolean }

export function GraphTaskPreview({ compact = false, ...props }: Props) {
  const { t } = useI18n()
  return <Dialog>
    <DialogTrigger asChild>
      {compact
        ? <Button type="button" size="icon-sm" variant="ghost" aria-label={t("task.preview.title")} title={t("task.preview.title")}><Eye aria-hidden="true" /></Button>
        : <Button type="button" size="sm" variant="outline"><Eye aria-hidden="true" />{t("task.preview.title")}</Button>}
    </DialogTrigger>
    <DialogContent className="agent-graph-wiring-dialog" closeLabel={t("common.close")}>
      <DialogHeader>
        <DialogTitle>{t("task.preview.title")}</DialogTitle>
        <DialogDescription>{t("task.preview.help")}</DialogDescription>
      </DialogHeader>
      <TaskTemplate {...props} />
    </DialogContent>
  </Dialog>
}

export function TaskTemplate({ definition, node }: Props) {
  const { t } = useI18n()
  const handoff = readGraphHandoff(definition)
  const artifacts = artifactsOf(handoff, node.id)
  const contract = definition.result_contract
  const terminal = definition.edges.filter(edge => edge.source_node_id === node.id && contract?.terminal_edges.includes(edge.id))
  const tools = node.tools.map(graphToolLabel)
  if (node.connector_tools_default) tools.push(t(node.connector_reads_only ? "task.preview.read" : "graphFields.allConnectedSelected"))
  return <div className="task-preview">
    <section><h3>{t("task.inputs")}</h3>
      <p>{t("task.prompt")}</p>
      {Object.entries(node.inputs).map(([name, binding]) => <p key={name}><strong>{name}</strong>: {bindingSource(definition, binding, t)}</p>)}
      {needsOf(handoff, node.id).flatMap(need => need.artifact_ids.map(id => <p key={id}>
        {artifactById(handoff, id)?.name ?? id} · {t("task.receives", { name: definition.nodes.find(item => item.id === need.source_node_id)?.label ?? need.source_node_id })}
      </p>))}
    </section>
    <section><h3>{t("editor.agentTask")}</h3><p className="task-instructions">{node.instructions || t("task.preview.empty")}</p></section>
    {tools.length > 0 && <section><h3>{t("graphFields.tools")}</h3><p>{tools.join(", ")}</p></section>}
    <section><h3>{t("task.result")}</h3><p>{t("task.summary")}</p>
      {node.outputs.filter(key => !artifacts.some(item => item.id === key)).map(key => <p key={key}>{t("task.field")}: {key}</p>)}
      {artifacts.map(item => <p key={item.id}>{item.name} · {item.type} · {item.id}{node.outputs.includes(item.id) && ` · ${t("task.required")}`}</p>)}
      {contract && terminal.map(edge => <p key={edge.id}>{edge.on_outcome}: {[
        ...contract.outputs.map(item => item.name), ...contract.required_artifacts.map(item => item.name),
        ...contract.evidence.map(item => item.kind),
      ].join(", ") || t("task.preview.contract")}</p>)}
    </section>
    <section><h3>{t("task.outcomes")}</h3><p>{node.outcomes.join(", ")}</p></section>
  </div>
}
