import assert from "node:assert/strict"
import test from "node:test"
import {
  acceptUnconfirmedFirstGoal, acknowledgeGoalRead, clearConversationDraft, clearConversationDrafts, conversationDraftKey,
  readConversationDraft, submitConversationMessage, subscribeConversationDraft, writeConversationDraft,
} from "./conversation-draft"
import { authoritativeFirstGoalOutcome } from "./first-goal-submission"
import { ApiError } from "./api"
import { InterfaceError } from "./i18n"
import type { NewMessage } from "./generated/api"
import { goalPolicyDraft, goalPolicyTerms } from "./goal-policy"

test("each account and conversation owns its own in-memory draft", () => {
  clearConversationDrafts()
  const mine = conversationDraftKey("user-a", "session-1")
  const sibling = conversationDraftKey("user-a", "session-2")
  const otherAccount = conversationDraftKey("user-b", "session-1")
  assert.ok(mine && sibling && otherAccount)
  assert.notEqual(mine, sibling)
  assert.notEqual(mine, otherAccount)
  assert.equal(conversationDraftKey(undefined, "session-1"), null)

  writeConversationDraft(mine, { text: "Черновик ребёнка ✓" })
  writeConversationDraft(sibling, { text: "PARENT" })
  assert.deepEqual(readConversationDraft(mine), { text: "Черновик ребёнка ✓", goalMode: false })
  assert.deepEqual(readConversationDraft(sibling), { text: "PARENT", goalMode: false })
  assert.deepEqual(readConversationDraft(otherAccount), { text: "", goalMode: false })
  clearConversationDrafts()
})

test("text and goal mode merge without mixing the two input modes", () => {
  clearConversationDrafts()
  const key = conversationDraftKey("user-a", "session-1")
  writeConversationDraft(key, { goalMode: true })
  writeConversationDraft(key, { text: "Преследовать цель" })
  assert.deepEqual(readConversationDraft(key), { text: "Преследовать цель", goalMode: true })
  writeConversationDraft(key, { goalMode: false })
  assert.deepEqual(readConversationDraft(key), { text: "Преследовать цель", goalMode: false })
  clearConversationDrafts()
})

test("clearing one conversation or one account leaves the rest intact", () => {
  clearConversationDrafts()
  const a1 = conversationDraftKey("user-a", "session-1")
  const a2 = conversationDraftKey("user-a", "session-2")
  const b1 = conversationDraftKey("user-b", "session-1")
  writeConversationDraft(a1, { text: "A1" })
  writeConversationDraft(a2, { text: "A2" })
  writeConversationDraft(b1, { text: "B1" })

  clearConversationDraft(a1)
  assert.deepEqual(readConversationDraft(a1), { text: "", goalMode: false })
  assert.equal(readConversationDraft(a2).text, "A2")

  clearConversationDrafts("user-a")
  assert.equal(readConversationDraft(a2).text, "")
  assert.equal(readConversationDraft(b1).text, "B1")
  clearConversationDrafts()
  assert.equal(readConversationDraft(b1).text, "")
})

test("reopening a pending draft cannot send it twice or clear a newer edit", async () => {
  const key = conversationDraftKey("user-a", "session-1")
  for (const goalMode of [false, true]) {
    const body = { prompt: goalMode ? "/goal --budget none TEXT" : "TEXT" }
    const send = () => submitConversationMessage(key, "composer", body, async message => message.request_key)
    writeConversationDraft(key, { text: "TEXT", goalMode })
    const pending = send()
    const second = send()
    writeConversationDraft(key, { text: "" })
    writeConversationDraft(key, { text: "TEXT" })
    await assert.rejects(second, InterfaceError)
    const first = await pending
    assert.deepEqual(readConversationDraft(key), { text: "TEXT", goalMode })
    assert.notEqual(await send(), first)
    assert.deepEqual(readConversationDraft(key), { text: "", goalMode: false })
  }
})

