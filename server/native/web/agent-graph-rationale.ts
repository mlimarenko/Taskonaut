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
