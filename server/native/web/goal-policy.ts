import type { BrowserArtifactInput, EngineeringGoalTermsInput, EngineeringGoalTermsOutput, RequiredDeliverableInput } from "./generated/api"
import { InterfaceError } from "./i18n.ts"

type Effect = EngineeringGoalTermsInput["allowed_effects"][number]
export const goalEffects: Effect[] = ["read", "write", "publish", "deploy", "delete"]

// Mirrors what save_artifact retains: raster images are verified by signature,
// and SVG/AVIF/BMP/TIFF are deliberately refused, so the editor must not author
// an artifact the run can never produce.
const IMAGE_MEDIA_TYPES: Record<string, string> = {
  png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif", webp: "image/webp",
}
const OTHER_MEDIA_TYPES: Record<string, string> = {
  zip: "application/zip", json: "application/json", md: "text/markdown", txt: "text/plain",
  csv: "text/csv", pdf: "application/pdf",
}
export const CANONICAL_BROWSER_ARTIFACT: BrowserArtifactInput = {
  name: "screenshot.png", media_type: "image/png", min_bytes: 1,
}
export function seededBrowserArtifacts(draft: GoalPolicyDraft): BrowserArtifactInput[] {
  return draft.browserPolicySeen || draft.browserArtifacts.length
    ? draft.browserArtifacts
    : [{ ...CANONICAL_BROWSER_ARTIFACT }]
}

export type GoalPolicyDraft = {
  enabled: boolean
  targets: string
  effects: Effect[]
  deadline: string
  phase: EngineeringGoalTermsInput["acceptance_phase"]
  policy: "none" | "git" | "delivery" | "research" | "browser"
  grant: string
  project: string
  ref: string
  pipeline: string
  checks: string
  expectedTargetProtected: boolean
  externalDecision: boolean
  structuredReview: boolean
  externalMarker: string
  externalApprovers: string
  verifyStand: boolean
  standGrant: string
  standResultSha: string
  coverage: string
  browserTarget: string
  browserOrigins: string
  browserScenario: string
  browserAssertions: string
  browserViewport: string
  browserMutations: boolean
  browserDeadline: string
  browserActorRef: string
  browserArtifacts: BrowserArtifactInput[]
  browserPolicySeen: boolean
  runtime: boolean
  runtimeTarget: string
  artifact: string
  sha: string
  deliverables: RequiredDeliverableInput[]
  deployment: EngineeringGoalTermsOutput["deployment"]
  operation: EngineeringGoalTermsOutput["operation"]
}

