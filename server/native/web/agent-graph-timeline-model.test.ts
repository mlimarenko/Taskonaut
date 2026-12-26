import assert from "node:assert/strict"
import test from "node:test"
import type { ConnectorAttempt, GraphStep, TurnWorkProgress } from "./generated/api"
import {
  buildRunTimeline, connectorTiming, graphRunWindow, timelinePoint, timelinePosition, visitTiming,
} from "./agent-graph-timeline-model.ts"

const window = {
  created_at: "2026-12-10T10:00:00.000Z",
  finished_at: "2026-12-10T10:10:00.000Z",
}

function step(overrides: Partial<GraphStep> & Pick<GraphStep, "ordinal" | "node_id" | "started_at">): GraphStep {
  return {
    outcome: "ok", updated_at: null, finished_at: null, error: null, wait: null, delegated: false,
    attempts: [], attempts_limited: false, ...overrides,
  } as unknown as GraphStep
}

function attempt(overrides: Partial<GraphStep["attempts"][number]>) {
  return {
    id: "attempt", phase: "inference", status: "completed", model: "deepseek-flash",
    started_at: "2026-12-10T10:01:30.000Z", finished_at: "2026-12-10T10:04:59.000Z",
    ...overrides,
  } as GraphStep["attempts"][number]
}

const progress = {
  messages: [],
  subagents: [
    {
      id: "agent-linked", name: "Worker", status: "completed", created_at: "2026-12-10T10:02:00.000Z",
      updated_at: "2026-12-10T10:03:00.000Z", source_step_ordinal: 2, source_turn_id: "turn-1",
    },
    {
      id: "agent-unlinked", name: "Orphan", status: "completed", created_at: "2026-12-10T10:07:00.000Z",
      updated_at: "2026-12-10T10:08:00.000Z", source_step_ordinal: 99, source_turn_id: "turn-1",
    },
    {
      id: "agent-other-turn", name: "Elsewhere", status: "completed", created_at: "2026-12-10T10:07:30.000Z",
      updated_at: "2026-12-10T10:08:30.000Z", source_step_ordinal: 2, source_turn_id: "turn-2",
    },
    {
      id: "agent-no-turn", name: "Unproven", status: "completed", created_at: "2026-12-10T10:07:30.000Z",
      updated_at: "2026-12-10T10:08:30.000Z", source_step_ordinal: 2, source_turn_id: null,
    },
  ],
  subagents_limited: false,
  tools: [
    { id: "visit_2", name: "read_file", status: "running", created_at: "2026-12-10T10:02:30.000Z", finished_at: null },
    { id: "call_1", name: "write_file", status: "completed", created_at: "2026-12-10T10:06:00.000Z", finished_at: "2026-12-10T10:06:30.000Z" },
  ],
  tools_limited: false,
} as unknown as TurnWorkProgress
const work = [{ turnId: "turn-1", data: progress }]

const steps: GraphStep[] = [
  step({ ordinal: 1, node_id: "choose", started_at: "2026-12-10T10:00:01.000Z" }),
  step({
    ordinal: 2, node_id: "agent", started_at: "2026-12-10T10:01:00.000Z", updated_at: "2026-12-10T10:05:00.000Z",
    attempts: [attempt({})],
  }),
  step({ ordinal: 3, node_id: "choose", started_at: "2026-12-10T10:06:00.000Z", updated_at: "2026-12-10T10:09:00.000Z" }),
  step({ ordinal: 4, node_id: "branch", started_at: "2026-12-10T10:03:00.000Z", updated_at: "2026-12-10T10:07:00.000Z" }),
]

test("completed scale is exactly the admitted and backend-finished window", () => {
  const timeline = buildRunTimeline({ steps, work, turnId: "turn-1", window, open: false })
  assert.equal(timeline.admittedAt, Date.parse(window.created_at))
  assert.equal(timeline.finishedAt, Date.parse(window.finished_at!))
  assert.equal(timeline.durationMs, 600_000)
  assert.equal(timeline.domainStart, Date.parse(window.created_at))
  assert.equal(timeline.domainEnd, Date.parse(window.finished_at!))
})

test("repeats stay within one confirmed child branch and attempt", () => {
  const child = { ...steps[0], delegated: true }
  const branch = { parent_visit: 1, item_ordinal: 0, attempt: 0, interruption: null }
  const rows = [
    steps[0], { ...child, ordinal: 2, branch }, { ...child, ordinal: 3, branch: { ...branch, item_ordinal: 1 } },
    { ...child, ordinal: 4, branch }, { ...child, ordinal: 5, branch: { ...branch, attempt: 1 } },
    { ...child, ordinal: 6, branch: null }, { ...child, ordinal: 7, branch: null },
  ]
  const { visits } = buildRunTimeline({ steps: rows, turnId: "root", window, open: false })
  assert.deepEqual(visits.map(v => v.nodeVisitCount), [1, 2, 1, 2, 1, 1, 1])
  assert.equal(visits[3].nodeVisitIndex, 2)
})

