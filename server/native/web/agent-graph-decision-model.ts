import type { AgentGraphDefinitionOutput, EvidenceVerdict } from "./generated/api"
import {
  introducesCycleViolation, isGraphId, maxGraphEdges, newGraphEdgeId, outcomeEdges,
  protectedEndReason, removeNodeOutcome, renameNodeOutcome, setOutcomeTargets,
} from "./agent-graph-node-wiring-model"

type Definition = AgentGraphDefinitionOutput
type Decision = Extract<Definition["nodes"][number], { kind: "decision" }>
type Gate = Extract<Definition["nodes"][number], { kind: "evidence_gate" }>

export type DecisionChoiceDraft = {
  key: string
  description: string
  targets: string[]
  verdict: { outcome: EvidenceVerdict["outcome"]; explanation: string; step: string | null } | null
}

export type DecisionChoiceError =
  | "missing" | "conflict" | "invalidKey" | "invalidDescription" | "invalidTargets"
  | "gateConflict" | "gateTargets" | "invalidVerdict" | "verdictConflict"
  | "limit" | "minimum" | "protected" | "cycle"

export type DecisionChoiceResult =
  | { next: Definition; error: null }
  | { next: null; error: DecisionChoiceError }

const fail = (error: DecisionChoiceError): DecisionChoiceResult => ({ next: null, error })
const gateFor = (definition: Definition, nodeId: string): Gate[] =>
  definition.nodes.filter((node): node is Gate => node.kind === "evidence_gate" && node.deciders.includes(nodeId))
const decisionFor = (definition: Definition, nodeId: string): Decision | undefined =>
  definition.nodes.find((node): node is Decision => node.kind === "decision" && node.id === nodeId)

export function choiceIssue(node: Decision, previous: string | null, name: string, description: string): DecisionChoiceError | null {
  const key = name.trim()
  if (!isGraphId(key)) return "invalidKey"
  if (key !== previous && (Object.hasOwn(node.choices, key) || node.outcomes.includes(key))) return "conflict"
  if (!description.trim() || description.includes("\0") || new TextEncoder().encode(description).length > 500) return "invalidDescription"
  return null
}

/** Saves the choice, its transition and, when applicable, its gate verdict atomically. */
export function saveDecisionChoice(
  definition: Definition, nodeId: string, previousKey: string | null, draft: DecisionChoiceDraft,
  nextEdgeId: () => string = newGraphEdgeId,
): DecisionChoiceResult {
  const node = decisionFor(definition, nodeId)
  if (!node || (previousKey !== null && (!Object.hasOwn(node.choices, previousKey) || !node.outcomes.includes(previousKey)))) return fail("missing")
  const key = draft.key.trim()
  const issue = choiceIssue(node, previousKey, key, draft.description)
  if (issue) return fail(issue)
  if (previousKey === null && (node.outcomes.length >= 32 || Object.keys(node.choices).length >= 32)) return fail("limit")
  if (new Set(draft.targets).size !== draft.targets.length || draft.targets.some(id => id === nodeId || !definition.nodes.some(item => item.id === id))) return fail("invalidTargets")

  const gates = gateFor(definition, nodeId)
  if (gates.length > 1) return fail("gateConflict")
  const gate = gates[0]
  if (gate) {
    if (draft.targets.length !== 1 || draft.targets[0] !== gate.id) return fail("gateTargets")
    const verdict = draft.verdict
    if (!verdict || !["accepted", "changes_requested"].includes(verdict.outcome) ||
      !verdict.explanation.trim() || verdict.explanation.includes("\0") || [...verdict.explanation].length > 4000 ||
      (verdict.step !== null && (verdict.outcome !== "changes_requested" || !gate.rework?.from_nodes.includes(verdict.step)))) return fail("invalidVerdict")
    if (key === gate.success_outcome || key === gate.blocked_outcome) return fail("conflict")
    if ((gate.verdicts ?? []).some(item => item.decider === nodeId && item.choice === key && key !== previousKey)) return fail("conflict")
    const retained = (gate.verdicts ?? []).filter(item => !(item.decider === nodeId && item.choice === previousKey))
    if (retained.some(item => item.decider === nodeId && item.outcome === verdict.outcome && item.explanation === verdict.explanation && (item.step ?? null) === verdict.step)) return fail("verdictConflict")
    if (retained.length >= 256) return fail("limit")
  } else if (draft.verdict !== null) return fail("invalidVerdict")

  if (previousKey !== null && draft.targets.length && protectedEndReason(definition, node, previousKey)) return fail("protected")
  const oldEdges = previousKey === null ? [] : outcomeEdges(definition, nodeId, previousKey)
  if (definition.edges.length - oldEdges.length + Math.max(1, draft.targets.length) > maxGraphEdges) return fail("limit")

  const build = (edgeId: () => string): Definition => {
    let next = previousKey === null ? definition : renameNodeOutcome(definition, nodeId, previousKey, key)
    next = {
      ...next,
      nodes: next.nodes.map(item => {
        if (item.id === nodeId && item.kind === "decision") return {
          ...item,
          outcomes: previousKey === null ? [...item.outcomes, key] : item.outcomes,
          choices: { ...item.choices, [key]: draft.description },
        }
        if (gate && item.id === gate.id && item.kind === "evidence_gate" && draft.verdict) {
          const verdict: EvidenceVerdict = { decider: nodeId, choice: key, outcome: draft.verdict.outcome, explanation: draft.verdict.explanation,
            ...(draft.verdict.step === null ? {} : { step: draft.verdict.step }) }
          return { ...item, verdicts: [...(item.verdicts ?? []).filter(value => !(value.decider === nodeId && (value.choice === previousKey || value.choice === key))), verdict] }
        }
        return item
      }),
    }
    return setOutcomeTargets(next, nodeId, key, draft.targets, edgeId)
  }
  if (introducesCycleViolation(definition, build(() => ""))) return fail("cycle")
  return { next: build(nextEdgeId), error: null }
}

/** Removes a decision choice and its authored gate verdict without weakening terminal protection. */
export function removeDecisionChoice(definition: Definition, nodeId: string, key: string): DecisionChoiceResult {
  const node = decisionFor(definition, nodeId)
  if (!node || !Object.hasOwn(node.choices, key) || !node.outcomes.includes(key)) return fail("missing")
  if (node.outcomes.length <= 2 || Object.keys(node.choices).length <= 2) return fail("minimum")
  if (protectedEndReason(definition, node, key)) return fail("protected")
  const gates = gateFor(definition, nodeId)
  if (gates.length > 1) return fail("gateConflict")
  const choices = { ...node.choices }
  delete choices[key]
  const prepared = { ...definition, nodes: definition.nodes.map(item => {
    if (item.id === nodeId && item.kind === "decision") return { ...item, choices }
    if (item.kind === "evidence_gate" && item.deciders.includes(nodeId)) return {
      ...item, verdicts: (item.verdicts ?? []).filter(verdict => !(verdict.decider === nodeId && verdict.choice === key)),
    }
    return item
  }) }
  return { next: removeNodeOutcome(prepared, nodeId, key), error: null }
}
