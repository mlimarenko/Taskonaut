import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { Question } from "./generated/api"
import { QuestionChoices, isGraphWaitRequest, pendingQuestionVisibility, questionActions } from "./question-choices"

const question: Question = {
  header: "Question",
  question: "Should the process continue?",
  multi_select: false,
  options: [{ label: "Yes" }, { label: "No" }],
}

const base = {
  question,
  selected: [],
  customAnswer: "",
  disabled: false,
  onSelect: () => {},
  onCustomAnswer: () => {},
  onConfirm: () => {},
}

const render = (overrides: Partial<Parameters<typeof QuestionChoices>[0]>) =>
  renderToStaticMarkup(<QuestionChoices {...base} {...overrides} />)

test("a single choice submits immediately without duplicating the composer's reply action", () => {
  const request = { id: "call", questions: [question] }
  assert.deepEqual(questionActions([request], true), { multiple: false, autoSubmitChoice: true, reply: null })
  assert.equal(questionActions([request], false).reply, "chat.replyShort")
  assert.equal(questionActions([], false).reply, null)
})

test("multi-select has its own submit action even when the composer accepts text", () => {
  assert.deepEqual(questionActions([{ id: "call", questions: [{ ...question, multi_select: true }] }], true),
    { multiple: false, autoSubmitChoice: false, reply: "chat.submitSelection" })
})

test("a group of answers waits for confirmation regardless of the order or number of tool calls", () => {
  const other = { ...question, header: "Other", multi_select: true }
  const batch = { multiple: true, autoSubmitChoice: false, reply: "chat.replyShort" }
  assert.deepEqual(questionActions([{ id: "call", questions: [other, question] }], false), batch)
  assert.deepEqual(questionActions([{ id: "a", questions: [question] }, { id: "b", questions: [other] }], false), batch)
})

test("genuine choices and the custom answer stay visible by default", () => {
  const markup = render({})
  assert.match(markup, /Should the process continue\?/)
  assert.match(markup, /Yes/)
  assert.match(markup, /No/)
  assert.match(markup, /question-custom-input/)
})

test("the conversation composer can be the one text reply surface", () => {
  const markup = render({ showCustomAnswer: false })
  assert.match(markup, /Yes/)
  assert.match(markup, /No/)
  assert.equal(markup.includes("question-custom-input"), false)
})

test("platform-generated wait options are not presented as authored choices", () => {
  const markup = render({ showChoices: false })
  assert.match(markup, /Should the process continue\?/)
  assert.equal(markup.includes(">Yes<"), false)
  assert.equal(markup.includes(">No<"), false)
  assert.match(markup, /question-custom-input/)
})

test("a graph wait leaves the whole answer to the composer", () => {
  const markup = render({ showChoices: false, showCustomAnswer: false })
  assert.match(markup, /Should the process continue\?/)
  assert.equal(markup.includes(">Yes<"), false)
  assert.equal(markup.includes(">No<"), false)
  assert.equal(markup.includes("question-custom-input"), false)
  assert.doesNotMatch(markup, /<button/)
})

test("only a graph wait request carries the wait marker", () => {
  assert.equal(isGraphWaitRequest({ call: { taskonaut_graph_wait: "wait-1" } }, "call"), true)
  assert.equal(isGraphWaitRequest({ call: { taskonaut_question_required: true } }, "call"), false)
  assert.equal(isGraphWaitRequest(undefined, "call"), false)
  assert.equal(isGraphWaitRequest({ other: { taskonaut_graph_wait: "wait-1" } }, "call"), false)
})

test("the consumer shows authored choices and leaves exactly one text reply surface", () => {
  assert.deepEqual(pendingQuestionVisibility({ call: { taskonaut_graph_wait: "wait-1" } }, "call", true),
    { showChoices: false, showCustomAnswer: false })
  assert.deepEqual(pendingQuestionVisibility({ call: { taskonaut_graph_wait: "wait-1" } }, "call", false),
    { showChoices: false, showCustomAnswer: true })
  assert.deepEqual(pendingQuestionVisibility({ call: {} }, "call", true),
    { showChoices: true, showCustomAnswer: false })
  assert.deepEqual(pendingQuestionVisibility({ call: {} }, "call", false),
    { showChoices: true, showCustomAnswer: true })
})