export function goalPolicyDraft(terms: EngineeringGoalTermsOutput | null | undefined): GoalPolicyDraft {
  const policy = terms?.acceptance_policy
  const shared = policy?.kind === "git" || policy?.kind === "delivery" ? policy : null
  const stand = policy?.kind === "delivery" ? policy.stand : null
  return {
    enabled: Boolean(terms), targets: terms?.allowed_targets.join("\n") ?? "", effects: [...(terms?.allowed_effects ?? [])],
    deadline: terms?.deadline ?? "", phase: terms?.acceptance_phase ?? "source", policy: policy?.kind ?? "none",
    grant: shared?.grant_id ?? "", project: shared?.project_id ?? "",
    ref: shared ? (shared.kind === "git" ? shared.ref : shared.target_branch) : "",
    pipeline: shared?.pipeline_source ?? "",
    checks: shared?.extra_required_checks.join("\n") ?? "",
    expectedTargetProtected: policy?.kind === "delivery" ? policy.expected_target_protected : true,
    externalDecision: policy?.kind === "delivery" && Boolean(policy.external_decision),
    structuredReview: policy?.kind === "delivery" && Boolean(policy.structured_review),
    externalMarker: policy?.kind === "delivery" && policy.external_decision ? policy.external_decision.marker : "taskonaut-decision",
    externalApprovers: policy?.kind === "delivery" && policy.external_decision
      ? policy.external_decision.approvers.map(item => `${item.user_id} ${item.username}`).join("\n") : "",
    verifyStand: Boolean(stand),
    standGrant: stand?.grant_id ?? "",
    standResultSha: stand?.result_sha256 ?? "",
    coverage: policy?.kind === "research" ? policy.coverage.join("\n") : "",
    browserTarget: policy?.kind === "browser" ? policy.target_url : "",
    browserOrigins: policy?.kind === "browser" ? policy.allowed_origins.join("\n") : "",
    browserScenario: policy?.kind === "browser" ? policy.scenario : "",
    browserAssertions: policy?.kind === "browser"
      ? policy.assertions.map(item => `${item.kind}: ${item.expected}`).join("\n") : "",
    browserViewport: policy?.kind === "browser" ? `${policy.viewport.width}x${policy.viewport.height}` : "1280x720",
    browserMutations: policy?.kind === "browser" ? policy.allow_mutations : false,
    browserDeadline: policy?.kind === "browser" ? String(policy.deadline_seconds) : "300",
    browserActorRef: policy?.kind === "browser" ? policy.actor_ref ?? "" : "",
    browserArtifacts: policy?.kind === "browser" ? policy.artifacts.map(item => ({ ...item })) : [],
    browserPolicySeen: policy?.kind === "browser",
    runtime: Boolean(terms?.runtime_requirement), runtimeTarget: terms?.runtime_requirement?.target ?? "",
    artifact: terms?.runtime_requirement?.artifact_id ?? "", sha: terms?.runtime_requirement?.source_sha ?? "",
    deliverables: [...(terms?.required_deliverables ?? [])],
    deployment: terms?.deployment ? { ...terms.deployment } : null,
    operation: terms?.operation ? { ...terms.operation } : null,
  }
}