test("an explicit retry keeps its request key only for the same unconfirmed submission", async () => {
  const key = conversationDraftKey("user-a", "session-1")
  const keys: string[] = []
  async function fail(status: number, reply_to?: string) {
    await assert.rejects(submitConversationMessage(key, "composer", { prompt: "TEXT", reply_to }, async message => {
      keys.push(message.request_key)
      throw new ApiError("", status)
    }), ApiError)
    assert.equal(readConversationDraft(key).text, "TEXT")
  }
  writeConversationDraft(key, { text: "TEXT" })
  await fail(503)
  await fail(403)
  await fail(503)
  await fail(409, "another-turn")
  await fail(503, "another-turn")
  writeConversationDraft(key, { text: "TEXT" })
  await fail(503, "another-turn")
  assert.equal(keys[0], keys[1])
  assert.equal(keys[1], keys[2])
  assert.equal(new Set(keys).size, 4)
  clearConversationDrafts()
})

test("a lost first receipt replays the original request after the conversation pins its process", async () => {
  const key = conversationDraftKey("user-a", "new-session")
  for (const goalMode of [false, true]) {
    writeConversationDraft(key, { text: "TEXT", goalMode })
    const body = { prompt: goalMode ? "/goal --budget none TEXT" : "TEXT", attachments: [] }
    const launch = { graph: { id: "process", revision: 1 }, parameters: { topic: "original" } }
    const requests: NewMessage[] = []
    await assert.rejects(submitConversationMessage(key, "composer", { ...body, ...launch }, async (message, retry) => {
      assert.equal(retry, false)
      requests.push(structuredClone(message))
      throw new ApiError("", 0, "network")
    }), ApiError)
    launch.parameters.topic = "edited elsewhere"
    await submitConversationMessage(key, "composer", body, async (message, retry) => {
      assert.equal(retry, true)
      requests.push(message)
    })
    assert.deepEqual(requests[1], requests[0])
    assert.equal(readConversationDraft(key).text, "")
  }
})

test("an uncertain first goal only permits retrying its original contract", async () => {
  const key = conversationDraftKey("user-a", "empty-chat")
  writeConversationDraft(key, { text: "work", goalMode: true })
  const terms = goalPolicyTerms({ ...goalPolicyDraft(null), enabled: true, targets: "grant:git", effects: ["read"] }, Date.now())!
  const body = { prompt: "/goal --budget none work", engineering_contract: terms }
  const requests: NewMessage[] = []
  await assert.rejects(submitConversationMessage(key, "composer", body, async message => {
    requests.push(message); throw new ApiError("", 0, "network")
  }))
  await assert.rejects(submitConversationMessage(key, "composer", body, async (message, retry) => {
    assert.equal(retry, true); requests.push(message); throw new ApiError("", 0, "network")
  }))
  await assert.rejects(submitConversationMessage(key, "composer", { ...body, engineering_contract: { ...terms, allowed_effects: ["read", "write"] } }, async () => {}), InterfaceError)
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: body.prompt }, async () => {}), InterfaceError)
  await submitConversationMessage(key, "composer", body, async (message, retry) => { assert.equal(retry, true); requests.push(message) })
  assert.deepEqual(requests[0], requests[1])
  assert.deepEqual(requests[1], requests[2])
  acknowledgeGoalRead(key, requests[2])
  clearConversationDrafts()
})

test("leaving during a first goal preserves single flight and clears the draft on success", async () => {
  const key = conversationDraftKey("user-a", "flight")
  writeConversationDraft(key, { text: "work", goalMode: true })
  const terms = goalPolicyTerms({ ...goalPolicyDraft(null), enabled: true }, Date.now())!
  const body = { prompt: "/goal work", engineering_contract: terms }
  let resolve!: () => void
  let submitted!: NewMessage
  const leave = subscribeConversationDraft(key, () => {})
  const pending = submitConversationMessage(key, "composer", body, message => { submitted = message; return new Promise<void>(done => { resolve = done }) })
  leave()
  let notifications = 0
  const returnToChat = subscribeConversationDraft(key, () => { notifications++ })
  await assert.rejects(submitConversationMessage(key, "composer", body, async () => {}), InterfaceError)
  resolve()
  await pending
  assert.equal(notifications, 1)
  returnToChat()
  assert.equal(readConversationDraft(key).text, "")
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "next" }, async () => {}), InterfaceError)
  acknowledgeGoalRead(key, { ...submitted })
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "next" }, async () => {}), InterfaceError)
  acknowledgeGoalRead(key, submitted)
  await submitConversationMessage(key, "composer", { prompt: "next" }, async (_, retry) => assert.equal(retry, false))
  clearConversationDrafts()
})

