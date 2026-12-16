import type { BrowserArtifactInput, DeliveryAcceptancePolicyOutput, EngineeringGoalTermsInput, EngineeringGoalTermsOutput, RequiredDeliverableInput } from "./generated/api"
import { InterfaceError } from "./i18n.ts"
import { equal, mergeFields, type RebaseConflict } from "./draft-rebase.ts"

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

export type DeploymentDraft = Omit<NonNullable<EngineeringGoalTermsOutput["deployment"]>, "minimum_generation"> & {
  minimum_generation: string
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
  deliveryIdentity: Pick<DeliveryAcceptancePolicyOutput, "pinned_candidate" | "sonar_project" | "default_branch_push" | "tracker_completion_stage">
  expectedTargetProtected: boolean
  advisoryCI: boolean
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
  deliverableConflicts: RequiredDeliverableInput[]
  deployment: DeploymentDraft | null
  operation: EngineeringGoalTermsOutput["operation"]
}

export function goalPolicyDraft(terms: EngineeringGoalTermsOutput | null | undefined): GoalPolicyDraft {
  const policy = terms?.acceptance_policy
  const shared = policy?.kind === "git" || policy?.kind === "delivery" ? policy : null
  const stand = policy?.kind === "delivery" ? policy.stand : null
  const deliveryIdentity: GoalPolicyDraft["deliveryIdentity"] = {}
  if (policy?.kind === "delivery") {
    if (policy.pinned_candidate) deliveryIdentity.pinned_candidate = policy.pinned_candidate
    if (policy.default_branch_push) deliveryIdentity.default_branch_push = policy.default_branch_push
    if (policy.tracker_completion_stage) deliveryIdentity.tracker_completion_stage = policy.tracker_completion_stage
    if (policy.sonar_project !== undefined) deliveryIdentity.sonar_project = policy.sonar_project
  }
  return {
    enabled: Boolean(terms), targets: terms?.allowed_targets.join("\n") ?? "", effects: [...(terms?.allowed_effects ?? [])],
    deadline: terms?.deadline ?? "", phase: terms?.acceptance_phase ?? "source", policy: policy?.kind ?? "none",
    grant: shared?.grant_id ?? "", project: shared?.project_id ?? "",
    ref: shared ? (shared.kind === "git" ? shared.ref : shared.target_branch) : "",
    pipeline: shared?.pipeline_source ?? "",
    checks: shared?.extra_required_checks.join("\n") ?? "", deliveryIdentity,
    expectedTargetProtected: policy?.kind === "delivery" ? policy.expected_target_protected : true,
    advisoryCI: policy?.kind === "delivery" && policy.advisory_ci?.kind === "all_advisory",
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
    deliverableConflicts: [],
    deployment: terms?.deployment ? { ...terms.deployment, minimum_generation: safeGeneration(terms.deployment.minimum_generation)
      ? String(terms.deployment.minimum_generation) : "" } : null,
    operation: terms?.operation ? { ...terms.operation } : null,
  }
}

export type TargetRequirementKind = "runtime" | "deployment" | "operation"

export function targetRequirementKind(draft: Pick<GoalPolicyDraft, "runtime" | "deployment" | "operation">): TargetRequirementKind | null {
  return draft.operation ? "operation" : draft.deployment ? "deployment" : draft.runtime ? "runtime" : null
}
export function targetRequirementOptions(phase: GoalPolicyDraft["phase"]): TargetRequirementKind[] {
  if (phase === "operation") return ["operation"]
  if (phase === "runtime" || phase === "runnable") return ["runtime", "deployment"]
  return []
}
function emptyDeploymentDraft(): DeploymentDraft {
  return {
    kind: "deployment", target: "", source_sha: "", manifest_digest: "", artifact_digest: "",
    minimum_generation: "", data_preservation: true, recovery_outcome: "rollback_ready",
  }
}
function emptyOperationDraft(): NonNullable<GoalPolicyDraft["operation"]> {
  return { kind: "operation", resource: "", intent_digest: "", observed_state_digest: "" }
}
export function selectTargetRequirement(draft: GoalPolicyDraft, kind: TargetRequirementKind): GoalPolicyDraft {
  if (kind === "runtime") return { ...draft, runtime: true, deployment: null, operation: null }
  if (kind === "deployment") return { ...draft, runtime: false, deployment: draft.deployment ?? emptyDeploymentDraft(), operation: null }
  return { ...draft, runtime: false, deployment: null, operation: draft.operation ?? emptyOperationDraft() }
}

