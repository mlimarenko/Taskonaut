// Auto placement for the shared agent-graph topology. It is a pure projection of
// the stored nodes and edges: array order and references are preserved, no
// coordinate is persisted, and layout never changes graph semantics.

import { transitionCaption, type TransitionCaption } from "./agent-graph-topology-caption"

export type TopologyLayoutNode = { id: string; label?: string }
export type TopologyLayoutEdge = { source: string; target: string | null; label?: string }

export type TopologyMetrics = {
  nodeWidth: number
  nodeHeight: number
  columnGap: number
  rowGap: number
  inset: number
  laneWidth: number
}

export type TopologyPlacement = {
  id: string
  x: number
  y: number
  /** Forward band from the entry step; disconnected blocks continue after it. */
  depth: number
}

/** One drawn row of cards and the free vertical space under it. */
export type TopologyRow = {
  y: number
  ids: readonly string[]
  /** Room below the row: the gap to the next row, or the tail that names endings. */
  gap: number
}

export type TopologyLayout = {
  /** Placement order: top-to-bottom reading order, entry step first. */
  order: readonly string[]
  placements: ReadonlyMap<string, TopologyPlacement>
  rows: readonly TopologyRow[]
  width: number
  height: number
  metrics: TopologyMetrics
  /** Right-hand gutter for edges that cannot run between adjacent bands. */
  laneX: number | null
}

export const topologyMetrics: TopologyMetrics = {
  nodeWidth: 208, nodeHeight: 100, columnGap: 32, rowGap: 56, inset: 20, laneWidth: 32,
}

/** Hit area an editor caption control keeps; `agent-graph-topology.css` sizes it to the same box. */
export const captionTouchTarget = 44

// Room below the last card for a caption that names the outcomes ending a run.
const tailHeight = 60

// Caption geometry. The estimate only reserves room; the browser renders the
// text it was given, so every figure below stays a little generous.
const captionAdvance = 6.4
const captionLineHeight = 14
const captionPad = 4
const captionSidePad = 10
/** Room between two captions that share a region. */
const captionGap = 6
/** Room between a caption and the cards around it. */
const captionInset = 4
/** Room the gutter keeps on each side of a caption turned upright. */
const laneSidePad = 8
// Terminal branch: a straight run to its own arrowhead, a short leader away
// from the shared port, and the room its caption keeps above the head.
const endArrow = 24
const endShoulder = 6
const endLead = 56
const endGap = 6

function graphDepths(nodes: readonly TopologyLayoutNode[], edges: readonly TopologyLayoutEdge[], entry: string): Map<string, number> {
  const order = new Map<string, number>()
  nodes.forEach((node, index) => { if (!order.has(node.id)) order.set(node.id, index) })
  const outgoing = new Map<string, string[]>()
  for (const id of order.keys()) outgoing.set(id, [])
  for (const edge of edges) {
    if (!outgoing.has(edge.source)) continue
    if (edge.target === null || !order.has(edge.target)) continue
    outgoing.get(edge.source)!.push(edge.target)
  }
  const depths = new Map<string, number>()
  const queue: string[] = []
  const walk = (root: string, start: number) => {
    let reached = start
    queue.length = 0
    queue.push(root)
    depths.set(root, start)
    for (let index = 0; index < queue.length; index++) {
      const current = queue[index]
      for (const next of outgoing.get(current)!) {
        if (depths.has(next)) continue
        // The first arrival is the shallowest band, so cycles settle on the
        // forward distance instead of growing without end.
        depths.set(next, depths.get(current)! + 1)
        reached = Math.max(reached, depths.get(next)!)
        queue.push(next)
      }
    }
    const members = new Set(queue)
    const incoming = new Map(queue.map(id => [id, 0]))
    for (const id of queue) for (const next of outgoing.get(id)!) {
      if (members.has(next)) incoming.set(next, incoming.get(next)! + 1)
    }
    const ready = queue.filter(id => incoming.get(id) === 0)
    const ordered: string[] = []
    for (let index = 0; index < ready.length; index++) {
      const id = ready[index]
      ordered.push(id)
      for (const next of outgoing.get(id)!) {
        if (!members.has(next)) continue
        incoming.set(next, incoming.get(next)! - 1)
        if (incoming.get(next) === 0) ready.push(next)
      }
    }
    if (ordered.length === queue.length) {
      for (const id of ordered) for (const next of outgoing.get(id)!) {
        if (!members.has(next)) continue
        const depth = Math.max(depths.get(next)!, depths.get(id)! + 1)
        depths.set(next, depth)
        reached = Math.max(reached, depth)
      }
    }
    return reached
  }
  const ids = [...order.keys()]
  const root = order.has(entry) ? entry : ids[0]
  if (root === undefined) return depths
  let band = walk(root, 0)
  for (const id of ids) {
    if (depths.has(id)) continue
    band = walk(id, band + 1)
  }
  return depths
}

