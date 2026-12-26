import assert from "node:assert/strict"
import test from "node:test"
import type { AgentGraphDefinitionOutput } from "./generated/api"
import {
  addGraphParameter, addParameterChoice, authoredParameters, changeGraphParameterType, graphParameterIssues,
  maxGraphParameters, nextParameterKey, parseParameterInteger, removeGraphParameter, setParameterDefault,
  updateGraphParameter, withAuthoredParameters,
} from "./agent-graph-parameters-model.ts"

const definition = {
  id: "graph", name: "Graph", entry_node_id: "entry", nodes: [], edges: [], entries: [],
  artifact_outputs: [], needs: [], parameters: [], allow_entry_override: false, require_youtrack_issue: false,
  result_contract: null, system_policy: "native-v1",
  limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
} as unknown as AgentGraphDefinitionOutput

test("an unchanged document reads as no parameters and writes only the additive field", () => {
  assert.deepEqual(authoredParameters(definition), [])
  const written = withAuthoredParameters(definition, [])
  assert.deepEqual(written.parameters, [])
  assert.equal(written.id, "graph")
})

test("parameter keys are stable, unique and bounded", () => {
  assert.equal(nextParameterKey([]), "param")
  assert.equal(nextParameterKey([{ key: "param" }]), "param_2")
  assert.equal(nextParameterKey([{ key: "param" }, { key: "param_2" }]), "param_3")

  let value = definition
  for (let index = 0; index < maxGraphParameters; index += 1) value = addGraphParameter(value)
  assert.equal(authoredParameters(value).length, maxGraphParameters)
  assert.equal(authoredParameters(addGraphParameter(value)).length, maxGraphParameters)
})

test("adding, updating and removing one declaration preserves the others", () => {
  const added = addGraphParameter(definition)
  assert.equal(authoredParameters(added)[0].key, "param")
  const renamed = updateGraphParameter(added, 0, { key: "ticket", label: "Ticket", type: "integer" })
  assert.deepEqual(authoredParameters(renamed), [{
    key: "ticket", label: "Ticket", type: "integer", required: false, default: null, choices: [],
  }])
  const required = updateGraphParameter(renamed, 0, { required: true })
  assert.equal(authoredParameters(required)[0].required, true)
  assert.equal(authoredParameters(required)[0].default, null)
  assert.deepEqual(authoredParameters(removeGraphParameter(required, 0)), [])
})

test("false, zero and empty string stay real defaults", () => {
  const boolean = { key: "flag", label: "Flag", type: "boolean" as const, required: false, default: null, choices: [] }
  const integer = { key: "count", label: "Count", type: "integer" as const, required: false, default: null, choices: [] }
  const string = { key: "note", label: "Note", type: "string" as const, required: false, default: null, choices: [] }

  assert.equal(setParameterDefault(boolean, true).default, false)
  assert.equal(setParameterDefault(integer, true).default, 0)
  assert.equal(setParameterDefault(string, true).default, "")
  assert.equal(setParameterDefault({ ...integer, choices: [7, 8] }, true).default, 7)
  assert.equal(setParameterDefault({ ...boolean, choices: [true] }, true).default, true)
  assert.equal(setParameterDefault(boolean, false).default, null)
})

test("a type change clears values instead of coercing them", () => {
  const parameter = { key: "value", label: "Value", type: "string" as const, required: false, default: "x", choices: ["x"], folder_defaults: { Docs: "x" } }
  assert.deepEqual(changeGraphParameterType(parameter, "integer"), {
    key: "value", label: "Value", type: "integer", required: false, default: null, choices: [],
  })
  assert.equal(changeGraphParameterType(parameter, "string"), parameter)
})

test("integer drafts reject fractions, exponents and unsafe values", () => {
  assert.equal(parseParameterInteger("0"), 0)
  assert.equal(parseParameterInteger("-9007199254740991"), -9007199254740991)
  assert.equal(parseParameterInteger("1.5"), null)
  assert.equal(parseParameterInteger("1e3"), null)
  assert.equal(parseParameterInteger("9007199254740992"), null)
  assert.equal(parseParameterInteger(""), null)
})

test("local issues name duplicates, reserved keys and inconsistent defaults", () => {
  const good = { key: "size", label: "Size", type: "integer" as const, required: false, default: 1, choices: [1, 2] }
  assert.deepEqual(graphParameterIssues(good, [good]), [])

  assert.deepEqual(graphParameterIssues({ ...good, key: "Bad" }, []), ["invalidKey"])
  assert.deepEqual(graphParameterIssues(good, [good, { ...good }]), ["duplicateKey"])
  assert.deepEqual(graphParameterIssues({ ...good, key: "api_key" }, []), ["reservedKey"])
  assert.deepEqual(graphParameterIssues({ ...good, default: 3 }, [good]), ["defaultNotChoice"])
  assert.deepEqual(graphParameterIssues({ ...good, choices: [1, 1] }, [good]), ["duplicateChoice"])
  assert.deepEqual(graphParameterIssues({ ...good, required: true }, [good]), [])
})

test("a required parameter may resolve through a false, zero or empty default", () => {
  for (const parameter of [
    { key: "flag", label: "Flag", type: "boolean" as const, required: true, default: false, choices: [] },
    { key: "count", label: "Count", type: "integer" as const, required: true, default: 0, choices: [] },
    { key: "note", label: "Note", type: "string" as const, required: true, default: "", choices: [] },
  ]) {
    assert.deepEqual(graphParameterIssues(parameter, [parameter]), [])
    const authored = withAuthoredParameters(definition, [parameter])
    const updated = updateGraphParameter(authored, 0, { required: true })
    assert.equal(authoredParameters(updated)[0].default, parameter.default)
  }
})

test("choices are bounded and typed", () => {
  const base = { key: "value", label: "Value", type: "string" as const, required: false, default: null, choices: [] }
  const added = addParameterChoice(base)
  assert.deepEqual(added.choices, [""])
  assert.deepEqual(addParameterChoice({ ...base, choices: Array(32).fill("x") }), { ...base, choices: Array(32).fill("x") })
})
