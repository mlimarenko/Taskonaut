import type { GraphPublication, GraphRunStatus, GraphStep } from "./generated/api"

/** The one available follow-up from the run summary, never a new execution. */
export type RunNextAction =
  | { kind: "current"; ordinal: number }
  | { kind: "latest"; ordinal: number }
  | { kind: "result" }
  | { kind: "limits" }
  | { kind: "diagnostics" }

export type RunTiming = {
  startedAt: string | null
  finishedAt: string | null
  durationMs: number | null
}

export function currentRunStep(run: GraphRunStatus, steps: readonly GraphStep[]): GraphStep | undefined {
  return steps.find(step => step.ordinal === run.visit && step.node_id === run.node_id)
}

function timestamp(value: string | null | undefined): number | null {
  if (!value) return null
  const parsed = Date.parse(value)
  return Number.isFinite(parsed) ? parsed : null
}

/** Recorded wall-clock bounds only; an active run has no finish yet. */
export function runTiming(run: GraphRunStatus, steps: readonly GraphStep[]): RunTiming {
  let started: { at: string; ms: number } | null = null
  let updated: { at: string; ms: number } | null = null
  for (const step of steps) {
    const start = timestamp(step.started_at)
    if (start !== null && (!started || start < started.ms)) started = { at: step.started_at, ms: start }
    for (const at of [step.updated_at, step.started_at]) {
      const ms = timestamp(at)
      if (ms !== null && (!updated || ms > updated.ms)) updated = { at: at as string, ms }
    }
  }
  const evaluated = timestamp(run.result?.evaluated_at)
  if (evaluated !== null && run.result && (!updated || evaluated > updated.ms)) {
    updated = { at: run.result.evaluated_at, ms: evaluated }
  }
  const finished = run.state === "active" ? null : updated
  return {
    startedAt: started?.at ?? null,
    finishedAt: finished?.at ?? null,
    durationMs: started && finished && finished.ms >= started.ms ? finished.ms - started.ms : null,
  }
}

/** The one honest next action for a recorded step, never a new execution. */
export type StepAction = "answer" | "stop" | "none"

export function stepAction(step: Pick<GraphStep, "wait">, pending: boolean): StepAction {
  if (step.wait && (step.wait.mode === "question" || step.wait.mode === "approval")) return "answer"
  return pending ? "stop" : "none"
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

/**
 * Human-readable step label without leaking opaque node IDs (TSK-945).
 * Never reconstructs names from a newer revision or inaccessible graph.
 */
export function readableStepLabel(
  step: Pick<GraphStep, "ordinal" | "node_id" | "delegated">,
  publication: Pick<GraphPublication, "definition"> | undefined,
  format: { step: (ordinal: number) => string; delegated: (ordinal: number) => string },
): { label: string; isFallback: boolean } {
  if (step.delegated) {
    return { label: format.delegated(step.ordinal), isFallback: true }
  }
  const defined = publication?.definition.nodes.find(node => node.id === step.node_id)?.label?.trim()
  if (defined) return { label: defined, isFallback: false }
  return { label: format.step(step.ordinal), isFallback: true }
}

/** Distinguish unvisited, single-visit, and repeated-visit nodes in the run graph (TSK-943). */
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

/** Build a deep-link href from a child conversation back to its exact spawning parent visit (TSK-941). */
export function parentVisitHref(
  parentSessionId: string,
  parentTurnId?: string | null,
  parentStepOrdinal?: number | null,
): string {
  if (parentTurnId && typeof parentStepOrdinal === "number" && Number.isSafeInteger(parentStepOrdinal) && parentStepOrdinal > 0) {
    return `?step=${encodeURIComponent(`${parentTurnId}.${parentStepOrdinal}`)}#${parentSessionId}`
  }
  return `#${parentSessionId}`
}