/** Long or reversing transitions belong in the side gutter instead of over card titles. */
function lanesNeeded(edges: readonly TopologyLayoutEdge[], depths: ReadonlyMap<string, number>): boolean {
  return edges.some(edge => {
    if (edge.source === edge.target) return true
    const from = depths.get(edge.source)
    if (from === undefined || edge.target === null) return false
    const to = depths.get(edge.target)
    if (to === undefined) return false
    return to <= from || to - from > 1
  })
}

export function layoutGraphTopology(
  nodes: readonly TopologyLayoutNode[],
  edges: readonly TopologyLayoutEdge[],
  entry: string,
  available: number,
  overrides: Partial<TopologyMetrics> = {},
  extraGaps: readonly number[] = [],
): TopologyLayout {
  const given = { ...topologyMetrics, ...overrides }
  const depths = graphDepths(nodes, edges, entry)
  const ids = [...new Set(nodes.map(node => node.id))]
  const bands: string[][] = []
  for (const id of ids) {
    const depth = depths.get(id)!
    ;(bands[depth] ??= []).push(id)
  }
  const widest = Math.max(1, ...bands.map(band => band.length))
  const withoutLane = Math.max(1, Math.floor((available - given.inset * 2 + given.columnGap) / (given.nodeWidth + given.columnGap)))
  const wrapsBranches = widest > withoutLane && edges.some(edge => edge.target !== null)
  const lane = wrapsBranches || lanesNeeded(edges, depths) ? given.laneWidth : 0
  const width = Math.max(1, Math.floor(available))
  const inner = Math.max(1, width - given.inset * 2 - lane)
  const nodeWidth = Math.max(1, Math.min(given.nodeWidth, inner))
  const columns = Math.max(1, Math.min(widest, Math.floor((inner + given.columnGap) / (nodeWidth + given.columnGap))))
  const wrapped: string[][] = []
  for (const band of bands) {
    for (let index = 0; index < band.length; index += columns) wrapped.push(band.slice(index, index + columns))
  }
  const ends = edges.some(edge => edge.target === null)
  const placements = new Map<string, TopologyPlacement>()
  const rows: TopologyRow[] = []
  const order: string[] = []
  let cursor = given.inset
  wrapped.forEach((row, index) => {
    const rowWidth = row.length * nodeWidth + (row.length - 1) * given.columnGap
    row.forEach((id, column) => {
      placements.set(id, {
        id,
        x: Math.round(given.inset + (inner - rowWidth) / 2 + column * (nodeWidth + given.columnGap)),
        y: cursor,
        depth: depths.get(id)!,
      })
      order.push(id)
    })
    const extra = extraGaps[index] ?? 0
    const gap = index === wrapped.length - 1 ? (ends ? tailHeight + extra : extra) : given.rowGap + extra
    rows.push({ y: cursor, ids: row, gap })
    cursor += given.nodeHeight + gap
  })
  return {
    order,
    placements,
    rows,
    width,
    height: rows.length ? cursor + given.inset : given.inset * 2,
    metrics: { ...given, nodeWidth, laneWidth: lane },
    laneX: lane ? given.inset + inner + lane / 2 : null,
  }
}

