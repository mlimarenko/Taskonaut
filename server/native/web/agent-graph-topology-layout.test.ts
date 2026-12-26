import assert from "node:assert/strict"
import test from "node:test"
import { layoutGraphTopology, planGraphTopology, captionTouchTarget, overviewFitScale, type TopologyLayout, type TopologyPlan } from "./agent-graph-topology-layout.ts"

const node = (id: string) => ({ id })
const block = (id: string, label: string) => ({ id, label })
const edge = (source: string, target: string | null) => ({ source, target })
const outcome = (source: string, target: string | null, label: string) => ({ source, target, label })

function y(layout: TopologyLayout, id: string) {
  return layout.placements.get(id)!.y
}
function x(layout: TopologyLayout, id: string) {
  return layout.placements.get(id)!.x
}
function right(layout: TopologyLayout, id: string) {
  return layout.placements.get(id)!.x + layout.metrics.nodeWidth
}
function bottom(layout: TopologyLayout, id: string) {
  return layout.placements.get(id)!.y + layout.metrics.nodeHeight
}
function overlaps(layout: TopologyLayout, a: string, b: string) {
  const left = layout.placements.get(a)!, other = layout.placements.get(b)!
  return left.x < other.x + layout.metrics.nodeWidth && other.x < left.x + layout.metrics.nodeWidth
    && left.y < other.y + layout.metrics.nodeHeight && other.y < left.y + layout.metrics.nodeHeight
}

type Point = { x: number; y: number }
type CubicSegment = { from: Point; c1: Point; c2: Point; to: Point }

function pathSegments(path: string): CubicSegment[] {
  const commands = path.match(/[A-Za-z]/g) ?? []
  assert.ok(commands.every(command => command === "M" || command === "C"),
    `route path uses smooth cubic segments only: ${path}`)
  const segments: CubicSegment[] = []
  let current: Point | undefined
  for (const raw of path.match(/[MC][^MC]*/g) ?? []) {
    const values = (raw.slice(1).match(/-?(?:\d+(?:\.\d+)?|\.\d+)/g) ?? []).map(Number)
    if (raw[0] === "M") {
      current = { x: values[0], y: values[1] }
      continue
    }
    assert.equal(values.length, 6, raw)
    const segment = {
      from: current!,
      c1: { x: values[0], y: values[1] },
      c2: { x: values[2], y: values[3] },
      to: { x: values[4], y: values[5] },
    }
    segments.push(segment)
    current = segment.to
  }
  assert.ok(segments.length > 0, `route has cubic geometry: ${path}`)
  return segments
}

function pointOnSegment(segment: CubicSegment, t: number): Point {
  const u = 1 - t
  return {
    x: u ** 3 * segment.from.x + 3 * u * u * t * segment.c1.x + 3 * u * t * t * segment.c2.x + t ** 3 * segment.to.x,
    y: u ** 3 * segment.from.y + 3 * u * u * t * segment.c1.y + 3 * u * t * t * segment.c2.y + t ** 3 * segment.to.y,
  }
}

test("the entry step is placed first and reachability decides the forward direction", () => {
  const layout = layoutGraphTopology(
    [node("deliver"), node("plan"), node("review")],
    [edge("plan", "review"), edge("review", "deliver")],
    "plan", 720,
  )
  assert.deepEqual(layout.order, ["plan", "review", "deliver"])
  assert.ok(y(layout, "plan") < y(layout, "review"))
  assert.ok(y(layout, "review") < y(layout, "deliver"))
})

test("steps of one band keep their stored array order", () => {
  const layout = layoutGraphTopology(
    [node("beta"), node("alpha"), node("entry")],
    [edge("entry", "alpha"), edge("entry", "beta")],
    "entry", 720,
  )
  assert.deepEqual(layout.order, ["entry", "beta", "alpha"])
  assert.equal(y(layout, "beta"), y(layout, "alpha"))
  assert.ok(x(layout, "beta") < x(layout, "alpha"))
})

test("a join follows the longest fork even when a direct edge reaches it", () => {
  for (const width of [320, 720]) {
    const layout = layoutGraphTopology(
      ["entry", "short", "long", "middle", "join"].map(node),
      [edge("entry", "short"), edge("entry", "long"), edge("short", "join"), edge("long", "middle"), edge("middle", "join")],
      "entry", width,
    )
    assert.ok(y(layout, "join") > y(layout, "middle"))
    assert.ok(!overlaps(layout, "join", "middle"))
  }
})

