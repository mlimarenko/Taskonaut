import assert from "node:assert/strict"
import test from "node:test"
import type { EngineeringGoalTermsOutput } from "./generated/api"
import { goalPolicyDraft, goalPolicyTerms, seededBrowserArtifacts } from "./goal-policy.ts"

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
  assert.deepEqual(goalPolicyTerms(goalPolicyDraft(deployment), now), deployment)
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

test("editing a preserved runtime Git deployment form is blocked before submission", () => {
  const draft = goalPolicyDraft(runtimeGitDeployment)
  assert.throws(() => goalPolicyTerms({ ...draft, deadline: "2030-01-01T12:00:00Z" }, now, runtimeGitDeployment))
})

test("unchanged operation terms survive an objective or budget edit", () => {
  assert.deepEqual(goalPolicyTerms(goalPolicyDraft(operation), now), operation)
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
