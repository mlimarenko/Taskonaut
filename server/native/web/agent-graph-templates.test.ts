import assert from "node:assert/strict"
import test from "node:test"
import { PROCESS_STARTER_TEMPLATES, duplicateGraphNode } from "./agent-graph-templates.ts"

let edgeSeq = 0
const nextEdgeId = () => `edge-test-${++edgeSeq}`

test("PROCESS_STARTER_TEMPLATES builds valid multi-step graphs with starters", () => {
  assert.equal(PROCESS_STARTER_TEMPLATES.length, 3)
  for (const template of PROCESS_STARTER_TEMPLATES) {
    const ruDef = template.build("model-a", "ru", nextEdgeId)
    const enDef = template.build("model-a", "en", nextEdgeId)
    assert.ok(ruDef.nodes.length >= 3, `${template.id} should have at least 3 nodes`)
    assert.equal(ruDef.entry_node_id, ruDef.nodes[0].id)
    assert.ok((ruDef.starters?.length ?? 0) >= 1, `${template.id} should define starters`)
    assert.notEqual(ruDef.name, enDef.name)
    // Verify chain edges connect step[i] -> step[i+1] on "done"
    const firstDoneEdge = ruDef.edges.find(e => e.source_node_id === ruDef.nodes[0].id && e.on_outcome === "done")
    assert.equal(firstDoneEdge?.target_node_id, ruDef.nodes[1].id)
  }
})

test("duplicateGraphNode clones node with unique id and unlinked outgoing edges", () => {
  const def = PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", nextEdgeId)
  const result = duplicateGraphNode(def, "intake", nextEdgeId, "copy")
  assert.ok(result)
  assert.equal(result.duplicatedId, "intake-copy")
  assert.equal(result.next.nodes.length, def.nodes.length + 1)
  assert.equal(result.next.nodes[1].id, "intake-copy")
  const clonedEdges = result.next.edges.filter(e => e.source_node_id === "intake-copy")
  assert.ok(clonedEdges.length > 0)
  assert.ok(clonedEdges.every(e => e.target_node_id === null))

  // Second duplicate gets a disambiguated id
  const second = duplicateGraphNode(result.next, "intake", nextEdgeId, "copy")
  assert.ok(second)
  assert.equal(second.duplicatedId, "intake-copy-2")
})

test("duplicating a consumer preserves an independent exclusive binding", () => {
  const def = PROCESS_STARTER_TEMPLATES[0].build("model-a", "en", nextEdgeId)
  const consumer = def.nodes[2]
  consumer.inputs.selected = { kind: "exclusive_reference", sources: [
    { kind: "reference", node_id: def.nodes[0].id, field: "result" },
    { kind: "reference", node_id: def.nodes[1].id, field: "result" },
  ] }
  const result = duplicateGraphNode(def, consumer.id, nextEdgeId, "copy")
  assert.ok(result)
  const binding = result.next.nodes.find(node => node.id === result.duplicatedId)?.inputs.selected
  assert.deepEqual(binding, consumer.inputs.selected)
  assert.notEqual(binding, consumer.inputs.selected)
})
