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
  nodeWidth: 208, nodeHeight: 76, columnGap: 32, rowGap: 56, inset: 20, laneWidth: 32,
}

/** Minimum hit area of a diagram caption. */
export const captionTouchTarget = 44

export function overviewFitScale(width: number, height: number, viewportWidth: number, viewportHeight: number): number {
  if (!(width > 0) || !(height > 0) || !(viewportWidth > 0) || !(viewportHeight > 0)) return 1
  return Math.min(1, viewportWidth / width, viewportHeight / height)
}

// Room below the last card for a caption that names the outcomes ending a run.
const tailHeight = 60

// Caption geometry. The estimate only reserves room; the browser renders the
// text it was given, so every figure below stays a little generous.
// Matches >= 12px CSS font size.
const captionAdvance = 7.2
const captionLineHeight = 16
const captionPad = 6
const captionSidePad = 26
/** Room between two captions that share a region. */
const captionGap = 6
/** Room between a caption and the cards around it. */
const captionInset = 4
/** Room the gutter keeps on each side of a horizontal caption. */
const laneSidePad = 8
/** Horizontal separation between parallel gutter tracks when room allows. */
const laneTrackPitch = 14
// Terminal branch: a curved run to its own arrowhead, a short leader away
// from the shared port, and the room its caption keeps above the head.
const endArrow = 24
const endLead = 56
const endGap = 6

// Smooth route curves: every join keeps the same tangent direction and the
// final approach ends on a diagonal so the marker follows the path instead of
// snapping to a card edge.
const minEntryGap = 16

type CurvePoint = { x: number; y: number }

function coord(value: number): string {
  const rounded = Math.round(value * 100) / 100
  return Object.is(rounded, -0) ? "0" : String(rounded)
}

function moveTo(point: CurvePoint): string {
  return `M ${coord(point.x)} ${coord(point.y)}`
}

function curveTo(control1: CurvePoint, control2: CurvePoint, to: CurvePoint): string {
  return `C ${coord(control1.x)} ${coord(control1.y)}, ${coord(control2.x)} ${coord(control2.y)}, ${coord(to.x)} ${coord(to.y)}`
}

/** A curve from a card's bottom centre to an ending tip with a diagonal tangent. */
function endingPath(port: number, gapTop: number, x: number): string {
  const tipY = gapTop + endArrow
  const offset = Math.abs(x - port)
  const run = offset > 0.001 ? Math.min(10, Math.max(5, offset * 0.25)) : 6
  const lead = offset > 0.001 ? 8 : Math.min(10, endArrow * 0.42)
  const start = { x: port, y: gapTop }
  return `${moveTo(start)} ${curveTo(
    { x: port, y: gapTop + endArrow * 0.4 },
    { x: x + run, y: tipY - lead },
    { x, y: tipY },
  )}`
}

/** A direct curve between adjacent row bands; the hand-off to the head is diagonal. */
function directPath(port: number, gapTop: number, x2: number, toY: number): string {
  const drop = toY - gapTop
  const lead = Math.min(40, drop * 0.45)
  const dx = x2 - port
  const travel = dx < -0.5 ? -1 : 1
  const push = Math.abs(dx) < 0.5 ? 8 : Math.min(26, Math.max(4, Math.abs(dx) * 0.24))
  const start = { x: port, y: gapTop }
  return `${moveTo(start)} ${curveTo(
    { x: port, y: gapTop + lead },
    { x: x2 - travel * push, y: toY - lead },
    { x: x2, y: toY },
  )}`
}

/**
 * A flowing detour through the side gutter: a vertical-tangent sweep into the
 * lane, one gentle outward bow inside the gutter, and a diagonal arrival.
 */
