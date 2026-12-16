import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { BindingFields } from "./agent-graph-fields"
import { PROCESS_STARTER_TEMPLATES } from "./agent-graph-templates"
import { setLocale } from "./i18n"

setLocale("en")

test("exclusive editor shows alternatives and warns when one source remains", () => {
  const graph = PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", () => "edge")
  const node = graph.nodes[0]
  const html = renderToStaticMarkup(<BindingFields binding={{ kind: "exclusive_reference", sources: [
    { kind: "reference", node_id: node.id, field: node.outputs[0] ?? "" },
  ] }} nodes={graph.nodes} exclusiveNodes={graph.nodes} parameters={[]} onChange={() => {}} report={() => {}} pending={false} exclusiveAllowed />)
  assert.match(html, /Choose 2–8 different source steps/)
  assert.match(html, /Add source/)
  assert.match(html, /Every path to this step/)
})

test("pending and unsupported graphs disable exclusive source controls", () => {
  const graph = PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", () => "edge")
  const binding = { kind: "exclusive_reference" as const, sources: graph.nodes.slice(0, 2).map(node => ({
    kind: "reference" as const, node_id: node.id, field: node.outputs[0] ?? "",
  })) }
  for (const [pending, exclusiveAllowed] of [[true, true], [false, false]] as const) {
    const html = renderToStaticMarkup(<BindingFields binding={binding} nodes={graph.nodes} exclusiveNodes={graph.nodes}
      parameters={[]} onChange={() => {}} report={() => {}} pending={pending} exclusiveAllowed={exclusiveAllowed} />)
    assert.match(html, /disabled=""[^>]*>Add source/)
    const buttons = html.match(/<button\b[^>]*>/g) ?? []
    assert.equal(buttons.filter(button => /(?:^| )disabled=""/.test(button)).length, pending ? 8 : 7)
  }
})

test("two alternatives cannot be removed, while an invalid one-source draft can add a source", () => {
  const graph = PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", () => "edge")
  const refs = graph.nodes.slice(0, 2).map(node => ({ kind: "reference" as const, node_id: node.id, field: node.outputs[0] ?? "" }))
  const render = (sources: typeof refs) => renderToStaticMarkup(<BindingFields binding={{ kind: "exclusive_reference", sources }}
    nodes={graph.nodes} exclusiveNodes={graph.nodes} parameters={[]} onChange={() => {}} report={() => {}} pending={false} exclusiveAllowed />)
  const two = render(refs)
  const removeButtons = (two.match(/<button\b[^>]*aria-label="Remove [^"]*"[^>]*>/g) ?? [])
  assert.equal(removeButtons.length, 2)
  assert.ok(removeButtons.every(button => /(?:^| )disabled=""/.test(button)))
  const one = render(refs.slice(0, 1))
  assert.match(one, /Choose 2–8 different source steps/)
  const addButton = (one.match(/<button\b[^>]*>Add source/) ?? [])[0]
  assert.ok(addButton && !/(?:^| )disabled=""/.test(addButton))
})
