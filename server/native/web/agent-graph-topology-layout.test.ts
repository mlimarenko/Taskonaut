import assert from "node:assert/strict"
import test from "node:test"
import { layoutGraphTopology, planGraphTopology, captionTouchTarget, type TopologyLayout, type TopologyPlan } from "./agent-graph-topology-layout.ts"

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
