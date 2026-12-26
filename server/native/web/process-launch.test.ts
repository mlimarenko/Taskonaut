import { strict as assert } from "node:assert"
import { test } from "node:test"
import {
  activeProcessConnections, applyStarter, canSubmitConversationInput, conversationProcessState, homeSubmission, isLaunchBlockerError, launchBlocker, launchBlockerError,
  messageLaunchFields, parseLaunchParameters, processConnectionsReady, processStarters,
} from "./process-launch-state"
import type { GraphParameterOutput, GraphPinnedRevision } from "./generated/api"
import { visibleGraphReference } from "./agent-graph-selection-state"
import { localizedError, setLocale } from "./i18n"
import { goalPolicyDraft, goalPolicyTerms } from "./goal-policy"

const declarations: GraphParameterOutput[] = [
  { key: "count", label: "Count", type: "integer", required: true, default: null, choices: [1, 2] },
  { key: "enabled", label: "Enabled", type: "boolean", required: false, default: false, choices: [] },
]

test("launch sends only declared, valid typed values", () => {
  assert.deepEqual(parseLaunchParameters(declarations, { count: "2", enabled: "false", stale: "secret" }),
    { valid: true, values: { count: 2, enabled: false }, issues: [] })
  assert.equal(parseLaunchParameters(declarations, {}).valid, false)
  assert.equal(parseLaunchParameters(declarations, { count: "3" }).valid, false)
  assert.equal(parseLaunchParameters(declarations, { count: "1.5" }).valid, false)
  assert.equal(parseLaunchParameters(declarations, { count: "1", enabled: "invalid" }).valid, false)
  const text: GraphParameterOutput = { key: "text", label: "Text", type: "string", required: true, default: null, choices: [""] }
  assert.deepEqual(parseLaunchParameters([text], { text: "" }), { valid: true, values: { text: "" }, issues: [] })
  assert.equal(parseLaunchParameters([{ ...text, choices: [] }], { text: " " }).valid, false)
  assert.equal(parseLaunchParameters([{ ...text, choices: [" "] }], { text: " " }).valid, true)
  assert.equal(parseLaunchParameters([{ ...text, required: false, choices: [] }], { text: "" }).valid, true)
  assert.equal(parseLaunchParameters([{ ...text, key: "constructor", choices: [] }], {}).valid, false)
  for (const fallback of [false, 0, ""] as const) {
    assert.equal(parseLaunchParameters([{ ...text, default: fallback }], {}).valid, true)
  }
})

test("optional issue leaves declared connections active; an issue restricts to its grant", () => {
  const rows = [{ id: "yt", kind: "youtrack" }, { id: "git", kind: "gitlab" }, { id: "sonar", kind: "sonar" }]
  const issue = { grant_id: "yt", issue_id: "APP-1" }
  assert.deepEqual(activeProcessConnections(rows, undefined, true), [rows[1], rows[2]])
  assert.deepEqual(activeProcessConnections(rows, undefined, false), rows)
  assert.deepEqual(activeProcessConnections(rows, issue, true), [rows[0]])
  assert.equal(processConnectionsReady(true, 0, false, true, undefined), true)
  assert.equal(processConnectionsReady(true, 0, true, true, undefined), false)
  assert.equal(processConnectionsReady(true, 0, true, true, issue), true)
  assert.equal(processConnectionsReady(true, 1, false, true, undefined), false)
  assert.equal(processConnectionsReady(true, 0, false, false, undefined), false)
  assert.equal(processConnectionsReady(false, 0, false, true, undefined), false)
})

test("the session pin takes precedence over stale local and initial selections", () => {
  const actual = { id: "pinned", revision: 3 }, stale = { id: "draft", revision: 8 }, initial = { id: "initial", revision: 1 }
  assert.deepEqual(visibleGraphReference(true, actual, stale, initial), actual)
  assert.deepEqual(visibleGraphReference(false, actual, stale, initial), stale)
  assert.deepEqual(visibleGraphReference(false, actual, null, initial), initial)
})

test("a missing executable pin blocks new input, but not a reply or queued edit", () => {
  const unavailable = conversationProcessState({ instance: true, pinned: null }, true)
  assert.equal(unavailable, "unavailable-pin")
  assert.equal(canSubmitConversationInput(unavailable, "send"), false)
  assert.equal(canSubmitConversationInput(unavailable, "reply"), true)
  assert.equal(canSubmitConversationInput(unavailable, "save"), true)

  const pinned: GraphPinnedRevision = {
    graph: { id: "pinned", revision: 3 }, name: "Retained revision",
    entry: { id: "timer", label: "Timer", kind: "wait", selection: null },
    allow_entry_override: false,
  }
  const retained = conversationProcessState({ instance: true, pinned }, false)
  assert.equal(canSubmitConversationInput(retained, "send"), true)
  assert.equal(canSubmitConversationInput(conversationProcessState({ instance: false, pinned: null }, true), "send"), true)
  assert.equal(canSubmitConversationInput(conversationProcessState(undefined, false), "send"), false)
})

