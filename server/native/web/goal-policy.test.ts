import assert from "node:assert/strict"
import test from "node:test"
import { equal } from "./draft-rebase.ts"
import type { EngineeringGoalTermsOutput } from "./generated/api"
import {
  applyPolicy, canRemoveResult, goalPolicyDraft, goalPolicyTerms, mergeGoalPolicy, mergeGoalText, parseGeneration, phaseAllowed, policyAllowed,
  seededBrowserArtifacts, selectPhase, selectTargetRequirement, storedGoalTerms, targetRequirementKind, targetRequirementOptions,
  type GoalPolicyDraft,
} from "./goal-policy.ts"

const now = Date.parse("2026-01-01T00:00:00Z")
const git: EngineeringGoalTermsOutput = {
  version: 1, allowed_targets: ["workspace:session", "grant:git"], allowed_effects: ["read", "publish"],
  deadline: "2030-01-01T00:00:00Z", acceptance_phase: "runtime",
  acceptance_policy: { kind: "git", grant_id: "git", project_id: "42", ref: "main", pipeline_source: "push", extra_required_checks: ["test"] },
  runtime_requirement: { target: "staging", artifact_id: "artifact", source_sha: "a".repeat(40) },
  deployment: null, operation: null,
  required_deliverables: [
    { kind: "source_commit", code: "source_commit" }, { kind: "artifact", code: "artifact" },
    { kind: "target_observation", code: "target_observation" }, { kind: "report", code: "release-notes" },
  ],
}

test("saved git and runtime terms survive an unrelated edit", () => {
  assert.deepEqual(goalPolicyTerms(goalPolicyDraft(git), now), git)
})

type DeliveryPolicy = Extract<NonNullable<EngineeringGoalTermsOutput["acceptance_policy"]>, { kind: "delivery" }>
const deliveryPolicy: DeliveryPolicy = {
  kind: "delivery", grant_id: "git", project_id: "42", target_branch: "main",
  pipeline_source: "merge_request_event", expected_target_protected: true,
  extra_required_checks: ["test", "review"], stand: null, external_decision: null, structured_review: null,
}

const delivery: EngineeringGoalTermsOutput & { acceptance_policy: DeliveryPolicy } = {
  version: 1, allowed_targets: ["workspace:session", "grant:git"], allowed_effects: ["read"],
  deadline: null, acceptance_phase: "source",
  acceptance_policy: deliveryPolicy,
  runtime_requirement: null, deployment: null, operation: null,
  required_deliverables: [
    { kind: "source_commit", code: "source_commit" }, { kind: "report", code: "release-notes" },
  ],
}

test("saved delivery terms keep the delivery kind and every owner field", () => {
  const draft = goalPolicyDraft(delivery)
  assert.equal(draft.policy, "delivery")
  assert.equal(draft.expectedTargetProtected, true)
  assert.deepEqual(goalPolicyTerms(draft, now), delivery)
})

test("advisory CI needs explicit delivery consent and cannot transfer to another policy", () => {
  const terms = { ...delivery, acceptance_policy: { ...deliveryPolicy, advisory_ci: { kind: "all_advisory" as const } } }
  const draft = goalPolicyDraft(terms)
  assert.equal(draft.advisoryCI, true)
  assert.deepEqual(goalPolicyTerms(draft, now), terms)
  assert.deepEqual(goalPolicyTerms({ ...draft, advisoryCI: false }, now), delivery)
  assert.throws(() => goalPolicyTerms({ ...draft, pipeline: "push" }, now))
  assert.equal(applyPolicy(draft, "git").advisoryCI, false)
})

test("editing delivery terms never promotes tracker Review to automatic completion", () => {
  const policy: DeliveryPolicy = { ...deliveryPolicy, tracker_completion_stage: "review" }
  const terms = { ...delivery, acceptance_policy: policy }
  const draft = goalPolicyDraft(terms)
  assert.deepEqual(goalPolicyTerms({ ...draft, targets: "grant:git" }, now, terms)?.acceptance_policy, policy)
  assert.throws(() => goalPolicyTerms({ ...draft, pipeline: "push" }, now, terms))
  assert.throws(() => goalPolicyTerms({
    ...draft, verifyStand: true, standGrant: "git", standResultSha: "a".repeat(64),
  }, now, terms))
})

test("editing delivery terms preserves sealed push CI without moving checks across merge", () => {
  const policy: DeliveryPolicy = {
    ...deliveryPolicy, extra_required_checks: [],
    default_branch_push: {
      kind: "default_branch_push", target_branch: "main", base_sha: "b".repeat(40),
      ci_config_path: ".gitlab-ci.yml", ci_config_digest: "a".repeat(64),
    },
  }
  const terms = { ...delivery, acceptance_policy: policy }
  const draft = goalPolicyDraft(terms)
  assert.deepEqual(goalPolicyTerms({ ...draft, targets: "grant:git" }, now, terms)?.acceptance_policy, policy)
  for (const edit of [{ ref: "other" }, { advisoryCI: true }, { checks: "lint" }, { expectedTargetProtected: false }]) {
    assert.throws(() => goalPolicyTerms({ ...draft, ...edit }, now, terms))
  }
})

test("an explicitly unprotected delivery target survives the round trip", () => {
  const unprotected = {
    ...delivery,
    acceptance_policy: { ...delivery.acceptance_policy!, expected_target_protected: false },
  }
  const draft = goalPolicyDraft(unprotected)
  assert.equal(draft.expectedTargetProtected, false)
  assert.deepEqual(goalPolicyTerms(draft, now), unprotected)
})