/** One drawn route and the caption that names the stored transition behind it. */
export type TopologyRoute = {
  /** Grouping key of the stored transition this route draws. */
  key: string
  source: string
  /** Every outcome label that selects this route. */
  outcomes: readonly string[]
  target: string | null
  /** Arrow that keeps the stored direction of the transition. */
  path: string
  /** The stored transition returns to an earlier band, so the arrow is dashed. */
  loop: boolean
  /** The selected block owns this route and carries the accent. */
  current: boolean
  caption: TransitionCaption
  /** Room the caption keeps on the canvas, in canvas coordinates. */
  box: { left: number; top: number; right: number; bottom: number }
  /** Where the arrow leaves the source card and where its head lands. */
  start: { x: number; y: number }
  tip: { x: number; y: number }
  /** The caption reads bottom-to-top in the right-hand gutter. */
  rotate: boolean
  maxWidth: number
}

export type TopologyPlan = {
  layout: TopologyLayout
  routes: readonly TopologyRoute[]
}

export type TopologyPlanInput = {
  nodes: readonly TopologyLayoutNode[]
  edges: readonly TopologyLayoutEdge[]
  entry: string
  /** Width of the region the canvas lives in, in CSS pixels. */
  available: number
  /** Label for a transition that ends the run. */
  endLabel: string
  selected?: string
  /** Smallest square a caption control keeps, so a touch can pick one transition. */
  touchTarget?: number
  overrides?: Partial<TopologyMetrics>
}

type RouteDraft = {
  route: Omit<TopologyRoute, "box">
  /** Preferred horizontal centre of a caption that sits between rows. */
  x: number
  /** Row whose free space below the source carries the caption. */
  row: number
  /** Room the caption keeps under the cards of its row before its own box starts. */
  minTop?: number
  /** Where a caption in the right-hand gutter prefers to sit and how far it may slide. */
  lane?: { y: number; span: { top: number; bottom: number } }
  /** Exact labels a gutter caption may shorten into; the description keeps them all. */
  labels?: { outcomes: readonly string[]; destination: string | null }
  size: { width: number; height: number }
  /** Room a caption already keeps; only a caption that reads up the gutter sets it. */
  box?: CaptionBox
}

/** The nearest free centre for an upright caption on its own run, or nothing. */
function gutterSpot(run: number, preferred: number, span: { top: number; bottom: number }, taken: readonly { top: number; bottom: number }[]): number | undefined {
  const low = span.top + run / 2
  const high = span.bottom - run / 2
  const centre = high >= low ? Math.min(Math.max(preferred, low), high) : (span.top + span.bottom) / 2
  const free = (value: number) => taken.every(item => value + run / 2 + captionGap <= item.top || value - run / 2 >= item.bottom + captionGap)
  if (free(centre)) return centre
  const edges: number[] = []
  for (const item of taken) edges.push(item.top - captionGap - run / 2, item.bottom + captionGap + run / 2)
  const fits = edges.filter(value => value >= low && value <= high && free(value))
    .sort((a, b) => Math.abs(a - centre) - Math.abs(b - centre))
  return fits[0]
}

/**
 * Place the upright captions down the right-hand gutter. Each one keeps to the
 * run its own arrow draws; when the run is already taken, the visible text
 * shortens until the caption fits beside its neighbour instead of drifting away
 * from its arrow.
 */
function placeGutter(drafts: RouteDraft[], touch: number): void {
  const slack = (draft: RouteDraft) => draft.lane!.span.bottom - draft.lane!.span.top - draft.size.width
  const lane = drafts.filter(draft => draft.lane).sort((a, b) => slack(a) - slack(b) || a.lane!.y - b.lane!.y || (a.route.key < b.route.key ? -1 : 1))
  const taken: { top: number; bottom: number }[] = []
  for (const draft of lane) {
    const { span, y } = draft.lane!
    const room = Math.max(0, span.bottom - span.top - captionGap * 2)
    const labels = draft.labels!
    let fitted = fitCaption(labels.outcomes, labels.destination, room, touch)
    let spot = gutterSpot(fitted.run, y, span, taken)
    for (let limit = fitted.limit - 2; spot === undefined && limit >= 4; limit -= 2) {
      fitted = fitCaption(labels.outcomes, labels.destination, room, touch, limit)
      spot = gutterSpot(fitted.run, y, span, taken)
    }
    const centre = spot ?? (span.top + span.bottom) / 2
    taken.push({ top: centre - fitted.run / 2, bottom: centre + fitted.run / 2 })
    draft.route.caption = fitted.caption
    draft.route.maxWidth = Math.max(fitted.run, draft.route.maxWidth)
    draft.size = { width: fitted.run, height: draft.size.height }
    draft.box = {
      left: draft.x - draft.size.height / 2, top: centre - fitted.run / 2,
      right: draft.x + draft.size.height / 2, bottom: centre + fitted.run / 2,
    }
  }
}