function lines(value: string, max: number, maxLength = 512): string[] {
  const result = value.split("\n").map(item => item.trim()).filter(Boolean)
  if (result.length > max || new Set(result).size !== result.length || result.some(item => item.length > maxLength)) throw new InterfaceError("goalPolicy.invalidList")
  return result
}
function identifier(value: string): string {
  const result = value.trim()
  if (!result || result.length > 512) throw new InterfaceError("goalPolicy.requiredFields")
  return result
}
export function externalDecision(draft: Pick<GoalPolicyDraft, "externalMarker" | "externalApprovers">) {
  const marker = draft.externalMarker.trim()
  if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$/.test(marker)) throw new InterfaceError("goalPolicy.invalidApprovers")
  const ids = new Set<number>()
  const approvers = lines(draft.externalApprovers, 32, 255).map(line => {
    const parts = line.split(/\s+/)
    const rawId = parts[0] ?? "", username = parts[1] ?? ""
    const userId = Number(rawId)
    if (parts.length !== 2 || !/^[1-9][0-9]*$/.test(rawId) || !Number.isSafeInteger(userId) ||
      !/^[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(username) || username.length > 255 || ids.has(userId)) {
      throw new InterfaceError("goalPolicy.invalidApprovers")
    }
    ids.add(userId)
    return { user_id: userId, username }
  })
  if (!approvers.length) throw new InterfaceError("goalPolicy.invalidApprovers")
  return { kind: "gitlab_review" as const, marker, approvers }
}
export function goalPolicyDeadline(value: string, now: number): string | null {
  const deadline = value.trim() || null
  if (deadline && (!/(?:Z|[+-]\d\d:\d\d)$/i.test(deadline) || !Number.isFinite(Date.parse(deadline)) || Date.parse(deadline) <= now)) throw new InterfaceError("goalPolicy.invalidDeadline")
  return deadline
}
function browserPolicy(draft: GoalPolicyDraft): EngineeringGoalTermsInput["acceptance_policy"] {
  if (draft.policy !== "browser") return null
  const target = identifier(draft.browserTarget)
  const origins = lines(draft.browserOrigins, 16, 2048)
  const scenario = draft.browserScenario.trim()
  if (!origins.length || !scenario || scenario.length > 4000) throw new InterfaceError("goalPolicy.requiredFields")
  const assertions = lines(draft.browserAssertions, 32, 2000).map(line => {
    const separator = line.indexOf(":")
    const kind = separator > 0 ? line.slice(0, separator).trim() : ""
    const expected = separator > 0 ? line.slice(separator + 1).trim() : ""
    if ((kind !== "url" && kind !== "text") || !expected) throw new InterfaceError("goalPolicy.invalidAssertions")
    return { kind, expected } as { kind: "url" | "text"; expected: string }
  })
  if (!assertions.length) throw new InterfaceError("goalPolicy.requiredFields")
  const viewport = /^(\d{3,4})x(\d{3,4})$/.exec(draft.browserViewport.trim())
  if (!viewport) throw new InterfaceError("goalPolicy.invalidViewport")
  const width = Number(viewport[1]), height = Number(viewport[2])
  if (width < 320 || width > 3840 || height < 320 || height > 2160) throw new InterfaceError("goalPolicy.invalidViewport")
  const deadline = Number(draft.browserDeadline)
  if (!Number.isInteger(deadline) || deadline < 60 || deadline > 7200) throw new InterfaceError("goalPolicy.invalidDeadline")
  const actorRef = draft.browserActorRef.trim()
  if (actorRef.length > 512 || /[\r\n]/.test(actorRef)) throw new InterfaceError("goalPolicy.invalidActorRef")
  if (draft.browserArtifacts.length > 16) throw new InterfaceError("goalPolicy.invalidArtifacts")
  const artifactNames = new Set<string>()
  const artifacts = draft.browserArtifacts.map(item => {
    const name = item.name.trim(), mediaType = item.media_type.trim(), minBytes = item.min_bytes ?? 1
    if (!/^[a-z0-9][a-z0-9_.-]*$/.test(name) || name.length > 128 ||
      !/^[\w.+-]+\/[\w.+-]+$/.test(mediaType) || mediaType.length > 150 ||
      !Number.isInteger(minBytes) || minBytes < 1 || minBytes > 20 * 1024 * 1024 ||
      artifactNames.has(name)) {
      throw new InterfaceError("goalPolicy.invalidArtifacts")
    }
    const extension = name.includes(".") ? name.split(".").pop()!.toLowerCase() : ""
    const expected = IMAGE_MEDIA_TYPES[extension] ?? OTHER_MEDIA_TYPES[extension]
    if (mediaType.startsWith("image/") && !Object.values(IMAGE_MEDIA_TYPES).includes(mediaType)) {
      throw new InterfaceError("goalPolicy.invalidArtifacts")
    }
    if (expected === undefined && mediaType.startsWith("image/")) throw new InterfaceError("goalPolicy.invalidArtifacts")
    if (expected !== undefined && mediaType !== expected) throw new InterfaceError("goalPolicy.invalidArtifacts")
    artifactNames.add(name)
    return { name, media_type: mediaType, min_bytes: minBytes }
  })
  const origin = (value: string) => {
    try {
      const parsed = new URL(value)
      return parsed.protocol === "http:" || parsed.protocol === "https:"
        ? `${parsed.protocol}//${parsed.host}` : null
    } catch {
      return null
    }
  }
  const allowed = new Set(origins.map(origin))
  if (allowed.has(null) || !allowed.has(origin(target))) throw new InterfaceError("goalPolicy.invalidTargets")
  return {
    kind: "browser", target_url: target, allowed_origins: origins, scenario, assertions,
    viewport: { width, height }, allow_mutations: draft.browserMutations, deadline_seconds: deadline,
    actor_ref: actorRef || null,
    artifacts,
  }
}
export function goalPolicyTerms(draft: GoalPolicyDraft, now: number, original?: EngineeringGoalTermsOutput | null): EngineeringGoalTermsInput | null {
  if (original && (original.deployment || original.operation)) {
    if (JSON.stringify(draft) === JSON.stringify(goalPolicyDraft(original))) return original
    throw new InterfaceError("goalPolicy.unsupportedTargetTerms")
  }
  if (!draft.enabled) return null
  const targets = lines(draft.targets, 100, 550)
  if (targets.some(target => target.length > 550 || !/^(grant|workspace):\S+$/.test(target))) throw new InterfaceError("goalPolicy.invalidTargets")
  const deadline = goalPolicyDeadline(draft.deadline, now)
  const stand = draft.policy === "delivery" && draft.verifyStand ? {
    grant_id: identifier(draft.standGrant), result_sha256: draft.standResultSha.trim(),
  } : null
  if (stand && (!/^[a-f0-9]{64}$/.test(stand.result_sha256) || !targets.includes(`grant:${stand.grant_id}`))) {
    throw new InterfaceError("goalPolicy.invalidStand")
  }
  const external = draft.policy === "delivery" && draft.externalDecision ? externalDecision(draft) : null
  if (external && stand) throw new InterfaceError("goalPolicy.externalExcludesStand")
  const structured = draft.policy === "delivery" && draft.structuredReview ? { kind: "technical_product" as const } : null
  if (structured && !external) throw new InterfaceError("goalPolicy.structuredRequiresExternal")
  const acceptance_policy: EngineeringGoalTermsInput["acceptance_policy"] = draft.policy === "delivery" ? {
    kind: "delivery", grant_id: identifier(draft.grant), project_id: identifier(draft.project),
    target_branch: identifier(draft.ref), pipeline_source: identifier(draft.pipeline),
    expected_target_protected: draft.expectedTargetProtected, extra_required_checks: lines(draft.checks, Infinity),
    stand, external_decision: external, structured_review: structured,
  } : draft.policy === "git" ? {
    kind: "git", grant_id: identifier(draft.grant), project_id: identifier(draft.project), ref: identifier(draft.ref),
    pipeline_source: identifier(draft.pipeline), extra_required_checks: lines(draft.checks, Infinity),
  } : draft.policy === "research" ? { kind: "research", coverage: lines(draft.coverage, 100) } : browserPolicy(draft)
  if (acceptance_policy?.kind === "research" && !acceptance_policy.coverage.length) throw new InterfaceError("goalPolicy.requiredFields")
  const runtime_requirement = draft.runtime ? { target: identifier(draft.runtimeTarget), artifact_id: identifier(draft.artifact), source_sha: draft.sha.trim() } : null
  if (runtime_requirement && !/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(runtime_requirement.source_sha)) throw new InterfaceError("goalPolicy.invalidSha")
  if (acceptance_policy) {
    if (draft.phase === "research") {
      if ((acceptance_policy.kind !== "research" && acceptance_policy.kind !== "browser") || runtime_requirement) throw new InterfaceError("goalPolicy.invalidCombination")
      if (acceptance_policy.kind === "browser" && (
        !targets.some(target => target.startsWith("workspace:")) || !draft.effects.includes("read") ||
        (acceptance_policy.allow_mutations && !draft.effects.includes("write")))) throw new InterfaceError("goalPolicy.invalidCombination")
    } else if (acceptance_policy.kind === "delivery") {
      if (draft.phase !== "source" || runtime_requirement || !/^[1-9][0-9]*$/.test(acceptance_policy.project_id) ||
        !targets.includes(`grant:${acceptance_policy.grant_id}`) || !draft.effects.includes("read")) throw new InterfaceError("goalPolicy.invalidCombination")
    } else {
      if (acceptance_policy.kind !== "git" || !/^[1-9][0-9]*$/.test(acceptance_policy.project_id) ||
        !targets.includes(`grant:${acceptance_policy.grant_id}`) || !draft.effects.includes("read") ||
        (draft.phase === "runtime") !== Boolean(runtime_requirement)) throw new InterfaceError("goalPolicy.invalidCombination")
    }
  }
  return { version: 1, allowed_targets: targets, allowed_effects: draft.effects, deadline, acceptance_phase: draft.phase, acceptance_policy, runtime_requirement, deployment: draft.deployment ? { ...draft.deployment } : null, operation: draft.operation ? { ...draft.operation } : null, required_deliverables: draft.deliverables }
}
