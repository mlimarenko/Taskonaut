import assert from "node:assert/strict"
import test from "node:test"
import { createGraphNode } from "./agent-graph-fields-model"
import { allowedComparisons, assignOutcome, conditionName, conditionSources, readRule, renameConditionInput, ruleLimit, writeRule } from "./agent-graph-condition-model"

test("a condition can combine a numeric threshold and two non-empty strings", () => {
  const rule = readRule(`project > 0 and issue != '' and branch != ""`)
  assert.deepEqual(rule?.checks, [
    { input: "project", op: ">", value: "0" },
    { input: "issue", op: "notBlank", value: "" },
    { input: "branch", op: "notBlank", value: "" },
  ])
  assert.ok(rule)
  assert.equal(writeRule({ ...rule, join: "or" }), `project > 0 or issue != "" or branch != ""`)
})

test("renaming a condition input changes names only, never text or another input", () => {
  const predicate = String.raw`item == "item or \"item\" and \\" or item_id == 7 or len(item) > 0`
  assert.equal(renameConditionInput(predicate, "item", "name"),
    String.raw`name == "item or \"item\" and \\" or item_id == 7 or len(name) > 0`)
  assert.equal(renameConditionInput(predicate, "other", "name"), predicate)
})

test("simple comparisons retain operand types and empty values across edits", () => {
  for (const predicate of [
    `value == "0" or value == 0 or value is False or value is None`,
    `t != "True" and done is True and count != 1.25 and len(items) == 0`,
    `счёт >= 1e-2 and ответ is not None`,
  ]) {
    const rule = readRule(predicate)
    assert.ok(rule)
    assert.equal(writeRule(rule), predicate)
  }
})

test("a partial parse cannot replace a custom expression", () => {
  for (const predicate of [
    "valid", "x > 0 and y > 0 or z > 0", "x > 0 and (y > 0 or z > 0)", "x is not True",
    `state["value"] == "ok"`, `x in ["ok"]`, "True == 1", "x == y", "x > -1", "x > 2 and",
    "x > 1 # keep", "x == 01", "x == 9007199254740993", String.raw`x == "\u0041"`,
  ]) {
    assert.equal(readRule(predicate), null, predicate)
    assert.equal(renameConditionInput(predicate, "x", "key"), predicate)
  }
  for (const name of ["False", "for", "1st", "a-b", "a.b", "a b", ""]) assert.equal(conditionName(name), false)
})

test("moving an assigned outcome keeps the other three branches reachable", () => {
  const node = createGraphNode("condition", "condition", "")
  assert.ok(node.kind === "condition")
  const changed = assignOutcome(node, "true_outcome", node.missing_outcome)
  assert.equal(changed.true_outcome, "missing")
  assert.equal(changed.missing_outcome, "true")
  assert.deepEqual(assignOutcome(changed, "missing_outcome", "missing"), node)
})

test("a rename cannot capture an unbound name or push the expression past its limit", () => {
  assert.equal(renameConditionInput("x > 0 and y > 0", "x", "y"), null)
  assert.equal(renameConditionInput(`x == "y"`, "x", "y"), `y == "y"`)
  assert.equal(renameConditionInput(`x == "${"a".repeat(993)}"`, "x", "longer"), null)
})

test("the builder offers compatible checks without overwriting an existing source", () => {
  const node = createGraphNode("condition", "condition", "")
  assert.ok(node.kind === "condition")
  node.inputs = {
    request: { kind: "input", key: "prompt" },
    limit: { kind: "literal", value: 3 },
    accepted: { kind: "literal", value: true },
    items: { kind: "literal", value: [] },
    result: { kind: "reference", node_id: "read", field: "result" },
  }
  const graph = { nodes: [node], needs: [], artifact_outputs: [], edges: [], parameters: ["limit", "count"].map(key => ({
    key, label: key, type: "integer" as const, required: true, choices: [], default: null,
  })) }
  const sources = conditionSources(node, graph)
  assert.deepEqual(sources.map(s => s.value), ["request", "limit", "accepted", "items", "result", "count"])
  assert.equal(sources[0].direct.includes(">"), false)
  assert.ok(sources[0].ops.includes(">"))
  const edge = { id: "route", source_node_id: node.id, on_outcome: node.true_outcome, target_node_id: null }
  const dag = conditionSources(node, { ...graph, edges: [edge, { ...edge, id: "parallel" }] })
  assert.equal(dag[0].ops.includes(">"), false)
  assert.ok(sources[0].ops.includes("notBlank"))
  assert.equal(sources[1].binding.kind, "literal")
  assert.deepEqual(sources[1].ops, sources[5].ops)
  assert.deepEqual(sources[2].ops, ["is True", "is False"])
  assert.deepEqual(sources[3].ops, ["length >", "length =="])
  assert.deepEqual(sources[4].ops, allowedComparisons("unknown"))
})

test("exclusive branch outputs remain unknown typed in the condition builder", () => {
  const node = createGraphNode("condition", "condition", "")
  assert.equal(node.kind, "condition")
  if (node.kind !== "condition") return
  node.inputs.result = { kind: "exclusive_reference", sources: [
    { kind: "reference", node_id: "a", field: "value" },
    { kind: "reference", node_id: "b", field: "value" },
  ] }
  const sources = conditionSources(node, { nodes: [node], needs: [], artifact_outputs: [], edges: [], parameters: [] })
  assert.deepEqual(sources.find(source => source.value === "result")?.ops, allowedComparisons("unknown"))
})

test("the rule accounts for the server tree limit before the character limit", () => {
  for (const [part, count] of [["x > 0", 50], ["len(x) > 0", 31]] as const) {
    const rule = readRule(Array(count).fill(part).join(" and "))
    assert.ok(rule)
    assert.equal(ruleLimit(rule), null)
    rule.checks.push(rule.checks[0])
    assert.equal(ruleLimit(rule), "condition.tooMany")
  }
})