/** Width the caption text needs on one line. */
function captionRun(text: string): number {
  return Math.max(captionSidePad, Math.ceil(text.length * captionAdvance) + captionSidePad)
}

/** A caption at one visible-label limit, with the room its text occupies. */
type FittedCaption = { caption: TransitionCaption; run: number; limit: number }

function captionAt(outcomes: readonly string[], destination: string | null, limit: number, touch: number): FittedCaption {
  const caption = transitionCaption(outcomes, destination, limit)
  return { caption, run: Math.max(captionRun(caption.text), touch), limit }
}

/**
 * Keep a caption that reads up a short gutter run on its own arrow: the visible
 * text shortens to the room left, while `description` keeps every authored
 * label for the title and the accessible name.
 */
function fitCaption(outcomes: readonly string[], destination: string | null, room: number, touch: number, from = 18): FittedCaption {
  for (let limit = from; limit >= 4; limit -= 2) {
    const fitted = captionAt(outcomes, destination, limit, touch)
    if (fitted.run <= room) return fitted
  }
  return captionAt(outcomes, destination, 4, touch)
}

/** Reserve the room a caption needs at the given width limit and touch target. */
function captionSize(text: string, limit: number, touch: number): { width: number; height: number } {
  const natural = captionRun(text)
  const width = Math.max(captionSidePad, Math.min(natural, Math.max(limit, captionSidePad)))
  const lines = Math.max(1, Math.ceil(natural / width))
  return { width: Math.max(width, touch), height: Math.max(lines * captionLineHeight + captionPad, touch) }
}

