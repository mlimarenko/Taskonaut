/** Presentation of the SDK's root-only stream. Saved messages remain authoritative. */
import type { LiveEvent as LiveEventFrame, SessionActivity, TextEvent, TurnEvidence } from "./generated/api"

export function atTranscriptEnd(view: Pick<HTMLElement, "scrollHeight" | "clientHeight" | "scrollTop">) {
  // scrollTop can be fractional while the two heights are rounded.
  return view.scrollHeight - view.clientHeight - view.scrollTop <= 1
}

/** One server frame; activity rows also record when the browser received them. */
export type LiveEvent = LiveEventFrame & { created_at?: string }
/** Tool and capability frames, which the activity panel keeps. */
export type ActivityEvent = Extract<LiveEvent, { type: "tool_call" | "tool_result" | "capability" }>
type TextPart = Pick<TextEvent, "text" | "phase">
export type LiveTranscript = {
  turnId: string
  offset: number
  response: { parts: Record<number, TextPart>; receivedAt: string } | null
  activity: ActivityEvent[]
}
export const emptyLiveTranscript = (turnId = ""): LiveTranscript => ({
  turnId, offset: -1, response: null, activity: [],
})
export function applyLiveEvent(state: LiveTranscript, event: LiveEvent, offset: number, receivedAt = new Date().toISOString()): LiveTranscript {
  if (!Number.isSafeInteger(offset) || offset < 0 || offset <= state.offset) return state
  const next = { ...state, offset }
  if (event.type === "response_start") {
    // Graph visits and retries can reuse step and part indices. The stream order,
    // not either index, identifies the response that is being written now.
    return { ...next, response: event.run_id === state.turnId && Number.isSafeInteger(event.step) && event.step >= 0
      ? { parts: {}, receivedAt } : null }
  }
  if (event.type === "text_start" || event.type === "text_delta" || event.type === "text_end") {
    const response = state.response
    const { index, text, phase } = event
    if (!response || !Number.isSafeInteger(index) || index < 0 || typeof text !== "string") return next
    const previous = response.parts[index]
    if (event.type !== "text_start" && !previous) return next
    return { ...next, response: { ...response, parts: {
      ...response.parts, [index]: {
        text: event.type === "text_delta" ? (previous?.text ?? "") + text : text,
        phase: phase ?? previous?.phase ?? null,
      },
    } } }
  }
  if (event.type === "tool_call" || event.type === "tool_result" || event.type === "capability") {
    return { ...next, activity: [...state.activity.slice(-199), {
      ...event, created_at: event.created_at ?? receivedAt,
    }] }
  }
  return next
}
export function liveResponseText({ response }: LiveTranscript) {
  if (!response) return undefined
  const parts = Object.values(response.parts).filter(part => part.text.trim())
  if (!parts.length) return undefined
  const answer = parts.filter(part => part.phase === "final_answer")
  return {
    text: (answer.length ? answer : parts).map(part => part.text).join("\n\n"),
    draftAnswer: answer.length > 0,
    receivedAt: response.receivedAt,
  }
}

/** The journal can observe a new turn before the conversation poll does. */
export function activityJournal(saved: SessionActivity | undefined, live: LiveTranscript, observed: TurnEvidence | undefined) {
  const turn = saved ? saved.turn : observed
  const stream = turn?.id === live.turnId ? live.activity : []
  return { turn, items: activityItems([...(saved?.events ?? []), ...stream]) }
}

/** One row per recorded invocation; parallel or repeated same-name calls stay distinct. */
export type ActivityCall = {
  kind: "call"; id: string; name: string; status: "running" | "completed" | "failed"
  request: unknown; output: string | null; failed: boolean
}
export type ActivityNote = { kind: "note"; id: string; name: string; data: Record<string, unknown> }
export type ActivityItem = ActivityCall | ActivityNote

/**
 * A saved start and its retried or streamed copy describe one call: identity is
 * the recorded call id, never the tool name. Result-only entries keep their
 * completion state, and a call without a result stays running.
 */
export function activityItems(events: ActivityEvent[]): ActivityItem[] {
  const items: ActivityItem[] = []
  const calls = new Map<string, ActivityCall>()
  const seen = new Set<string>()
  for (const event of events) {
    const key = event.type !== "capability" && event.id ? `${event.type}:${event.id}` : JSON.stringify(event)
    if (seen.has(key)) continue
    seen.add(key)
    if (event.type === "capability") {
      items.push({ kind: "note", id: `note:${items.length}`, name: event.name, data: event.data })
      continue
    }
    const existing = calls.get(event.id)
    const call: ActivityCall = existing ?? { kind: "call", id: event.id, name: event.name, status: "running", request: null, output: null, failed: false }
    if (!existing) { calls.set(event.id, call); items.push(call) }
    call.name = event.name || call.name
    if (event.type === "tool_call") {
      call.request = event.arguments
      continue
    }
    call.failed = event.failed
    call.status = event.failed ? "failed" : "completed"
    call.output = event.content
  }
  return items
}