test("a disconnected block stays visible below the reachable steps and keeps its own order", () => {
  const layout = layoutGraphTopology(
    [node("entry"), node("next"), node("island"), node("island-next")],
    [edge("entry", "next"), edge("island", "island-next")],
    "entry", 720,
  )
  assert.equal(layout.placements.size, 4)
  assert.ok(bottom(layout, "next") < y(layout, "island"))
  assert.ok(y(layout, "island") < y(layout, "island-next"))
  assert.ok(!overlaps(layout, "island", "island-next"))
  assert.ok(!overlaps(layout, "next", "island"))
})

test("cycles and branches settle once, with no repeated step", () => {
  const nodes = [node("entry"), node("a"), node("b"), node("c")]
  const edges = [edge("entry", "a"), edge("a", "b"), edge("b", "a"), edge("b", "c"), edge("a", null)]
  const first = layoutGraphTopology(nodes, edges, "entry", 720)
  const second = layoutGraphTopology(nodes, edges, "entry", 720)
  assert.deepEqual([...first.order], [...second.order])
  assert.deepEqual([...first.placements], [...second.placements])
  assert.deepEqual([...first.order].sort(), ["a", "b", "c", "entry"])
  assert.ok(!overlaps(first, "a", "b"))
})

test("selection distinguishes both ends of a route without moving the graph", () => {
  const graph = {
    nodes: ["entry", "check", "retry", "done"].map(node),
    edges: [
      outcome("entry", "check", "one"), outcome("entry", "check", "two"),
      edge("check", "retry"), edge("retry", "check"), edge("check", "check"),
      edge("check", null), edge("retry", "done"), edge("done", null),
    ],
    entry: "entry", available: 680, endLabel: "End",
  }
  const unselected = planGraphTopology(graph)
  assert.ok(unselected.routes.every(route => !route.direction))
  const check = planGraphTopology({ ...graph, selected: "check" })
  assert.deepEqual(check.routes.map(route => route.path), unselected.routes.map(route => route.path))
  assert.deepEqual(check.routes.map(route => [route.source, route.target, route.direction]), [
    ["entry", "check", "incoming"], ["check", "retry", "outgoing"], ["retry", "check", "incoming"],
    ["check", "check", "self"], ["check", null, "outgoing"], ["retry", "done", undefined], ["done", null, undefined],
  ])
  const retry = planGraphTopology({ ...graph, selected: "retry" })
  assert.deepEqual(retry.routes.map(route => route.direction),
    [undefined, "incoming", "outgoing", undefined, undefined, "outgoing", undefined])
})

test("duplicate identifiers render once and keep the first stored position", () => {
  const layout = layoutGraphTopology([node("entry"), node("step"), node("step")], [edge("entry", "step")], "entry", 720)
  assert.deepEqual(layout.order, ["entry", "step"])
  assert.equal(layout.placements.size, 2)
})

test("a 320px surface keeps every card inside the available width", () => {
  const nodes = ["entry", "a", "b", "c", "d", "e", "f"].map(node)
  const edges = [edge("entry", "a"), edge("a", "b"), edge("b", "c"), edge("c", "d"), edge("d", "e"), edge("e", "f")]
  const layout = layoutGraphTopology(nodes, edges, "entry", 320)
  assert.ok(layout.width <= 320)
  for (const id of layout.order) {
    assert.ok(x(layout, id) >= 0, `${id} starts inside the surface`)
    assert.ok(right(layout, id) <= 320, `${id} ends inside the surface`)
  }
  assert.equal(new Set(layout.order.map(id => x(layout, id))).size, 1)
})

test("band-skipping and reversing transitions get a right-hand gutter clear of cards", () => {
  const layout = layoutGraphTopology(
    [node("entry"), node("check"), node("retry"), node("done")],
    [edge("entry", "check"), edge("check", "retry"), edge("retry", "check"), edge("entry", "done"), edge("done", null)],
    "entry", 720,
  )
  assert.notEqual(layout.laneX, null)
  for (const id of layout.order) assert.ok(right(layout, id) < layout.laneX!, `${id} stays clear of the gutter`)
  assert.ok(layout.laneX! < layout.width)
  assert.ok(layout.height > bottom(layout, "done"))
})

function cardBoxes(plan: TopologyPlan) {
  const { nodeWidth, nodeHeight } = plan.layout.metrics
  return plan.layout.order.map(id => {
    const point = plan.layout.placements.get(id)!
    return { id, left: point.x, top: point.y, right: point.x + nodeWidth, bottom: point.y + nodeHeight }
  })
}
const disjoint = (a: TopologyPlan["routes"][number]["box"], b: TopologyPlan["routes"][number]["box"]) =>
  a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top