function routeDrafts(layout: TopologyLayout, input: TopologyPlanInput): RouteDraft[] {
  const { nodeWidth, nodeHeight, inset, laneWidth } = layout.metrics
  const touch = input.touchTarget ?? 0
  const innerLeft = inset
  const innerRight = layout.width - inset - laneWidth
  const limit = Math.max(96, Math.min(220, innerRight - innerLeft))
  const labels = new Map(input.nodes.map(node => [node.id, node.label]))
  const grouped = new Map<string, TopologyLayoutEdge[]>()
  for (const edge of input.edges) {
    const key = JSON.stringify([edge.source, edge.target])
    const route = grouped.get(key)
    if (route) route.push(edge)
    else grouped.set(key, [edge])
  }
  const rowOf = new Map<string, number>()
  layout.rows.forEach((row, index) => row.ids.forEach(id => rowOf.set(id, index)))
  const drafts: RouteDraft[] = []
  for (const [key, route] of grouped) {
    const edge = route[0]
    const from = layout.placements.get(edge.source)
    if (!from) continue
    const to = edge.target === null ? undefined : layout.placements.get(edge.target)
    const outcomes = route.map(item => item.label ?? "")
    // Several outcomes that share one next block, and every ending outcome,
    // name their destination; the arrow alone would leave it ambiguous.
    const destination = edge.target === null ? input.endLabel : route.length > 1 ? labels.get(edge.target) ?? edge.target : null
    const caption = transitionCaption(outcomes, destination)
    const current = edge.source === input.selected
    const row = rowOf.get(edge.source) ?? 0
    const size = captionSize(caption.text, limit, touch)
    const head = { key, source: edge.source, outcomes, current, caption, rotate: false, maxWidth: limit }
    const gapTop = from.y + nodeHeight
    const port = from.x + nodeWidth / 2
    if (!to) {
      // A block that also continues keeps its ending on a short leader: the
      // arrowhead then lands on its own vertical, clear of the other curves,
      // and the caption sits below the head instead of over it.
      const shared = input.edges.some(other => other.source === edge.source && other.target !== null)
      const x = shared ? Math.max(innerLeft + nodeWidth * 0.12, port - Math.min(endLead, nodeWidth / 3)) : port
      const path = shared ? `M ${port} ${gapTop} v ${endShoulder} H ${x} v ${endArrow - endShoulder}` : `M ${port} ${gapTop} v ${endArrow}`
      drafts.push({
        route: { ...head, target: null, path, loop: false, start: { x: port, y: gapTop }, tip: { x, y: gapTop + endArrow } },
        x, row, minTop: endArrow + endGap, size,
      })
    } else if (rowOf.get(to.id) === row + 1) {
      const x2 = to.x + nodeWidth / 2
      const bend = Math.max(20, (to.y - gapTop) / 2)
      drafts.push({
        route: { ...head, target: edge.target, path: `M ${port} ${gapTop} C ${port} ${gapTop + bend}, ${x2} ${to.y - bend}, ${x2} ${to.y}`, loop: false,
          start: { x: port, y: gapTop }, tip: { x: x2, y: to.y } },
        x: (port + x2) / 2, row, size,
      })
    } else if (to.id === from.id) {
      // A block that returns to itself keeps its outcome beside its own card:
      // the loop stays in the gutter, the caption reads next to it.
      const laneX = layout.laneX ?? layout.width - inset / 2
      const startY = gapTop + 10, endY = Math.max(4, to.y - 12)
      drafts.push({
        route: { ...head, target: edge.target, loop: true,
          path: `M ${port} ${gapTop} V ${startY} H ${laneX} V ${endY} H ${port} V ${to.y}`,
          start: { x: port, y: gapTop }, tip: { x: port, y: to.y } },
        x: laneX, row, minTop: 16, size,
      })
    } else {
      // The arrow approaches the ports through row gaps instead of the middle of
      // the cards between them; its caption reads up the same gutter.
      const laneX = layout.laneX ?? layout.width - inset / 2
      const x2 = to.x + nodeWidth / 2
      const startY = gapTop + 10, endY = Math.max(4, to.y - 12)
      const span = { top: Math.min(startY, endY), bottom: Math.max(startY, endY) }
      const fitted = fitCaption(outcomes, destination, Math.max(0, span.bottom - span.top - captionGap * 2), touch)
      drafts.push({
        route: { ...head, target: edge.target, rotate: true, caption: fitted.caption,
          maxWidth: Math.max(fitted.run, layout.height - inset * 2), loop: to.depth <= from.depth,
          path: `M ${port} ${gapTop} V ${startY} H ${laneX} V ${endY} H ${x2} V ${to.y}`,
          start: { x: port, y: gapTop }, tip: { x: x2, y: to.y } },
        x: laneX, row, lane: { y: (startY + endY) / 2, span }, labels: { outcomes, destination },
        size: { width: fitted.run, height: Math.max(captionLineHeight + captionPad, touch) },
      })
    }
  }
  placeGutter(drafts, touch)
  return drafts
}

type CaptionBox = TopologyRoute["box"]

type CaptionGeometry = {
  boxes: Map<string, CaptionBox>
  /** Extra height each row's free space needs before its captions fit. */
  extra: Map<number, number>
  height: number
}