test("uncertain submitted terms survive draft edits and account clearing, but not across users or sessions", async () => {
  const key = conversationDraftKey("user-a", "flight-unknown")
  const other = conversationDraftKey("user-b", "flight-unknown")
  const sibling = conversationDraftKey("user-a", "another-session")
  writeConversationDraft(key, { text: "work", goalMode: true })
  const terms = goalPolicyTerms({ ...goalPolicyDraft(null), enabled: true }, Date.now())!
  const body = { prompt: "/goal work", engineering_contract: terms }
  let reject!: (reason: unknown) => void
  let original!: NewMessage
  const pending = submitConversationMessage(key, "composer", body, message => {
    original = message
    return new Promise<void>((_, fail) => { reject = fail })
  })
  writeConversationDraft(key, { text: "changed" })
  clearConversationDrafts("user-a")
  await assert.rejects(submitConversationMessage(key, "composer", body, async () => {}), InterfaceError)
  await submitConversationMessage(other, "composer", { prompt: "other" }, async message => assert.equal(message.engineering_contract, undefined))
  await submitConversationMessage(sibling, "composer", { prompt: "other" }, async message => assert.equal(message.engineering_contract, undefined))
  reject(new ApiError("", 0, "network"))
  await assert.rejects(pending)
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "/goal work" }, async () => {}), InterfaceError)
  await submitConversationMessage(key, "composer", body, async (message, retry) => {
    assert.equal(retry, true)
    assert.deepEqual(message, original)
  })
  acknowledgeGoalRead(key, original)
  clearConversationDrafts()
})

test("the composer and goal panel retain independent retries", async () => {
  const key = conversationDraftKey("user-a", "goal-session")
  const message = { prompt: "TEXT" }
  const command = { prompt: "/goal pause", goal_generation: 1, goal_status: "active" } as const
  const keys: string[] = []
  async function send(body: NewMessage) {
    keys.push(body.request_key)
    if (keys.length <= 2) throw new ApiError("", 503)
  }
  writeConversationDraft(key, { text: "TEXT" })
  await assert.rejects(submitConversationMessage(key, "composer", message, send), ApiError)
  await assert.rejects(submitConversationMessage(key, "panel", command, send), ApiError)
  await submitConversationMessage(key, "panel", command, send)
  assert.equal(readConversationDraft(key).text, "TEXT")
  await submitConversationMessage(key, "composer", message, send)
  assert.notEqual(keys[0], keys[1])
  assert.equal(keys[1], keys[2])
  assert.equal(keys[0], keys[3])
  assert.equal(readConversationDraft(key).text, "")
  clearConversationDrafts()
})

test("a retry cannot add back removed attachments or silently replace a chosen process", async () => {
  const key = conversationDraftKey("user-a", "new-session")
  const graph = { id: "process", revision: 1 }
  const bodies: NewMessage[] = []
  writeConversationDraft(key, { text: "TEXT" })
  for (const launch of [{ graph, attachments: ["file"] }, { graph }, { graph: { ...graph, revision: 2 } }]) {
    await assert.rejects(submitConversationMessage(key, "composer", { prompt: "TEXT", ...launch }, async message => {
      bodies.push(message)
      throw new ApiError("", 503)
    }), ApiError)
  }
  assert.equal(new Set(bodies.map(body => body.request_key)).size, 3)
  assert.equal(bodies[1].attachments, undefined)
  assert.equal(bodies[2].graph?.revision, 2)
  clearConversationDrafts()
})