test("first admission carries launch fields; pinned messages and replies never relaunch", () => {
  const graph = { graph: { id: "process", revision: 3 }, selection: null }
  const issue = { grant_id: "authorized", issue_id: "APP-1" }
  assert.deepEqual(messageLaunchFields(graph, { count: 0 }, issue, false, false),
    { ...graph, parameters: { count: 0 }, youtrack_issue: issue })
  const home = homeSubmission("work", { ...graph, parameters: { count: 0 }, youtrack_issue: issue }, true, ["file"])
  assert.deepEqual(home.body, { prompt: "work", ...graph, parameters: { count: 0 }, youtrack_issue: issue, attachments: ["file"] })
  assert.equal(home.visibility, "private")
  assert.deepEqual(messageLaunchFields(graph, { count: 0 }, issue, true, false), {})
  assert.deepEqual(messageLaunchFields(graph, { count: 0 }, issue, false, true), {})
})

test("first-goal terms participate in Home admission and retry identity", () => {
  const draft = { ...goalPolicyDraft(null), enabled: true, targets: "grant:git", effects: ["read"] as const }
  const terms = goalPolicyTerms({ ...draft, effects: [...draft.effects] }, Date.now())
  const first = homeSubmission("/goal work", {}, true, [], terms)
  assert.deepEqual(first.body.engineering_contract, terms)
  assert.equal(first.signature, homeSubmission("/goal work", {}, true, [], terms).signature)
  assert.notEqual(first.signature, homeSubmission("/goal work", {}, true, [], null).signature)
  const changed = goalPolicyTerms({ ...draft, effects: ["read", "write"] }, Date.now())
  assert.notEqual(first.signature, homeSubmission("/goal work", {}, true, [], changed).signature)
  assert.equal("engineering_contract" in homeSubmission("hello", {}, true, []).body, false)
})

test("launch blocker prioritizes missing parameters over connections and accepts 0 and false as valid", () => {
  const params: GraphParameterOutput[] = [
    { key: "repo", label: "Repository", type: "string", required: true, default: null, choices: [] },
    { key: "retries", label: "Retries", type: "integer", required: true, default: null, choices: [] },
    { key: "dry_run", label: "Dry run", type: "boolean", required: true, default: null, choices: [] },
  ]
  const readyConnections = {
    loading: false, error: false, hasData: true, missingRequired: 0,
    issueRequired: false, hasGrant: false, issueValid: true, hasIssue: false,
  }
  const missingAll = parseLaunchParameters(params, {})
  const blocker = launchBlocker(missingAll.issues, readyConnections)
  assert.equal(blocker?.kind, "parameters")
  if (blocker?.kind === "parameters") {
    assert.equal(blocker.firstKey, "repo")
    assert.equal(blocker.focusField, "param:repo")
    assert.deepEqual(blocker.issues.map(i => i.key), ["repo", "retries", "dry_run"])
  }
  setLocale("ru")
  const ruErr = launchBlockerError(blocker!)
  assert.equal(isLaunchBlockerError(ruErr), true)
  assert.match(localizedError(ruErr), /Repository, Retries, Dry run/)
  assert.doesNotMatch(localizedError(ruErr), /подключения/i)
  setLocale("en")
  assert.match(localizedError(ruErr), /Repository, Retries, Dry run/)

  // Numeric 0 and boolean false are valid required values, not missing.
  const validWithZeroAndFalse = parseLaunchParameters(params, { repo: "app", retries: "0", dry_run: "false" })
  assert.deepEqual(validWithZeroAndFalse, { valid: true, values: { repo: "app", retries: 0, dry_run: false }, issues: [] })
  assert.equal(launchBlocker(validWithZeroAndFalse.issues, readyConnections), null)

  // Genuine missing connection reports connection reason when parameters are valid.
  const connBlocker = launchBlocker(validWithZeroAndFalse.issues, { ...readyConnections, missingRequired: 1 })
  assert.equal(connBlocker?.kind, "connections-missing")
  setLocale("ru")
  assert.match(localizedError(launchBlockerError(connBlocker!)), /подключение/i)
})

test("quick actions preserve the task, command and formatting without double insertion", () => {
  const task = "/goal Change the button\n  color: blue"
  const action = "Deploy and verify."
  assert.equal(applyStarter("", action), action)
  assert.equal(applyStarter(task, ""), task)
  for (const suffix of ["", "\n", "\n\n"]) {
    const result = applyStarter(task + suffix, action)
    assert.equal(result, `${task}\n\n${action}`)
    assert.equal(applyStarter(result, action), result)
  }
})

test("process starters are returned only when explicitly defined by the selected process", () => {
  assert.deepEqual(processStarters(null), [])
  assert.deepEqual(processStarters(undefined), [])
  // Never guess starters from process name, ID, model, or locale.
  assert.deepEqual(processStarters({ definition: { id: "code-review", name: "Review code" } }), [])
  assert.deepEqual(processStarters({ definition: { id: "hr-intake", name: "HR Intake", starters: [] } }), [])
  assert.deepEqual(processStarters({
    definition: {
      id: "support",
      name: "Support triage",
      starters: [
        { label: "  Summarize ticket  ", prompt: "Summarize this customer ticket: " },
        { label: "", prompt: "ignored" },
        { label: "Empty prompt", prompt: "   " },
        null,
        { label: "Draft reply", prompt: "Draft a polite response for: " },
      ],
    },
  }), [
    { label: "Summarize ticket", prompt: "Summarize this customer ticket: " },
    { label: "Draft reply", prompt: "Draft a polite response for: " },
  ])
})
