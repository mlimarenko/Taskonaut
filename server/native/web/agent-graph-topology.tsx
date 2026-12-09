import React, { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react"
import {
  AlertTriangle, Bot, Clock, Eye, EyeOff, FolderCode, GitBranch, Layers, List, Map as MapIcon,
  Play, Shapes, ShieldCheck, Split, Square, Terminal, Waypoints, type LucideIcon,
} from "lucide-react"
import { Button } from "@piping-space/ui"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useI18n, formatNumber } from "./i18n"
import { nodeKindLabelKeys } from "./agent-graph-fields-model"
import { planGraphTopology, captionTouchTarget, type TopologyRoute } from "./agent-graph-topology-layout"
import "./agent-graph-topology.css"

// Presentation-only projection. The editor and the run inspector map generated
// API types into this view; placement, selection and visits never grant
// execution or change graph edges.
export type TopologyKind = keyof typeof nodeKindLabelKeys
export type TopologyNode = {
  id: string
  label: string
  modelLabel: string
  kind?: TopologyKind
  /** The gate starts this process after approval; the graph itself stays read-only. */
  delivery?: string
  /** Declared outcomes that have no stored transition edge in the draft. */
  unconfiguredOutcomes?: readonly string[]
}
export type TopologyEdge = { id: string; source: string; target: string | null; label: string }
/** One drawn route and the stored transition it stands for. */
export type TopologyTransition = { key: string; source: string; outcomes: readonly string[]; target: string | null }

export type NodeRouteRole = "start" | "intermediate" | "end" | "mixed" | "start-end"

export type NodeRoleSummary = {
  role: NodeRouteRole
  /** True when the entry node also has both ending and continuing outcomes. */
  mixed: boolean
  /** Count of declared outcomes with no stored transition edge (draft warning). */
  unconfiguredCount: number
}

/**
 * Derive a block's route role from its entry status and outgoing transitions.
 * Never maps a normal explicit End to "success" or "error".
 */
export function classifyNodeRole(
  node: Pick<TopologyNode, "id" | "unconfiguredOutcomes">,
  edges: readonly Pick<TopologyEdge, "source" | "target">[],
  entry: string,
  mode: "transitions" | "data" = "transitions",
): NodeRoleSummary {
  const isEntry = entry === node.id
  if (mode === "data") return { role: isEntry ? "start" : "intermediate", mixed: false, unconfiguredCount: 0 }
  const outgoing = edges.filter(edge => edge.source === node.id)
  const hasContinue = outgoing.some(edge => edge.target !== null)
  const hasEnd = outgoing.some(edge => edge.target === null)
  const unconfiguredCount = node.unconfiguredOutcomes?.length ?? 0
  const isAllEnd = hasEnd && !hasContinue && unconfiguredCount === 0
  const isMixed = hasEnd && hasContinue
  if (isEntry && isAllEnd) return { role: "start-end", mixed: false, unconfiguredCount }
  if (isEntry) return { role: "start", mixed: isMixed, unconfiguredCount }
  if (isAllEnd) return { role: "end", mixed: false, unconfiguredCount }
  if (isMixed) return { role: "mixed", mixed: true, unconfiguredCount }
  return { role: "intermediate", mixed: false, unconfiguredCount }
}

/** One glyph per block kind, shared by the canvas, the palette and the inspector. */
export const graphNodeGlyphs: Record<TopologyKind, LucideIcon> = {
  agent: Bot, deterministic: Terminal, condition: Split, workspace: FolderCode, wait: Clock, subworkflow: Layers, decision: Waypoints, evidence_gate: ShieldCheck,
}

const roleMarks = {
  start: { Icon: Play, label: "graphs.role.start" },
  end: { Icon: Square, label: "graphs.role.end" },
  mixed: { Icon: GitBranch, label: "graphs.role.mixed" },
  unconfigured: { Icon: AlertTriangle, label: "graphs.role.unconfigured" },
} as const

type RoleMarkKind = keyof typeof roleMarks

function RoleMark({ kind, label }: { kind: RoleMarkKind; label?: string }) {
  const { Icon } = roleMarks[kind]
  return <span className={`agent-graph-node-role agent-graph-node-role-${kind}`}
    role={label ? "img" : undefined} aria-label={label} aria-hidden={label ? undefined : true}>
    <Icon aria-hidden="true" />
  </span>
}