// The review flow from the reported failure: four blocks, one block with three
// different next steps and an ending, a self-loop and a return to the entry.
const reviewFlow = {
  nodes: [block("sort", "Sort request"), block("manual", "Manual review"), block("auto", "Automatic review"), block("summary", "Summarize")],
  edges: [
    outcome("sort", "manual", "send_for_manual_review"),
    outcome("sort", "auto", "send_for_automatic_review"),
    outcome("sort", "auto", "review_with_existing_context"),
    outcome("sort", null, "not_applicable"),
    outcome("manual", "summary", "prepare_summary"),
    outcome("manual", "manual", "retry_current_review"),
    outcome("auto", "summary", "pass_to_summary"),
    outcome("summary", "sort", "return_to_intake"),
    outcome("summary", null, "complete"),
  ],
}

/** No caption meets another caption or a card, every caption stays on the canvas, and it keeps its target. */
function assertCaptionsClear(plan: TopologyPlan, available: number, touch: number) {
  assert.ok(plan.layout.width <= available, `${available}px surface does not widen the canvas`)
  for (const route of plan.routes) {
    const { box } = route
    assert.ok(box.left >= 0 && box.top >= 0, `${available}px: ${route.key} starts inside the canvas`)
    assert.ok(box.right <= plan.layout.width && box.bottom <= plan.layout.height,
      `${available}px: ${route.key} ends inside the canvas`)
    if (touch > 0) {
      assert.ok(box.right - box.left >= touch, `${available}px: ${route.key} keeps its ${touch}px width`)
      assert.ok(box.bottom - box.top >= touch, `${available}px: ${route.key} keeps its ${touch}px height`)
    }
    for (const card of cardBoxes(plan)) {
      assert.ok(box.right <= card.left || card.right <= box.left || box.bottom <= card.top || card.bottom <= box.top,
        `${available}px: ${route.key} stays clear of block ${card.id}`)
    }
  }
  for (let index = 0; index < plan.routes.length; index++) {
    for (let other = index + 1; other < plan.routes.length; other++) {
      assert.ok(disjoint(plan.routes[index].box, plan.routes[other].box),
        `${available}px: ${plan.routes[index].key} and ${plan.routes[other].key} keep separate captions`)
    }
  }
}

test("captions of diverging, ending and returning transitions keep their own room at every width", () => {
  for (const available of [1200, 1024, 900, 768, 640, 520, 420, 360, 320, 296, 248]) {
    const plan = planGraphTopology({ ...reviewFlow, entry: "sort", available, endLabel: "End" })
    assert.equal(plan.routes.length, 8, "outcomes that share a next block stay one route")
    assert.equal(plan.routes.find(route => route.key === JSON.stringify(["sort", "auto"]))!.caption.description,
      "send_for_automatic_review, review_with_existing_context → Automatic review", "a shared next block is named once")
    assert.equal(plan.routes.find(route => route.target === null && route.source === "sort")!.caption.description,
      "not_applicable → End", "the ending route still names where it goes")
    assertCaptionsClear(plan, available, 0)
  }
})

test("an editor caption keeps its touch target on a narrow surface", () => {
  for (const available of [900, 640, 420, 360, 320, 296, 248]) {
    const plan = planGraphTopology({ ...reviewFlow, entry: "sort", available, endLabel: "End", touchTarget: captionTouchTarget })
    assertCaptionsClear(plan, available, captionTouchTarget)
  }
})

test("a long caption does not make its row or gutter slot taller", () => {
  const nodes = [block("start", "Start"), block("review", "Review")]
  const plan = (label: string) => planGraphTopology({
    nodes,
    edges: [outcome("start", "review", label), outcome("review", "start", label), outcome("review", null, label)],
    entry: "start", available: 296, endLabel: "End",
  })
  const long = "outcome_with_a_very_long_key_that_must_stay_on_one_line"
  const short = plan("done")
  const wide = plan(long)
  assert.equal(wide.layout.height, short.layout.height)
  assert.deepEqual(wide.routes.map(({ box }) => box.bottom - box.top), short.routes.map(({ box }) => box.bottom - box.top))
  assert.ok(wide.routes.every(route => route.caption.description.startsWith(long)))
  assertCaptionsClear(wide, 296, 0)
})

