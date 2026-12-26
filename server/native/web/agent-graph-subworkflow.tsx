import React, { useEffect, useRef, useState } from "react"
import { ArrowLeft, Network } from "lucide-react"
import { Button } from "@/components/ui"
import type { AgentGraphDefinitionOutput, ConnectionView, ModelDescriptor, SubworkflowNodeOutput } from "./generated/api"
import { AgentGraphTopology } from "./agent-graph-topology"
import { GraphStepSettings, StepInputs } from "./agent-graph-step-settings"
import { declaredTerminalMap, nodeKindLabelKeys } from "./agent-graph-fields-model"
import { readGraphPublication } from "./agent-graph-portable-data"
import { useResource } from "./settings-state"
import { useI18n } from "./i18n"

type Definition = AgentGraphDefinitionOutput

export const SUBWORKFLOW_WORKSPACE_MODES = ["none", "shared_serial", "isolated_branch"] as const
export type SubworkflowWorkspaceMode = typeof SUBWORKFLOW_WORKSPACE_MODES[number]

export function subworkflowWorkspaceLabelKey(mode: SubworkflowWorkspaceMode) {
  switch (mode) {
    case "shared_serial": return "graphs.rationale.workspace.shared_serial" as const
    case "isolated_branch": return "graphs.rationale.workspace.isolated_branch" as const
    default: return "graphs.rationale.workspace.none" as const
  }
}

export function parentRoutesForExit(node: SubworkflowNodeOutput, parent: Definition, edgeId: string) {
  const mapped = declaredTerminalMap(node.terminal_maps[edgeId])
  if (!mapped) return []
  const outcome = mapped.outcome === "success" ? node.success_outcome : node.failure_outcome
  return parent.edges.filter(edge => edge.source_node_id === node.id && edge.on_outcome === outcome)
}

export function SubworkflowSummary({ node, definition, onOpen, onSelect }: {
  node: SubworkflowNodeOutput; definition: Definition; onOpen: () => void; onSelect: (id: string) => void
}) {
  const { t } = useI18n()
  const pinned = node.revision !== null && Boolean(node.graph_id)
  const workspaceMode = (node.workspace ?? "none") as SubworkflowWorkspaceMode
  return <section className="agent-graph-panel agent-graph-subworkflow">
    <p><code>{node.graph_id}</code> · {pinned ? `r${node.revision}` : t("graphs.unpinned")} · {t(node.fan_out ? "graphs.multiCall" : "graphs.singleCall")} · {t(subworkflowWorkspaceLabelKey(workspaceMode))}</p>
    <Button type="button" onClick={onOpen} disabled={!pinned}><Network aria-hidden="true" />{t("graphs.openChild")}</Button>
    {!pinned && <p role="status">{t("graphs.childUnavailable")}</p>}
    <h3>{t("graphs.childInputs")}</h3>
    <StepInputs step={node} definition={definition} />
    <h3>{t("graphs.childReturns")}</h3>
    <ul className="agent-graph-readonly-list">{node.outcomes.map(outcome => {
      const edges = definition.edges.filter(edge => edge.source_node_id === node.id && edge.on_outcome === outcome)
      const outputs = new Set(Object.values(node.terminal_maps).flatMap(value => {
        const map = declaredTerminalMap(value)
        return map && (map.outcome === "success" ? node.success_outcome : node.failure_outcome) === outcome ? map.outputs : []
      }))
      return <li key={outcome}><code>{outcome}</code>{outputs.size > 0 && <span> ({[...outputs].join(", ")})</span>}{edges.length ? edges.map(edge => {
        const target = definition.nodes.find(item => item.id === edge.target_node_id)
        return <span key={edge.id}> → {target ? <Button type="button" variant="link" onClick={() => onSelect(target.id)}>{target.label}</Button> : edge.target_node_id ?? t("graphs.end")}</span>
      }) : ` → ${t("graphs.childUnmapped")}`}</li>
    })}</ul>
  </section>
}