function gutterPath(
  port: number, gapTop: number, laneX: number, bow: number,
  startY: number, endY: number, x2: number, toY: number,
): string {
  const direction = endY >= startY ? 1 : -1
  const startOffset = Math.max(1, startY - gapTop)
  const gapAbove = Math.max(1, toY - endY)
  const horizontalRoom = Math.max(0, laneX - x2)
  const run = Math.max(6, Math.min(12, horizontalRoom * 0.1))
  const lead = Math.max(4, Math.min(gapAbove * 0.6, Math.max(5, run * 0.6)))
  const start = { x: port, y: gapTop }
  // Give the turn its own arc: a single long cubic with a short vertical
  // handle looks like a right angle when it spans several columns.
  const radius = Math.min(18, Math.abs(endY - startY) / 4, horizontalRoom / 3)
  const shoulder = laneX - radius
  const handle = radius * 0.5523
  const laneEntry = { x: laneX, y: startY + direction * radius }
  const laneExit = { x: laneX, y: endY - direction * radius }
  const tip = { x: x2, y: toY }

  const leave = curveTo(
    { x: port + 10, y: gapTop + startOffset * 1.4 },
    { x: shoulder - (shoulder - port) * 0.32, y: startY },
    { x: shoulder, y: startY },
  )
  const turnIn = curveTo({ x: shoulder + handle, y: startY }, { x: laneX, y: laneEntry.y - direction * handle }, laneEntry)

  const middle = (startY + endY) / 2
  const halfSpan = Math.abs(laneExit.y - laneEntry.y) / 2
  const laneHandle = halfSpan / 3
  const apex = { x: laneX + bow, y: middle }
  const lane = halfSpan <= 0.001
    ? ""
    : [
        curveTo(
          { x: laneX, y: laneEntry.y + direction * laneHandle },
          { x: apex.x, y: middle - direction * laneHandle },
          apex,
        ),
        curveTo(
          { x: apex.x, y: middle + direction * laneHandle },
          { x: laneX, y: laneExit.y - direction * laneHandle },
          laneExit,
        ),
      ].join(" ")

  const turnOut = curveTo(
    { x: laneX, y: laneExit.y + direction * handle },
    { x: shoulder + handle, y: endY },
    { x: shoulder, y: endY },
  )
  const arrive = curveTo(
    { x: shoulder - (shoulder - x2) * 0.45, y: endY },
    { x: x2 + run, y: toY - lead },
    tip,
  )
  return [moveTo(start), leave, turnIn, lane, turnOut, arrive].join(" ")
}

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
  const needsLane = wrapsBranches || lanesNeeded(edges, depths)
  const width = Math.max(1, Math.floor(available))
  const maxLane = Math.max(given.laneWidth, Math.floor((width - given.inset * 2) * 0.38))
  const lane = needsLane ? Math.min(given.laneWidth, maxLane) : 0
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
  /** Relative to the selected step, independent of the route's position on the canvas. */
  direction: "incoming" | "outgoing" | "self" | undefined
  caption: TransitionCaption
  /** Room the caption keeps on the canvas, in canvas coordinates. */
  box: { left: number; top: number; right: number; bottom: number }
  /** Where the arrow leaves the source card and where its head lands. */
  start: { x: number; y: number }
  tip: { x: number; y: number }
  /** The caption is never rotated 90 degrees; kept false for readability. */
  rotate: boolean
  /** True when the route travels through the side gutter (self-loop, return, or long-span). */
  gutter: boolean
  /** Distinct lane index within the side gutter, or null for direct row-to-row/terminal routes. */
  laneIndex: number | null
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
  size: { width: number; height: number }
  /** Room a caption already keeps; only a caption that reads up the gutter sets it. */
  box?: CaptionBox
}

/** Check whether two axis-aligned boxes stay strictly disjoint with a gap. */
function boxesClear(a: CaptionBox, b: CaptionBox, gap = captionGap): boolean {
  return a.right + gap <= b.left || b.right + gap <= a.left || a.bottom + gap <= b.top || b.bottom + gap <= a.top
}

/**
 * Place horizontal captions in the right-hand gutter. Each route keeps its own
 * lane track and a single-line box. If the span is crowded, the box moves to
 * the nearest slot clear of its neighbours.
 */
function placeGutter(drafts: RouteDraft[], layout: TopologyLayout, touch: number): number {
  const gutterLeft = layout.width - layout.metrics.inset - layout.metrics.laneWidth + captionInset
  const gutterRight = layout.width - captionInset
  const gutterAvail = Math.max(touch, gutterRight - gutterLeft)
  const slack = (draft: RouteDraft) => (draft.lane!.span.bottom - draft.lane!.span.top) - draft.size.height
  const lane = drafts.filter(draft => draft.lane).sort((a, b) => slack(a) - slack(b) || a.lane!.y - b.lane!.y || (a.route.key < b.route.key ? -1 : 1))
  const placed: CaptionBox[] = []
  let maxBottom = layout.height

  for (const draft of lane) {
    const { span, y } = draft.lane!
    const { width: w, height: h } = captionSize(draft.route.caption.text, gutterAvail, touch)
    const left = Math.min(Math.max(draft.x - w / 2, gutterLeft), Math.max(gutterLeft, gutterRight - w))
    const low = Math.max(captionInset, span.top)
    const high = Math.max(low, span.bottom - h)
    const preferredTop = Math.min(Math.max(y - h / 2, low), high)

    const makeBox = (top: number): CaptionBox => ({ left, top, right: left + w, bottom: top + h })
    const fits = (top: number) => top >= captionInset && placed.every(other => boxesClear(makeBox(top), other))

    let chosenTop: number | undefined = fits(preferredTop) ? preferredTop : undefined
    if (chosenTop === undefined) {
      const candidates: number[] = []
      for (const other of placed) {
        candidates.push(other.top - captionGap - h, other.bottom + captionGap)
      }
      candidates.push(low, high)
      const inSpan = candidates
        .filter(top => top >= low && top <= high && fits(top))
        .sort((a, b) => Math.abs(a - preferredTop) - Math.abs(b - preferredTop))
      if (inSpan.length > 0) {
        chosenTop = inSpan[0]
      } else {
        const anywhere = candidates
          .filter(top => top >= captionInset && fits(top))
          .sort((a, b) => Math.abs(a - preferredTop) - Math.abs(b - preferredTop))
        chosenTop = anywhere[0] ?? (placed.reduce((max, b) => Math.max(max, b.bottom), captionInset) + captionGap)
      }
    }
    const box = makeBox(chosenTop)
    placed.push(box)
    maxBottom = Math.max(maxBottom, box.bottom + layout.metrics.inset)
    draft.box = box
  }
  return maxBottom
}