test("updated_at is a recorded observation, never a visit finish", () => {
  const timeline = buildRunTimeline({ steps, work, turnId: "turn-1", window, open: false })
  const finished = timeline.visits[1]
  assert.equal(finished.observedAt, Date.parse("2026-12-10T10:05:00.000Z"))
  assert.equal(finished.end, null)
  assert.equal(visitTiming(steps[1]).durationMs, null)
  const observed = timelinePoint(finished.observedAt, timeline.domainStart, timeline.domainEnd)
  assert.ok(observed !== null && observed > 0 && observed < 100)
})

test("a native finish measures one visit, even when another branch starts earlier", () => {
  const measured = { ...steps[1], finished_at: "2026-12-10T10:05:12.025Z" }
  const timeline = buildRunTimeline({ steps: [measured, steps[3]], turnId: "turn-1", window, open: false })
  assert.equal(timeline.visits[0].end, Date.parse(measured.finished_at))
  assert.equal(visitTiming(measured).durationMs, 252025)
  assert.equal(visitTiming({ ...measured, finished_at: window.created_at }).durationMs, null)
  assert.equal(visitTiming({ ...measured, finished_at: measured.started_at }).durationMs, 0)
})

test("only explicit tool provenance links the correct repeat; never the tool ID or clock", () => {
  const tool = { ...progress.tools![0], source_step_ordinal: 3, source_turn_id: "turn-1" }
  const tools = [tool, { ...tool, id: "foreign", source_turn_id: "turn-2" },
    { ...tool, id: "not-loaded", source_step_ordinal: 5 }, { ...tool, id: "unknown", source_step_ordinal: null }]
  const timeline = buildRunTimeline({ steps, work: [{ turnId: "turn-1", data: { ...progress, tools, subagents: [] } }], turnId: "turn-1", window, open: false })
  assert.deepEqual(timeline.visits.map(item => item.operations.map(op => op.id)), [[], [], ["visit_2"], []])
  assert.deepEqual(timeline.unlinked.map(item => item.id), ["foreign", "not-loaded", "unknown"])
})

test("resumed work spans both turns and keeps each action's address even for equal IDs", () => {
  const turns = [
    { id: "original", status: "resumed", created_at: window.created_at, finished_at: "2026-12-10T10:05:00Z" },
    { id: "continued", status: "completed", created_at: "2026-12-10T10:06:00Z", finished_at: window.finished_at },
  ]
  const bounds = graphRunWindow({ turns, run_id: "original" })
  assert.deepEqual(bounds, window)
  const work = turns.map(({ id }, index) => ({ turnId: id, data: { ...progress, subagents: [], tools: [{
    ...progress.tools![0], source_turn_id: "original", source_step_ordinal: 2 + index,
  }] } }))
  const timeline = buildRunTimeline({ steps, work, turnId: "original", window: bounds, open: false })
  assert.deepEqual(timeline.visits.flatMap(row => row.operations.map(op => [row.ordinal, op.turnId, op.id])),
    [[2, "original", "visit_2"], [3, "continued", "visit_2"]])
  assert.equal(timeline.durationMs, 600_000)
  assert.deepEqual(graphRunWindow({ turns: turns.slice(1), run_id: "original" }), { created_at: null, finished_at: null })
})

test("repeated visits are linked by ordinal and counted per node", () => {
  const timeline = buildRunTimeline({ steps, work, turnId: "turn-1", window, open: false })
  const repeats = timeline.visits.filter(visit => visit.nodeId === "choose")
  assert.deepEqual(repeats.map(visit => [visit.ordinal, visit.nodeVisitIndex, visit.nodeVisitCount]), [[1, 1, 2], [3, 2, 2]])
  assert.deepEqual(timeline.visits.map(visit => visit.ordinal), [1, 2, 3, 4])
})

test("measured attempts and linked subagents stay with their visit", () => {
  const timeline = buildRunTimeline({ steps, work, turnId: "turn-1", window, open: false })
  const agent = timeline.visits[1]
  assert.equal(agent.attempts.length, 1)
  assert.equal(agent.attempts[0].endKnown, true)
  assert.equal(agent.attempts[0].inconsistent, false)
  assert.equal(agent.attempts[0].end! - agent.attempts[0].start!, 209_000)
  assert.deepEqual(agent.operations.map(operation => operation.id), ["agent-linked"])
  assert.equal(agent.operations[0].linked, true)
  assert.equal(agent.operations[0].end, null)
})