export function SubworkflowViewer({ node, parent, models, grants, onBack, onParentSelect }: {
  node: SubworkflowNodeOutput; parent: Definition; models: readonly ModelDescriptor[]; grants: readonly ConnectionView[]
  onBack: () => void; onParentSelect: (id: string) => void
}) {
  const { t } = useI18n()
  const key = node.revision === null ? null : JSON.stringify([node.graph_id, node.revision])
  const resource = useResource(key, async signal => {
    const publication = await readGraphPublication({ id: node.graph_id, revision: node.revision! }, signal)
    if (publication.graph.id !== node.graph_id || publication.graph.revision !== node.revision) throw new Error("Revision mismatch")
    return publication
  })
  const [selected, setSelected] = useState<string | null>(null)
  const [child, setChild] = useState<SubworkflowNodeOutput | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => { if (!child) heading.current?.focus() }, [child])
  useEffect(() => {
    if (child) return
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || document.querySelector('[role="dialog"]')) return
      event.preventDefault()
      onBack()
    }
    window.addEventListener("keydown", escape)
    return () => window.removeEventListener("keydown", escape)
  }, [child, onBack])
  const definition = resource.loading || resource.error ? undefined : resource.data?.definition
  const current = definition?.nodes.find(item => item.id === selected) ?? definition?.nodes.find(item => item.id === definition.entry_node_id) ?? definition?.nodes[0]
  return <div className="agent-graph-subworkflow-view">
    <div hidden={child !== null}>
      <header className="agent-graph-stage-bar">
        <Button type="button" variant="ghost" onClick={onBack}><ArrowLeft />{parent.name || t("graphs.backToParent")}</Button>
        <h2 ref={heading} tabIndex={-1}>{definition?.name || node.graph_id} · r{node.revision}</h2>
        <span>{t("graphs.childReadOnly")}</span>
      </header>
      {resource.loading && <p role="status">{t("graphs.loadingChild")}</p>}
      {!resource.loading && (!definition || !current) && <div role="alert"><p>{t("graphs.childUnavailable")}</p><Button type="button" variant="outline" onClick={() => { heading.current?.focus(); resource.refresh() }}>{t("graphs.retry")}</Button></div>}
      {definition && current && <div className="agent-graph-workbench agent-graph-subworkflow-workbench">
        <section className="agent-graph-stage" aria-label={t("editor.stepStructure")}>
          <AgentGraphTopology nodes={definition.nodes.map(item => ({ id: item.id, label: item.label, kind: item.kind, modelLabel: t(nodeKindLabelKeys[item.kind]), step: item }))}
            edges={definition.edges.map(edge => ({ id: edge.id, source: edge.source_node_id, target: edge.target_node_id, label: edge.on_outcome }))}
            entry={definition.entry_node_id} selected={current.id} onSelect={setSelected} workbench />
        </section>
        <aside className="agent-graph-inspector agent-graph-inspector-body agent-graph-inspector-panel" aria-label={t("editor.inspector")}>
          <h3>{current.label}</h3>
          <GraphStepSettings step={current} definition={definition} models={models} grants={grants} />
          {current.kind === "subworkflow" && <SubworkflowSummary node={current} definition={definition} onOpen={() => setChild(current)} onSelect={setSelected} />}
          <section className="agent-graph-panel"><h3>{t("graphs.outgoingRoutes")}</h3>
            <ul className="agent-graph-readonly-list">{definition.edges.filter(edge => edge.source_node_id === current.id).map(edge => {
              const target = definition.nodes.find(item => item.id === edge.target_node_id)
              const routes = parentRoutesForExit(node, parent, edge.id)
              return <li key={edge.id}><code>{edge.on_outcome}</code> → {target
                ? <Button type="button" variant="link" onClick={() => setSelected(target.id)}>{target.label}</Button>
                : edge.target_node_id !== null ? <code>{edge.target_node_id}</code> : <>{t("graphs.backToParent")}: {routes.length ? routes.map(route => {
                  const parentTarget = parent.nodes.find(item => item.id === route.target_node_id)
                  return <span key={route.id}>{parentTarget ? <Button type="button" variant="link" onClick={() => onParentSelect(parentTarget.id)}>{parentTarget.label}</Button> : route.target_node_id ?? t("graphs.end")}</span>
                }) : t("graphs.childUnmapped")}</>}</li>
            })}</ul>
          </section>
        </aside>
      </div>}
    </div>
    {child && definition && <SubworkflowViewer node={child} parent={definition} models={models} grants={grants}
      onBack={() => setChild(null)}
      onParentSelect={id => { setSelected(id); setChild(null) }} />}
  </div>
}