test("an external human decision round-trips its marker and approvers", () => {
  const external_decision = {
    kind: "gitlab_review" as const, marker: "review-decision",
    approvers: [{ user_id: 7, username: "reviewer" }, { user_id: 9, username: "lead" }],
  }
  const terms = {
    ...delivery,
    acceptance_policy: { ...delivery.acceptance_policy!, external_decision },
  }
  const draft = goalPolicyDraft(terms)
  assert.equal(draft.externalDecision, true)
  assert.equal(draft.externalMarker, "review-decision")
  assert.equal(draft.externalApprovers, "7 reviewer\n9 lead")
  assert.deepEqual(goalPolicyTerms(draft, now), terms)
})

test("structured review opt-in round-trips and requires the human decision", () => {
  const external_decision = {
    kind: "gitlab_review" as const, marker: "review-decision",
    approvers: [{ user_id: 7, username: "reviewer" }],
  }
  const terms = {
    ...delivery,
    acceptance_policy: {
      ...delivery.acceptance_policy!, external_decision,
      structured_review: { kind: "technical_product" as const },
    },
  }
  const draft = goalPolicyDraft(terms)
  assert.equal(draft.structuredReview, true)
  assert.deepEqual(goalPolicyTerms(draft, now), terms)
  assert.throws(() => goalPolicyTerms({ ...draft, externalDecision: false, structuredReview: true }, now))
  const without = goalPolicyTerms({ ...draft, structuredReview: false }, now)?.acceptance_policy
  assert.equal(without?.kind === "delivery" ? without.structured_review : undefined, null)
})

test("external decision rejects bad approvers, markers and a stand combination", () => {
  const draft = {
    ...goalPolicyDraft({
      ...delivery,
      acceptance_policy: {
        ...delivery.acceptance_policy!, external_decision: {
          kind: "gitlab_review" as const, marker: "review-decision",
          approvers: [{ user_id: 7, username: "reviewer" }],
        },
      },
    }),
  }
  assert.throws(() => goalPolicyTerms({ ...draft, externalApprovers: "seven reviewer" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, externalApprovers: "7 reviewer\n7 second" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, externalApprovers: "" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, externalMarker: "bad marker" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, targets: `${draft.targets}\ngrant:stand`, verifyStand: true, standGrant: "stand", standResultSha: "a".repeat(64) }, now))
})

test("the optional stand survives an edit without adding deploy authority", () => {
  const stand = { grant_id: "stand-api", result_sha256: "a".repeat(64) }
  const terms = {
    ...delivery,
    allowed_targets: [...delivery.allowed_targets, "grant:stand-api"],
    acceptance_policy: { ...delivery.acceptance_policy!, stand },
  }
  const draft = goalPolicyDraft(terms)
  assert.equal(draft.verifyStand, true)
  assert.deepEqual(goalPolicyTerms(draft, now), terms)
  assert.deepEqual(goalPolicyTerms({ ...draft, verifyStand: false }, now)?.acceptance_policy, delivery.acceptance_policy)
  assert.throws(() => goalPolicyTerms({ ...draft, standResultSha: "unknown" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, standGrant: "not-selected" }, now))
})

test("delivery rejects phases, projects, grants, effects, checks and runtime evidence outside its bounds", () => {
  const draft = goalPolicyDraft(delivery)
  assert.throws(() => goalPolicyTerms({ ...draft, phase: "runtime" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, project: "not-numeric" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, targets: "workspace:session" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, effects: ["publish"] }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, checks: "test\ntest" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, ref: "" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, pipeline: "" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, grant: "" }, now))
  assert.throws(() => goalPolicyTerms({
    ...draft, runtime: true, runtimeTarget: "staging", artifact: "artifact", sha: "a".repeat(40),
  }, now))
})

const deployment: EngineeringGoalTermsOutput = {
  version: 1, allowed_targets: ["workspace:session"], allowed_effects: ["read", "deploy"],
  deadline: null, acceptance_phase: "runtime", acceptance_policy: null,
  runtime_requirement: null,
  deployment: {
    kind: "deployment", target: "staging", source_sha: "b".repeat(40),
    manifest_digest: "c".repeat(64), artifact_digest: "d".repeat(64),
    minimum_generation: 1, data_preservation: true, recovery_outcome: "rollback_ready",
  },
  operation: null,
  required_deliverables: [
    { kind: "source_commit", code: "source_commit" }, { kind: "artifact", code: "artifact" },
    { kind: "target_observation", code: "target_observation" }, { kind: "report", code: "release-notes" },
  ],
}

const operation: EngineeringGoalTermsOutput = {
  version: 1, allowed_targets: ["workspace:session"], allowed_effects: ["read", "deploy"],
  deadline: null, acceptance_phase: "operation", acceptance_policy: null,
  runtime_requirement: null, deployment: null,
  operation: {
    kind: "operation", resource: "production/api", intent_digest: "e".repeat(64),
    observed_state_digest: "f".repeat(64),
  },
  required_deliverables: [
    { kind: "target_observation", code: "target_observation" }, { kind: "report", code: "release-notes" },
  ],
}

test("unchanged deployment terms survive an objective or budget edit", () => {
  assert.deepEqual(goalPolicyTerms(goalPolicyDraft(deployment), now, deployment), deployment)
})