test("a terminal branch keeps its own port and a visible arrowhead", () => {
  const covers = (box: TopologyPlan["routes"][number]["box"], x: number, y: number) =>
    x >= box.left - 2 && x <= box.right + 2 && y >= box.top - 2 && y <= box.bottom + 2
  for (const available of [1200, 900, 768, 640, 420, 320, 296, 248]) {
    for (const touch of [0, captionTouchTarget]) {
      const plan = planGraphTopology({ ...reviewFlow, entry: "sort", available, endLabel: "End", touchTarget: touch })
      for (const route of plan.routes.filter(item => item.target === null)) {
        // The head is the last stretch of the run: it stays out of every caption.
        for (const y of [route.tip.y - 6, route.tip.y]) {
          for (const caption of plan.routes) {
            assert.ok(!covers(caption.box, route.tip.x, y),
              `${available}px: ${caption.key} leaves the arrowhead of ${route.key} visible`)
          }
        }
        // The ending names itself below its own head, and stays close to it: a
        // neighbouring label must never take the shelf under the arrowhead.
        const own = plan.routes.find(item => item.key === route.key)!
        assert.ok(own.box.top >= route.tip.y, `${available}px: ${route.key} names the ending under its head`)
        assert.ok(own.box.top - route.tip.y <= 8,
          `${available}px: ${route.key} stays next to its head, ${Math.round(own.box.top - route.tip.y)}px away`)
      }
      // A block that also continues draws its ending on its own vertical.
      const terminal = plan.routes.find(route => route.source === "sort" && route.target === null)!
      const continuing = plan.routes.find(route => route.source === "sort" && route.target !== null)!
      assert.ok(terminal.tip.y > terminal.start.y + 8, `${available}px: the ending keeps a visible run`)
      assert.ok(Math.abs(terminal.tip.x - continuing.start.x) >= 24,
        `${available}px: the ending leaves the shared port for its own vertical`)
    }
  }
})

test("a gutter caption stays on the interval of its own arrow without 90-degree rotation", () => {
  for (const available of [1200, 900, 768, 640, 420, 320, 296, 248]) {
    for (const touch of [0, captionTouchTarget]) {
      const plan = planGraphTopology({ ...reviewFlow, entry: "sort", available, endLabel: "End", touchTarget: touch })
      const gutter = plan.routes.filter(route => route.gutter)
      assert.ok(gutter.length > 0, `${available}px: the flow keeps its reversing transitions in the gutter`)
      for (const route of gutter) {
        assert.equal(route.rotate, false, `${available}px: ${route.key} stays horizontal instead of rotating 90 degrees`)
        assert.notEqual(route.laneIndex, null, `${available}px: ${route.key} has an assigned gutter lane`)
        // The visible label may shorten, but the exact labels stay reachable.
        for (const label of route.outcomes) {
          if (!label) continue
          assert.ok(route.caption.description.includes(label.trim()),
            `${available}px: ${route.key} keeps ${label} in its accessible name`)
        }
      }
    }
  }
})

test("dense overlapping return edges, self-loops and long spans separate onto distinct gutter lanes", () => {
  const dense = {
    nodes: [
      block("intake", "Intake"),
      block("triage", "Triage"),
      block("work", "Execute"),
      block("review", "Review"),
      block("verify", "Verify"),
      block("finish", "Finish"),
    ],
    edges: [
      outcome("intake", "triage", "start"),
      outcome("triage", "work", "assign"),
      outcome("work", "review", "submit"),
      outcome("review", "verify", "approve"),
      outcome("verify", "finish", "pass"),
      outcome("finish", null, "done"),
      // 6 overlapping return / self-loop / long-span edges:
      outcome("triage", "triage", "retry_triage"),
      outcome("work", "intake", "escalate_intake"),
      outcome("review", "work", "request_changes"),
      outcome("review", "intake", "reopen_intake"),
      outcome("verify", "work", "failed_checks"),
      outcome("finish", "intake", "reopen_from_finish"),
    ],
  }
  for (const available of [1200, 900, 640, 320]) {
    const plan = planGraphTopology({ ...dense, entry: "intake", available, endLabel: "End", touchTarget: captionTouchTarget })
    const gutter = plan.routes.filter(route => route.gutter)
    assert.equal(gutter.length, 6)
    const distinctLanes = new Set(gutter.map(route => route.laneIndex))
    assert.ok(distinctLanes.size >= 3, `${available}px: overlapping gutter routes separate onto multiple lanes (got ${distinctLanes.size})`)
    for (const route of gutter) assert.equal(route.rotate, false)
    assertCaptionsClear(plan, available, captionTouchTarget)
  }
})