// Match the phase constraints in goal_contracts.py before submitting edits.
type DeliverableKind = RequiredDeliverableInput["kind"]
export const MAX_DELIVERABLES = 16
const PHASE_DELIVERABLES: Record<GoalPolicyDraft["phase"], DeliverableKind[]> = {
  research: ["report"],
  source: ["source_commit"],
  runtime: ["source_commit", "artifact", "target_observation"],
  runnable: ["source_commit", "artifact", "runnable"],
  operation: ["target_observation"],
}
const PHASE_DELIVERABLE_KINDS: Record<GoalPolicyDraft["phase"], DeliverableKind[]> = {
  research: ["report"],
  source: ["source_commit", "report", "merge_request"],
  runtime: ["source_commit", "report", "artifact", "target_observation", "merge_request"],
  runnable: ["source_commit", "report", "artifact", "target_observation", "runnable", "merge_request"],
  operation: ["report", "target_observation"],
}
export function canRemoveResult({ phase, deliverables }: GoalPolicyDraft, kind: DeliverableKind) {
  return !PHASE_DELIVERABLES[phase].includes(kind) || deliverables.filter(item => item.kind === kind).length > 1
}
export function selectPhase(draft: GoalPolicyDraft, phase: GoalPolicyDraft["phase"]): GoalPolicyDraft {
  if (phase === draft.phase) return draft
  const allowed = new Set(PHASE_DELIVERABLE_KINDS[phase])
  const candidates = [...draft.deliverables, ...draft.deliverableConflicts]
  const deliverables = candidates.filter(item => allowed.has(item.kind))
  const deliverableConflicts = candidates.filter(item => !allowed.has(item.kind))
  const present = new Set(deliverables.map(item => item.kind))
  const taken = new Set(candidates.map(item => item.code || item.kind))
  for (const kind of PHASE_DELIVERABLES[phase]) {
    if (present.has(kind)) continue
    let code: string = kind
    for (let suffix = 2; taken.has(code); suffix++) code = `${kind}-${suffix}`
    deliverables.push({ kind, code })
    taken.add(code)
  }
  return { ...draft, phase, deliverables, deliverableConflicts }
}
function phaseForPolicy(policy: GoalPolicyDraft["policy"], phase: GoalPolicyDraft["phase"]): GoalPolicyDraft["phase"] {
  if (policy === "delivery") return "source"
  if (policy === "browser" || policy === "research") return "research"
  if (policy === "git") return phase === "source" || phase === "runtime" || phase === "runnable" ? phase : "source"
  return phase
}
export function phaseAllowed(policy: GoalPolicyDraft["policy"], phase: GoalPolicyDraft["phase"]): boolean {
  return phaseForPolicy(policy, phase) === phase
}
export function policyAllowed(draft: Pick<GoalPolicyDraft, "runtime" | "deployment" | "operation">, policy: GoalPolicyDraft["policy"]): boolean {
  const kind = targetRequirementKind(draft)
  if (kind === "operation") return policy === "none"
  if (kind) return policy === "none" || policy === "git"
  return true
}
export function applyPolicy(draft: GoalPolicyDraft, policy: GoalPolicyDraft["policy"]): GoalPolicyDraft {
  const phase = phaseForPolicy(policy, draft.phase)
  const next = selectPhase({ ...draft, policy, advisoryCI: policy === draft.policy && draft.advisoryCI }, phase)
  if (policy === "browser") return { ...next, browserPolicySeen: true, browserArtifacts: seededBrowserArtifacts(draft) }
  if (policy === "delivery") return { ...next, pipeline: draft.pipeline || "merge_request_event" }
  return next
}
function safeGeneration(value: number) {
  return Number.isSafeInteger(value) && value >= 0
}
export function parseGeneration(value: string): number {
  if (!/^(0|[1-9][0-9]*)$/.test(value) || !safeGeneration(Number(value))) throw new InterfaceError("goalPolicy.invalidGeneration")
  return Number(value)
}