const runtimeGitDeployment: EngineeringGoalTermsOutput = {
  ...deployment,
  allowed_targets: ["workspace:session", "grant:git"],
  allowed_effects: ["read", "deploy"],
  acceptance_policy: {
    kind: "git", grant_id: "git", project_id: "42", ref: "main",
    pipeline_source: "push", extra_required_checks: ["test"],
  },
}

test("unchanged runtime Git deployment terms are sent as the exact received object", () => {
  const draft = goalPolicyDraft(runtimeGitDeployment)
  assert.equal(goalPolicyTerms(draft, now, runtimeGitDeployment), runtimeGitDeployment)
  assert.deepEqual(draft.deliverables, runtimeGitDeployment.required_deliverables)
})

test("extending the deadline of a preserved runtime Git deployment changes only the deadline", () => {
  const draft = goalPolicyDraft(runtimeGitDeployment)
  const terms = goalPolicyTerms({ ...draft, deadline: "2030-01-01T12:00:00Z" }, now, runtimeGitDeployment)
  assert.equal(terms?.deadline, "2030-01-01T12:00:00Z")
  assert.deepEqual(terms?.deployment, runtimeGitDeployment.deployment)
  assert.deepEqual(terms?.acceptance_policy, runtimeGitDeployment.acceptance_policy)
  assert.deepEqual(terms?.runtime_requirement, runtimeGitDeployment.runtime_requirement)
  assert.deepEqual(terms?.required_deliverables, runtimeGitDeployment.required_deliverables)
  assert.deepEqual(terms?.allowed_effects, runtimeGitDeployment.allowed_effects)
  assert.deepEqual(terms?.allowed_targets, runtimeGitDeployment.allowed_targets)
})

test("an explicit deployment target field edit is validated and submitted", () => {
  const draft = goalPolicyDraft(deployment)
  const edited = goalPolicyTerms({
    ...draft,
    deployment: { ...draft.deployment!, target: "production", minimum_generation: "2", recovery_outcome: "restore_verified" },
  }, now, deployment)
  assert.deepEqual(edited?.deployment, {
    ...deployment.deployment, target: "production", minimum_generation: 2, recovery_outcome: "restore_verified",
  })
  assert.deepEqual(edited?.required_deliverables, deployment.required_deliverables)
  assert.throws(() => goalPolicyTerms({ ...draft, deployment: { ...draft.deployment!, manifest_digest: "short" } }, now, deployment))
  assert.throws(() => goalPolicyTerms({ ...draft, deployment: { ...draft.deployment!, artifact_digest: "e".repeat(63) } }, now, deployment))
  assert.throws(() => goalPolicyTerms({ ...draft, deployment: { ...draft.deployment!, source_sha: "b".repeat(41) } }, now, deployment))
  assert.throws(() => goalPolicyTerms({ ...draft, deployment: { ...draft.deployment!, minimum_generation: "-1" } }, now, deployment))
  assert.throws(() => goalPolicyTerms({ ...draft, deployment: { ...draft.deployment!, target: "staging" }, runtime: true, runtimeTarget: "staging", artifact: "artifact", sha: "a".repeat(40) }, now, deployment))
})

test("a deployment target cannot be carried outside runtime or runnable", () => {
  const draft = goalPolicyDraft(deployment)
  assert.throws(() => goalPolicyTerms({ ...draft, phase: "source" }, now, deployment))
  assert.throws(() => goalPolicyTerms({ ...draft, phase: "operation" }, now, deployment))
  const runnable = goalPolicyTerms(selectPhase(draft, "runnable"), now, deployment)
  assert.equal(runnable?.acceptance_phase, "runnable")
  assert.deepEqual(runnable?.deployment, deployment.deployment)
  assert.ok(runnable?.required_deliverables?.some(item => item.kind === "runnable"))
})

test("unchanged operation terms survive an objective or budget edit", () => {
  assert.deepEqual(goalPolicyTerms(goalPolicyDraft(operation), now), operation)
})

test("extending the deadline of a preserved operation changes only the deadline", () => {
  const original = { ...operation, deadline: "2026-02-01T00:00:00Z" }
  const draft = goalPolicyDraft(original)
  const terms = goalPolicyTerms({ ...draft, deadline: "2030-01-01T12:00:00Z" }, now, original)
  assert.equal(terms?.deadline, "2030-01-01T12:00:00Z")
  assert.deepEqual(terms?.operation, original.operation)
  assert.deepEqual(terms?.required_deliverables, original.required_deliverables)
  assert.deepEqual(terms?.allowed_effects, original.allowed_effects)
})

test("an explicit operation target field edit is validated and submitted", () => {
  const draft = goalPolicyDraft(operation)
  const edited = goalPolicyTerms({
    ...draft, operation: { ...draft.operation!, resource: "production/db", intent_digest: "a".repeat(64) },
  }, now, operation)
  assert.deepEqual(edited?.operation, { ...operation.operation, resource: "production/db", intent_digest: "a".repeat(64) })
  assert.throws(() => goalPolicyTerms({ ...draft, operation: { ...draft.operation!, intent_digest: "short" } }, now, operation))
  assert.throws(() => goalPolicyTerms({ ...draft, operation: { ...draft.operation!, observed_state_digest: "f".repeat(63) } }, now, operation))
  assert.throws(() => goalPolicyTerms({ ...draft, operation: { ...draft.operation!, resource: " " } }, now, operation))
})

