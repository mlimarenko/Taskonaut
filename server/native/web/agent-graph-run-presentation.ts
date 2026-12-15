import type { GraphPublication, GraphRunStatus, GraphStep } from "./generated/api"
import { formatNumber } from "./i18n"
import { isPendingWait, isUnsettledVisit, withStepSelection } from "./agent-graph-step-state"

/** The one available follow-up from the run summary, never a new execution. */
export type RunNextAction =
  | { kind: "current"; ordinal: number }
  | { kind: "latest"; ordinal: number }
  | { kind: "result" }
  | { kind: "limits" }
  | { kind: "diagnostics" }

export function currentRunStep(run: GraphRunStatus, steps: readonly GraphStep[]): GraphStep | undefined {
  if (run.state !== "active" || !run.active_visits.includes(run.visit)) return
  return steps.find(step => !step.delegated && step.ordinal === run.visit && step.node_id === run.node_id && isUnsettledVisit(step))
}

/** Only explicit transitions identify the supplying repeat. Parallel branches have no such chain. */
export function inputSources(steps: readonly GraphStep[], visit: GraphStep) {
  const sources = new Map<string, GraphStep>()
  if (visit.delegated) return sources
  let ordinal = visit.ordinal
  for (let index = steps.length - 1; index >= 0; index--) {
    const step = steps[index]
    if (step.delegated || step.ordinal >= ordinal || step.next_visit !== ordinal) continue
    if (!sources.has(step.node_id)) sources.set(step.node_id, step)
    ordinal = step.ordinal
  }
  return sources
}

/** One compact localized duration; native subsecond measurements stay visible. */
export function formatDuration(milliseconds: number): string {
  if (!Number.isFinite(milliseconds)) return ""
  const seconds = Math.max(0, milliseconds) / 1000
  const unit = (value: number, name: "minute" | "second", digits?: number) =>
    formatNumber(value, {
      style: "unit", unit: name, unitDisplay: "narrow",
      ...(digits === undefined ? {} : { maximumFractionDigits: digits }),
    })
  if (seconds < 60) return unit(seconds, "second", 3)
  const whole = Math.floor(seconds)
  return `${unit(Math.floor(whole / 60), "minute")} ${unit(whole % 60, "second")}`
}

/** The one honest next action for a recorded step, never a new execution. */
export type StepAction = "answer" | "stop" | "none"

export function stepAction(step: Pick<GraphStep, "wait">, pending: boolean): StepAction {
  if (!pending) return "none"
  if (isPendingWait(step.wait) && (step.wait?.mode === "question" || step.wait?.mode === "approval")) return "answer"
  return "stop"
}

/** Prefer a recorded result, then the current or last recorded step. */
export function nextRunAction(run: GraphRunStatus, steps: readonly GraphStep[]): RunNextAction | null {
  if (run.state === "exhausted") return { kind: "limits" }
  if (run.state === "blocked") return { kind: "diagnostics" }
  if (run.result) return { kind: "result" }
  const latest = steps.at(-1)
  if (run.state === "active") {
    if (currentRunStep(run, steps)) return { kind: "current", ordinal: run.visit }
    return latest ? { kind: "latest", ordinal: latest.ordinal } : null
  }
  return latest ? { kind: "latest", ordinal: latest.ordinal } : { kind: "diagnostics" }
}

export type VisitLabel = { label: string; isFallback: boolean; branch?: string }

/**
 * Human-readable step label without leaking opaque node IDs.
 * Never reconstructs names from a newer revision or inaccessible graph.
 */
export function readableStepLabel(
  step: Pick<GraphStep, "ordinal" | "node_id" | "delegated">,
  publication: Pick<GraphPublication, "definition"> | undefined,
  format: { step: (ordinal: number) => string; delegated: (ordinal: number) => string },
): VisitLabel {
  if (step.delegated) {
    return { label: format.delegated(step.ordinal), isFallback: true }
  }
  const defined = publication?.definition.nodes.find(node => node.id === step.node_id)?.label?.trim()
  if (defined) return { label: defined, isFallback: false }
  return { label: format.step(step.ordinal), isFallback: true }
}

/** Distinguish unvisited, single-visit, and repeated-visit nodes in the run graph. */
export type NodeVisitSelection<T extends Pick<GraphStep, "ordinal" | "node_id" | "delegated"> = GraphStep> =
  | { kind: "unvisited" }
  | { kind: "single"; ordinal: number }
  | { kind: "multiple"; visits: T[] }

export function nodeVisitSelection<T extends Pick<GraphStep, "ordinal" | "node_id" | "delegated">>(
  steps: readonly T[],
  nodeId: string,
): NodeVisitSelection<T> {
  const matching = steps.filter(item => !item.delegated && item.node_id === nodeId)
  if (matching.length === 0) return { kind: "unvisited" }
  if (matching.length === 1) return { kind: "single", ordinal: matching[0].ordinal }
  return { kind: "multiple", visits: matching }
}

/** Build a deep-link href from a child conversation back to its exact spawning parent visit. */
export function parentVisitHref(
  parentSessionId: string,
  parentTurnId?: string | null,
  parentStepOrdinal?: number | null,
  search = "",
): string {
  if (parentTurnId && typeof parentStepOrdinal === "number" && Number.isSafeInteger(parentStepOrdinal) && parentStepOrdinal > 0) {
    return `${withStepSelection(search, { turnId: parentTurnId, ordinal: parentStepOrdinal })}#${parentSessionId}`
  }
  return `#${parentSessionId}`
}

export function outputPages(json: string): string[] {
  const pages: string[] = []
  for (let start = 0; start < json.length;) {
    let end = Math.min(start + 20_000, json.length)
    if (json.codePointAt(end - 1)! > 0xffff) end--
    pages.push(json.slice(start, end))
    start = end
  }
  return pages
}