test("a wrapped branch keeps room to reach the next row without drawing across a block", () => {
  const nodes = ["entry", "a", "b"].map(node)
  const edges = [edge("entry", "a"), edge("entry", "b")]
  const wide = layoutGraphTopology(nodes, edges, "entry", 720)
  const narrow = layoutGraphTopology(nodes, edges, "entry", 320)
  assert.equal(wide.laneX, null)
  assert.ok(narrow.laneX !== null && narrow.laneX < narrow.width)
  assert.ok(bottom(narrow, "a") < y(narrow, "b"))
  for (const id of narrow.order) assert.ok(right(narrow, id) < narrow.laneX)
})

const editorMetrics = { nodeWidth: 248, nodeHeight: 96 }

test("multiple incoming links spread across a card's top edge with at least 16px between heads", () => {
  const dense = {
    nodes: ["intake", "triage", "work", "review", "verify", "finish"].map(id => block(id, id)),
    edges: [
      outcome("intake", "triage", "start"), outcome("triage", "work", "assign"),
      outcome("work", "review", "submit"), outcome("review", "verify", "approve"),
      outcome("verify", "finish", "pass"), outcome("finish", null, "done"),
      outcome("triage", "triage", "retry_triage"), outcome("work", "intake", "escalate_intake"),
      outcome("review", "work", "request_changes"), outcome("review", "intake", "reopen_intake"),
      outcome("verify", "work", "failed_checks"), outcome("finish", "intake", "reopen_from_finish"),
    ],
  }
  for (const overrides of [undefined, editorMetrics]) {
    for (const available of [1200, 900, 640, 420, 360, 320, 296, 248]) {
      for (const touchTarget of [0, captionTouchTarget]) {
        const plan = planGraphTopology({ ...dense, entry: "intake", available, endLabel: "End", touchTarget, overrides })
        const incoming = new Map<string, typeof plan.routes[number][]>()
        for (const route of plan.routes) {
          if (route.target === null) continue
          const list = incoming.get(route.target) ?? []
          list.push(route)
          incoming.set(route.target, list)
        }
        for (const [target, list] of incoming) {
          if (list.length < 2) continue
          const to = plan.layout.placements.get(target)!
          const positions = list.map(route => route.tip.x).sort((a, b) => a - b)
          for (const position of positions) {
            assert.ok(position >= to.x && position <= to.x + plan.layout.metrics.nodeWidth,
              `${available}px: ${target} keeps every arrowhead on its top edge`)
          }
          for (let index = 1; index < positions.length; index++) {
            assert.ok(positions[index] - positions[index - 1] >= 16 - 0.01,
              `${available}px: ${target} separates incoming heads by at least 16px, got ${positions[index] - positions[index - 1]}`)
          }
        }
      }
    }
  }
})