test("an operation cannot silently drop its requirement or carry a Git policy", () => {
  const draft = goalPolicyDraft(operation)
  assert.throws(() => goalPolicyTerms({ ...draft, operation: null }, now, operation))
  assert.throws(() => goalPolicyTerms({ ...draft, policy: "git" }, now, operation))
  assert.throws(() => goalPolicyTerms({ ...draft, runtime: true, runtimeTarget: "staging", artifact: "artifact", sha: "a".repeat(40) }, now, operation))
})

test("editing only the deadline keeps policy fields the editor does not represent", () => {
  const pinned = {
    ...delivery,
    acceptance_policy: {
      ...delivery.acceptance_policy!, sonar_project: "example:app",
      pinned_candidate: { iid: 4, mr_id: 40, sha: "a".repeat(40), pipeline_id: 400 },
    },
  }
  const draft = goalPolicyDraft(pinned)
  const terms = goalPolicyTerms({ ...draft, deadline: "2030-01-01T12:00:00Z" }, now, pinned)
  assert.equal(terms?.deadline, "2030-01-01T12:00:00Z")
  assert.deepEqual(terms?.acceptance_policy, pinned.acceptance_policy)
  assert.deepEqual(terms?.required_deliverables, pinned.required_deliverables)

  const updated = { ...delivery, acceptance_policy: git.acceptance_policy }
  const local = { ...draft, checks: "review\nlint" }
  const result = mergeGoalPolicy(draft, local, goalPolicyDraft(updated))
  assert.deepEqual(result.conflicts.map(c => c.path), ["policy"])
  assert.deepEqual(goalPolicyTerms(result.draft, now, updated)?.acceptance_policy, {
    ...pinned.acceptance_policy, extra_required_checks: ["review", "lint"],
  })
})

test("research policy and allowances are submitted as structured terms", () => {
  const draft = { ...goalPolicyDraft(null), enabled: true, targets: "workspace:session\ngrant:search", effects: ["read"] as const,
    phase: "research" as const, policy: "research" as const, coverage: "sources\nfindings" }
  const terms = goalPolicyTerms({ ...draft, effects: [...draft.effects] }, now)
  assert.deepEqual(terms?.acceptance_policy, { kind: "research", coverage: ["sources", "findings"] })
  assert.deepEqual(terms?.allowed_targets, ["workspace:session", "grant:search"])
  assert.deepEqual(terms?.allowed_effects, ["read"])
})

const browser: EngineeringGoalTermsOutput = {
  version: 1, allowed_targets: ["workspace:session"], allowed_effects: ["read", "write"],
  deadline: null, acceptance_phase: "research",
  acceptance_policy: {
    kind: "browser", target_url: "https://example.com/app", allowed_origins: ["https://example.com"],
    scenario: "Open the app and confirm the dashboard.",
    assertions: [
      { kind: "url", expected: "https://example.com/app" },
      { kind: "text", expected: "Dashboard" },
    ],
    actor_ref: "owner", viewport: { width: 390, height: 844 },
    allow_mutations: true, deadline_seconds: 300,
    artifacts: [
      { name: "screenshot.png", media_type: "image/png", min_bytes: 1 },
      { name: "trace.zip", media_type: "application/zip", min_bytes: 1024 },
    ],
  },
  runtime_requirement: null, deployment: null, operation: null,
  required_deliverables: [{ kind: "report", code: "report" }],
}

test("saved browser terms survive an unrelated edit", () => {
  assert.deepEqual(goalPolicyTerms(goalPolicyDraft(browser), now), browser)
})

test("an explicit empty browser artifact list survives the round trip", () => {
  const empty = {
    ...browser,
    acceptance_policy: { ...browser.acceptance_policy!, artifacts: [] },
  }
  assert.deepEqual(goalPolicyTerms(goalPolicyDraft(empty), now), empty)
})

test("browser actor reference and custom artifacts are authored and validated", () => {
  const draft = goalPolicyDraft(browser)
  assert.deepEqual(goalPolicyTerms(draft, now), browser)
  assert.throws(() => goalPolicyTerms({ ...draft, browserActorRef: "x".repeat(513) }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserActorRef: "two\nlines" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserArtifacts: [{ name: "Bad Name.png", media_type: "image/png", min_bytes: 1 }] }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserArtifacts: [{ name: "report.pdf", media_type: "", min_bytes: 1 }] }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserArtifacts: [{ name: "report.pdf", media_type: "application/pdf", min_bytes: 0 }] }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserArtifacts: [{ name: "report.pdf", media_type: "application/pdf", min_bytes: 20 * 1024 * 1024 + 1 }] }, now))
  assert.throws(() => goalPolicyTerms({
    ...draft,
    browserArtifacts: Array.from({ length: 17 }, (_, index) => ({ name: `file-${index}.png`, media_type: "image/png", min_bytes: 1 })),
  }, now))
})

test("browser policy requires origins, assertions, a matching target and write for page input", () => {
  const draft = goalPolicyDraft(browser)
  assert.throws(() => goalPolicyTerms({ ...draft, browserTarget: "https://other.example/app" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserOrigins: "" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserAssertions: "wrong" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserViewport: "100x900" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserDeadline: "30" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, effects: ["read"] }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, phase: "source" }, now))
  const submitted = goalPolicyTerms({ ...draft, targets: "workspace:session\ngrant:other" }, now)
  assert.equal(submitted?.acceptance_policy?.kind, "browser")
})

