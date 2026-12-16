import type { GraphStep, ModelDescriptor, ModelSelectionOutput } from "./generated/api"

/** Public, receipt-backed facts of one visit. Never a model's private reasoning. */
export type AcceptedSelection = { label: string; effort: ModelSelectionOutput["effort"] }

export function acceptedSelection(step: GraphStep, models: readonly ModelDescriptor[]): AcceptedSelection | null {
  if (!step.selection) return null
  const model = models.find(item => item.alias === step.selection?.model)
  return { label: model?.label ?? step.selection.model, effort: step.selection.effort }
}

export function recordedModels(step: GraphStep): string[] {
  return [...new Set(step.recorded_models)]
}

export function responseModels(step: GraphStep): string[] {
  return [...new Set(step.response_models)]
}

export function planMissing(step: GraphStep): boolean {
  return step.missing.includes("plan")
}

const stopReasonLabels = {
  attempts_exhausted: "graphs.rework.attemptsExhausted",
  deadline_exhausted: "graphs.rework.deadlineExhausted",
  graph_limit_exhausted: "graphs.rework.graphLimitExhausted",
  budget_exhausted: "graphs.rework.budgetExhausted",
  budget_holds: "graphs.rework.budgetHolds",
  effectful_child: "graphs.rework.effectfulChild",
  not_declared: "graphs.rework.notDeclared",
  technical_failure: "graphs.rework.technicalFailure",
} as const

function isIndex(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 && value < Number.MAX_SAFE_INTEGER
}

function reworkPosition(value: unknown) {
  if (!value || typeof value !== "object" || !("ordinal" in value) || !("attempt" in value)) return null
  const { ordinal, attempt } = value
  return isIndex(ordinal) && isIndex(attempt) ? { ordinal, attempt } : null
}

export function recordedReworkStops(step: GraphStep) {
  const output = step.output_data
  if (step.node_kind !== "subworkflow" || !step.output_digest
      || step.missing.includes("subworkflow_terminal_receipt") || !Array.isArray(output?.stop_reasons)) return []

  const retained = new Map<number, number>()
  if (Array.isArray(output.results)) {
    for (const result of output.results) {
      const position = reworkPosition(result)
      if (position) retained.set(position.ordinal, position.attempt)
    }
  }
  return output.stop_reasons.flatMap((reason: unknown) => {
    const position = reworkPosition(reason)
    if (!position || !reason || typeof reason !== "object" || !("code" in reason)
        || typeof reason.code !== "string" || !reason.code) return []
    const label = Object.hasOwn(stopReasonLabels, reason.code)
      ? stopReasonLabels[reason.code as keyof typeof stopReasonLabels]
      : "graphs.rework.otherReason"
    return [{
      ...position,
      label,
      retainedAttempt: retained.get(position.ordinal),
    } as const]
  })
}