function captionGeometry(layout: TopologyLayout, drafts: readonly RouteDraft[]): CaptionGeometry {
  const { nodeHeight, inset, laneWidth } = layout.metrics
  const innerLeft = inset
  const innerRight = layout.width - inset - laneWidth
  const boxes = new Map<string, CaptionBox>()
  const extra = new Map<number, number>()
  for (const draft of drafts) {
    if (draft.box) boxes.set(draft.route.key, draft.box)
  }

  // Captions below a row sit side by side while their room does not meet, and
  // take a shelf of their own when it does.
  const below = new Map<number, RouteDraft[]>()
  for (const draft of drafts) {
    if (draft.lane) continue
    const list = below.get(draft.row) ?? []
    list.push(draft)
    below.set(draft.row, list)
  }
  for (const [index, list] of below) {
    const row = layout.rows[index]
    const top = row.y + nodeHeight
    const sorted = [...list].sort((a, b) => a.x - b.x || (a.route.key < b.route.key ? -1 : 1))
    // The ending takes the first shelf, directly under its own arrowhead, so the
    // label under the head is always the one that ends the run; the other arcs
    // keep their order below it.
    const ordered = [...sorted.filter(draft => draft.route.target === null), ...sorted.filter(draft => draft.route.target !== null)]
    const shelves: { height: number; room: { left: number; right: number }[] }[] = []
    const slot = new Map<string, { shelf: number; left: number }>()
    for (const draft of ordered) {
      const { width } = draft.size
      const left = Math.min(Math.max(draft.x - width / 2, innerLeft), Math.max(innerLeft, innerRight - width))
      const right = left + width
      let shelf = shelves.findIndex(item => item.room.every(room => right + captionGap <= room.left || left >= room.right + captionGap))
      if (shelf < 0) { shelf = shelves.length; shelves.push({ height: 0, room: [] }) }
      shelves[shelf].room.push({ left, right })
      shelves[shelf].height = Math.max(shelves[shelf].height, draft.size.height)
      slot.set(draft.route.key, { shelf, left })
    }
    const total = shelves.reduce((sum, item) => sum + item.height, 0) + captionGap * Math.max(0, shelves.length - 1)
    // Arrowheads drawn above the row stay visible, so the whole stack starts
    // below them; the row grows when the stack does not fit.
    const floor = Math.max(captionInset, ...sorted.map(draft => draft.minTop ?? 0))
    const slack = Math.max(floor, (row.gap - total) / 2)
    let cursor = row.y + nodeHeight + slack
    const tops = shelves.map((shelf, position) => {
      if (position > 0) cursor += captionGap
      const shelfTop = cursor
      cursor += shelf.height
      return shelfTop
    })
    const required = shelves.length ? Math.max(cursor + captionInset, top + floor) - top : 0
    if (required > row.gap) extra.set(index, required - row.gap)

    for (const draft of sorted) {
      const at = slot.get(draft.route.key)!
      boxes.set(draft.route.key, {
        left: at.left, top: tops[at.shelf],
        right: at.left + draft.size.width, bottom: tops[at.shelf] + shelves[at.shelf].height,
      })
    }
  }
  return { boxes, extra, height: layout.height }
}

function assemble(layout: TopologyLayout, drafts: readonly RouteDraft[], geometry: CaptionGeometry): TopologyPlan {
  return {
    layout: geometry.height === layout.height ? layout : { ...layout, height: geometry.height },
    routes: drafts.map(draft => ({ ...draft.route, box: geometry.boxes.get(draft.route.key)! })),
  }
}

/**
 * Place the cards, the arrows and the captions of the shared topology. Captions
 * keep a reserved box of their own, so neighbouring transitions stay readable
 * and separately reachable.
 */
export function planGraphTopology(input: TopologyPlanInput): TopologyPlan {
  const available = Math.max(input.available, topologyMetrics.nodeWidth + topologyMetrics.inset * 2)
  // A caption turned upright is as wide as the control is tall, so the gutter
  // that carries it takes the whole touch target.
  const touch = input.touchTarget ?? 0
  const laneWidth = Math.max(input.overrides?.laneWidth ?? topologyMetrics.laneWidth, touch > 0 ? touch + laneSidePad : 0)
  const overrides = { ...input.overrides, laneWidth }
  const first = layoutGraphTopology(input.nodes, input.edges, input.entry, available, overrides)
  const drafts = routeDrafts(first, input)
  const geometry = captionGeometry(first, drafts)
  if (!geometry.extra.size) return assemble(first, drafts, geometry)
  // The reserved caption room outgrew the default gap: give those rows the
  // height their captions need and place once more against the final rows.
  const gaps: number[] = []
  for (const [row, room] of geometry.extra) gaps[row] = room
  const settled = layoutGraphTopology(input.nodes, input.edges, input.entry, available, overrides, gaps)
  const settledDrafts = routeDrafts(settled, input)
  return assemble(settled, settledDrafts, captionGeometry(settled, settledDrafts))
}