// The JSON client cannot recover digits already lost while decoding a stored generation.
export function storedGoalTerms(terms?: EngineeringGoalTermsOutput | null, replacement?: EngineeringGoalTermsInput | null) {
  if (terms?.deployment && !safeGeneration(terms.deployment.minimum_generation) &&
      !(replacement?.deployment && safeGeneration(replacement.deployment.minimum_generation))) {
    throw new InterfaceError("goalPolicy.unsafeGeneration")
  }
  return replacement ?? terms
}

function groupConditions({
  deadline, targets, effects, enabled, phase, deliverables, deliverableConflicts,
  runtime, runtimeTarget, artifact, sha, deployment, operation, ...policy
}: GoalPolicyDraft) {
  return { deadline, targets, effects, conditions: {
    enabled, results: { phase, deliverables, deliverableConflicts },
    requirement: { runtime, runtimeTarget, artifact, sha, deployment, operation }, policy,
  } }
}

type Conditions = ReturnType<typeof groupConditions>["conditions"]

function deploymentPolicyAllowed(policy: GoalPolicyDraft["policy"], existingWithoutGit: boolean) {
  return policy === "git" || (policy === "none" && existingWithoutGit)
}

function compatible({ policy, results: { phase }, requirement }: Conditions, base: Conditions) {
  const kind = targetRequirementKind(requirement), options = targetRequirementOptions(phase)
  if (kind === "deployment" && !deploymentPolicyAllowed(policy.policy, Boolean(base.requirement.deployment && base.policy.policy === "none"))) return false
  return (kind ? options.includes(kind) : !options.length) && phaseAllowed(policy.policy, phase) && policyAllowed(requirement, policy.policy)
}

function mergeConditions(base: Conditions, mine: Conditions, theirs: Conditions, conflicts: RebaseConflict[]) {
  const variants = [mine, theirs]
  const samePolicy = variants.every(({ policy }) => policy.policy === base.policy.policy &&
    policy.advisoryCI === base.policy.advisoryCI &&
    policy.externalDecision === base.policy.externalDecision && policy.verifyStand === base.policy.verifyStand)
  const sameKind = variants.every(({ requirement }) => targetRequirementKind(requirement) === targetRequirementKind(base.requirement))
  return mergeFields(base, mine, theirs, "", conflicts, {
    policy: samePolicy ? (a, b, c) => mergeFields(a, b, c, "", conflicts) : undefined,
    requirement: sameKind ? (a, b, c) => mergeFields(a, b, c, "", conflicts, {
      deployment: (a, b, c, path, issues) => a && b && c ? mergeFields(a, b, c, path, issues) : b,
      operation: (a, b, c, path, issues) => a && b && c ? mergeFields(a, b, c, path, issues) : b,
    }) : undefined,
  })
}

type GoalTextDraft = { objective: string; budget: string }
export function mergeGoalText(base: GoalTextDraft, mine: GoalTextDraft, theirs: GoalTextDraft) {
  const conflicts: RebaseConflict[] = []
  const draft = mergeFields(base, mine, theirs, "", conflicts)
  return { draft, conflicts }
}

