import { ApiError } from "./api"
import type { EngineeringGoalTermsInput, EngineeringGoalTermsOutput, GoalView, NewMessage } from "./generated/api"

const PHASE_DELIVERABLES: Record<EngineeringGoalTermsInput["acceptance_phase"], RequiredDeliverableKind[]> = {
  research: ["report"],
  source: ["source_commit"],
  runtime: ["source_commit", "artifact", "target_observation"],
  runnable: ["source_commit", "artifact", "runnable"],
  operation: ["target_observation"],
}
type RequiredDeliverableKind = EngineeringGoalTermsInput["required_deliverables"] extends (infer T)[] | undefined
  ? T extends { kind: infer K } ? K : never : never

export function isFirstGoalMessage(message?: NewMessage): boolean {
  return Boolean((message?.engineering_contract || message?.delivery_intent) && message.goal_generation == null)
}

export function isAmbiguousSubmissionFailure(reason: unknown): boolean {
  return !(reason instanceof ApiError)
    || reason.kind !== "http" || reason.isGenericRateLimit() || reason.status === 408 || reason.status >= 500
}

export function isDefinitiveSubmissionFailure(reason: unknown): boolean {
  return reason instanceof ApiError && reason.kind === "http"
    && !reason.isGenericRateLimit() && reason.status !== 408 && reason.status < 500
}

export function goalObjective(prompt: string | undefined): string | null {
  if (!prompt) return null
  const trimmed = prompt.trim()
  if (!/^\/goal(?:\s|$)/.test(trimmed)) return null
  let value = trimmed.slice(5).trim()
  if (!value || value === "pause" || value === "resume" || value === "clear" || /^edit(?:\s|$)/.test(value)) return null
  if (value.startsWith("--budget")) {
    const match = /^--budget\s+(?:[1-9]\d{0,8}|none)\s+([\s\S]+)$/.exec(value)
    if (!match) return null
    value = match[1].trim()
  }
  return value || null
}

type LegibleTerms = EngineeringGoalTermsInput | EngineeringGoalTermsOutput
type Loose = Record<string, unknown>

function object(value: unknown): Loose | null {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Loose : null
}

function deadline(value: unknown): unknown {
  if (typeof value !== "string") return null
  const time = Date.parse(value)
  return Number.isFinite(time) ? time : value
}

function sortedStrings(value: unknown): string[] {
  return Array.isArray(value) ? [...value].filter((item): item is string => typeof item === "string").sort() : []
}

function normalizedDeliverables(phase: unknown, value: unknown): unknown[] {
  const items = Array.isArray(value) && value.length ? value : PHASE_DELIVERABLES[phase as keyof typeof PHASE_DELIVERABLES]?.map(kind => ({ kind })) ?? []
  return items.map(item => {
    const entry = object(item) ?? {}
    const kind = entry.kind
    return { kind, code: typeof entry.code === "string" && entry.code.trim() ? entry.code : kind }
  }).sort((left, right) => JSON.stringify(left).localeCompare(JSON.stringify(right)))
}

function normalizedPolicy(value: unknown): unknown {
  const policy = object(value)
  if (!policy) return null
  const result: Loose = { ...policy }
  if (result.kind === "delivery") {
    const defaults: Loose = {
      pipeline_source: "merge_request_event", expected_target_protected: true, extra_required_checks: [],
      sonar_project: null, stand: null, external_decision: null, structured_review: null,
      advisory_ci: null, default_branch_push: null, tracker_completion_stage: null,
    }
    for (const [key, fallback] of Object.entries(defaults)) if (result[key] == null) result[key] = fallback
    if (result.pinned_candidate === null) delete result.pinned_candidate
  } else if (result.kind === "git") {
    result.extra_required_checks = sortedStrings(result.extra_required_checks)
  } else if (result.kind === "research") {
    result.coverage = sortedStrings(result.coverage)
  } else if (result.kind === "browser") {
    const defaults: Loose = {
      actor_ref: null, allow_mutations: false, deadline_seconds: 300,
      viewport: { height: 720, width: 1280 },
      artifacts: [{ media_type: "image/png", min_bytes: 1, name: "screenshot.png" }],
    }
    for (const [key, fallback] of Object.entries(defaults)) if (result[key] == null) result[key] = fallback
  }
  return canonicalObject(result)
}

function canonicalObject(value: Loose): Loose {
  const result: Loose = {}
  for (const key of Object.keys(value).sort()) {
    const item = value[key]
    if (item === undefined) continue
    if (Array.isArray(item)) result[key] = item.map(entry => object(entry) ? canonicalObject(entry) : entry)
    else if (object(item)) result[key] = canonicalObject(item as Loose)
    else result[key] = item
  }
  return result
}

function canonicalTerms(value: LegibleTerms): unknown {
  const terms = value as unknown as Loose
  return {
    version: terms.version,
    allowed_targets: sortedStrings(terms.allowed_targets),
    allowed_effects: sortedStrings(terms.allowed_effects),
    deadline: deadline(terms.deadline),
    acceptance_phase: terms.acceptance_phase,
    acceptance_policy: normalizedPolicy(terms.acceptance_policy),
    runtime_requirement: object(terms.runtime_requirement) ? canonicalObject(object(terms.runtime_requirement)!) : null,
    deployment: object(terms.deployment) ? canonicalObject(object(terms.deployment)!) : null,
    operation: object(terms.operation) ? canonicalObject(object(terms.operation)!) : null,
    required_deliverables: normalizedDeliverables(terms.acceptance_phase, terms.required_deliverables),
  }
}

export function goalMatchesFirstGoalSubmission(goal: GoalView | null | undefined, message: NewMessage): boolean {
  if (!goal) return false
  const objective = goalObjective(message.prompt)
  if (!objective || goal.objective !== objective) return false
  if (!message.engineering_contract) return !goal.contract
  if (!goal.contract || goal.contract.objective !== objective) return false
  return JSON.stringify(canonicalTerms(goal.contract.terms)) === JSON.stringify(canonicalTerms(message.engineering_contract))
}

/** Only a matching authoritative goal proves the original request accepted. */
export function authoritativeFirstGoalOutcome(
  goal: GoalView | null | undefined, message: NewMessage,
): "accepted" | "unknown" {
  return goalMatchesFirstGoalSubmission(goal, message) ? "accepted" : "unknown"
}