test("unsupported image artifacts, media/name mismatches and duplicates are rejected", () => {
  const draft = goalPolicyDraft(browser)
  const artifact = (name: string, media_type: string) => ({ name, media_type, min_bytes: 1 })
  assert.throws(() => goalPolicyTerms({ ...draft, browserArtifacts: [artifact("logo.svg", "image/svg+xml")] }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserArtifacts: [artifact("logo.avif", "image/avif")] }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, browserArtifacts: [artifact("screenshot.png", "image/jpeg")] }, now))
  assert.throws(() => goalPolicyTerms({
    ...draft,
    browserArtifacts: [artifact("same.png", "image/png"), artifact("same.png", "image/png")],
  }, now))
})

test("an existing browser policy is marked as seen so the editor does not reseed", () => {
  assert.equal(goalPolicyDraft(browser).browserPolicySeen, true)
  assert.equal(goalPolicyDraft(null).browserPolicySeen, false)
})

test("the editor seeds the canonical screenshot only for a fresh browser policy", () => {
  const fresh = goalPolicyDraft(null)
  assert.deepEqual(seededBrowserArtifacts(fresh), [{ name: "screenshot.png", media_type: "image/png", min_bytes: 1 }])
  const emptied = { ...goalPolicyDraft(browser), browserArtifacts: [] }
  assert.deepEqual(seededBrowserArtifacts(emptied), [])
  const custom = { ...fresh, browserArtifacts: [{ name: "trace.zip", media_type: "application/zip", min_bytes: 1 }] }
  assert.deepEqual(seededBrowserArtifacts(custom), [{ name: "trace.zip", media_type: "application/zip", min_bytes: 1 }])
})

test("known artifact formats are accepted and an extensionless image is rejected", () => {
  const draft = goalPolicyDraft(browser)
  const formats = [
    ["a.png", "image/png"], ["b.jpg", "image/jpeg"], ["c.jpeg", "image/jpeg"], ["d.gif", "image/gif"],
    ["e.webp", "image/webp"], ["f.zip", "application/zip"], ["g.md", "text/markdown"],
    ["h.json", "application/json"], ["i.txt", "text/plain"], ["j.csv", "text/csv"], ["k.pdf", "application/pdf"],
  ] as const
  const submitted = goalPolicyTerms({
    ...draft,
    browserArtifacts: formats.map(([name, media_type]) => ({ name, media_type, min_bytes: 1 })),
  }, now)
  assert.equal(submitted?.acceptance_policy?.kind, "browser")
  assert.deepEqual(
    submitted?.acceptance_policy?.kind === "browser"
      ? submitted.acceptance_policy.artifacts?.map(item => item.name) : null,
    formats.map(([name]) => name),
  )
  assert.throws(() => goalPolicyTerms({
    ...draft,
    browserArtifacts: [{ name: "screenshot", media_type: "image/png", min_bytes: 1 }],
  }, now))
})

function fresh(phase: GoalPolicyDraft["phase"]): GoalPolicyDraft {
  return { ...goalPolicyDraft(null), enabled: true, targets: "workspace:session", effects: ["read", "deploy"], phase }
}

test("a target requirement is selected and filled from an empty form", () => {
  const runtime = selectTargetRequirement(fresh("runtime"), "runtime")
  assert.equal(runtime.runtime, true)
  assert.equal(runtime.deployment, null)
  const runtimeTerms = goalPolicyTerms({
    ...runtime, runtimeTarget: "staging", artifact: "artifact", sha: "a".repeat(40),
  }, now)
  assert.deepEqual(runtimeTerms?.runtime_requirement, { target: "staging", artifact_id: "artifact", source_sha: "a".repeat(40) })
  assert.equal(runtimeTerms?.deployment, null)

  const deploymentDraft = {
    ...selectTargetRequirement(fresh("runnable"), "deployment"),
    policy: "git" as const, targets: "workspace:session\ngrant:git",
    grant: "git", project: "42", ref: "main", pipeline: "push",
  }
  assert.equal(deploymentDraft.runtime, false)
  assert.equal(deploymentDraft.deployment?.target, "")
  const deploymentTermsInput = goalPolicyTerms({
    ...deploymentDraft,
    deployment: {
      ...deploymentDraft.deployment!, target: "staging", source_sha: "a".repeat(40),
      manifest_digest: "b".repeat(64), artifact_digest: "c".repeat(64), minimum_generation: "3",
    },
  }, now)
  assert.equal(deploymentTermsInput?.acceptance_phase, "runnable")
  assert.equal(deploymentTermsInput?.deployment?.minimum_generation, 3)
  assert.equal(deploymentTermsInput?.acceptance_policy?.kind, "git")

  const operationDraft = selectTargetRequirement(fresh("operation"), "operation")
  assert.equal(operationDraft.operation?.resource, "")
  const operationTermsInput = goalPolicyTerms({
    ...operationDraft,
    operation: {
      ...operationDraft.operation!, resource: "db:primary",
      intent_digest: "c".repeat(64), observed_state_digest: "d".repeat(64),
    },
  }, now)
  assert.deepEqual(operationTermsInput?.operation, {
    kind: "operation", resource: "db:primary", intent_digest: "c".repeat(64), observed_state_digest: "d".repeat(64),
  })
  assert.equal(operationTermsInput?.acceptance_policy, null)
})