/** Width the caption text needs on one line. */
function captionRun(text: string): number {
  return Math.max(captionSidePad, Math.ceil(text.length * captionAdvance) + captionSidePad)
}

/** Long captions keep one line; the view elides text beyond the reserved width. */
function captionSize(text: string, limit: number, touch: number): { width: number; height: number } {
  return {
    width: Math.max(captionSidePad, Math.min(captionRun(text), limit), touch),
    height: Math.max(captionLineHeight + captionPad, touch),
  }
}

/** Assign non-overlapping vertical lane tracks to side-gutter routes via interval coloring. */
function assignGutterLanes(intervals: readonly { key: string; top: number; bottom: number }[]): { lanes: Map<string, number>; count: number } {
  const sorted = [...intervals].sort((a, b) => a.top - b.top || a.bottom - b.bottom || (a.key < b.key ? -1 : 1))
  const ends: number[] = []
  const lanes = new Map<string, number>()
  for (const item of sorted) {
    let index = ends.findIndex(end => end + captionGap <= item.top)
    if (index < 0) {
      index = ends.length
      ends.push(item.bottom)
    } else {
      ends[index] = item.bottom
    }
    lanes.set(item.key, index)
  }
  return { lanes, count: ends.length }
}

function routeDrafts(layout: TopologyLayout, input: TopologyPlanInput): { drafts: RouteDraft[]; minHeight: number } {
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

  // Pre-collect side-gutter routes (self-loops, returns, long spans) to assign distinct tracks.
  const gutterIntervals: { key: string; top: number; bottom: number }[] = []
  for (const [key, route] of grouped) {
    const edge = route[0]
    const from = layout.placements.get(edge.source)
    if (!from) continue
    const to = edge.target === null ? undefined : layout.placements.get(edge.target)
    const row = rowOf.get(edge.source) ?? 0
    if (to && rowOf.get(to.id) !== row + 1) {
      const gapTop = from.y + nodeHeight
      gutterIntervals.push({ key, top: Math.min(gapTop, to.y), bottom: Math.max(gapTop, to.y) })
    }
  }
  const { lanes: gutterLanes, count: gutterLaneCount } = assignGutterLanes(gutterIntervals)
  const trackStart = innerRight + 20
  const trackEnd = Math.max(trackStart, layout.width - inset - 4)
  const trackStep = gutterLaneCount > 1 ? Math.min(laneTrackPitch, (trackEnd - trackStart) / (gutterLaneCount - 1)) : 0

  // Several transitions into one step land on separate points along its top
  // edge so their arrowheads stay individually visible.
  const incoming = new Map<string, { key: string; sourceX: number; sourceY: number }[]>()
  for (const [key, route] of grouped) {
    const edge = route[0]
    if (edge.target === null) continue
    const from = layout.placements.get(edge.source)
    const to = layout.placements.get(edge.target)
    if (!from || !to) continue
    const list = incoming.get(edge.target) ?? []
    list.push({ key, sourceX: from.x, sourceY: from.y })
    incoming.set(edge.target, list)
  }
  const entryX = new Map<string, number>()
  for (const [targetId, list] of incoming) {
    const to = layout.placements.get(targetId)!
    const center = to.x + nodeWidth / 2
    if (list.length === 1) {
      entryX.set(list[0].key, center)
      continue
    }
    list.sort((a, b) => a.sourceX - b.sourceX || a.sourceY - b.sourceY || (a.key < b.key ? -1 : 1))
    const margin = Math.min(16, nodeWidth * 0.1)
    const usable = Math.max(0, nodeWidth - margin * 2)
    const desired = Math.max(minEntryGap, Math.min(36, nodeWidth / (list.length + 1)))
    const spacing = Math.min(desired, usable / (list.length - 1))
    list.forEach((item, index) => {
      const offset = (index - (list.length - 1) / 2) * spacing
      const position = Math.min(to.x + nodeWidth - margin, Math.max(to.x + margin, center + offset))
      entryX.set(item.key, position)
    })
  }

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
    const direction: TopologyRoute["direction"] = edge.source === input.selected
      ? edge.target === edge.source ? "self" : "outgoing"
      : edge.target === input.selected ? "incoming" : undefined
    const row = rowOf.get(edge.source) ?? 0
    const size = captionSize(caption.text, limit, touch)
    const head = { key, source: edge.source, outcomes, direction, caption, rotate: false, gutter: false, laneIndex: null as number | null }
    const gapTop = from.y + nodeHeight
    const port = from.x + nodeWidth / 2
    if (!to) {
      // A block that also continues keeps its ending on a short leader: the
      // arrowhead then lands on its own run, clear of the other curves, and
      // the caption sits below the head instead of over it.
      const shared = input.edges.some(other => other.source === edge.source && other.target !== null)
      const x = shared ? Math.max(innerLeft + nodeWidth * 0.12, port - Math.min(endLead, nodeWidth / 3)) : port
      const path = endingPath(port, gapTop, x)
      drafts.push({
        route: { ...head, target: null, path, loop: false, start: { x: port, y: gapTop }, tip: { x, y: gapTop + endArrow } },
        x, row, minTop: endArrow + endGap, size,
      })
    } else if (rowOf.get(to.id) === row + 1) {
      const x2 = entryX.get(key) ?? to.x + nodeWidth / 2
      drafts.push({
        route: { ...head, target: edge.target, path: directPath(port, gapTop, x2, to.y), loop: false,
          start: { x: port, y: gapTop }, tip: { x: x2, y: to.y } },
        x: (port + x2) / 2, row, size,
      })
    } else {
      // Self-loops, return edges, and long-span jumps each get a dedicated
      // track in the right-hand gutter with horizontal captions (no 90° rotation).
      const laneIndex = gutterLanes.get(key) ?? 0
      const laneX = Math.round(trackStart + laneIndex * trackStep)
      const bow = Math.max(0, Math.min(10, layout.width - 4 - laneX))
      const x2 = entryX.get(key) ?? to.x + nodeWidth / 2
      const startOffset = 12 + (laneIndex % 4) * 5
      const endOffset = 14 + (laneIndex % 4) * 5
      const startY = gapTop + startOffset
      const endY = Math.max(4, to.y - endOffset)
      const span = { top: Math.min(startY, endY), bottom: Math.max(startY, endY) }
      const isSelf = to.id === from.id
      drafts.push({
        route: {
          ...head, target: edge.target, rotate: false, gutter: true, laneIndex,
          loop: isSelf || to.depth <= from.depth,
          path: gutterPath(port, gapTop, laneX, bow, startY, endY, x2, to.y),
          start: { x: port, y: gapTop }, tip: { x: x2, y: to.y },
        },
        x: laneX, row, lane: { y: (startY + endY) / 2, span }, size,
      })
    }
  }
  const minHeight = placeGutter(drafts, layout, touch)
  return { drafts, minHeight }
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
  // Horizontal gutter captions need room beside cards without rotating 90 degrees.
  const touch = input.touchTarget ?? 0
  const preferredLane = Math.max(input.overrides?.laneWidth ?? topologyMetrics.laneWidth, touch > 0 ? Math.max(touch + laneSidePad, 88) : 84)
  const overrides = { ...input.overrides, laneWidth: preferredLane }
  const first = layoutGraphTopology(input.nodes, input.edges, input.entry, available, overrides)
  const firstRun = routeDrafts(first, input)
  const geometry = captionGeometry(first, firstRun.drafts)
  if (!geometry.extra.size) return assemble(first, firstRun.drafts, { ...geometry, height: Math.max(geometry.height, firstRun.minHeight) })
  // The reserved caption room outgrew the default gap: give those rows the
  // height their captions need and place once more against the final rows.
  const gaps: number[] = []
  for (const [row, room] of geometry.extra) gaps[row] = room
  const settled = layoutGraphTopology(input.nodes, input.edges, input.entry, available, overrides, gaps)
  const settledRun = routeDrafts(settled, input)
  const settledGeometry = captionGeometry(settled, settledRun.drafts)
  return assemble(settled, settledRun.drafts, { ...settledGeometry, height: Math.max(settledGeometry.height, settledRun.minHeight) })
}