const narrowBreakpoint = 380
const legendOpenWidth = 560

type CanvasPan = { pointerId: number; x: number; y: number; left: number; top: number; moved: boolean }

export function AgentGraphTopology({
  nodes, edges, entry, selected, active, visits, workbench = false, selectionDisabled = false,
  mode = "transitions", view, showViewToggle = true, onSelect, onTraverse,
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
  /** Active topology mode: transitions (default) or data dependencies. */
  mode?: "transitions" | "data"
  /** Caller-owned diagram/list choice; the internal toggle is hidden when set. */
  view?: "diagram" | "list"
  showViewToggle?: boolean
  onSelect: (id: string) => void
  /** Editor only: a caption opens the stored transition it describes. */
  onTraverse?: (transition: TopologyTransition) => void
}) {
  const { t } = useI18n()
  const marker = `graph-arrow-${useId().replace(/:/g, "")}`
  const legendId = useId()
  const legendToggle = useRef<HTMLButtonElement>(null)
  const legendPanel = useRef<HTMLDivElement>(null)
  const surface = useRef<HTMLDivElement>(null)
  const region = useRef<HTMLDivElement>(null)
  const canvas = useRef<HTMLDivElement>(null)
  const diagramScroll = useRef<ScrollToOptions | null>(null)
  const drag = useRef<CanvasPan | null>(null)
  const [{ available, scrollbar }, setViewport] = useState({ available: 0, scrollbar: 0 })
  const [panning, setPanning] = useState(false)
  const [legendChoice, setLegendChoice] = useState<boolean | null>(null)
  const [viewChoice, setViewChoice] = useState<"diagram" | "list" | null>(null)
  const [highlightedRouteKey, setHighlightedRouteKey] = useState<string | null>(null)
  const [rovingTarget, setRovingTarget] = useState<string | null>(null)

  useLayoutEffect(() => {
    const element = region.current
    if (!element) return
    const measure = () => {
      const available = element.clientWidth
      const scrollbar = element.offsetHeight - element.clientHeight
      if (available > 0) setViewport(current =>
        current.available === available && current.scrollbar === scrollbar ? current : { available, scrollbar })
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [])

  const isNarrow = available > 0 && available <= narrowBreakpoint
  const viewMode = view ?? viewChoice ?? (isNarrow ? "list" : "diagram")
  const legendOpen = legendChoice ?? (available === 0 || available >= legendOpenWidth)
  const canFocusRoutes = viewMode === "diagram" || Boolean(onTraverse)
  const endLabel = t("graphs.end")
  const legendAction = legendOpen ? t("graphs.hideLegend") : t("graphs.showLegend")

  useLayoutEffect(() => {
    if (viewMode !== "diagram" || !available || !canvas.current) return
    const { offsetLeft: left, offsetTop: top } = canvas.current
    diagramScroll.current ??= { left, top }
    region.current?.scrollTo(diagramScroll.current)
  }, [available, viewMode])

  useEffect(() => {
    if (viewMode !== "diagram") setHighlightedRouteKey(null)
  }, [viewMode])

  const startPan = (event: React.PointerEvent<HTMLDivElement>) => {
    if (viewMode !== "diagram" || event.pointerType !== "mouse" || event.button !== 0 ||
      !(event.target instanceof Element) || event.target.closest("button")) return
    const viewport = event.currentTarget
    const box = viewport.getBoundingClientRect()
    if (event.clientX - box.left >= viewport.clientWidth || event.clientY - box.top >= viewport.clientHeight) return
    event.preventDefault()
    viewport.focus({ preventScroll: true })
    viewport.setPointerCapture(event.pointerId)
    drag.current = {
      pointerId: event.pointerId, x: event.clientX, y: event.clientY,
      left: viewport.scrollLeft, top: viewport.scrollTop, moved: false,
    }
  }

  const movePan = (event: React.PointerEvent<HTMLDivElement>) => {
    const pan = drag.current
    if (!pan || pan.pointerId !== event.pointerId) return
    const dx = event.clientX - pan.x
    const dy = event.clientY - pan.y
    if (!pan.moved) {
      if (Math.hypot(dx, dy) < 4) return
      pan.moved = true
      setPanning(true)
      setHighlightedRouteKey(null)
    }
    event.currentTarget.scrollTo({ left: pan.left - dx, top: pan.top - dy })
  }

  const stopPan = (event: React.PointerEvent<HTMLDivElement>) => {
    if (drag.current?.pointerId !== event.pointerId) return
    drag.current = null
    setPanning(false)
  }

  const { layout, routes } = useMemo(() => planGraphTopology({
    nodes, edges, entry, available, selected, endLabel, touchTarget: captionTouchTarget,
  }), [nodes, edges, entry, available, selected, endLabel])
  const { nodeWidth, nodeHeight } = layout.metrics
  const byId = new Map(nodes.map(node => [node.id, node]))
  const incoming = new Set<string>(), outgoing = new Set<string>()
  for (const edge of edges) {
    outgoing.add(edge.source)
    if (edge.target !== null) incoming.add(edge.target)
  }

  const roles = new Map(nodes.map(node => [node.id, classifyNodeRole(node, edges, entry, mode)]))
  const legendMarks: RoleMarkKind[] = mode === "data" ? ["start"] : ["start", "end", "mixed"]
  if ([...roles.values()].some(role => role.unconfiguredCount > 0)) legendMarks.push("unconfigured")

  // Roving tabindex anchor: always start on the selected node, else entry node, else first node.
  const defaultFocusNode = selected && layout.order.includes(selected)
    ? selected
    : layout.order.includes(entry)
      ? entry
      : layout.order[0] ?? null
  const activeTabTarget = rovingTarget && (layout.order.includes(rovingTarget) || (canFocusRoutes && routes.some(r => r.key === rovingTarget)))
    ? rovingTarget
    : defaultFocusNode

  const highlightedRoute: TopologyRoute | undefined = highlightedRouteKey
    ? routes.find(route => route.key === highlightedRouteKey)
    : undefined

  const focusSelector = (selector: string, targetKey: string) => {
    const el = region.current?.querySelector<HTMLElement>(selector)
    if (!el) return
    setRovingTarget(targetKey)
    // Let ancestor scroll events finish before the next tooltip opens on focus.
    el.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" })
    requestAnimationFrame(() => {
      if (el.isConnected) el.focus({ preventScroll: true })
    })
  }

  const focusNode = (id: string) => focusSelector(`[data-topology-node="${CSS.escape(id)}"]`, id)
  const focusEdge = (key: string) => focusSelector(`[data-topology-edge="${CSS.escape(key)}"]`, key)

  const uncoverCanvasFocus = (event: React.FocusEvent<HTMLDivElement>) => {
    if (!legendOpen || !legendPanel.current || !event.target.matches(":focus-visible")) return
    const item = event.target.getBoundingClientRect()
    const panel = legendPanel.current.getBoundingClientRect()
    if (item.left < panel.right && item.right > panel.left && item.top < panel.bottom && item.bottom > panel.top) {
      setLegendChoice(false)
    }
  }

  const handleNodeKeyDown = (event: React.KeyboardEvent, id: string) => {
    const index = layout.order.indexOf(id)
    if (index < 0) return
    if (event.key === "ArrowDown") {
      event.preventDefault()
      const next = layout.order[(index + 1) % layout.order.length]
      if (next) focusNode(next)
    } else if (event.key === "ArrowUp") {
      event.preventDefault()
      const prev = layout.order[(index - 1 + layout.order.length) % layout.order.length]
      if (prev) focusNode(prev)
    } else if (event.key === "ArrowRight") {
      event.preventDefault()
      const firstEdge = canFocusRoutes ? routes.find(route => route.source === id) : undefined
      if (firstEdge) focusEdge(firstEdge.key)
      else {
        const next = layout.order[(index + 1) % layout.order.length]
        if (next) focusNode(next)
      }
    } else if (event.key === "ArrowLeft") {
      event.preventDefault()
      const prev = layout.order[(index - 1 + layout.order.length) % layout.order.length]
      if (prev) focusNode(prev)
    } else if (event.key === "Home") {
      event.preventDefault()
      if (layout.order[0]) focusNode(layout.order[0])
    } else if (event.key === "End") {
      event.preventDefault()
      const last = layout.order[layout.order.length - 1]
      if (last) focusNode(last)
    }
  }

  const handleEdgeKeyDown = (event: React.KeyboardEvent, route: TopologyRoute) => {
    const siblings = routes.filter(item => item.source === route.source)
    const idx = siblings.findIndex(item => item.key === route.key)
    if (event.key === "ArrowLeft" || event.key === "Escape") {
      event.preventDefault()
      focusNode(route.source)
    } else if (event.key === "ArrowUp") {
      event.preventDefault()
      if (idx > 0) focusEdge(siblings[idx - 1].key)
      else focusNode(route.source)
    } else if (event.key === "ArrowRight") {
      event.preventDefault()
      if (idx >= 0 && idx + 1 < siblings.length) focusEdge(siblings[idx + 1].key)
      else if (route.target) focusNode(route.target)
      else focusNode(route.source)
    } else if (event.key === "ArrowDown") {
      event.preventDefault()
      if (route.target) focusNode(route.target)
      else {
        const sourceIdx = layout.order.indexOf(route.source)
        const next = layout.order[(sourceIdx + 1) % layout.order.length]
        if (next) focusNode(next)
      }
    }
  }

  const renderRoleMarkers = (summary: NodeRoleSummary) => {
    const markers: RoleMarkKind[] = []
    if (summary.role === "start" || summary.role === "start-end") markers.push("start")
    if (summary.role === "end" || summary.role === "start-end") markers.push("end")
    if (summary.mixed) markers.push("mixed")
    if (!markers.length) return null
    return <span className="agent-graph-node-roles">
      {markers.map(kind => <RoleMark key={kind} kind={kind} label={t(roleMarks[kind].label)} />)}
    </span>
  }

  // Render highlighted route last in SVG so it paints on top of crossings.
  const orderedSvgRoutes = highlightedRoute
    ? [...routes.filter(route => route.key !== highlightedRoute.key), highlightedRoute]
    : routes

  return <div ref={surface} className={`agent-graph-topology${workbench ? " agent-graph-topology-workbench" : ""}`}
    role="region" aria-label={t("graphs.topology")}>
    {showViewToggle && <div className="agent-graph-topology-controls">
      <div className="agent-graph-topology-view-toggle" role="group" aria-label={t("graphs.topology")}>
        <Button type="button" size="sm" variant="ghost" aria-pressed={viewMode === "diagram"}
          onClick={() => setViewChoice("diagram")}><MapIcon size={14} aria-hidden="true" /><span>{t("graphs.viewDiagram")}</span></Button>
        <Button type="button" size="sm" variant="ghost" aria-pressed={viewMode === "list"}
          onClick={() => setViewChoice("list")}><List size={14} aria-hidden="true" /><span>{t("graphs.viewList")}</span></Button>
      </div>
    </div>}

    {viewMode === "diagram" && <div className="agent-graph-legend-layer" style={{ paddingBlockEnd: 8 + scrollbar }} onKeyDown={event => {
      if (event.key !== "Escape" || !legendOpen) return
      event.preventDefault()
      legendToggle.current?.focus()
      setLegendChoice(false)
    }}>
      <div className="agent-graph-legend-dock">
        <Tooltip>
          <TooltipTrigger asChild>
            <Button ref={legendToggle} type="button" size="icon" variant={legendOpen ? "ghost" : "outline"}
              className="agent-graph-legend-toggle" aria-label={legendAction}
              aria-expanded={legendOpen} aria-controls={legendId} onClick={() => setLegendChoice(!legendOpen)}>
              {legendOpen ? <EyeOff aria-hidden="true" /> : <Eye aria-hidden="true" />}
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right" sideOffset={6}>{legendAction}</TooltipContent>
        </Tooltip>
        <div ref={legendPanel} id={legendId} hidden={!legendOpen} className="agent-graph-topology-legend">
          <div className="agent-graph-legend-body" role="region" aria-labelledby={`${legendId}-title`} tabIndex={0}>
            <table aria-labelledby={`${legendId}-title`}><tbody>
              <tr><th scope="row">{t("graphs.legendMarkers")}</th><td><ul className="agent-graph-legend-items">
                {legendMarks.map(kind => <li key={kind}>
                  <RoleMark kind={kind} />{t(roleMarks[kind].label)}
                </li>)}
              </ul></td></tr>
              <tr><th scope="row">{t("graphs.legendEdges")}</th><td><ul className="agent-graph-legend-items">
                <li><span className="agent-graph-legend-line" aria-hidden="true" />{t(mode === "data" ? "graphs.legendEdgeData" : "graphs.legendEdgeNext")}</li>
                {(mode === "transitions" || routes.some(route => route.loop)) && <li>
                  <span className="agent-graph-legend-line agent-graph-legend-line-loop" aria-hidden="true" />{t("graphs.legendEdgeLoop")}
                </li>}
                {mode === "transitions" && <li>
                  <span className="agent-graph-legend-line agent-graph-legend-line-end" aria-hidden="true" />{t("graphs.legendEdgeEnd")}
                </li>}
              </ul></td></tr>
            </tbody></table>
          </div>
          <div className="agent-graph-legend-title" id={`${legendId}-title`}>{t("graphs.legend")}</div>
        </div>
      </div>
    </div>}

    <div ref={region} className="agent-graph-topology-viewport" data-view={viewMode} data-panning={panning || undefined}
      role={viewMode === "diagram" ? "group" : undefined} aria-label={viewMode === "diagram" ? t("graphs.canvas") : undefined}
      tabIndex={viewMode === "diagram" ? 0 : undefined}
      onPointerDown={startPan} onPointerMove={movePan}
      onPointerUp={stopPan} onPointerCancel={stopPan} onLostPointerCapture={stopPan}
      onScroll={event => {
        if (viewMode === "diagram") diagramScroll.current = { left: event.currentTarget.scrollLeft, top: event.currentTarget.scrollTop }
      }}>{viewMode === "list"
      ? <ol className="agent-graph-topology-list">
        {layout.order.map(id => {
          const node = byId.get(id)
          if (!node) return null
          const summary = roles.get(id) ?? { role: "intermediate", mixed: false, unconfiguredCount: 0 }
          const count = visits?.[id] ?? 0
          const unvisited = visits !== undefined && count === 0
          const isActive = active === id
          const Glyph = node.kind ? graphNodeGlyphs[node.kind] : Shapes
          const kindKey = node.kind ? nodeKindLabelKeys[node.kind] : undefined
          const kindText = kindKey ? t(kindKey) : undefined
          const nodeRoutes = routes.filter(route => route.source === id)
          return <li key={id} className={`agent-graph-list-card agent-graph-role-${summary.role}${summary.unconfiguredCount > 0 ? " agent-graph-node-unconfigured" : ""}${unvisited ? " agent-graph-node-unvisited" : ""}${selected === id ? " agent-graph-list-card-selected" : ""}`}>
            <button type="button" className="agent-graph-list-node" data-topology-node={id} data-node-id={id}
              disabled={selectionDisabled || unvisited} aria-pressed={unvisited ? undefined : selected === id}
              tabIndex={activeTabTarget === id ? 0 : -1}
              onFocus={() => setRovingTarget(id)}
              onKeyDown={event => handleNodeKeyDown(event, id)}
              onClick={() => { if (!unvisited) onSelect(id) }}>
              <span className="agent-graph-node-head">
                <span className="agent-graph-node-glyph"><Glyph aria-hidden="true" /></span>
                <span className="agent-graph-node-name">{node.label}</span>
              </span>
              <span className="agent-graph-node-state">
                {renderRoleMarkers(summary)}
                {summary.unconfiguredCount > 0 && <span className="agent-graph-node-badge agent-graph-node-badge-warning">
                  <AlertTriangle size={12} aria-hidden="true" />
                  {summary.unconfiguredCount === 1 ? t("graphs.role.unconfigured") : t("graphs.role.unconfiguredCount", { count: summary.unconfiguredCount })}
                </span>}
                {isActive && <span className="agent-graph-node-badge agent-graph-node-badge-active">{t("graphs.running")}</span>}
                {unvisited
                  ? <span className="agent-graph-node-badge agent-graph-node-badge-unvisited">{t("graphRun.nodeNotExecuted")}</span>
                  : count > 0 && <span className="agent-graph-node-badge" title={t("graphs.visits", { count })}>{formatNumber(count)}</span>}
              </span>
            </button>
            {nodeRoutes.length > 0 && <ul className="agent-graph-list-routes">
              {nodeRoutes.map(route => {
                const targetLabel = route.target === null ? t("graphs.end") : (byId.get(route.target)?.label ?? route.target)
                return <li key={route.key}>
                  {onTraverse
                    ? <button type="button" className="agent-graph-list-route-btn" data-topology-edge={route.key}
                      disabled={selectionDisabled}
                      tabIndex={activeTabTarget === route.key ? 0 : -1}
                       onFocus={() => setRovingTarget(route.key)}
                      onKeyDown={event => handleEdgeKeyDown(event, route)}
                      onClick={() => onTraverse({ key: route.key, source: route.source, outcomes: route.outcomes, target: route.target })}>
                      <span className="agent-graph-list-outcomes">{route.outcomes.filter(Boolean).map(item => <code key={item}>{item}</code>)}</span>
                      <span aria-hidden="true"> → </span>
                      <span className="agent-graph-list-target">{targetLabel}</span>
                    </button>
                    : <div className="agent-graph-list-route-text">
                      <span className="agent-graph-list-outcomes">{route.outcomes.filter(Boolean).map(item => <code key={item}>{item}</code>)}</span>
                      <span aria-hidden="true"> → </span>
                      <span className="agent-graph-list-target">{targetLabel}</span>
                    </div>}
                </li>
              })}
            </ul>}
          </li>
        })}
      </ol>
      : <div className="agent-graph-pan-plane"><div ref={canvas} className="agent-graph-topology-canvas"
        style={{ width: layout.width, height: layout.height }} onFocusCapture={uncoverCanvasFocus}>
        <svg width={layout.width} height={layout.height} aria-hidden="true" focusable="false">
          <defs>
            <marker id={marker} markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path className="agent-graph-arrow" d="M 0 0 L 8 4 L 0 8 z" /></marker>
            <marker id={`${marker}-current`} markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path className="agent-graph-arrow agent-graph-arrow-current" d="M 0 0 L 8 4 L 0 8 z" /></marker>
            <marker id={`${marker}-highlight`} markerWidth="9" markerHeight="9" refX="7" refY="4.5" orient="auto"><path className="agent-graph-arrow agent-graph-arrow-highlight" d="M 0 0 L 9 4.5 L 0 9 z" /></marker>
          </defs>
          {orderedSvgRoutes.map(route => {
            const isHighlighted = highlightedRoute?.key === route.key
            const isDimmed = Boolean(highlightedRoute) && !isHighlighted
            const markerId = isHighlighted ? `${marker}-highlight` : route.current ? `${marker}-current` : marker
            return <path key={route.key}
              className={`agent-graph-edge${route.loop ? " agent-graph-edge-loop" : ""}${route.target === null ? " agent-graph-edge-end" : ""}${route.current ? " agent-graph-edge-current" : ""}${isHighlighted ? " agent-graph-edge-highlighted" : ""}${isDimmed ? " agent-graph-edge-dimmed" : ""}`}
              d={route.path} markerEnd={`url(#${markerId})`} />
          })}
        </svg>

        {/* Nodes render BEFORE edge buttons in DOM order so keyboard traversal lands on a node first. */}
        {layout.order.map(id => {
          const node = byId.get(id)
          const point = layout.placements.get(id)
          if (!node || !point) return null
          const summary = roles.get(id) ?? { role: "intermediate", mixed: false, unconfiguredCount: 0 }
          const count = visits?.[id] ?? 0
          const unvisited = visits !== undefined && count === 0
          const isEntry = entry === id, isActive = active === id
          const kindKey = node.kind ? nodeKindLabelKeys[node.kind] : undefined
          const kindText = kindKey ? t(kindKey) : undefined
          const Glyph = node.kind ? graphNodeGlyphs[node.kind] : Shapes
          const isRouteSource = highlightedRoute?.source === id
          const isRouteTarget = highlightedRoute?.target === id
          const visitText = unvisited ? t("graphRun.nodeNotExecuted") : count ? t("graphs.visits", { count }) : null
          const roleText = [
            summary.role === "start" || summary.role === "start-end" ? t("graphs.role.start") : null,
            summary.role === "end" || summary.role === "start-end" ? t("graphs.role.end") : null,
            summary.mixed ? t("graphs.role.mixed") : null,
          ].filter(Boolean).join(" · ")
          const title = [node.label, roleText, kindText && kindText !== node.modelLabel ? kindText : null, node.modelLabel,
            summary.unconfiguredCount > 0 ? t("graphs.role.unconfiguredCount", { count: summary.unconfiguredCount }) : null,
            visitText].filter(Boolean).join(" · ")
          return <Button key={id} type="button" variant="outline" disabled={selectionDisabled || unvisited}
            data-topology-node={id} data-node-id={id}
            tabIndex={activeTabTarget === id ? 0 : -1}
            className={`agent-graph-node agent-graph-role-${summary.role}${isEntry ? " agent-graph-node-entry" : ""}${isActive ? " agent-graph-node-active" : ""}${count ? " agent-graph-node-visited" : ""}${unvisited ? " agent-graph-node-unvisited" : ""}${summary.unconfiguredCount > 0 ? " agent-graph-node-unconfigured" : ""}${isRouteSource ? " agent-graph-node-route-source" : ""}${isRouteTarget ? " agent-graph-node-route-target" : ""}`}
            style={{ left: point.x, top: point.y, width: nodeWidth, height: nodeHeight }}
            title={title} aria-label={title} aria-pressed={unvisited ? undefined : selected === id}
            onFocus={() => setRovingTarget(id)}
            onKeyDown={event => handleNodeKeyDown(event, id)}
            onClick={() => { if (!unvisited) onSelect(id) }}>
            {incoming.has(id) && <span className="agent-graph-node-port agent-graph-node-port-in" aria-hidden="true" />}
            <span className="agent-graph-node-head">
              <span className="agent-graph-node-icons">
                <span className="agent-graph-node-glyph"><Glyph aria-hidden="true" /></span>
                {renderRoleMarkers(summary)}
                {node.delivery && <span className="agent-graph-node-delivery" title={t("graphs.deliveryHint")}>{t("graphs.deliveryBadge")}</span>}
              </span>
              <span className="agent-graph-node-name">{node.label}</span>
            </span>
            <span className="agent-graph-node-state">
              {summary.unconfiguredCount > 0 && <span className="agent-graph-node-badge agent-graph-node-badge-warning">
                <AlertTriangle size={12} aria-hidden="true" />
                {summary.unconfiguredCount === 1 ? t("graphs.role.unconfigured") : t("graphs.role.unconfiguredCount", { count: summary.unconfiguredCount })}
              </span>}
              {isActive && <span className="agent-graph-node-badge agent-graph-node-badge-active">{t("graphs.running")}</span>}
              {!unvisited && count > 0 && <span className="agent-graph-node-badge" title={t("graphs.visits", { count })}>{formatNumber(count)}</span>}
            </span>
            {outgoing.has(id) && <span className="agent-graph-node-port agent-graph-node-port-out" aria-hidden="true" />}
          </Button>
        })}

        {routes.map(route => {
          const isHighlighted = highlightedRoute?.key === route.key
          const tone = route.target === null ? " agent-graph-edge-caption-end" : route.loop ? " agent-graph-edge-caption-loop" : ""
          const { left, top, right, bottom } = route.box
          const sourceLabel = byId.get(route.source)?.label ?? route.source
          const targetLabel = route.target === null ? endLabel : (byId.get(route.target)?.label ?? route.target)
          const outcomes = route.outcomes.filter(Boolean).join(", ")
          return <Tooltip key={route.key} open={isHighlighted}
            onOpenChange={open => setHighlightedRouteKey(current => open ? route.key : current === route.key ? null : current)}>
            <TooltipTrigger asChild>
              <button type="button" className={`agent-graph-edge-caption${tone}${route.current ? " agent-graph-edge-caption-current" : ""}`}
                style={{ left, top, width: right - left, height: bottom - top }}
                data-topology-edge={route.key} tabIndex={activeTabTarget === route.key ? 0 : -1}
                aria-label={route.caption.description || `${sourceLabel} → ${targetLabel}`}
                disabled={selectionDisabled && Boolean(onTraverse)}
                onFocus={() => setRovingTarget(route.key)}
                onKeyDown={event => handleEdgeKeyDown(event, route)}
                onClick={event => {
                  if (onTraverse) onTraverse({ key: route.key, source: route.source, outcomes: route.outcomes, target: route.target })
                  else {
                    event.preventDefault()
                    setHighlightedRouteKey(route.key)
                  }
                }}>
                <span className="agent-graph-edge-label">
                  <span className="agent-graph-edge-dot" aria-hidden="true" />
                  <span className="agent-graph-edge-text">{route.caption.text || targetLabel}</span>
                </span>
              </button>
            </TooltipTrigger>
            <TooltipContent container={surface.current} className="agent-graph-edge-tooltip" side="top"
              collisionPadding={8} sideOffset={6} hideWhenDetached>
              <strong>{sourceLabel} → {targetLabel}</strong>
              {outcomes && <span>{outcomes}</span>}
            </TooltipContent>
          </Tooltip>
        })}
      </div></div>}</div>
  </div>
}