test("target requirement options follow the phase and only an explicit choice replaces the others", () => {
  assert.deepEqual(targetRequirementOptions("runtime"), ["runtime", "deployment"])
  assert.deepEqual(targetRequirementOptions("runnable"), ["runtime", "deployment"])
  assert.deepEqual(targetRequirementOptions("operation"), ["operation"])
  assert.deepEqual(targetRequirementOptions("source"), [])
  assert.deepEqual(targetRequirementOptions("research"), [])
  const base = { ...fresh("runtime"), deployment: { ...deployment.deployment!, minimum_generation: "1" } }
  assert.equal(targetRequirementKind(base), "deployment")
  const asRuntime = selectTargetRequirement(base, "runtime")
  assert.equal(asRuntime.runtime, true)
  assert.equal(asRuntime.deployment, null)
  const asDeployment = selectTargetRequirement(base, "deployment")
  assert.equal(asDeployment.deployment?.target, "staging")
})

test("a phase or policy change keeps existing requirements until they are explicitly removed", () => {
  const base = goalPolicyDraft(runtimeGitDeployment)
  assert.equal(targetRequirementKind(base), "deployment")
  const delivery = applyPolicy(base, "delivery")
  assert.equal(delivery.phase, "source")
  assert.deepEqual(delivery.deployment, base.deployment)
  assert.equal(policyAllowed(base, "delivery"), false)
  const operationDraft = selectTargetRequirement(fresh("operation"), "operation")
  const moved = { ...operationDraft, phase: "runtime" as const }
  assert.equal(targetRequirementKind(moved), "operation")
  assert.throws(() => goalPolicyTerms(moved, now))
})

test("only phases the selected policy can confirm are offered", () => {
  assert.equal(phaseAllowed("none", "operation"), true)
  assert.equal(phaseAllowed("git", "operation"), false)
  assert.equal(phaseAllowed("delivery", "runtime"), false)
  assert.equal(phaseAllowed("delivery", "source"), true)
  assert.equal(phaseAllowed("git", "runtime"), true)
  assert.equal(phaseAllowed("research", "runtime"), false)
  assert.equal(phaseAllowed("browser", "research"), true)
  assert.equal(phaseAllowed("research", "source"), false)
})

test("the target generation is parsed from exact digits and unsafe values are rejected, not rounded", () => {
  assert.equal(parseGeneration("0"), 0)
  assert.equal(parseGeneration("3"), 3)
  assert.equal(parseGeneration("9007199254740991"), Number.MAX_SAFE_INTEGER)
  assert.throws(() => parseGeneration("9007199254740992"))
  assert.throws(() => parseGeneration("1e3"))
  assert.throws(() => parseGeneration("01"))
  assert.throws(() => parseGeneration("-1"))
  assert.throws(() => parseGeneration("1.0"))
  assert.throws(() => parseGeneration(""))
  const draft = goalPolicyDraft(deployment)
  const erased = { ...draft, deployment: { ...draft.deployment!, minimum_generation: "" } }
  assert.throws(() => goalPolicyTerms(erased, now, deployment))
  const retyped = { ...draft, deployment: { ...draft.deployment!, minimum_generation: "2" } }
  assert.equal(goalPolicyTerms(retyped, now, deployment)?.deployment?.minimum_generation, 2)
})

test("a deadline keeps its exact text on a budget or target edit", () => {
  const precise = { ...deployment, deadline: "2036-05-04T03:02:01.987+03:00" }
  assert.equal(goalPolicyTerms(goalPolicyDraft(precise), now, precise), precise)
  const draft = goalPolicyDraft(precise)
  const edited = goalPolicyTerms({
    ...draft, deployment: { ...draft.deployment!, target: "production" },
  }, now, precise)
  assert.equal(edited?.deadline, "2036-05-04T03:02:01.987+03:00")
})

test("a 409 retry carries only my edits onto the current goal in both directions", () => {
  const base = goalPolicyDraft(deployment)
  const deadlineMine = { ...base, deadline: "2031-01-01T00:00:00Z" }
  const targetTheirs = { ...base, deployment: { ...base.deployment!, target: "production" } }
  const first = mergeGoalPolicy(base, deadlineMine, targetTheirs)
  assert.deepEqual(first.conflicts, [])
  assert.equal(first.draft.deadline, "2031-01-01T00:00:00Z")
  assert.equal(first.draft.deployment?.target, "production")

  const targetMine = { ...base, deployment: { ...base.deployment!, target: "production" } }
  const deadlineTheirs = { ...base, deadline: "2032-02-02T00:00:00Z" }
  const second = mergeGoalPolicy(base, targetMine, deadlineTheirs)
  assert.deepEqual(second.conflicts, [])
  assert.equal(second.draft.deadline, "2032-02-02T00:00:00Z")
  assert.equal(second.draft.deployment?.target, "production")
})

test("a field changed differently on both sides needs an explicit choice", () => {
  const base = goalPolicyDraft(deployment)
  const mine = { ...base, deployment: { ...base.deployment!, target: "production" } }
  const theirs = { ...base, deployment: { ...base.deployment!, target: "candidate" } }
  const merged = mergeGoalPolicy(base, mine, theirs)
  assert.deepEqual(merged.conflicts, [{ path: "deployment.target", local: "production", saved: "candidate" }])
  assert.equal(merged.draft.deployment?.target, "production")
})