test("empty or mismatched authoritative reads keep the unconfirmed first goal until matching proof", async () => {
  const key = conversationDraftKey("user-a", "reconciled")
  writeConversationDraft(key, { text: "work", goalMode: true })
  const terms = goalPolicyTerms({ ...goalPolicyDraft(null), enabled: true, targets: "grant:git-synth", effects: ["read"],
    policy: "delivery", grant: "git-synth", project: "42", ref: "main", pipeline: "merge_request_event",
    deliveryIdentity: { tracker_completion_stage: "review" } }, Date.now())!
  const body = { prompt: "/goal --budget none work", engineering_contract: terms }
  let pending: { prompt: string; engineering_contract: typeof terms; request_key: string } | undefined
  const original = await submitConversationMessage(key, "composer", body, async message => {
    pending = message as typeof pending
    throw new ApiError("", 0, "network")
  }).catch((error: unknown) => error)
  assert.ok(original instanceof ApiError)
  if (!pending) throw new Error("missing submitted message")
  const originalMessage = pending
  assert.equal(authoritativeFirstGoalOutcome(null, originalMessage), "unknown")
  assert.equal(authoritativeFirstGoalOutcome({
    objective: "different work", contract: { generation: 1, objective: "different work", session_id: "reconciled", terms },
  } as never, originalMessage), "unknown")
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "changed" }, async () => {}), InterfaceError)
  await assert.rejects(submitConversationMessage(key, "composer", body, async (message, retry) => {
    assert.equal(retry, true)
    assert.equal(message.request_key, originalMessage.request_key)
    assert.equal(message.engineering_contract, originalMessage.engineering_contract)
    throw new ApiError("expired", 422)
  }), ApiError)
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "still blocked" }, async () => {}), InterfaceError)
  assert.deepEqual(readConversationDraft(key), { text: "work", goalMode: true })
  const matching = {
    objective: "work", contract: { generation: 1, objective: "work", session_id: "reconciled", terms },
  } as never
  assert.equal(authoritativeFirstGoalOutcome(matching, originalMessage), "accepted")
  acceptUnconfirmedFirstGoal(key, originalMessage)
  assert.deepEqual(readConversationDraft(key), { text: "", goalMode: false })
  await assert.rejects(submitConversationMessage(key, "composer", { prompt: "next" }, async () => {}), InterfaceError)
  acknowledgeGoalRead(key, originalMessage)
  await submitConversationMessage(key, "composer", { prompt: "next" }, async (message, retry) => {
    assert.equal(retry, false)
    assert.notEqual(message.request_key, originalMessage.request_key)
  })
  clearConversationDrafts()
})

test("goal controls and acknowledgements from a previous sign-in leave the composer alone", async () => {
  const key = conversationDraftKey("user-a", "goal-session")
  const sent = { text: "Сверить список", goalMode: true }
  writeConversationDraft(key, sent)
  await submitConversationMessage(key, "panel", { prompt: "/goal pause" }, async () => {})
  assert.deepEqual(readConversationDraft(key), sent)

  const pending = submitConversationMessage(key, "composer", { prompt: `/goal ${sent.text}` }, async () => {})
  clearConversationDrafts()
  writeConversationDraft(key, sent)
  await pending
  assert.deepEqual(readConversationDraft(key), sent)
  clearConversationDrafts()
})

test("subscribers hear the change and unsubscribe cleanly", () => {
  clearConversationDrafts()
  const key = conversationDraftKey("user-a", "session-1")
  let calls = 0
  const stop = subscribeConversationDraft(key, () => { calls += 1 })
  writeConversationDraft(key, { text: "one" })
  assert.equal(calls, 1)
  clearConversationDraft(key)
  assert.equal(calls, 2)
  stop()
  writeConversationDraft(key, { text: "two" })
  assert.equal(calls, 2, "an unsubscribed view is not notified")
  clearConversationDrafts()
})
