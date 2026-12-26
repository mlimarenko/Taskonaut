import assert from "node:assert/strict"
import test from "node:test"
import type { Message, Turn } from "./conversation-state"
import { applyLiveEvent, activityItems, activityJournal, atTranscriptEnd, emptyLiveTranscript, liveResponseText, type ActivityEvent } from "./live-transcript"
import { liveWorkText, positionWorkSegments, unanchoredWorkSegments, workSegments, type WorkSegment } from "./work-timeline"

test("a short scroll away from the latest response pauses following until the bottom", () => {
  const view = { scrollHeight: 1400, clientHeight: 600, scrollTop: 752 }
  assert.equal(atTranscriptEnd(view), false)
  view.scrollHeight += 120
  assert.equal(atTranscriptEnd(view), false)
  view.scrollTop = 919.5
  assert.equal(atTranscriptEnd(view), true)
  assert.equal(atTranscriptEnd({ ...view, scrollHeight: 300, scrollTop: 0 }), true)
})

test("root text grows without replaying deltas and the next graph visit starts clean", () => {
  const at = "2026-11-22T08:30:00Z"
  const start = { type: "response_start", run_id: "root", step: 1 } as const
  const text = { type: "text_start", text: "Checking", index: 0, phase: "commentary" } as const
  const delta = { type: "text_delta", text: " the inputs", index: 0, phase: null } as const
  let state = applyLiveEvent(emptyLiveTranscript("root"), start, 0, at)
  state = applyLiveEvent(state, text, 1)
  assert.equal(liveResponseText(state)?.text, "Checking")
  state = applyLiveEvent(state, delta, 2)
  assert.equal(liveResponseText(state)?.text, "Checking the inputs")
  assert.equal(applyLiveEvent(state, delta, 2), state)
  state = applyLiveEvent(state, { ...delta, type: "text_end", text: "Checking the inputs." }, 3)
  assert.equal(liveResponseText(state)?.text, "Checking the inputs.")

  state = applyLiveEvent(state, start, 4, at)
  state = applyLiveEvent(state, delta, 5)
  state = applyLiveEvent(state, { ...delta, type: "text_end" }, 6)
  assert.equal(liveResponseText(state), undefined)
  state = applyLiveEvent(state, { ...text, phase: "final_answer", text: "Ready to verify" }, 7)
  assert.deepEqual(liveResponseText(state), { text: "Ready to verify", draftAnswer: true, receivedAt: at })
  state = applyLiveEvent(state, { ...start, run_id: "child" }, 8)
  state = applyLiveEvent(state, text, 9)
  assert.equal(liveResponseText(state), undefined)
})

test("only the current unfinished part of the turn shows a preview", () => {
  const at = "2026-11-22T08:30:00Z"
  const turn: Turn = {
    id: "root", session_id: "session", actor_id: "user", model: "fixture", status: "running",
    mode: "asap", parent_turn: null, enqueue_id: null, connections: [], accepted_at: at,
    usage: {}, error: null, created_at: at, finished_at: null, elapsed_seconds: null,
  }
  const segment: WorkSegment = { id: "root:1", turn, earlier: false, after: null, before: null, hasFinalAnswer: false }
  const state = applyLiveEvent(
    applyLiveEvent(emptyLiveTranscript("root"), { type: "response_start", run_id: "root", step: 1 }, 0, at),
    { type: "text_start", text: "Result in progress", index: 0, phase: null }, 1,
  )
  assert.equal(liveWorkText(segment, state)?.text, "Result in progress")
  assert.equal(liveWorkText({ ...segment, hasFinalAnswer: true }, state), undefined)
  assert.equal(liveWorkText({ ...segment, earlier: true, before: Date.parse(at) + 1 }, state), undefined)
  assert.equal(liveWorkText({ ...segment, after: Date.parse(at) + 1 }, state), undefined)
  for (const status of ["stopping", "stopped", "failed"]) {
    assert.equal(liveWorkText({ ...segment, turn: { ...turn, status } }, state), undefined)
  }
})

test("one activity row per recorded call identity, with a truthful state", () => {
  const events: ActivityEvent[] = [
    { type: "tool_call", id: "call-a", name: "gitlab_b5400c9d_projects", arguments: { search: "demo" } },
    { type: "tool_call", id: "call-b", name: "read_file", arguments: { path: "one.txt" } },
    { type: "tool_result", id: "call-a", name: "gitlab_b5400c9d_projects", content: "[]", failed: false },
    { type: "tool_result", id: "call-b", name: "read_file", content: "denied", failed: true },
    { type: "tool_call", id: "call-c", name: "read_file", arguments: { path: "two.txt" } },
    { type: "tool_result", id: "call-d", name: "shell", content: "orphan output", failed: false },
    { type: "capability", name: "EnqueuedMessages", data: { enqueue_id: "synthetic" } },
    { type: "tool_result", id: "call-a", name: "gitlab_b5400c9d_projects", content: "[]", failed: false },
  ]
  const items = activityItems(events)
  assert.deepEqual(items.map(item => item.kind), ["call", "call", "call", "call", "note"])
  assert.deepEqual(items.filter(item => item.kind === "call").map(item => item.id), ["call-a", "call-b", "call-c", "call-d"])
  const [projects, failedRead, running, orphan] = items
  assert.deepEqual(projects, { kind: "call", id: "call-a", name: "gitlab_b5400c9d_projects", status: "completed", request: { search: "demo" }, output: "[]", failed: false })
  assert.equal(failedRead.kind === "call" && failedRead.status, "failed")
  assert.equal(failedRead.kind === "call" && failedRead.output, "denied")
  assert.equal(running.kind === "call" && running.status, "running")
  assert.equal(running.kind === "call" && running.output, null)
  assert.equal(orphan.kind === "call" && orphan.status, "completed", "a result without a recorded start stays visible")
  const note = items[4]
  assert.equal(note.kind === "note" && note.data.enqueue_id, "synthetic")
})

