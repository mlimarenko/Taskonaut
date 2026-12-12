import type { Message, Turn } from "./conversation-state"
import { liveResponseText, type LiveTranscript } from "./live-transcript"
import type { TurnWorkProgress, WorkAgentProgress, WorkCommentary, WorkToolProgress } from "./generated/api"

export type ToolProgress = WorkToolProgress
export type AgentProgress = WorkAgentProgress
export type WorkSnapshot = TurnWorkProgress
export type WorkEntry = { data?: WorkSnapshot; status?: string; loading?: boolean; error?: string }
export type WorkSegment = {
  id: string; turn: Turn; after: number | null; before: number | null
  earlier: boolean; hasFinalAnswer: boolean
}
export type WorkItem =
  | { kind: "message"; id: string; at: number; message: WorkCommentary }
  | { kind: "tools"; id: string; at: number; tools: ToolProgress[] }
  | { kind: "agent"; id: string; at: number; agent: AgentProgress }

const instant = (value?: string | null) => {
  const parsed = value ? Date.parse(value) : NaN
  return Number.isFinite(parsed) ? parsed : null
}
const belongsToSegment = (segment: WorkSegment, at: number | null) => at === null ? !segment.earlier
  : (segment.after === null || at >= segment.after)
    && (segment.before === null ? !segment.earlier : at < segment.before)
export const isSavedAnswer = (message: Message) => message.id >= 0 && message.role === "assistant"
  && message.source !== "delegation" && Boolean(message.content.trim())

export function liveWorkText(segment: WorkSegment, live?: LiveTranscript) {
  if (!live || live.turnId !== segment.turn.id || segment.earlier || segment.hasFinalAnswer
      || !["running", "saving"].includes(segment.turn.status)) return undefined
  const preview = liveResponseText(live)
  if (preview && belongsToSegment(segment, instant(preview.receivedAt))) return preview
}

export type RunTurn = Pick<Turn, "id" | "status" | "parent_turn" | "created_at">

export function numberRuns(turns: readonly RunTurn[]) {
  return new Map(turns.filter(turn => !turn.parent_turn && turn.status !== "queued")
    .sort((a, b) => a.created_at.localeCompare(b.created_at) || a.id.localeCompare(b.id))
    .map((turn, index) => [turn.id, index + 1]))
}

/** A steering message belongs to its original execution, not a new empty run. */
export function rootTurn(turn: Turn | undefined, turns: Turn[]): Turn | undefined {
  const seen = new Set<string>()
  while (turn?.parent_turn) {
    if (seen.has(turn.id)) return undefined
    seen.add(turn.id)
    const parent = turns.find(item => item.id === turn!.parent_turn)
    if (!parent || parent.actor_id !== turn.actor_id) return undefined
    turn = parent
  }
  return turn
}

/** Place available output with its execution, without waiting for that execution to finish. */
export function orderedWorkMessages(messages: Message[], turns: Turn[]): Message[] {
  const result = [...messages]
  const roots = new Map(turns.map(turn => [turn.id, rootTurn(turn, turns)?.id]))
  const groups = new Map<string, { index: number; message: Message; at: number }[]>()
  messages.forEach((message, index) => {
    if (message.role !== "user" && message.source !== "delegation") return
    const input = turns.find(turn => turn.id === message.turn_id)
    const root = rootTurn(input, turns)
    if (!input || !root || input.status === "queued") return
    const at = instant(input.parent_turn ? input.guidance_at ?? input.accepted_at : undefined)
      ?? instant(message.created_at) ?? instant(input.created_at)
    if (at === null) return
    const group = groups.get(root.id) ?? []
    group.push({ index, message, at })
    groups.set(root.id, group)
  })
  for (const group of groups.values()) {
    const ordered = [...group].sort((a, b) => a.at - b.at || a.index - b.index)
    group.forEach((item, index) => { result[item.index] = ordered[index].message })
  }
  // Queued inputs are saved immediately, often before the preceding answer.
  // Storage order must not put that answer below the next execution's input.
  // Keep admitted steering in the same execution, in its admission order above.
  const executions = new Map<string, Message[]>()
  for (const message of result) {
    const root = roots.get(message.turn_id)
    if (!root) continue
    const execution = executions.get(root) ?? []
    execution.push(message)
    executions.set(root, execution)
  }
  const emitted = new Set<string>()
  return result.flatMap(message => {
    const root = roots.get(message.turn_id)
    if (!root) return [message]
    if (emitted.has(root)) return []
    emitted.add(root)
    return executions.get(root)!
  })
}

/** Keep a distinct activity segment on each side of an admitted steering input. */
export function workSegments(messages: Message[], turns: Turn[]): Map<number, WorkSegment> {
  const groups = new Map<string, { message: Message; turn: Turn; at: number | null }[]>()
  for (const message of messages) {
    if (message.role !== "user" && message.source !== "delegation") continue
    const input = turns.find(turn => turn.id === message.turn_id)
    const root = rootTurn(input, turns)
    if (!input || !root || input.status === "queued") continue
    const at = instant(input.parent_turn ? input.guidance_at ?? input.accepted_at : undefined)
      ?? instant(message.created_at) ?? instant(input.created_at)
    const group = groups.get(root.id) ?? []
    group.push({ message, turn: root, at })
    groups.set(root.id, group)
  }
  const segments = new Map<number, WorkSegment>()
  for (const group of groups.values()) {
    let previous: number | null = null
    const boundaries = group.map(item => {
      previous = item.at === null ? previous : previous === null ? item.at : Math.max(previous, item.at)
      return previous
    })
    group.forEach((item, index) => segments.set(item.message.id, {
      id: `${item.turn.id}:${item.message.id}`, turn: item.turn,
      after: index === 0 ? null : boundaries[index],
      before: boundaries[index + 1] ?? null,
      earlier: index < group.length - 1,
      hasFinalAnswer: index === group.length - 1 && messages.some(message =>
        message.turn_id === item.turn.id && isSavedAnswer(message)),
    }))
  }
  return segments
}