test("every route keeps smooth tangents at joins, flows through the gutter and stays clear of cards", () => {
  const dense = {
    nodes: ["intake", "triage", "work", "review", "verify", "finish"].map(id => block(id, id)),
    edges: [
      outcome("intake", "triage", "start"), outcome("triage", "work", "assign"),
      outcome("work", "review", "submit"), outcome("review", "verify", "approve"),
      outcome("verify", "finish", "pass"), outcome("finish", null, "done"),
      outcome("triage", "triage", "retry_triage"), outcome("work", "intake", "escalate_intake"),
      outcome("review", "work", "request_changes"), outcome("review", "intake", "reopen_intake"),
      outcome("verify", "work", "failed_checks"), outcome("finish", "intake", "reopen_from_finish"),
    ],
  }
  const graphs = [{ graph: { ...reviewFlow }, entry: "sort" }, { graph: dense, entry: "intake" }]
  for (const overrides of [undefined, editorMetrics]) {
    for (const available of [1200, 900, 640, 420, 320]) {
      for (const { graph, entry } of graphs) {
        const plan = planGraphTopology({ ...graph, entry, available, endLabel: "End", touchTarget: captionTouchTarget, overrides })
        const cards = cardBoxes(plan)
        for (const route of plan.routes) {
          const segments = pathSegments(route.path)
          const first = segments[0]
          assert.ok(Math.hypot(first.from.x - route.start.x, first.from.y - route.start.y) < 0.02,
            `${available}px: ${route.key} starts at its card port`)
          const last = segments[segments.length - 1]
          assert.ok(Math.hypot(last.to.x - route.tip.x, last.to.y - route.tip.y) < 0.02,
            `${available}px: ${route.key} lands on its tip`)
          // Every cubic joint keeps the same tangent direction.
          for (let index = 1; index < segments.length; index++) {
            const previous = segments[index - 1]
            const next = segments[index]
            const incoming = { x: previous.to.x - previous.c2.x, y: previous.to.y - previous.c2.y }
            const outgoing = { x: next.c1.x - next.from.x, y: next.c1.y - next.from.y }
            const inLength = Math.hypot(incoming.x, incoming.y)
            const outLength = Math.hypot(outgoing.x, outgoing.y)
            assert.ok(inLength > 0.01 && outLength > 0.01, `${available}px: ${route.key} keeps nonzero handles at joins`)
            const cross = incoming.x * outgoing.y - incoming.y * outgoing.x
            const dot = incoming.x * outgoing.x + incoming.y * outgoing.y
            assert.ok(Math.abs(cross) <= 0.02 * inLength * outLength && dot > 0,
              `${available}px: ${route.key} keeps a smooth tangent at join ${index}`)
          }
          // The head arrives diagonally, with the 11x9 marker kept above the landing.
          const tangent = { x: last.to.x - last.c2.x, y: last.to.y - last.c2.y }
          assert.ok(Math.abs(tangent.x) > 0.5 && Math.abs(tangent.y) > 0.5,
            `${available}px: ${route.key} arrowhead follows a diagonal tangent`)
          const length = Math.hypot(tangent.x, tangent.y)
          const unit = { x: tangent.x / length, y: tangent.y / length }
          const base = { x: last.to.x - 11 * unit.x, y: last.to.y - 11 * unit.y }
          for (const side of [-4.5, 4.5]) {
            const corner = { x: base.x - unit.y * side, y: base.y + unit.x * side }
            assert.ok(corner.y <= route.tip.y + 0.01,
              `${available}px: ${route.key} keeps its arrowhead above the card top`)
          }
          if (route.gutter) {
            assert.ok(segments.length >= 4, `${available}px: ${route.key} bends through the gutter instead of a polyline`)
            for (const segment of segments) {
              const dx = segment.to.x - segment.from.x
              const dy = segment.to.y - segment.from.y
              const chord = Math.hypot(dx, dy)
              const deviation = Math.abs(dx * (segment.c1.y - segment.from.y) - dy * (segment.c1.x - segment.from.x)) / chord
              assert.ok(deviation > 0.1, `${available}px: ${route.key} keeps its gutter segment curved`)
            }
          }
          for (const segment of segments) {
            for (let step = 1; step < 24; step++) {
              const point = pointOnSegment(segment, step / 24)
              assert.ok(point.x >= 0 && point.x <= plan.layout.width && point.y >= 0 && point.y <= plan.layout.height,
                `${available}px: ${route.key} stays on the canvas`)
              for (const card of cards) {
                const inside = point.x > card.left + 0.01 && point.x < card.right - 0.01
                  && point.y > card.top + 0.01 && point.y < card.bottom - 0.01
                assert.ok(!inside, `${available}px: ${route.key} stays clear of block ${card.id}`)
              }
            }
          }
        }
      }
    }
  }
})

test("editor-sized cards keep every caption clear at narrow and wide widths", () => {
  for (const available of [1200, 1024, 900, 768, 640, 520, 420, 360, 320, 296, 248]) {
    for (const touch of [0, captionTouchTarget]) {
      const plan = planGraphTopology({
        ...reviewFlow, entry: "sort", available, endLabel: "End", touchTarget: touch, overrides: editorMetrics,
      })
      assertCaptionsClear(plan, available, touch)
    }
  }
})

test("overview fits both axes even for long runs and tolerates unknown sizes", () => {
  // The graph already fits: it stays at 1:1 instead of growing.
  assert.equal(overviewFitScale(400, 300, 800, 600), 1)
  // Exact fit at half scale on both axes.
  assert.equal(overviewFitScale(800, 600, 400, 300), 0.5)
  // The tighter axis dominates.
  assert.equal(overviewFitScale(1000, 500, 500, 500), 0.5)
  assert.equal(overviewFitScale(4000, 3000, 400, 300), 0.1)
  assert.equal(overviewFitScale(900, 8400, 900, 420), 0.05)
  // Unknown sizes (before measurement) stay neutral.
  assert.equal(overviewFitScale(0, 300, 400, 300), 1)
  assert.equal(overviewFitScale(800, 600, 0, 300), 1)
})