test("operations without a visit association stay in a separate unlinked lane", () => {
  const timeline = buildRunTimeline({ steps, work, turnId: "turn-1", window, open: false })
  assert.deepEqual(timeline.unlinked.map(operation => operation.id).sort(),
    ["agent-no-turn", "agent-other-turn", "agent-unlinked", "call_1", "visit_2"])
  assert.ok(timeline.unlinked.every(operation => operation.linked === false))
  const running = timeline.unlinked.find(operation => operation.id === "visit_2")!
  assert.equal(running.endKnown, false)
  assert.equal(running.end, null)
})

test("parallel visits never bound each other or claim overlap", () => {
  const timeline = buildRunTimeline({ steps, work, turnId: "turn-1", window, open: false })
  const agent = timeline.visits[1]
  const branch = timeline.visits[3]
  assert.equal(agent.observedAt, Date.parse("2026-12-10T10:05:00.000Z"))
  assert.equal(branch.observedAt, Date.parse("2026-12-10T10:07:00.000Z"))
  assert.equal(Object.hasOwn(agent, "overlaps"), false)
  assert.equal(Object.hasOwn(branch, "overlaps"), false)
  const point = timelinePoint(agent.observedAt, timeline.domainStart, timeline.domainEnd)
  assert.ok(point !== null && point > 0 && point < 100)
})

test("an inverted native interval is not a measured span", () => {
  const inverted = [
    step({
      ordinal: 1, node_id: "agent", started_at: "2026-12-10T10:01:00.000Z",
      attempts: [attempt({ started_at: "2026-12-10T10:02:00.000Z", finished_at: "2026-12-10T10:01:30.000Z" })],
    }),
  ]
  const timeline = buildRunTimeline({ steps: inverted, turnId: "turn-1", window, open: false })
  const row = timeline.visits[0].attempts[0]
  assert.equal(row.endKnown, true)
  assert.equal(row.inconsistent, true)
  assert.equal(timelinePosition(row.start, row.end, timeline.domainStart, timeline.domainEnd), null)
})

test("an active run has no finish and a pending visit never claims one", () => {
  const activeSteps = [
    step({ ordinal: 1, node_id: "agent", started_at: "2026-12-10T10:00:01.000Z", updated_at: "2026-12-10T10:01:00.000Z", outcome: null }),
  ]
  const timeline = buildRunTimeline({
    steps: activeSteps, turnId: "turn-1", open: true,
    window: { created_at: window.created_at, finished_at: null },
  })
  assert.equal(timeline.finishedAt, null)
  assert.equal(timeline.durationMs, null)
  assert.equal(timeline.open, true)
  assert.equal(timeline.visits[0].observedAt, Date.parse("2026-12-10T10:01:00.000Z"))
  assert.equal(timeline.domainEnd, Date.parse("2026-12-10T10:01:00.000Z"))
  assert.equal(timeline.admittedAt, Date.parse(window.created_at))
})

test("invalid timestamps stay unknown instead of inventing bounds", () => {
  const timeline = buildRunTimeline({
    steps: [step({ ordinal: 1, node_id: "agent", started_at: "not-a-date" })],
    turnId: "turn-1", window: { created_at: "not-a-date", finished_at: "also-not-a-date" }, open: false,
  })
  assert.equal(timeline.admittedAt, null)
  assert.equal(timeline.finishedAt, null)
  assert.equal(timeline.domainStart, null)
  assert.equal(timeline.domainEnd, null)
  assert.equal(timeline.visits[0].start, null)
  assert.equal(timeline.durationMs, null)
})


function connectorAttempt(overrides: Partial<ConnectorAttempt> & Pick<ConnectorAttempt, "attempt" | "started_at" | "finished_at">): ConnectorAttempt {
  return { outcome: "success", reason: null, status_code: null, retry_at: null, ...overrides }
}

test("connector calls, actual inter-call waits and planned retries stay separate", () => {
  const attempts = [
    connectorAttempt({
      attempt: 1, started_at: "2026-12-10T10:01:00.000Z", finished_at: "2026-12-10T10:01:20.000Z",
      outcome: "retry", reason: "rate_limit", status_code: 429, retry_at: "2026-12-10T10:01:25.000Z",
    }),
    connectorAttempt({
      attempt: 2, started_at: "2026-12-10T10:01:30.000Z", finished_at: "2026-12-10T10:01:40.000Z",
      outcome: "success", status_code: 200,
    }),
  ]
  const timing = connectorTiming(attempts)!
  assert.equal(timing.attempts, 2)
  assert.equal(timing.callsMs, 30_000)
  assert.equal(timing.waitMs, 10_000)
  assert.equal(timing.callsComplete, true)
  assert.equal(timing.waitComplete, true)
  assert.equal(timing.nextRetryAt, null)
  assert.equal(timing.latestOutcome, "success")
  assert.equal(timing.rows[0].retryAt, Date.parse("2026-12-10T10:01:25.000Z"))
  assert.equal(timing.rows[1].waitBeforeMs, 10_000)
  assert.equal(timing.rows[1].waitStart, Date.parse("2026-12-10T10:01:20.000Z"))
  assert.equal(timing.rows[1].waitEnd, Date.parse("2026-12-10T10:01:30.000Z"))
})

