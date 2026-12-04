import React, { useEffect, useId, useRef, useState } from "react"
import { Bot, Clock, FolderCode, Layers, Shapes, ShieldCheck, Split, Terminal, Waypoints, type LucideIcon } from "lucide-react"
import { Button } from "@piping-space/ui"
import { useI18n } from "./i18n"
import { nodeKindLabelKeys } from "./agent-graph-fields-model"
import { planGraphTopology, captionTouchTarget } from "./agent-graph-topology-layout"
import "./agent-graph-topology.css"

// Presentation-only projection. The editor and the run inspector map generated
// API types into this view; placement, selection and visits never grant
// execution or change graph edges.
type TopologyKind = keyof typeof nodeKindLabelKeys
type TopologyNode = { id: string; label: string; modelLabel: string; kind?: TopologyKind }
type TopologyEdge = { id: string; source: string; target: string | null; label: string }
/** One drawn route and the stored transition it stands for. */
export type TopologyTransition = { source: string; outcomes: readonly string[]; target: string | null }

/** One glyph per block kind, shared by the canvas, the palette and the inspector. */
export const graphNodeGlyphs: Record<TopologyKind, LucideIcon> = {
  agent: Bot, deterministic: Terminal, condition: Split, workspace: FolderCode, wait: Clock, subworkflow: Layers, decision: Waypoints, evidence_gate: ShieldCheck,
}

export function AgentGraphTopology({
  nodes, edges, entry, selected, active, visits, workbench = false, selectionDisabled = false, onSelect, onTraverse,
}: {
  nodes: readonly TopologyNode[]
  edges: readonly TopologyEdge[]
  entry: string
  selected?: string
  active?: string
  /** Recorded visits per node; only the run inspector supplies them. */
  visits?: Readonly<Record<string, number>>
  /** Editor surface: the block canvas fills its column instead of a fixed cap. */
  workbench?: boolean
  /** The editor is pending or locked; the run inspector keeps selection live. */
  selectionDisabled?: boolean
  onSelect: (id: string) => void
  /** Editor only: a caption opens the stored transition it describes. */
  onTraverse?: (transition: TopologyTransition) => void
}) {
  const { t } = useI18n()
  const marker = `graph-arrow-${useId().replace(/:/g, "")}`
  const region = useRef<HTMLDivElement>(null)
  const [available, setAvailable] = useState(0)
  useEffect(() => {
    const element = region.current
    if (!element) return
    // The content box already excludes the stable scrollbar gutter, so the
    // canvas width cannot overflow the region.
    const measure = (width: number) => { if (width > 0) setAvailable(Math.floor(width)) }
    measure(element.clientWidth)
    const observer = new ResizeObserver(entries => {
      measure(entries.at(-1)?.contentRect.width ?? element.clientWidth)
    })
    observer.observe(element)
    return () => observer.disconnect()
  }, [])
  const { layout, routes } = planGraphTopology({
    nodes, edges, entry, available, selected, endLabel: t("graphs.end"),
    // Only the editor turns captions into controls; the run inspector keeps them as text.
    touchTarget: onTraverse ? captionTouchTarget : 0,
  })
  const { nodeWidth, nodeHeight } = layout.metrics
  const byId = new Map(nodes.map(node => [node.id, node]))
  const incoming = new Set<string>(), outgoing = new Set<string>()
  for (const edge of edges) {
    outgoing.add(edge.source)
    if (edge.target !== null) incoming.add(edge.target)
  }
  return <div ref={region} className={`agent-graph-topology${workbench ? " agent-graph-topology-workbench" : ""}`}
    role="region" aria-label={t("graphs.topology")} tabIndex={0}>
    <div className="agent-graph-topology-canvas" style={{ width: layout.width, height: layout.height }}>
      <svg width={layout.width} height={layout.height} aria-hidden="true" focusable="false">
        <defs>
          <marker id={marker} markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path className="agent-graph-arrow" d="M 0 0 L 8 4 L 0 8 z" /></marker>
          <marker id={`${marker}-current`} markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path className="agent-graph-arrow agent-graph-arrow-current" d="M 0 0 L 8 4 L 0 8 z" /></marker>
        </defs>
        {routes.map(route => <path key={route.key} className={`agent-graph-edge${route.loop ? " agent-graph-edge-loop" : ""}${route.current ? " agent-graph-edge-current" : ""}`}
          d={route.path} markerEnd={`url(#${marker}${route.current ? "-current" : ""})`} />)}
      </svg>
      {routes.map(route => {
        const style: React.CSSProperties = {
          left: (route.box.left + route.box.right) / 2, top: (route.box.top + route.box.bottom) / 2,
          maxWidth: route.maxWidth,
          transform: `translate(-50%, -50%)${route.rotate ? " rotate(-90deg)" : ""}`,
        }
        const classes = `agent-graph-edge-caption${route.rotate ? " agent-graph-edge-caption-lane" : ""}${route.current ? " agent-graph-edge-caption-current" : ""}`
        return onTraverse
          ? <button key={route.key} type="button" className={`${classes} agent-graph-edge-link`} style={style}
            title={route.caption.description} aria-label={route.caption.description} disabled={selectionDisabled}
            onClick={() => onTraverse({ source: route.source, outcomes: route.outcomes, target: route.target })}>{route.caption.text}</button>
          : <span key={route.key} className={classes} style={style} title={route.caption.description} aria-label={route.caption.description}>{route.caption.text}</span>
      })}
      {layout.order.map(id => {
        const node = byId.get(id)
        const point = layout.placements.get(id)
        if (!node || !point) return null
        const count = visits?.[id] ?? 0
        const isEntry = entry === id, isActive = active === id
        const kindKey = node.kind ? nodeKindLabelKeys[node.kind] : undefined
        const kindText = kindKey ? t(kindKey) : undefined
        const Glyph = node.kind ? graphNodeGlyphs[node.kind] : Shapes
        const states = isActive ? t("graphs.running") : isEntry ? t("graphs.entry") : null
        const title = [node.label, kindText && kindText !== node.modelLabel ? kindText : null, node.modelLabel,
          count ? t("graphs.visits", { count }) : null].filter(Boolean).join(" · ")
        return <Button key={id} type="button" variant="outline" disabled={selectionDisabled}
          className={`agent-graph-node${isEntry ? " agent-graph-node-entry" : ""}${isActive ? " agent-graph-node-active" : ""}${count ? " agent-graph-node-visited" : ""}`}
          style={{ left: point.x, top: point.y, width: nodeWidth, height: nodeHeight }}
          title={title} aria-pressed={selected === id} onClick={() => onSelect(id)}>
          {incoming.has(id) && <span className="agent-graph-node-port agent-graph-node-port-in" aria-hidden="true" />}
          <span className="agent-graph-node-head">
            <span className="agent-graph-node-glyph"><Glyph aria-hidden="true" /></span>
            <span className="agent-graph-node-name">{node.label}</span>
          </span>
          <span className="agent-graph-node-meta">
            <span className="agent-graph-node-model">{node.modelLabel}</span>
          </span>
          {(states || count > 0) && <span className="agent-graph-node-state">
            {states && <span className={`agent-graph-node-badge${isEntry && !isActive ? " agent-graph-node-badge-entry" : ""}`}>{states}</span>}
            {count > 0 && <span className="agent-graph-node-badge">{t("graphs.visits", { count })}</span>}
          </span>}
          {outgoing.has(id) && <span className="agent-graph-node-port agent-graph-node-port-out" aria-hidden="true" />}
        </Button>
      })}
    </div>
  </div>
}
