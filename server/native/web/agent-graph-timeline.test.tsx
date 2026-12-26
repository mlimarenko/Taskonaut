import assert from "node:assert/strict"
import { registerHooks } from "node:module"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { setLocale } from "./i18n"

registerHooks({
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true }
    return nextLoad(url, context)
  },
})

const { AgentGraphTimeline, ConnectorAttemptDetails } = await import("./agent-graph-timeline")
setLocale("en")

function step(ordinal: number, nodeId: string, startedAt: string, updatedAt: string | null, outcome: string | null = "ok",
  attempts: unknown[] = [], connectorAttempts?: unknown[]) {
  return {
    ordinal, node_id: nodeId, started_at: startedAt, updated_at: updatedAt, finished_at: null, outcome,
    attempts, ...(connectorAttempts === undefined ? {} : { connector_attempts: connectorAttempts }),
    delegated: false, error: null, wait: null,
  } as unknown as import("./generated/api").GraphStep
}

const render = (props: React.ComponentProps<typeof AgentGraphTimeline>) => renderToStaticMarkup(<AgentGraphTimeline {...props} />)

test("completed run renders the admitted-to-finish scale and every measured state", () => {
  const steps = [
    step(1, "choose", "2026-12-10T10:00:01.000Z", null),
    step(2, "agent", "2026-12-10T10:01:00.000Z", "2026-12-10T10:05:00.000Z"),
    step(3, "choose", "2026-12-10T10:06:00.000Z", "2026-12-10T10:09:00.000Z"),
  ]
  const markup = render({
    steps, turnId: "turn-1", open: false, selectedOrdinal: 2,
    runWindow: { created_at: "2026-12-10T10:00:00.000Z", finished_at: "2026-12-10T10:10:00.000Z" },
    work: [{ turnId: "turn-1", data: {
      messages: [], subagents: [], subagents_limited: false, tools: [
        { id: "call_1", name: "read_file", status: "running", created_at: "2026-12-10T10:02:00.000Z", finished_at: null,
          source_turn_id: null, source_step_ordinal: null },
      ], tools_limited: true,
    } }],
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.match(markup, /Run timeline/)
  assert.match(markup, /Admitted/)
  assert.match(markup, /Backend finish/)
  assert.match(markup, /Visit 2 of 2/)
  assert.match(markup, /data-observed-at="2026-12-10T10:05:00.000Z"/)
  assert.match(markup, /End not recorded/)
  assert.match(markup, /Last recorded observation/)
  assert.doesNotMatch(markup, /Overlaps another visit/)
  assert.match(markup, /Unlinked operations/)
  assert.match(markup, /Some recorded operations are not shown/)
  assert.match(markup, /No visit association|recorded time only/)
  assert.match(markup, /aria-current="step"/)
  assert.match(markup, /one time scale/i)
})

test("a finished outcome with no native visit finish still says the end is unknown", () => {
  const markup = render({
    steps: [step(1, "agent", "2026-12-10T10:01:00.000Z", "2026-12-10T10:05:00.000Z", "ok")],
    turnId: "turn-1", open: false, selectedOrdinal: null,
    runWindow: { created_at: "2026-12-10T10:00:00.000Z", finished_at: "2026-12-10T10:10:00.000Z" },
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.match(markup, /End not recorded/)
  assert.match(markup, /Last recorded observation/)
  assert.match(markup, /data-observed-at="2026-12-10T10:05:00.000Z"/)
})

test("an inverted native interval is labeled and not drawn as measured", () => {
  const markup = render({
    steps: [step(1, "agent", "2026-12-10T10:01:00.000Z", "2026-12-10T10:05:00.000Z", "ok", [{
      id: "inverted", phase: "inference", status: "completed", model: "deepseek-flash",
      started_at: "2026-12-10T10:02:00.000Z", finished_at: "2026-12-10T10:01:30.000Z",
    }])],
    turnId: "turn-1", open: false, selectedOrdinal: null,
    runWindow: { created_at: "2026-12-10T10:00:00.000Z", finished_at: "2026-12-10T10:10:00.000Z" },
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.match(markup, /End precedes start/)
  assert.doesNotMatch(markup, /agent-graph-timeline-bar is-attempt/)
})

test("active run shows an open interval, never a fabricated finish", () => {
  const markup = render({
    steps: [step(1, "agent", "2026-12-10T10:00:01.000Z", "2026-12-10T10:01:00.000Z", null)],
    turnId: "turn-1", open: true, selectedOrdinal: null,
    runWindow: { created_at: "2026-12-10T10:00:00.000Z", finished_at: null },
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.match(markup, /Not finished/)
  assert.match(markup, /Open interval/)
  assert.doesNotMatch(markup, /10:10:00/)
})

test("a terminal run without a backend finish says so instead of inventing one", () => {
  const markup = render({
    steps: [step(1, "agent", "2026-12-10T10:00:01.000Z", null)],
    turnId: "turn-1", open: false, selectedOrdinal: null,
    runWindow: { created_at: "2026-12-10T10:00:00.000Z", finished_at: null },
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.match(markup, /Finish not recorded/)
  assert.match(markup, /End not recorded/)
})

test("no recorded admission time keeps the scale explicit", () => {
  const markup = render({
    steps: [], turnId: "turn-1", open: false, selectedOrdinal: null,
    runWindow: { created_at: "not-a-date", finished_at: null },
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.match(markup, /No admission time was recorded/)
  assert.match(markup, /No visit timestamps were recorded/)
})

test("a zero-length run does not invent an axis past the recorded finish", () => {
  const time = "2026-12-10T10:00:00.000Z"
  const markup = render({
    steps: [step(1, "agent", time, null)], turnId: "turn-1", open: false, selectedOrdinal: null,
    runWindow: { created_at: time, finished_at: time },
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.doesNotMatch(markup, /agent-graph-timeline-axis/)
  assert.match(markup, /<dt>Admitted<\/dt><dd>([^<]+)<\/dd><\/div><div><dt>Backend finish<\/dt><dd>\1<\/dd>/)
  assert.match(markup, /<dt>Admission to finish<\/dt><dd>0s<\/dd>/)
})


const connectorAttempts = [
  {
    attempt: 1, started_at: "2026-12-10T10:01:00.000Z", finished_at: "2026-12-10T10:01:20.000Z",
    outcome: "retry", reason: "rate_limit", status_code: 429, retry_at: "2026-12-10T10:01:25.000Z",
  },
  {
    attempt: 2, started_at: "2026-12-10T10:01:30.000Z", finished_at: "2026-12-10T10:01:40.000Z",
    outcome: "success", reason: null, status_code: 200, retry_at: null,
  },
]

test("connector attempts show actual calls, actual waits and planned retries on the timeline", () => {
  const markup = render({
    steps: [step(1, "fetch", "2026-12-10T10:01:00.000Z", "2026-12-10T10:01:40.000Z", "ok", [], connectorAttempts)],
    turnId: "turn-1", open: false, selectedOrdinal: null,
    runWindow: { created_at: "2026-12-10T10:00:00.000Z", finished_at: "2026-12-10T10:10:00.000Z" },
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.match(markup, /Connector attempts/)
  assert.match(markup, /<dt>Connector call time<\/dt><dd>30s<\/dd>/)
  assert.match(markup, /<dt>Actual wait between calls<\/dt><dd>10s<\/dd>/)
  assert.match(markup, /Connector attempt 1 · Retry · Rate limit · HTTP 429/)
  assert.match(markup, /Connector attempt 2 · Succeeded · HTTP 200/)
  assert.match(markup, /Actual wait between calls/)
  assert.match(markup, /Retry planned:/)
  assert.match(markup, /data-kind="connector"/)
  assert.match(markup, /data-kind="connector-wait"/)
  assert.match(markup, /Overlapping parallel intervals count once/)
})

test("a visit without connector attempts keeps that historical evidence absent", () => {
  const markup = render({
    steps: [step(1, "agent", "2026-12-10T10:01:00.000Z", "2026-12-10T10:05:00.000Z")],
    turnId: "turn-1", open: false, selectedOrdinal: null,
    runWindow: { created_at: "2026-12-10T10:00:00.000Z", finished_at: "2026-12-10T10:10:00.000Z" },
    labelFor: item => item.node_id,
    onSelect: () => {},
  })
  assert.doesNotMatch(markup, /Connector attempts|Connector call time|Actual wait between calls|Retry planned/)
})

test("Russian connector timing labels stay concise", () => {
  setLocale("ru")
  try {
    const markup = render({
      steps: [step(1, "fetch", "2026-12-10T10:01:00.000Z", "2026-12-10T10:01:40.000Z", "ok", [], [
        {
          attempt: 1, started_at: "2026-12-10T10:01:00.000Z", finished_at: "2026-12-10T10:01:20.000Z",
          outcome: "exhausted", reason: "server_error", status_code: 502, retry_at: null,
        },
      ])],
      turnId: "turn-1", open: false, selectedOrdinal: null,
      runWindow: { created_at: "2026-12-10T10:00:00.000Z", finished_at: "2026-12-10T10:10:00.000Z" },
      labelFor: item => item.node_id,
      onSelect: () => {},
    })
    assert.match(markup, /Попытки коннектора/)
    assert.match(markup, /Время вызовов коннектора/)
    assert.match(markup, /Фактическая пауза между вызовами/)
    assert.match(markup, /Исчерпано/)
    assert.match(markup, /Ошибка сервера/)
    assert.match(markup, /HTTP 502/)
  } finally {
    setLocale("en")
  }
})

test("run history shows attempt count, reason, HTTP code, actual waits and planned retry", () => {
  const markup = renderToStaticMarkup(<ConnectorAttemptDetails attempts={[
    {
      attempt: 1, started_at: "2026-12-10T10:01:00.000Z", finished_at: "2026-12-10T10:01:20.000Z",
      outcome: "retry", reason: "network", status_code: 503, retry_at: "2026-12-10T10:01:25.000Z",
    },
    {
      attempt: 2, started_at: "2026-12-10T10:01:30.000Z", finished_at: "2026-12-10T10:01:40.000Z",
      outcome: "exhausted", reason: "timeout", status_code: null, retry_at: null,
    },
  ] as import("./generated/api").ConnectorAttempt[]} />)
  assert.match(markup, /Connector attempts/)
  assert.match(markup, /<dt>Attempts<\/dt><dd>2<\/dd>/)
  assert.match(markup, /<dt>Outcome<\/dt><dd>Exhausted<\/dd>/)
  assert.match(markup, /<dt>Actual wait between calls<\/dt><dd>10s<\/dd>/)
  assert.doesNotMatch(markup, /Next retry \(planned\)/)
  assert.match(markup, /HTTP 503/)
  assert.match(markup, /Network/)
  assert.match(markup, /Timeout/)
  assert.match(markup, /Retry plan/)
  assert.match(markup, /<td[^>]*>Dec 10, 2026/)
})

test("a trailing retry shows the next planned retry separately from elapsed waiting", () => {
  const markup = renderToStaticMarkup(<ConnectorAttemptDetails attempts={[{
    attempt: 1, started_at: "2026-12-10T10:01:00.000Z", finished_at: "2026-12-10T10:01:20.000Z",
    outcome: "retry", reason: "timeout", status_code: null, retry_at: "2026-12-10T10:02:00.000Z",
  }] as import("./generated/api").ConnectorAttempt[]} />)
  assert.match(markup, /<dt>Next retry \(planned\)<\/dt><dd>Dec 10, 2026/)
  assert.match(markup, /<dt>Actual wait between calls<\/dt><dd>0s<\/dd>/)
  assert.match(markup, /<dt>Outcome<\/dt><dd>Retry<\/dd>/)
})

test("run history keeps connector timing absent for older rows without attempts", () => {
  assert.equal(renderToStaticMarkup(<ConnectorAttemptDetails attempts={undefined} />), "")
  assert.equal(renderToStaticMarkup(<ConnectorAttemptDetails attempts={[]} />), "")
})