/** Approval/login continuations have their own execution but no new user bubble. */
export function unanchoredWorkSegments(messages: Message[], turns: Turn[]): Map<number | null, WorkSegment[]> {
  const anchored = new Set([...workSegments(messages, turns).values()].map(segment => segment.turn.id))
  const result = new Map<number | null, WorkSegment[]>()
  const roots = turns.filter(turn => !turn.parent_turn && turn.status !== "queued" && !anchored.has(turn.id))
    .sort((a, b) => (instant(a.created_at) ?? 0) - (instant(b.created_at) ?? 0))
  for (const turn of roots) {
    const at = instant(turn.created_at)
    const next = messages.find(message => message.turn_id === turn.id
      || (at !== null && (instant(message.created_at) ?? -Infinity) > at))
    const key = next?.id ?? null
    const group = result.get(key) ?? []
    group.push({ id: `${turn.id}:continuation`, turn, after: null, before: null, earlier: false,
      hasFinalAnswer: messages.some(message => message.turn_id === turn.id && isSavedAnswer(message)) })
    result.set(key, group)
  }
  return result
}

/** Keep live work by its input and a completed receipt below its saved answer. */
export function positionWorkSegments(messages: Message[], anchored: Map<number, WorkSegment>, continuations: Map<number | null, WorkSegment[]>) {
  const answers = new Map<string, number>()
  for (const message of messages) {
    if (isSavedAnswer(message)) answers.set(message.turn_id, message.id)
  }
  const before = new Map<number | null, WorkSegment[]>()
  const after = new Map<number, WorkSegment[]>()
  function append<T>(target: Map<T, WorkSegment[]>, key: T, segment: WorkSegment) {
    const previous = target.get(key)
    if (previous) previous.push(segment)
    else target.set(key, [segment])
  }
  for (const [key, segments] of continuations) for (const segment of segments) {
    const answer = !segment.earlier && segment.turn.status === "completed" ? answers.get(segment.turn.id) : undefined
    if (answer !== undefined) append(after, answer, segment)
    else append(before, key, segment)
  }
  for (const [key, segment] of anchored) {
    const answer = !segment.earlier && segment.turn.status === "completed" ? answers.get(segment.turn.id) : undefined
    append(after, answer ?? key, segment)
  }
  return { before, after }
}

/** A replayed stream is history. Only an authoritative progress read drives current status. */
export function currentWorkTool(entry?: WorkEntry): ToolProgress | undefined {
  if (entry?.error) return undefined
  return entry?.data?.tools?.filter(tool => tool.status === "running").at(-1)
}

export function liveTools(live?: LiveTranscript): ToolProgress[] {
  const calls = new Map<string, ToolProgress>()
  for (const event of live?.activity ?? []) {
    if (event.type === "capability" || !event.id || !event.name) continue
    const previous = calls.get(event.id)
    const at = event.created_at ?? previous?.created_at ?? ""
    calls.set(event.id, {
      id: event.id, name: event.name,
      status: event.type === "tool_call" ? "running" : event.failed ? "failed" : "completed",
      created_at: previous?.created_at ?? at,
      finished_at: event.type === "tool_call" ? null : at,
      source_step_ordinal: null, source_turn_id: null,
    })
  }
  return [...calls.values()]
}

function mergeTools(saved: ToolProgress[], live: ToolProgress[]): ToolProgress[] {
  const tools = new Map(saved.map(tool => [tool.id, tool]))
  for (const tool of live) {
    const persisted = tools.get(tool.id)
    tools.set(tool.id, persisted ? {
      ...tool, ...persisted,
      ...(persisted.status === "running" && tool.status !== "running"
        ? { status: tool.status, finished_at: tool.finished_at } : {}),
    } : tool)
  }
  return [...tools.values()]
}

/** Ordering and grouping are presentation only; no activity can complete a turn. */
export function workItems(segment: WorkSegment, saved?: WorkSnapshot, live?: LiveTranscript): WorkItem[] {
  const messages = saved?.messages ?? []
  const tools = mergeTools(saved?.tools ?? [], liveTools(live))
  const belongs = (at: number | null) => belongsToSegment(segment, at)
  const entries: WorkItem[] = [
    ...messages.filter(message => belongs(instant(message.created_at))).map(message => ({
      kind: "message" as const, id: message.id, at: instant(message.created_at) ?? Number.MAX_SAFE_INTEGER, message,
    })),
    ...tools.filter(tool => belongs(instant(tool.created_at))).map(tool => ({
      kind: "tools" as const, id: `tool:${tool.id}`, at: instant(tool.created_at) ?? Number.MAX_SAFE_INTEGER,
      tools: [tool],
    })),
    ...(saved?.subagents ?? []).filter(agent => belongs(instant(agent.created_at))).map(agent => ({
      kind: "agent" as const, id: `agent:${agent.id}`, at: instant(agent.created_at) ?? Number.MAX_SAFE_INTEGER, agent,
    })),
  ]
  entries.sort((a, b) => a.at - b.at || a.id.localeCompare(b.id))
  const grouped: WorkItem[] = []
  for (const item of entries) {
    const previous = grouped.at(-1)
    if (item.kind === "tools" && previous?.kind === "tools") previous.tools.push(...item.tools)
    else grouped.push(item)
  }
  return grouped
}
