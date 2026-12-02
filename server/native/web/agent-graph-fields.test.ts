import assert from "node:assert/strict"
import test from "node:test"
import { compoundLiteralError, createGraphNode, parseGraphNumber, renameGraphInput, supportedGraphNodeKinds, updatePendingFields } from "./agent-graph-fields-model.ts"

test("new nodes retain their discriminant and independent state after serialization", () => {
  for (const kind of supportedGraphNodeKinds) {
    const node = createGraphNode(kind, "step", "model")
    const copy = JSON.parse(JSON.stringify(node))
    assert.equal(copy.kind, kind)
    assert.equal(copy.id, "step")
    assert.ok(copy.outcomes.length)
    node.outputs.push("result")
    assert.deepEqual(createGraphNode(kind, "other", "model").outputs, [])
    if (copy.kind === "workspace") assert.equal(copy.remote_inference, false)
  }
})

test("compound literal validation rejects primitive, excessive and non-finite values", () => {
  assert.equal(compoundLiteralError({ x: [1, true, null] }), null)
  assert.equal(compoundLiteralError("text"), "invalid")
  assert.equal(compoundLiteralError([Infinity]), "precision")
  assert.equal(compoundLiteralError(Array(10001).fill(0)), "invalid")
  let value: unknown = 0
  for (let i = 0; i < 34; i++) value = [value]
  assert.equal(compoundLiteralError(value), "invalid")
})

test("numeric literal drafts reject unsafe integers and non-finite numbers", () => {
  assert.deepEqual(parseGraphNumber("9007199254740991"), { value: Number.MAX_SAFE_INTEGER, error: null })
  assert.deepEqual(parseGraphNumber("-9007199254740991"), { value: Number.MIN_SAFE_INTEGER, error: null })
  assert.deepEqual(parseGraphNumber("9007199254740993"), { value: null, error: "precision" })
  assert.deepEqual(parseGraphNumber("-9007199254740992"), { value: null, error: "precision" })
  assert.deepEqual(parseGraphNumber("1e400"), { value: null, error: "precision" })
  assert.deepEqual(parseGraphNumber("1e"), { value: null, error: "invalid" })
  assert.deepEqual(parseGraphNumber("1.25"), { value: 1.25, error: null })
})

test("compound literals reject nested unsafe numbers before they can be emitted", () => {
  assert.equal(compoundLiteralError(JSON.parse('{"nested":[9007199254740993]}')), "precision")
  assert.equal(compoundLiteralError(JSON.parse('{"nested":[1e400]}')), "precision")
  assert.equal(compoundLiteralError(JSON.parse('{"nested":[-9007199254740991,1.25]}')), null)
})

test("renaming an input retains bindings and refuses collisions", () => {
  const inputs = { source: { kind: "reference" as const, node_id: "gone", field: "result" }, other: { kind: "literal" as const, value: 4 } }
  const renamed = renameGraphInput(inputs, "source", "renamed")
  assert.deepEqual(renamed, { renamed: inputs.source, other: inputs.other })
  assert.deepEqual(inputs.source, { kind: "reference", node_id: "gone", field: "result" })
  assert.equal(renameGraphInput(inputs, "source", "other"), inputs)
  assert.equal(renameGraphInput(inputs, "source", ""), inputs)
  assert.equal(Object.hasOwn(renameGraphInput(inputs, "source", "__proto__"), "__proto__"), true)
})

test("pending fields remain blocked until every draft is resolved or removed, and name the last unfinished control", () => {
  let fields: ReadonlyMap<string, string> = new Map()
  fields = updatePendingFields(fields, "rename", "input-name", true)
  fields = updatePendingFields(fields, "literal", "value-1", true)
  assert.deepEqual([...fields.values()], ["input-name", "value-1"])
  fields = updatePendingFields(fields, "literal", "value-1", false)
  assert.deepEqual([...fields.values()], ["input-name"])
  fields = updatePendingFields(fields, "rename", "input-name", false)
  assert.equal(fields.size, 0)
})