test("a trailing retry reports its planned retry without inventing an elapsed wait", () => {
  const timing = connectorTiming([
    connectorAttempt({
      attempt: 1, started_at: "2026-12-10T10:01:00.000Z", finished_at: "2026-12-10T10:01:20.000Z",
      outcome: "retry", reason: "timeout", retry_at: "2026-12-10T10:02:00.000Z",
    }),
  ])!
  assert.equal(timing.callsMs, 20_000)
  assert.equal(timing.waitMs, 0)
  assert.equal(timing.nextRetryAt, Date.parse("2026-12-10T10:02:00.000Z"))
  assert.equal(timing.latestOutcome, "retry")
})

test("historical missing connector evidence stays absent instead of zero or inferred", () => {
  assert.equal(connectorTiming(undefined), null)
  assert.equal(connectorTiming([]), null)
  const timing = connectorTiming([
    connectorAttempt({
      attempt: 1, started_at: "2026-12-10T10:01:00.000Z", finished_at: "not-a-date",
      outcome: "retry", retry_at: "not-a-date",
    }),
    connectorAttempt({
      attempt: 2, started_at: "not-a-date", finished_at: "2026-12-10T10:01:40.000Z",
      outcome: "exhausted",
    }),
  ])!
  assert.equal(timing.attempts, 2)
  assert.equal(timing.callsMs, null)
  assert.equal(timing.callsComplete, false)
  assert.equal(timing.waitMs, null)
  assert.equal(timing.waitComplete, false)
  assert.equal(timing.rows[1].waitBeforeMs, null)
  assert.equal(timing.rows[0].retryAt, null)
  assert.equal(timing.latestOutcome, "exhausted")
  assert.equal(timing.nextRetryAt, null)
})

test("inverted connector bounds are never counted as measured time", () => {
  const timing = connectorTiming([
    connectorAttempt({
      attempt: 1, started_at: "2026-12-10T10:02:00.000Z", finished_at: "2026-12-10T10:01:00.000Z",
      outcome: "failed", reason: "server_error", status_code: 503,
    }),
  ])!
  assert.equal(timing.rows[0].inconsistent, true)
  assert.equal(timing.rows[0].callMs, null)
  assert.equal(timing.callsMs, null)
})

test("parallel connector calls are unioned into wall time instead of summed", () => {
  const connectorSteps = [
    step({
      ordinal: 1, node_id: "fetch", started_at: "2026-12-10T10:01:00.000Z",
      connector_attempts: [
        connectorAttempt({
          attempt: 1, started_at: "2026-12-10T10:01:00.000Z", finished_at: "2026-12-10T10:01:20.000Z",
          outcome: "retry", retry_at: "2026-12-10T10:01:25.000Z",
        }),
        connectorAttempt({
          attempt: 2, started_at: "2026-12-10T10:01:30.000Z", finished_at: "2026-12-10T10:01:40.000Z",
        }),
      ],
    }),
    step({
      ordinal: 2, node_id: "fetch", started_at: "2026-12-10T10:01:10.000Z",
      connector_attempts: [
        connectorAttempt({ attempt: 1, started_at: "2026-12-10T10:01:10.000Z", finished_at: "2026-12-10T10:01:30.000Z" }),
      ],
    }),
  ]
  const timeline = buildRunTimeline({ steps: connectorSteps, turnId: "turn-1", window, open: false })
  assert.equal(timeline.connectorTime?.attempts, 3)
  // Calls: [10:01:00,10:01:20], [10:01:30,10:01:40], [10:01:10,10:01:30] cover 40s, not 50s.
  assert.equal(timeline.connectorTime?.callsMs, 40_000)
  assert.equal(timeline.connectorTime?.waitMs, 10_000)
  assert.equal(timeline.visits[0].connectorAttempts.length, 2)
  assert.equal(timeline.visits[0].connectorAttempts[1].waitBeforeMs, 10_000)
})

test("visits without connector attempts keep connector timing absent", () => {
  const timeline = buildRunTimeline({ steps, work, turnId: "turn-1", window, open: false })
  assert.equal(timeline.connectorTime, null)
  assert.ok(timeline.visits.every(visit => visit.connectorAttempts.length === 0))
})