test("objective and budget merge only the changed side", () => {
  const base = { objective: "ship", budget: "100" }
  const merged = mergeGoalText(base, { objective: "ship better", budget: "100" }, { objective: "ship", budget: "200" })
  assert.deepEqual(merged.conflicts, [])
  assert.deepEqual(merged.draft, { objective: "ship better", budget: "200" })
  const conflict = mergeGoalText(base, { objective: "a", budget: "100" }, { objective: "b", budget: "100" })
  assert.deepEqual(conflict.conflicts, [{ path: "objective", local: "a", saved: "b" }])
  assert.equal(conflict.draft.objective, "a")
})

test("a phase change adds required results and holds forbidden ones for explicit removal", () => {
  const runtime = goalPolicyDraft(deployment)
  const runnable = selectPhase(runtime, "runnable")
  assert.ok(runnable.deliverables.some(item => item.kind === "runnable"))
  assert.deepEqual(runnable.deliverableConflicts, [])
  const runnableTerms = goalPolicyTerms(runnable, now, deployment)
  assert.equal(runnableTerms?.acceptance_phase, "runnable")
  assert.ok(runnableTerms?.required_deliverables?.some(item => item.kind === "runnable"))

  const operation = selectPhase(runtime, "operation")
  assert.deepEqual(operation.deliverableConflicts.map(item => item.kind).sort(), ["artifact", "source_commit"])
  assert.ok(operation.deliverables.some(item => item.kind === "target_observation"))
  assert.throws(() => goalPolicyTerms(operation, now, deployment))
  const resolved = {
    ...selectTargetRequirement(operation, "operation"), deliverableConflicts: [],
    operation: {
      kind: "operation" as const, resource: "db:primary",
      intent_digest: "c".repeat(64), observed_state_digest: "d".repeat(64),
    },
  }
  const operationTerms = goalPolicyTerms(resolved, now, deployment)
  assert.equal(operationTerms?.acceptance_phase, "operation")
  assert.deepEqual(operationTerms?.required_deliverables?.map(item => item.kind), ["target_observation", "report"])
})

test("a phase change keeps compatible custom codes and adds the required kind", () => {
  const draft = {
    ...goalPolicyDraft(deployment),
    deliverables: [
      { kind: "source_commit" as const, code: "commit" },
      { kind: "artifact" as const, code: "bundle" },
      { kind: "target_observation" as const, code: "observed" },
    ],
  }
  const runnable = selectPhase(draft, "runnable")
  assert.ok(runnable.deliverables.some(item => item.code === "commit"))
  assert.ok(runnable.deliverables.some(item => item.code === "bundle"))
  assert.ok(runnable.deliverables.some(item => item.kind === "runnable" && item.code === "runnable"))
})

test("a new deployment needs an explicit Git policy while an existing one keeps its policy", () => {
  const none = selectTargetRequirement(fresh("runtime"), "deployment")
  const filled = {
    ...none,
    deployment: {
      ...none.deployment!, target: "staging", source_sha: "a".repeat(40),
      manifest_digest: "b".repeat(64), artifact_digest: "c".repeat(64), minimum_generation: "1",
    },
  }
  assert.throws(() => goalPolicyTerms(filled, now))
  const git = {
    ...filled, policy: "git" as const, targets: "workspace:session\ngrant:git",
    grant: "git", project: "42", ref: "main", pipeline: "push",
  }
  assert.equal(goalPolicyTerms(git, now)?.acceptance_policy?.kind, "git")
  const existing = { ...goalPolicyDraft(deployment), deadline: "2031-01-01T00:00:00Z" }
  assert.equal(goalPolicyTerms(existing, now, deployment)?.deadline, "2031-01-01T00:00:00Z")
})

test("a stored generation outside the safe integer range is refused even unchanged", () => {
  const unsafe = {
    ...deployment,
    deployment: { ...deployment.deployment!, minimum_generation: Number.MAX_SAFE_INTEGER + 1 },
  }
  assert.throws(() => storedGoalTerms(unsafe))
  assert.throws(() => goalPolicyTerms(goalPolicyDraft(unsafe), now, unsafe))
  assert.throws(() => goalPolicyTerms({ ...goalPolicyDraft(unsafe), deadline: "2031-01-01T00:00:00Z" }, now, unsafe))
  const draft = goalPolicyDraft(unsafe)
  assert.equal(draft.deployment?.minimum_generation, "")
  const replacement = goalPolicyTerms({ ...draft, deadline: "2031-01-01T00:00:00Z",
    deployment: { ...draft.deployment!, minimum_generation: "2" } }, now, unsafe)
  assert.equal(storedGoalTerms(unsafe, replacement)?.deployment?.minimum_generation, 2)
  const safe = {
    ...deployment,
    deployment: { ...deployment.deployment!, minimum_generation: Number.MAX_SAFE_INTEGER },
  }
  assert.equal(goalPolicyTerms(goalPolicyDraft(safe), now, safe), safe)
  assert.equal(storedGoalTerms(safe), safe)
})

