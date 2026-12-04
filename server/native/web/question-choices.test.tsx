import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { Question } from "./generated/api"
import { QuestionChoices, isGraphWaitRequest, pendingQuestionVisibility } from "./question-choices"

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
}

const render = (overrides: Partial<Parameters<typeof QuestionChoices>[0]>) =>
  renderToStaticMarkup(<QuestionChoices {...base} {...overrides} />)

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