test("reconnect duplicates do not add activity rows", () => {
  const call: ActivityEvent = { type: "tool_call", id: "call-a", name: "read_file", arguments: { path: "one.txt" } }
  const result: ActivityEvent = { type: "tool_result", id: "call-a", name: "read_file", content: "ok", failed: false }
  const items = activityItems([call, result, call, result, { ...call }])
  assert.equal(items.length, 1)
  assert.equal(items[0].kind === "call" && items[0].status, "completed")
})

test("a newer saved journal owns the context even before the conversation refreshes", () => {
  const live = applyLiveEvent(emptyLiveTranscript("first"), {
    type: "tool_call", id: "same", name: "read_file", arguments: { path: "first.txt" },
  }, 0)
  const result = { type: "tool_result", id: "same", name: "read_file", content: "second", failed: false } as const
  const first = { id: "first", model: "previous", status: "running", usage: {} }
  const second = { id: "second", model: "current", status: "completed", usage: { tool_calls: 2 } }
  const saved = { session_id: "chat", turn: second, events: [result] }
  const journal = activityJournal(saved, live, first)
  assert.equal(journal.turn, second)
  assert.deepEqual(journal.items, activityItems([result]))
  assert.deepEqual(activityJournal({ ...saved, turn: null, events: [] }, live, first), { turn: null, items: [] })
  assert.deepEqual(activityJournal(undefined, live, second), { turn: second, items: [] })
  assert.deepEqual(activityJournal(undefined, live, undefined), { turn: undefined, items: [] })
})

test("only the same turn can join a live invocation to its saved result", () => {
  const call = { type: "tool_call", id: "same", name: "read_file", arguments: { path: "read.txt" } } as const
  const live = applyLiveEvent(emptyLiveTranscript("active"), call, 0)
  const result = { type: "tool_result", id: "same", name: "read_file", content: "done", failed: false } as const
  const turn = { id: "active", model: "current", status: "running", usage: {} }
  assert.deepEqual(activityJournal(undefined, live, turn), { turn, items: activityItems([call]) })
  const saved = { session_id: "chat", turn, events: [result] }
  assert.deepEqual(activityJournal(saved, live, turn).items, activityItems([call, result]))
})

test("only retained completion with a saved answer moves the work log below that answer", () => {
  const at = "2026-11-22T08:30:00Z"
  const input = (id: string, status: string, parent_turn: string | null = null): Turn => ({
    id, parent_turn, session_id: "session", actor_id: "user", model: "fixture", status, mode: "asap",
    enqueue_id: null, connections: [], accepted_at: at, usage: {}, error: null, created_at: at, finished_at: null,
    elapsed_seconds: null,
  })
  const message = (id: number, turn_id: string, role: "user" | "assistant", source: Message["source"] = null): Message => ({
    id, turn_id, role, source, author_id: "user", created_at: at, content: "Evidence",
    attachments: [],
  })
  const turns = [input("root", "completed"), input("steer", "included", "root"), input("active", "running"),
    input("failed", "failed"), input("continuation", "completed")]
  const messages = [
    message(1, "root", "user"), message(2, "steer", "user"), message(3, "root", "assistant"),
    message(4, "active", "user"), message(-1, "active", "assistant"), message(5, "failed", "user"),
    message(6, "failed", "assistant", "delegation"), message(7, "continuation", "assistant"),
  ]
  const layout = positionWorkSegments(messages, workSegments(messages, turns), unanchoredWorkSegments(messages, turns))
  assert.deepEqual(layout.after.get(1)?.map(segment => segment.id), ["root:1"])
  assert.equal(layout.after.has(2), false)
  assert.deepEqual(layout.after.get(3)?.map(segment => segment.id), ["root:2"])
  assert.deepEqual(layout.after.get(4)?.map(segment => segment.id), ["active:4"])
  assert.equal(layout.after.has(-1), false)
  assert.deepEqual(layout.after.get(5)?.map(segment => segment.id), ["failed:5"])
  assert.deepEqual(layout.after.get(7)?.map(segment => segment.id), ["continuation:continuation"])
  assert.deepEqual([...layout.before], [])
})
