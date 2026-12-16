import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { StepInputs } from "./agent-graph-step-settings"
import { PROCESS_STARTER_TEMPLATES } from "./agent-graph-templates"
import { setLocale } from "./i18n"
import type { GraphStep } from "./generated/api"

setLocale("en")

test("run input shows the executed branch, never another branch's missing field", () => {
  const definition = PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", () => "edge")
  const [a, b, consumer] = definition.nodes
  const step = { ...consumer, inputs: { result: { kind: "exclusive_reference" as const, sources: [
    { kind: "reference" as const, node_id: a.id, field: "answer" },
    { kind: "reference" as const, node_id: b.id, field: "answer" },
  ] } } }
  const visit = { ordinal: 3, node_id: consumer.id, delegated: false, handoffs: {} } as GraphStep
  const executed = { ordinal: 2, next_visit: 3, node_id: a.id, delegated: false, output_data: {} } as GraphStep
  const unconnected = { ordinal: 1, next_visit: null, node_id: b.id, delegated: false, output_data: { answer: "wrong branch" } } as unknown as GraphStep
  const html = renderToStaticMarkup(<StepInputs step={step} definition={definition} visit={visit} steps={[unconnected, executed, visit]} />)
  assert.match(html, /not recorded/i)
  assert.doesNotMatch(html, /wrong branch/)
  const saved = renderToStaticMarkup(<StepInputs step={step} definition={definition} />)
  assert.match(saved, /Output from one branch/)
  assert.ok(saved.includes(a.label) && saved.includes(b.label))
})
