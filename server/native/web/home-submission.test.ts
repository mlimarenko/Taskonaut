import assert from "node:assert/strict"
import test from "node:test"
import { ApiError } from "./api"
import { acceptUnconfirmedFirstGoal, acknowledgeGoalRead, readConversationDraft, submitConversationMessage, writeConversationDraft } from "./conversation-draft"
import { authoritativeFirstGoalOutcome } from "./first-goal-submission"
import {
  beginHomeSubmission, clearHomeSubmissions, homeSubmissionKey, readHomeSubmission, setHomeAccepted, setHomeSession,
  takeHomeAccepted,
} from "./home-submission"
import { goalPolicyDraft, goalPolicyTerms } from "./goal-policy"
import type { Session, Turn } from "./conversation-state"
import type { NewMessage } from "./generated/api"
import { InterfaceError } from "./i18n"

function terms() {
  return goalPolicyTerms({ ...goalPolicyDraft(null), enabled: true, targets: "grant:git-synth", effects: ["read"],
    policy: "delivery", grant: "git-synth", project: "42", ref: "main", pipeline: "merge_request_event",
    deliveryIdentity: { tracker_completion_stage: "review" },
  }, Date.parse("2026-12-16T00:00:00Z"))!
}

test("Home retains its admitted session and blocks changed keys across remounts", async () => {
  clearHomeSubmissions()
  const userId = "user-a"
  const key = homeSubmissionKey(userId)!
  const session = { id: "new-session-1", visibility: "private", owner_id: userId } as Session
  const policy = goalPolicyDraft(null)
  const body = { prompt: "/goal home work", engineering_contract: terms() }
  const attempts: NewMessage[] = []
  const auth = () => "csrf-1"

  await assert.rejects(submitConversationMessage(key, "composer", body, async message => {
    assert.equal(auth(), "csrf-1")
    attempts.push(message)
    beginHomeSubmission(userId, message.request_key, "private", policy, [])
    setHomeSession(userId, message.request_key, session)
    throw new ApiError("", 0, "network")
  }), ApiError)

  const record = readHomeSubmission(userId)
  assert.equal(record.session, session)
  assert.equal(record.visibility, "private")
  assert.equal(record.requestKey, attempts[0].request_key)

  const changedContract = {
    ...body.engineering_contract,
    acceptance_policy: { ...body.engineering_contract.acceptance_policy!, tracker_completion_stage: null },
  } as typeof body.engineering_contract
  await assert.rejects(submitConversationMessage(key, "composer", {
    ...body, engineering_contract: changedContract,
  }, async () => {
    throw new Error("changed terms must not send")
  }), InterfaceError)

  await submitConversationMessage(key, "composer", body, async (message, retry) => {
    assert.equal(retry, true)
    assert.equal(message.request_key, attempts[0].request_key)
    assert.equal(message.engineering_contract?.acceptance_policy && "tracker_completion_stage" in message.engineering_contract.acceptance_policy
      ? message.engineering_contract.acceptance_policy.tracker_completion_stage : undefined, "review")
    assert.equal(readHomeSubmission(userId).session, session)
    return message
  })
  acknowledgeGoalRead(key, attempts[0])
  clearHomeSubmissions()
})

test("Home accepted result survives an unmounted view until consumed", () => {
  clearHomeSubmissions()
  const userId = "user-a"
  const key = homeSubmissionKey(userId)!
  const message: NewMessage = { prompt: "hello", request_key: "key-1" }
  const session = { id: "new-session-1", visibility: "private" } as Session
  const turn = { id: "turn-1", actor_id: "user-a", session_id: session.id } as Turn
  beginHomeSubmission(userId, message.request_key, "private", goalPolicyDraft(null), [])
  setHomeSession(userId, message.request_key, session)
  setHomeAccepted(userId, { message, session, turn, prompt: "hello", attachments: [] })
  const taken = takeHomeAccepted(userId)
  assert.equal(taken?.session, session)
  assert.equal(taken?.turn, turn)
  assert.equal(readHomeSubmission(userId).accepted, undefined)
  assert.equal(readHomeSubmission(userId).session, undefined)
  assert.equal(key, `${userId}\u0000home-new-chat`)
})

test("empty or mismatched authoritative reads keep the Home guard and session until matching proof", async () => {
  const key = `${"user-a"}\u0000home-new-chat`
  const body = { prompt: "/goal work", engineering_contract: terms() }
  const session = { id: "new-session-1", visibility: "private", owner_id: "user-a" } as Session
  const requests: NewMessage[] = []
  writeConversationDraft(key, { text: "work", goalMode: true })
  const first = submitConversationMessage(key, "composer", body, async message => {
    requests.push(message)
    beginHomeSubmission("user-a", message.request_key, "private", goalPolicyDraft(null), [])
    setHomeSession("user-a", message.request_key, session)
    throw new ApiError("", 0, "network")
  })
  await assert.rejects(first, ApiError)
  const original = requests[0]
  assert.equal(readHomeSubmission("user-a").session, session)
  assert.equal(authoritativeFirstGoalOutcome(null, original), "unknown")
  assert.equal(authoritativeFirstGoalOutcome({ objective: "other", contract: null } as never, original), "unknown")
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "changed" }, async () => {}), InterfaceError)
  await assert.rejects(submitConversationMessage(key, "composer", body, async (message, retry) => {
    assert.equal(retry, true)
    assert.equal(message.request_key, original.request_key)
    assert.equal(readHomeSubmission("user-a").session, session)
    assert.equal(readHomeSubmission("user-a").visibility, "private")
    throw new ApiError("expired", 422)
  }), ApiError)
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "still blocked" }, async () => {}), InterfaceError)
  assert.deepEqual(readConversationDraft(key), { text: "work", goalMode: true })
  acceptUnconfirmedFirstGoal(key, original)
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "next" }, async () => {}), InterfaceError)
  acknowledgeGoalRead(key, original)
  await submitConversationMessage(key, "composer", { prompt: "changed" }, async message => {
    assert.notEqual(message.request_key, original.request_key)
  })
  clearHomeSubmissions()
})