test("replacing a policy conflicts with a new mandatory check, not with a revised deadline", () => {
  const base = goalPolicyDraft(runtimeGitDeployment)
  const local = { ...goalPolicyDraft(operation), targets: base.targets, effects: base.effects }
  const saved = { ...base, checks: "test\nlint", deadline: "2031-02-02T00:00:00Z" }
  for (const [left, right] of [[local, saved], [saved, local]] as const) {
    const result = mergeGoalPolicy(base, left, right)
    assert.deepEqual(result.conflicts.map(c => c.path), ["conditions"])
    assert.equal(result.draft.deadline, saved.deadline)
    assert.equal(result.draft.policy, left.policy)
    assert.equal(result.draft.checks, left.checks)
    assert.ok(equal(result.draft, { ...left, deadline: saved.deadline }))
  }
  const carried = mergeGoalPolicy(base, local, { ...base, deadline: saved.deadline })
  assert.deepEqual(carried.conflicts, [])
  assert.deepEqual(carried.draft, { ...local, deadline: saved.deadline })
})

test("a policy change does not rewind independent changes to the allowed scope", () => {
  const base = goalPolicyDraft(runtimeGitDeployment)
  const saved = { ...base, effects: ["read" as const], targets: "grant:git" }
  const local = selectPhase(base, "runnable")
  const result = mergeGoalPolicy(base, local, saved)
  assert.deepEqual(result.conflicts, [])
  assert.deepEqual(result.draft, { ...local, targets: saved.targets, effects: saved.effects })
  assert.throws(() => goalPolicyTerms({ ...base, enabled: false }, now, runtimeGitDeployment))
})

test("a compatible phase change keeps the latest target, even on an earlier refresh", () => {
  const base = goalPolicyDraft(runtimeGitDeployment)
  const phase = selectPhase(base, "runnable")
  const target = { ...base, deployment: { ...base.deployment!, target: "approved" } }
  for (const [left, right] of [[phase, target], [target, phase]]) {
    const result = mergeGoalPolicy(base, left, right)
    assert.deepEqual(result.conflicts, [])
    assert.deepEqual(result.draft, { ...phase, deployment: target.deployment })
  }
  const runtime = selectTargetRequirement(base, "runtime")
  const checks = { ...base, checks: "build\nlint" }
  assert.deepEqual(mergeGoalPolicy(base, runtime, checks), { draft: { ...runtime, checks: checks.checks }, conflicts: [] })
  assert.deepEqual(mergeGoalPolicy(base, runtime, target).conflicts.map(c => c.path), ["requirement"])
})

test("a full result list can make room without losing any required kind", () => {
  const terms = { ...runtimeGitDeployment, required_deliverables: [
    ...runtimeGitDeployment.required_deliverables,
    ...Array.from({ length: 12 }, (_, i) => ({ kind: "report" as const, code: `part-${i}` })),
  ] }
  const draft = selectPhase(goalPolicyDraft(terms), "runnable")
  assert.equal(draft.deliverables.length, 17)
  assert.throws(() => goalPolicyTerms(draft, now, terms))
  assert.equal(canRemoveResult(draft, "artifact"), false)
  assert.equal(canRemoveResult(draft, "runnable"), false)
  assert.equal(canRemoveResult(draft, "report"), true)
  const deliverables = draft.deliverables.filter(item => item.code !== "part-7")
  assert.deepEqual(goalPolicyTerms({ ...draft, deliverables }, now, terms)?.required_deliverables, deliverables)
})

test("an existing goal cannot drop Git from a deployment or add a new one without Git", () => {
  const noGit = applyPolicy(goalPolicyDraft(runtimeGitDeployment), "none")
  assert.throws(() => goalPolicyTerms(noGit, now, runtimeGitDeployment))
  assert.throws(() => goalPolicyTerms(goalPolicyDraft(deployment), now, git))
})

test("a new deployment and concurrently removed Git require a choice before retry", () => {
  const base = goalPolicyDraft(git)
  const local = selectPhase({ ...selectTargetRequirement(base, "deployment"), deployment: goalPolicyDraft(deployment).deployment }, "runnable")
  const saved = applyPolicy(base, "none")
  for (const [left, right] of [[local, saved], [saved, local]]) {
    const result = mergeGoalPolicy(base, left, right)
    assert.deepEqual(result.conflicts.map(c => c.path), ["conditions"])
    assert.deepEqual(result.draft, left)
    assert.ok(goalPolicyTerms(result.draft, now, git))
  }
})

test("the phase allocates a free result code without changing an existing code", () => {
  const original = { ...runtimeGitDeployment, required_deliverables: deployment.required_deliverables.map(item =>
    item.kind === "artifact" ? { ...item, code: "runnable" } : item.kind === "report" ? { ...item, code: "runnable-2" } : item) }
  const changed = selectPhase(goalPolicyDraft(original), "runnable")
  const submitted = goalPolicyTerms(changed, now, original)
  assert.deepEqual(submitted?.required_deliverables, [...original.required_deliverables, { kind: "runnable", code: "runnable-3" }])
})

test("rejects invalid targets, duplicate coverage, expired deadlines and malformed SHA", () => {
  const draft = goalPolicyDraft(git)
  assert.throws(() => goalPolicyTerms({ ...draft, targets: "workspace:bad target" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, policy: "research", coverage: "same\nsame" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, deadline: "2025-01-01T00:00:00Z" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, sha: "not-a-sha" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, phase: "source" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, effects: ["publish"] }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, targets: "workspace:session" }, now))
  assert.throws(() => goalPolicyTerms({ ...draft, project: "not-numeric" }, now))
  assert.equal(goalPolicyTerms(goalPolicyDraft(null), now), null)
})
