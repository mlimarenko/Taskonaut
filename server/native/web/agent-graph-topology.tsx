import React, { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react"
import {
  AlertTriangle, ArrowRightFromLine, ArrowRightToLine, Bot, Clock, Eye, EyeOff, FolderCode, GitBranch, GitPullRequest, Layers, List, Map as MapIcon,
  Maximize, Minus, MoveUpRight, Play, Plus, RotateCcw, Shapes, ShieldCheck, Split, Square, Terminal, Trash2, Waypoints, X, type LucideIcon,
} from "lucide-react"
import { Button } from "@/components/ui"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useI18n, formatNumber } from "./i18n"
import { nodeKindLabelKeys } from "./agent-graph-fields-model"
import { toolLabel } from "./tool-labels"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import { planGraphTopology, captionTouchTarget, overviewFitScale, type TopologyRoute } from "./agent-graph-topology-layout"
import { useGraphConnection } from "./agent-graph-connection"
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
  step?: AgentGraphDefinitionOutput["nodes"][number]
  inputCount?: number
  outputCount?: number
  childSteps?: number
  /** The gate starts this process after approval; the graph itself stays read-only. */
  delivery?: string
  /** Declared outcomes that have no stored transition edge in the draft. */
  unconfiguredOutcomes?: readonly string[]
}
export type TopologyEdge = { id: string; source: string; target: string | null; label: string }
/** One drawn route and the stored transition it stands for. */
export type TopologyTransition = { key: string; source: string; outcomes: readonly string[]; target: string | null }

type CanvasActions = {
  touch: boolean
  add: (id: string, tabIndex: number) => React.ReactNode
  connect: (source: string, target: string) => void
  connectionError: (source: string, target: string) => string | null
  remove: (id: string, opener: HTMLButtonElement) => void
  removalError: (id: string) => string | null
}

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

const blockKinds = {
  ...nodeKindLabelKeys, deterministic: "graphs.operation", workspace: "graphs.stepCommand",
  subworkflow: "graphs.child", evidence_gate: "graphs.gate",
} as const

function stepAction(node: TopologyNode, t: ReturnType<typeof useI18n>["t"]) {
  const { step, kind } = node
  if (!kind) return null
  if (step?.kind === "deterministic" && step.operation) return toolLabel(step.operation)
  if (step?.kind === "wait") return t(`graphs.action.${step.wait.kind}`)
  if ((kind === "agent" || kind === "decision") && node.modelLabel && node.modelLabel !== t(nodeKindLabelKeys[kind])) {
    return node.modelLabel
  }
  return null
}