export function mergeGoalPolicy(base: GoalPolicyDraft, mine: GoalPolicyDraft, theirs: GoalPolicyDraft) {
  const conflicts: RebaseConflict[] = []
  const a = groupConditions(base), b = groupConditions(mine), c = groupConditions(theirs)
  const issues: RebaseConflict[] = []
  const merged = mergeConditions(a.conditions, b.conditions, c.conditions, issues)
  // Both choices must retain a valid phase, requirement and policy. Otherwise
  // choose those conditions together without reverting the deadline or scope.
  const independent = compatible(merged, a.conditions) &&
    (!issues.length || compatible(mergeConditions(a.conditions, c.conditions, b.conditions, []), a.conditions))
  const { conditions: { enabled, results, policy, requirement }, ...scope } = mergeFields(a, b, c, "", conflicts,
    independent ? { conditions: () => merged } : undefined)
  if (independent) conflicts.push(...issues)
  return { draft: { ...base, ...scope, enabled, ...results, ...policy, ...requirement }, conflicts }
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

const COMMIT_SHA = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/
const DIGEST = /^[a-f0-9]{64}$/
function digest(value: string): string {
  const result = value.trim()
  if (!DIGEST.test(result)) throw new InterfaceError("goalPolicy.invalidDigest")
  return result
}
function deploymentTerms(value: DeploymentDraft | null): EngineeringGoalTermsInput["deployment"] {
  if (!value) return null
  if (!COMMIT_SHA.test(value.source_sha)) throw new InterfaceError("goalPolicy.invalidSha")
  if (value.data_preservation !== true || (value.recovery_outcome !== "rollback_ready" && value.recovery_outcome !== "restore_verified")) throw new InterfaceError("goalPolicy.invalidDeployment")
  return {
    kind: "deployment", target: identifier(value.target), source_sha: value.source_sha,
    manifest_digest: digest(value.manifest_digest), artifact_digest: digest(value.artifact_digest),
    minimum_generation: parseGeneration(value.minimum_generation), data_preservation: true, recovery_outcome: value.recovery_outcome,
  }
}
function operationTerms(value: EngineeringGoalTermsOutput["operation"]): EngineeringGoalTermsInput["operation"] {
  if (!value) return null
  return {
    kind: "operation", resource: identifier(value.resource),
    intent_digest: digest(value.intent_digest), observed_state_digest: digest(value.observed_state_digest),
  }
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
  if (original) {
    if (!draft.deployment?.minimum_generation) storedGoalTerms(original)
    if (!draft.enabled) throw new InterfaceError("goalPolicy.cannotRemove")
    const saved = goalPolicyDraft(original)
    if (equal({ ...draft, deadline: saved.deadline }, saved)) {
      return saved.deadline === draft.deadline ? original : { ...original, deadline: goalPolicyDeadline(draft.deadline, now) }
    }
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
  if (draft.advisoryCI && (draft.policy !== "delivery" || external || draft.pipeline !== "merge_request_event")) {
    throw new InterfaceError("goalPolicy.invalidAdvisoryCI")
  }
  const push = draft.policy === "delivery" && draft.deliveryIdentity.default_branch_push
  if (draft.policy === "delivery" && draft.deliveryIdentity.tracker_completion_stage &&
    (external || stand || draft.pipeline !== "merge_request_event")) {
    throw new InterfaceError("goalPolicy.invalidCombination")
  }
  if (push && (draft.advisoryCI || external || draft.checks.trim() || !draft.expectedTargetProtected ||
    draft.ref.trim() !== push.target_branch || draft.pipeline !== "merge_request_event")) {
    throw new InterfaceError("goalPolicy.invalidCombination")
  }
  const acceptance_policy: EngineeringGoalTermsInput["acceptance_policy"] = draft.policy === "delivery" ? {
    ...draft.deliveryIdentity, kind: "delivery", grant_id: identifier(draft.grant), project_id: identifier(draft.project),
    target_branch: identifier(draft.ref), pipeline_source: identifier(draft.pipeline),
    expected_target_protected: draft.expectedTargetProtected, extra_required_checks: lines(draft.checks, Infinity),
    ...(draft.advisoryCI ? { advisory_ci: { kind: "all_advisory" as const } } : {}),
    stand, external_decision: external, structured_review: structured,
  } : draft.policy === "git" ? {
    kind: "git", grant_id: identifier(draft.grant), project_id: identifier(draft.project), ref: identifier(draft.ref),
    pipeline_source: identifier(draft.pipeline), extra_required_checks: lines(draft.checks, Infinity),
  } : draft.policy === "research" ? { kind: "research", coverage: lines(draft.coverage, 100) } : browserPolicy(draft)
  if (acceptance_policy?.kind === "research" && !acceptance_policy.coverage.length) throw new InterfaceError("goalPolicy.requiredFields")
  const runtime_requirement = draft.runtime ? { target: identifier(draft.runtimeTarget), artifact_id: identifier(draft.artifact), source_sha: draft.sha.trim() } : null
  if (runtime_requirement && !COMMIT_SHA.test(runtime_requirement.source_sha)) throw new InterfaceError("goalPolicy.invalidSha")
  const deployment = deploymentTerms(draft.deployment)
  const operation = operationTerms(draft.operation)
  if (deployment && !deploymentPolicyAllowed(draft.policy, Boolean(original?.deployment && !original.acceptance_policy))) {
    throw new InterfaceError("goalPolicy.deploymentRequiresGit")
  }
  if (draft.phase === "operation") {
    if (!operation || deployment || runtime_requirement || acceptance_policy) throw new InterfaceError("goalPolicy.invalidCombination")
  } else if (draft.phase === "runtime" || draft.phase === "runnable") {
    if ((runtime_requirement === null) === (deployment === null) || operation) throw new InterfaceError("goalPolicy.invalidCombination")
  } else if (runtime_requirement || deployment || operation) {
    throw new InterfaceError("goalPolicy.invalidCombination")
  }
  if (acceptance_policy) {
    if (draft.phase === "research") {
      if (acceptance_policy.kind !== "research" && acceptance_policy.kind !== "browser") throw new InterfaceError("goalPolicy.invalidCombination")
      if (acceptance_policy.kind === "browser" && (
        !targets.some(target => target.startsWith("workspace:")) || !draft.effects.includes("read") ||
        (acceptance_policy.allow_mutations && !draft.effects.includes("write")))) throw new InterfaceError("goalPolicy.invalidCombination")
    } else if (acceptance_policy.kind === "delivery") {
      if (draft.phase !== "source" || !/^[1-9][0-9]*$/.test(acceptance_policy.project_id) ||
        !targets.includes(`grant:${acceptance_policy.grant_id}`) || !draft.effects.includes("read")) throw new InterfaceError("goalPolicy.invalidCombination")
    } else if (acceptance_policy.kind === "git") {
      if (!/^[1-9][0-9]*$/.test(acceptance_policy.project_id) ||
        !targets.includes(`grant:${acceptance_policy.grant_id}`) || !draft.effects.includes("read")) throw new InterfaceError("goalPolicy.invalidCombination")
    } else {
      throw new InterfaceError("goalPolicy.invalidCombination")
    }
  }
  if (draft.deliverableConflicts.length) throw new InterfaceError("goalPolicy.deliverableConflicts")
  const deliverableCodes = draft.deliverables.map(item => item.code || item.kind)
  if (deliverableCodes.length > MAX_DELIVERABLES || new Set(deliverableCodes).size !== deliverableCodes.length) throw new InterfaceError("goalPolicy.invalidDeliverables")
  const allowedKinds = new Set(PHASE_DELIVERABLE_KINDS[draft.phase])
  const presentKinds = new Set(draft.deliverables.map(item => item.kind))
  if (draft.deliverables.some(item => !allowedKinds.has(item.kind)) ||
    (draft.deliverables.length > 0 && PHASE_DELIVERABLES[draft.phase].some(kind => !presentKinds.has(kind)))) {
    throw new InterfaceError("goalPolicy.invalidDeliverables")
  }
  return {
    version: 1, allowed_targets: targets, allowed_effects: draft.effects, deadline,
    acceptance_phase: draft.phase, acceptance_policy, runtime_requirement, deployment, operation,
    required_deliverables: draft.deliverables,
  }
}