function ArrowMarker({ id, tone }: { id: string; tone?: string }) {
  return <marker id={id} data-route-tone={tone} markerWidth="13" markerHeight="12" refX="11" refY="6"
    orient="auto" markerUnits="userSpaceOnUse">
    <path className={tone ? "agent-graph-arrow" : undefined} fill="currentColor" d="M1 1.5L11.5 6L1 10.5L3.5 6Z" />
  </marker>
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

const routeTones = ["next", "loop", "end", "incoming", "outgoing"] as const
const directionMarks = {
  incoming: { Icon: ArrowRightToLine, label: "graphs.legendIncoming" },
  outgoing: { Icon: ArrowRightFromLine, label: "graphs.legendOutgoing" },
  self: { Icon: RotateCcw, label: "graphs.legendSelf" },
} as const

function routeTone(route: TopologyRoute) {
  if (route.direction === "self") return "outgoing"
  return route.direction ?? (route.target === null ? "end" : route.loop ? "loop" : "next")
}

type CanvasPan = { pointerId: number; x: number; y: number; left: number; top: number; moved: boolean }

type ScrollViewport = { scrollLeft: number; scrollTop: number; scrollTo(options: ScrollToOptions): void }

/**
 * Overview scroll protocol. The capture must run before the shrunken plane
 * clamps the viewport scroll; entering jumps to the top-left corner and
 * leaving restores the saved position exactly once.
 */
export function captureOverviewScroll(viewport: ScrollViewport | null, saved: { current: ScrollToOptions | null }) {
  if (viewport && !saved.current) saved.current = { left: viewport.scrollLeft, top: viewport.scrollTop }
}

export function applyOverviewScroll(viewport: ScrollViewport | null, active: boolean, saved: { current: ScrollToOptions | null }) {
  if (!viewport) return
  if (active) viewport.scrollTo({ left: 0, top: 0 })
  else if (saved.current) {
    viewport.scrollTo(saved.current)
    saved.current = null
  }
}

export function AgentGraphTopology({
  nodes, edges, entry, selected, active, visits, workbench = false, selectionDisabled = false,
  mode = "transitions", view, showViewToggle = true, onSelect, onTraverse, actions, historyControls, toolbarStart, toolbarEnd,
}: {
  nodes: readonly TopologyNode[]
  edges: readonly TopologyEdge[]
  entry: string
  selected?: string
  active?: ReadonlySet<string>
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
  onSelect: (id: string, view: "diagram" | "list") => void
  /** Editor only: a caption opens the stored transition it describes. */
  onTraverse?: (transition: TopologyTransition) => void
  actions?: CanvasActions
  historyControls?: React.ReactNode
  toolbarStart?: React.ReactNode
  toolbarEnd?: React.ReactNode
}) {
  const { t } = useI18n()
  const marker = `graph-arrow-${useId().replace(/:/g, "")}`
  const legendId = useId()
  const legendToggle = useRef<HTMLButtonElement>(null)
  const surface = useRef<HTMLDivElement>(null)
  const region = useRef<HTMLDivElement>(null)
  const canvas = useRef<HTMLDivElement>(null)
  const diagramScroll = useRef<ScrollToOptions | null>(null)
  const drag = useRef<CanvasPan | null>(null)
  const [available, setAvailable] = useState(0)
  const [viewportHeight, setViewportHeight] = useState(0)
  const [panning, setPanning] = useState(false)
  const [legendOpen, setLegendOpen] = useState(false)
  const [overview, setOverview] = useState(false)
  const [zoom, setZoom] = useState(1)
  const zoomCenter = useRef<{ x: number; y: number } | null>(null)
  const [viewChoice, setViewChoice] = useState<"diagram" | "list" | null>(null)
  const [highlightedRouteKey, setHighlightedRouteKey] = useState<string | null>(null)
  const [rovingTarget, setRovingTarget] = useState<string | null>(null)
  const overviewScroll = useRef<ScrollToOptions | null>(null)

  useLayoutEffect(() => {
    const element = region.current
    if (!element) return
    const measure = () => {
      const available = element.clientWidth
      if (available > 0) setAvailable(available)
      const height = element.clientHeight
      if (height > 0) setViewportHeight(height)
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [])

  const isNarrow = available > 0 && available <= narrowBreakpoint
  const viewMode = view ?? viewChoice ?? (isNarrow ? "list" : "diagram")
  // Derived, so a view switch drops the overview attribute and scale in the
  // same render instead of waiting for the cleanup effect.
  const overviewActive = overview && viewMode === "diagram"
  const editing = viewMode === "diagram" && mode === "transitions" ? actions : undefined
  const connection = useGraphConnection(canvas, region, selectionDisabled ? undefined : editing?.connect)
  const { link } = connection
  const linkError = useMemo(() => link?.target && editing
    ? editing.connectionError(link.source, link.target) : null, [editing, link?.source, link?.target])
  const canFocusRoutes = viewMode === "diagram" || Boolean(onTraverse)
  const endLabel = t("graphs.end")
  const legendAction = legendOpen ? t("graphs.hideLegend") : t("graphs.showLegend")

  useLayoutEffect(() => {
    if (viewMode !== "diagram" || overviewActive || !available || !canvas.current) return
    const { offsetLeft: left, offsetTop: top } = canvas.current
    diagramScroll.current ??= { left, top }
    region.current?.scrollTo(diagramScroll.current)
  }, [available, viewMode, overviewActive])

  useEffect(() => {
    if (viewMode !== "diagram") {
      setHighlightedRouteKey(null)
      setOverview(false)
      overviewScroll.current = null
    }
  }, [viewMode])

  // The overview starts at the top-left corner; leaving it returns to the
  // position captured when the command was pressed.
  useLayoutEffect(() => {
    if (viewMode !== "diagram") return
    applyOverviewScroll(region.current, overviewActive, overviewScroll)
  }, [overviewActive, viewMode])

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

  const editable = Boolean(editing)
  const { layout, routes } = useMemo(() => planGraphTopology({
    nodes, edges, entry, available, selected, endLabel, touchTarget: captionTouchTarget,
    overrides: { nodeWidth: 248, nodeHeight: 96 },
  }), [nodes, edges, entry, available, selected, endLabel])
  const fit = overviewFitScale(layout.width, layout.height, available, viewportHeight)
  const scale = overviewActive ? fit : zoom
  const minZoom = Math.min(fit, 0.25)
  const overviewAction = t(overviewActive ? "graphs.restoreView" : "graphs.showWholeGraph")
  const changeZoom = (next: number) => {
    const viewport = region.current
    if (!viewport || !canvas.current || (!overviewActive && next === zoom)) return
    const frame = viewport.getBoundingClientRect(), box = canvas.current.getBoundingClientRect()
    zoomCenter.current = {
      x: (frame.left + viewport.clientWidth / 2 - box.left) / scale,
      y: (frame.top + viewport.clientHeight / 2 - box.top) / scale,
    }
    overviewScroll.current = null
    setOverview(false)
    setZoom(next)
  }
  useLayoutEffect(() => {
    const viewport = region.current, center = zoomCenter.current
    if (!viewport || !center || !canvas.current) return
    const frame = viewport.getBoundingClientRect(), box = canvas.current.getBoundingClientRect()
    viewport.scrollBy(box.left - frame.left + center.x * scale - viewport.clientWidth / 2,
      box.top - frame.top + center.y * scale - viewport.clientHeight / 2)
    zoomCenter.current = null
  }, [scale, overviewActive])
  // Only a selection change should reveal the rail. Background refreshes recreate actions and layout.
  useLayoutEffect(() => {
    if (!editable || !selected) return
    const viewport = region.current
    const actions = viewport?.querySelector<HTMLElement>(
      `[data-graph-step="${CSS.escape(selected)}"] .agent-graph-node-actions`)
    if (!viewport || !actions) return
    const view = viewport.getBoundingClientRect()
    const box = actions.getBoundingClientRect()
    const margin = 8
    if (box.bottom > view.bottom - margin) viewport.scrollTop += box.bottom - view.bottom + margin
    else if (box.top < view.top + margin) viewport.scrollTop -= view.top + margin - box.top
  }, [selected, editable])
  const { nodeWidth, nodeHeight } = layout.metrics
  const byId = new Map(nodes.map(node => [node.id, node]))
  const linkStart = link && layout.placements.get(link.source)
  const linkEnd = link?.target && layout.placements.get(link.target)
  const tip = linkEnd && linkEnd !== linkStart ? { x: linkEnd.x + nodeWidth / 2 + 20, y: linkEnd.y } : link?.point
  const preview = linkStart && linkEnd && linkEnd !== linkStart && linkEnd.y <= linkStart.y
    ? `M ${linkStart.x + nodeWidth} ${linkStart.y + nodeHeight / 2}
       C ${layout.width} ${linkStart.y + nodeHeight} ${layout.width} ${linkEnd.y + nodeHeight} ${linkEnd.x + nodeWidth} ${linkEnd.y + nodeHeight / 2}`
    : linkStart && tip && `M ${linkStart.x + nodeWidth / 2} ${linkStart.y + nodeHeight}
       C ${linkStart.x + nodeWidth} ${linkStart.y + nodeHeight + 34} ${tip.x + nodeWidth / 3} ${tip.y - 34} ${tip.x} ${tip.y}`
  const outgoing = new Set(edges.map(edge => edge.source))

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
    el.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "instant" })
    if (el.hasAttribute("data-topology-node")) {
      el.focus({ preventScroll: true })
      return
    }
    // Let the scroll finish before opening an edge tooltip, unless focus has moved on.
    const previous = document.activeElement
    requestAnimationFrame(() => {
      if (el.isConnected && document.activeElement === previous) el.focus({ preventScroll: true })
    })
  }

  const focusNode = (id: string) => focusSelector(`[data-topology-node="${CSS.escape(id)}"]`, id)
  const focusEdge = (key: string) => focusSelector(`[data-topology-edge="${CSS.escape(key)}"]`, key)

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
      const firstEdge = !link && canFocusRoutes ? routes.find(route => route.source === id) : undefined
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

  const unconfiguredText = (summary: NodeRoleSummary) => summary.unconfiguredCount === 1
    ? t("graphs.role.unconfigured")
    : t("graphs.role.unconfiguredCount", { count: summary.unconfiguredCount })

  // The canvas keeps its compact face: status flags stay on the icon row and the
  // name gets two readable lines, so no card reserves an empty actions row.
  // The list has room for the full text badges.
  const renderNodeContent = (node: TopologyNode, summary: NodeRoleSummary, count: number, surface: "diagram" | "list") => {
    const Glyph = node.kind ? graphNodeGlyphs[node.kind] : Shapes
    const action = stepAction(node, t)
    return <>
      <span className="agent-graph-node-head" data-block-kind={node.kind}>
        <span className="agent-graph-node-icons">
          <span className="agent-graph-node-glyph"><Glyph aria-hidden="true" /></span>
          {node.kind && <span className="agent-graph-kind">{t(blockKinds[node.kind])}</span>}
          {node.childSteps !== undefined && <span className="agent-graph-node-count">{t("graphs.inside", { count: node.childSteps })}</span>}
          {renderRoleMarkers(summary)}
          {surface === "diagram" && <>
            {node.delivery && <span className="agent-graph-node-flag agent-graph-node-flag-delivery"
              role="img" aria-label={t("graphs.deliveryBadge")} title={t("graphs.deliveryHint")}>
              <GitPullRequest aria-hidden="true" />
            </span>}
            {summary.unconfiguredCount > 0 && <span className="agent-graph-node-flag agent-graph-node-flag-warning"
              role="img" aria-label={unconfiguredText(summary)} title={unconfiguredText(summary)}>
              <AlertTriangle aria-hidden="true" />
            </span>}
            {active?.has(node.id) && <span className="agent-graph-node-flag agent-graph-node-flag-active"
              role="img" aria-label={t("graphs.running")} title={t("graphs.running")}>
              <Play aria-hidden="true" />
            </span>}
            {count > 0 && <span className="agent-graph-node-count"
              title={t("graphs.visits", { count })}>{formatNumber(count)}</span>}
          </>}
        </span>
        <span className="agent-graph-node-name">{node.label}</span>
        {action && action !== node.label && <span className="agent-graph-node-action">{action}</span>}
      </span>
      {surface === "list" && <span className="agent-graph-node-state">
        {node.delivery && <span className="agent-graph-node-delivery" title={t("graphs.deliveryHint")}>{t("graphs.deliveryBadge")}</span>}
        {summary.unconfiguredCount > 0 && <span className="agent-graph-node-badge agent-graph-node-badge-warning">
          <AlertTriangle size={12} aria-hidden="true" />
          {unconfiguredText(summary)}
        </span>}
        {active?.has(node.id) && <span className="agent-graph-node-badge agent-graph-node-badge-active">{t("graphs.running")}</span>}
        {visits !== undefined && count === 0
          ? <span className="agent-graph-node-badge agent-graph-node-badge-unvisited">{t("graphRun.nodeNotExecuted")}</span>
          : count > 0 && <span className="agent-graph-node-badge" title={t("graphs.visits", { count })}>{formatNumber(count)}</span>}
      </span>}
    </>
  }

  // Paint selected connections above crossings, with the inspected route on top.
  const paintOrder = (route: TopologyRoute) => route === highlightedRoute ? 2 : route.direction ? 1 : 0
  const orderedSvgRoutes = [...routes].sort((a, b) => paintOrder(a) - paintOrder(b))

  // Diagram-only tools (overview, legend) hide while a link is being drawn.
  const showDiagramTools = viewMode === "diagram" && !link
  return <div ref={surface} className={`agent-graph-topology${workbench ? " agent-graph-topology-workbench" : ""}`}
    role="region" aria-label={t("graphs.topology")} data-connecting={link ? "true" : undefined}
    onKeyDown={event => {
      if (event.key !== "Escape" || !legendOpen || event.defaultPrevented) return
      event.preventDefault()
      legendToggle.current?.focus({ preventScroll: true })
      setLegendOpen(false)
    }}>
    {(showViewToggle || toolbarStart || toolbarEnd || historyControls || showDiagramTools) && <div className="agent-graph-topology-controls">
      <div className="agent-graph-topology-primary">
        {toolbarStart}
        {showViewToggle && <div className="agent-graph-topology-view-toggle" role="group" aria-label={t("graphs.topology")}>
          <Button type="button" size="sm" variant="ghost" aria-pressed={viewMode === "diagram"}
            onClick={() => setViewChoice("diagram")}><MapIcon size={14} aria-hidden="true" /><span>{t("graphs.viewDiagram")}</span></Button>
          <Button type="button" size="sm" variant="ghost" aria-pressed={viewMode === "list"}
            onClick={() => { setOverview(false); overviewScroll.current = null; setViewChoice("list") }}>
            <List size={14} aria-hidden="true" /><span>{t("graphs.viewList")}</span></Button>
        </div>}
      </div>
      <div className="agent-graph-topology-options">
        {toolbarEnd}
        {historyControls}
        {showDiagramTools && <div className="agent-graph-zoom">
          <Button type="button" size="sm" variant="ghost" aria-label={t("graphs.zoomOut")} title={t("graphs.zoomOut")}
            disabled={scale <= minZoom} onClick={() => changeZoom(Math.max(minZoom, (Math.ceil(scale * 4) - 1) / 4))}>
            <Minus aria-hidden="true" />
          </Button>
          <Button type="button" size="sm" variant="ghost" aria-label={t("graphs.resetZoom")} title={t("graphs.resetZoom")}
            onClick={() => changeZoom(1)}>{formatNumber(scale, { style: "percent", maximumFractionDigits: 0 })}</Button>
          <Button type="button" size="sm" variant="ghost" aria-label={t("graphs.zoomIn")} title={t("graphs.zoomIn")}
            disabled={scale >= 2} onClick={() => changeZoom((Math.floor(scale * 4) + 1) / 4)}>
            <Plus aria-hidden="true" />
          </Button>
        </div>}
        {showDiagramTools && <Button type="button" size="sm" variant="ghost"
          className="agent-graph-overview-toggle" aria-pressed={overviewActive} aria-label={overviewAction} title={overviewAction}
          onClick={() => {
            // Capture the reader's scroll before the shrunken plane clamps it.
            captureOverviewScroll(region.current, overviewScroll)
            setOverview(!overviewActive)
          }}>
          {overviewActive ? <RotateCcw size={14} aria-hidden="true" /> : <Maximize size={14} aria-hidden="true" />}
          <span>{overviewAction}</span>
        </Button>}
        {showDiagramTools && <Button ref={legendToggle} type="button" size="sm" variant="ghost"
          className="agent-graph-legend-toggle" aria-label={legendAction} title={legendAction}
          aria-expanded={legendOpen} aria-controls={legendId} onClick={() => setLegendOpen(!legendOpen)}>
          {legendOpen ? <EyeOff aria-hidden="true" /> : <Eye aria-hidden="true" />}
          <span>{t("graphs.legend")}</span>
        </Button>}
      </div>
    </div>}

    {link && <div className="agent-graph-link-prompt" data-invalid={Boolean(linkError)}>
      <span role="status">{linkError ?? (link.target
        ? t("editor.linkTo", { name: byId.get(link.target)?.label ?? link.target })
        : t("editor.linkPrompt", { name: byId.get(link.source)?.label ?? link.source }))}</span>
      <Button type="button" size="sm" variant="ghost" onClick={connection.cancel}>
        <X aria-hidden="true" />{t("editor.cancel")}
      </Button>
    </div>}
    {viewMode === "diagram" && !link && <div className="agent-graph-topology-legend" hidden={!legendOpen}>
      <div id={legendId} className="agent-graph-legend-body" role="region" aria-label={t("graphs.legend")} tabIndex={0}>
        <ul className="agent-graph-legend-items agent-graph-kind-key" aria-label={t("graphs.blockTypes")}>
          {(Object.keys(graphNodeGlyphs) as TopologyKind[]).map(kind => {
            const Glyph = graphNodeGlyphs[kind]
            return <li key={kind} data-block-kind={kind}><Glyph size={16} aria-hidden="true" />{t(blockKinds[kind])}</li>
          })}
        </ul>
        <ul className="agent-graph-legend-items">
          {(["incoming", "outgoing"] as const).map(direction => {
            const { Icon, label } = directionMarks[direction]
            return <li key={direction}><Icon data-route-tone={direction} size={18} aria-hidden="true" />{t(label)}</li>
          })}
        </ul>
        <table aria-label={t("graphs.legend")}><tbody>
          <tr><th scope="row">{t("graphs.legendEdges")}</th><td><ul className="agent-graph-legend-items">
            <li><span className="agent-graph-legend-line" aria-hidden="true" />{t(mode === "data" ? "graphs.legendEdgeData" : "graphs.legendEdgeNext")}</li>
            {(mode === "transitions" || routes.some(route => route.loop)) && <li>
              <span className="agent-graph-legend-line" data-route-tone="loop" aria-hidden="true" />{t("graphs.legendEdgeLoop")}
            </li>}
            {mode === "transitions" && <li>
              <span className="agent-graph-legend-line" data-route-tone="end" aria-hidden="true" />{t("graphs.legendEdgeEnd")}
            </li>}
          </ul></td></tr>
          <tr><th scope="row">{t("graphs.legendMarkers")}</th><td><ul className="agent-graph-legend-items">
            {legendMarks.map(kind => <li key={kind}>
              <RoleMark kind={kind} />{t(roleMarks[kind].label)}
            </li>)}
          </ul></td></tr>
        </tbody></table>
      </div>
    </div>}

    <div ref={region} className="agent-graph-topology-viewport" data-view={viewMode} data-panning={panning || undefined}
      data-overview={overviewActive ? "true" : undefined}
      data-scaled={overviewActive || scale !== 1 ? "true" : undefined}
      role={viewMode === "diagram" ? "group" : undefined} aria-label={viewMode === "diagram" ? t("graphs.canvas") : undefined}
      tabIndex={viewMode === "diagram" ? 0 : undefined}
      onPointerDown={startPan} onPointerMove={movePan}
      onPointerUp={stopPan} onPointerCancel={stopPan} onLostPointerCapture={stopPan}
      onScroll={event => {
        // The overview owns the scroll while active; do not let its clamped
        // position overwrite the normal diagram memory.
        if (viewMode === "diagram" && !overviewActive) diagramScroll.current = { left: event.currentTarget.scrollLeft, top: event.currentTarget.scrollTop }
      }}>{viewMode === "list"
      ? <ol className="agent-graph-topology-list">
        {layout.order.map(id => {
          const node = byId.get(id)
          if (!node) return null
          const summary = roles.get(id) ?? { role: "intermediate", mixed: false, unconfiguredCount: 0 }
          const count = visits?.[id] ?? 0
          const unvisited = visits !== undefined && count === 0
          const nodeRoutes = routes.filter(route => route.source === id)
          return <li key={id} className={`agent-graph-list-card agent-graph-role-${summary.role}${summary.unconfiguredCount > 0 ? " agent-graph-node-unconfigured" : ""}${unvisited ? " agent-graph-node-unvisited" : ""}${selected === id ? " agent-graph-list-card-selected" : ""}`}>
            <button type="button" className="agent-graph-list-node" data-topology-node={id} data-node-id={id}
              disabled={selectionDisabled || unvisited} aria-pressed={unvisited ? undefined : selected === id}
              tabIndex={activeTabTarget === id ? 0 : -1}
              onFocus={() => setRovingTarget(id)}
              onKeyDown={event => handleNodeKeyDown(event, id)}
              onClick={() => { if (!unvisited) onSelect(id, viewMode) }}>
              {renderNodeContent(node, summary, count, "list")}
            </button>
            {nodeRoutes.length > 0 && <ul className="agent-graph-list-routes">
              {nodeRoutes.map(route => {
                const targetLabel = route.target === null ? t("graphs.end") : (byId.get(route.target)?.label ?? route.target)
                const mark = route.direction && directionMarks[route.direction]
                const content = <>
                  <span className="agent-graph-list-outcomes">{route.outcomes.filter(Boolean).map(item => <code key={item}>{item}</code>)}</span>
                  {mark ? <mark.Icon size={16} aria-hidden="true" /> : <span aria-hidden="true"> → </span>}
                  <span className="agent-graph-list-target">{targetLabel}</span>
                </>
                return <li key={route.key} data-route-tone={routeTone(route)}>
                  {onTraverse
                    ? <button type="button" className="agent-graph-list-route-btn" data-topology-edge={route.key}
                      disabled={selectionDisabled}
                      aria-description={mark && t(mark.label)}
                      tabIndex={activeTabTarget === route.key ? 0 : -1}
                      onFocus={() => setRovingTarget(route.key)}
                      onKeyDown={event => handleEdgeKeyDown(event, route)}
                      onClick={() => onTraverse({ key: route.key, source: route.source, outcomes: route.outcomes, target: route.target })}>
                      {content}
                    </button>
                    : <div className="agent-graph-list-route-text">{content}</div>}
                </li>
              })}
            </ul>}
          </li>
        })}
      </ol>
      : <div className="agent-graph-pan-plane"
        style={scale === 1 && !overviewActive ? undefined : { width: layout.width * scale, height: layout.height * scale }}>
        <div ref={canvas} className="agent-graph-topology-canvas"
          style={{ width: layout.width, height: layout.height, transform: scale === 1 ? undefined : `scale(${scale})` }}>
        <svg width={layout.width} height={layout.height} aria-hidden="true" focusable="false">
          <defs>
            {routeTones.map(tone => <ArrowMarker key={tone} id={`${marker}-${tone}`} tone={tone} />)}
          </defs>
          {orderedSvgRoutes.map(route => {
            const isHighlighted = highlightedRoute?.key === route.key
            const isDimmed = Boolean(highlightedRoute) && !isHighlighted
            const tone = routeTone(route)
            const tip = route.direction === "self" ? "incoming" : tone
            return <path key={route.key} data-route-tone={tone}
              className={`agent-graph-edge${route.loop ? " agent-graph-edge-loop" : ""}${isHighlighted ? " agent-graph-edge-highlighted" : ""}${isDimmed ? " agent-graph-edge-dimmed" : ""}`}
              d={route.path} markerEnd={`url(#${marker}-${tip})`} />
          })}
        </svg>
        {preview && <svg className="agent-graph-link-preview" width={layout.width} height={layout.height}
          aria-hidden="true" focusable="false" data-invalid={Boolean(linkError)}>
          <defs><ArrowMarker id={`${marker}-preview`} /></defs>
          <path d={preview} fill="none" stroke="currentColor" strokeWidth="2" strokeDasharray="5 3" markerEnd={`url(#${marker}-preview)`} />
        </svg>}

        {/* Nodes render BEFORE edge buttons in DOM order so keyboard traversal lands on a node first. */}
        {layout.order.map(id => {
          const node = byId.get(id)
          const point = layout.placements.get(id)
          if (!node || !point) return null
          const summary = roles.get(id) ?? { role: "intermediate", mixed: false, unconfiguredCount: 0 }
          const count = visits?.[id] ?? 0
          const unvisited = visits !== undefined && count === 0
          const isEntry = entry === id, isActive = active?.has(id)
          const kindKey = node.kind ? nodeKindLabelKeys[node.kind] : undefined
          const kindText = kindKey ? t(kindKey) : undefined
          const isRouteSource = highlightedRoute?.source === id
          const isRouteTarget = highlightedRoute?.target === id
          const visitText = unvisited ? t("graphRun.nodeNotExecuted") : count ? t("graphs.visits", { count }) : null
          const roleText = [
            summary.role === "start" || summary.role === "start-end" ? t("graphs.role.start") : null,
            summary.role === "end" || summary.role === "start-end" ? t("graphs.role.end") : null,
            summary.mixed ? t("graphs.role.mixed") : null,
          ].filter(Boolean).join(" · ")
          const action = stepAction(node, t)
          const detail = [roleText,
            node.inputCount ? t("task.inputsCount", { count: node.inputCount }) : null,
            node.outputCount ? t("task.outputsCount", { count: node.outputCount }) : null,
            kindText && kindText !== node.modelLabel ? kindText : null, node.modelLabel,
            action !== node.label ? action : null, node.childSteps !== undefined ? t("graphs.inside", { count: node.childSteps }) : null,
            node.delivery ? t("graphs.deliveryBadge") : null,
            summary.unconfiguredCount > 0 ? t("graphs.role.unconfiguredCount", { count: summary.unconfiguredCount }) : null,
            visitText].filter(Boolean).join(" · ")
          const title = [node.label, detail].filter(Boolean).join(" · ")
          const actionTab = activeTabTarget === id && !link ? 0 : -1
          const removeError = editing?.removalError(id)
          const connectLabel = t("editor.linkFrom", { name: node.label })
          const removeLabel = t("editor.removeStepNamed", { name: node.label })
          return <div key={id} data-graph-step={id} data-selected={selected === id}
            data-editable={editing ? "true" : undefined}
            data-link={link?.source === id ? "source" : link?.target === id ? linkError ? "invalid" : "target" : undefined}
            style={{ left: point.x, top: point.y, width: nodeWidth, height: nodeHeight }}
            onPointerEnter={() => connection.aim(id)} onPointerLeave={() => connection.aim()}>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button type="button" variant="outline" disabled={selectionDisabled || unvisited}
                data-topology-node={id} data-node-id={id}
                tabIndex={activeTabTarget === id ? 0 : -1}
                className={`agent-graph-node agent-graph-role-${summary.role}${isEntry ? " agent-graph-node-entry" : ""}${isActive ? " agent-graph-node-active" : ""}${count ? " agent-graph-node-visited" : ""}${unvisited ? " agent-graph-node-unvisited" : ""}${summary.unconfiguredCount > 0 ? " agent-graph-node-unconfigured" : ""}${isRouteSource ? " agent-graph-node-route-source" : ""}${isRouteTarget ? " agent-graph-node-route-target" : ""}`}
                aria-label={title} aria-pressed={unvisited ? undefined : selected === id}
                onFocus={() => { setRovingTarget(id); connection.aim(id) }}
                onKeyDown={event => handleNodeKeyDown(event, id)}
                onClick={() => { if (link) connection.choose(id); else if (!unvisited) onSelect(id, viewMode) }}>
                {renderNodeContent(node, summary, count, "diagram")}
                {outgoing.has(id) && <span className="agent-graph-node-port agent-graph-node-port-out" aria-hidden="true" />}
              </Button>
            </TooltipTrigger>
            <TooltipContent container={surface.current} className="agent-graph-node-tooltip" side="top"
              collisionPadding={8} sideOffset={6} hideWhenDetached>
              <strong>{node.label}</strong>
              {detail && <span>{detail}</span>}
            </TooltipContent>
          </Tooltip>
          {editing && <div className="agent-graph-node-actions" role="group" aria-label={node.label}>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button type="button" size="icon-sm" variant="ghost" tabIndex={actionTab} data-graph-connect={id}
                  aria-label={connectLabel} disabled={selectionDisabled || nodes.length < 2}
                  {...connection.handle(id)}><MoveUpRight aria-hidden="true" /></Button>
              </TooltipTrigger>
              {!link && <TooltipContent>{t("editor.linkGesture")}</TooltipContent>}
            </Tooltip>
            {editing.add(id, actionTab)}
            <Tooltip>
              <TooltipTrigger asChild>
                <Button type="button" size="icon-sm" variant="ghost" tabIndex={actionTab}
                  className="agent-graph-step-remove" aria-label={removeLabel} aria-disabled={Boolean(removeError)}
                  disabled={selectionDisabled} onClick={event => { if (!removeError) editing.remove(id, event.currentTarget) }}>
                  <Trash2 aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>{removeError ?? removeLabel}</TooltipContent>
            </Tooltip>
          </div>}
          </div>
        })}

        {routes.map(route => {
          const isHighlighted = highlightedRoute?.key === route.key
          const { left, top, right, bottom } = route.box
          const sourceLabel = byId.get(route.source)?.label ?? route.source
          const targetLabel = route.target === null ? endLabel : (byId.get(route.target)?.label ?? route.target)
          const outcomes = route.outcomes.filter(Boolean).join(", ")
          const mark = route.direction && directionMarks[route.direction]
          return <Tooltip key={route.key} open={isHighlighted}
            onOpenChange={open => setHighlightedRouteKey(current => open ? route.key : current === route.key ? null : current)}>
            <TooltipTrigger asChild>
              <button type="button" className="agent-graph-edge-caption" data-route-tone={routeTone(route)}
                style={{ left, top, width: right - left, height: bottom - top }}
                data-topology-edge={route.key} tabIndex={activeTabTarget === route.key ? 0 : -1}
                aria-label={route.caption.description || `${sourceLabel} → ${targetLabel}`}
                aria-description={mark && t(mark.label)}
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
                  {mark ? <mark.Icon size={14} aria-hidden="true" /> : <span className="agent-graph-edge-dot" aria-hidden="true" />}
                  <span className="agent-graph-edge-text">{route.caption.text || targetLabel}</span>
                </span>
              </button>
            </TooltipTrigger>
            <TooltipContent container={surface.current} className="agent-graph-edge-tooltip" side="top"
              collisionPadding={8} sideOffset={6} hideWhenDetached>
              <strong>{sourceLabel} → {targetLabel}</strong>
              {mark && <span>{t(mark.label)}</span>}
              {outcomes && <span>{outcomes}</span>}
            </TooltipContent>
          </Tooltip>
        })}
      </div></div>}</div>
  </div>
}
