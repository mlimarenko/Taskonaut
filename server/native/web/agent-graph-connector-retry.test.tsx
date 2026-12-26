import test from "node:test"
import assert from "node:assert/strict"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { ConnectorRetryEditor, GraphConnectorRetry, retryPolicyForMode, retainUsedRetryOverrides } from "./agent-graph-connector-retry"
import { GraphNodeFields } from "./agent-graph-fields"
import { createGraphNode } from "./agent-graph-fields-model"
import { setLocale } from "./i18n"
import type { AgentGraphDefinitionOutput, ConnectorRetryPolicyOutput } from "./generated/api"

const policy: ConnectorRetryPolicyOutput = { max_attempts: 6, window_seconds: 900, initial_interval_seconds: 5, multiplier: 6, max_interval_seconds: 900, retry_on: ["network", "timeout", "rate_limit", "server_error"] }
const report = () => {}
test("removing the last step using a connection removes only its retry override", () => {
  const definition = { nodes: [{ kind: "deterministic", grant_id: "a" }],
    connector_retry_overrides: { a: policy, b: policy } } as unknown as AgentGraphDefinitionOutput
  const next = retainUsedRetryOverrides(definition)
  assert.deepEqual(next.connector_retry_overrides, { a: policy })
  assert.equal(retainUsedRetryOverrides(next), next)
  assert.equal(retainUsedRetryOverrides({ ...next, nodes: [] }).connector_retry_overrides, undefined)
  assert.equal(definition.connector_retry_overrides?.b, policy)
})
test("custom policy exposes bounds, categories and deadline warning", () => {
  setLocale("en")
  const html = renderToStaticMarkup(<ConnectorRetryEditor label="Step" value={policy} deadline={30} report={report} onChange={() => {}} />)
  assert.match(html, /Maximum attempts \(including the first\)/)
  assert.match(html, /max="20"/)
  assert.match(html, /Network errors/)
  assert.match(html, /step deadline \(30 seconds\) is shorter/)
})
test("process policy lists only grants used by deterministic steps without mutating draft", () => {
  setLocale("en")
  const definition = { nodes: [{ kind: "deterministic", grant_id: "grant-a" }, { kind: "agent", grant_id: "other" }] } as unknown as AgentGraphDefinitionOutput
  const before = JSON.stringify(definition)
  const html = renderToStaticMarkup(<GraphConnectorRetry definition={definition} grants={[]} onChange={() => assert.fail("render changed draft")} report={report} />)
  assert.match(html, /Connection used by a deterministic step/)
  assert.doesNotMatch(html, /other/)
  assert.equal(JSON.stringify(definition), before)
})

test("custom override starts with the effective inherited settings", () => {
  const inherited = { ...policy, window_seconds: 45, retry_on: ["timeout"] as ConnectorRetryPolicyOutput["retry_on"] }
  assert.deepEqual(retryPolicyForMode("custom", undefined, inherited), inherited)
  assert.notEqual(retryPolicyForMode("custom", undefined, inherited)?.retry_on, inherited.retry_on)
})

test("turning off a broken override never hides invalid categories or intervals", () => {
  const invalid = { ...policy, retry_on: [], max_interval_seconds: 1 }
  assert.deepEqual(retryPolicyForMode("off", invalid), { ...policy, max_attempts: 1 })
  assert.equal(retryPolicyForMode("inherit", invalid), undefined)
})

test("deterministic step editor exposes inherited retry deadline warning", () => {
  setLocale("en")
  const created = createGraphNode("deterministic", "connector", "")
  if (created.kind !== "deterministic") throw new Error("expected deterministic step")
  const node = { ...created, grant_id: "grant-a", limits: { ...created.limits, deadline_seconds: 30 } }
  const limits = { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 }
  const definition = { nodes: [node], limits, edges: [], needs: [], artifact_outputs: [], parameters: [], connector_retry: policy } as unknown as AgentGraphDefinitionOutput
  const html = renderToStaticMarkup(<GraphNodeFields node={node} nodes={[node]} definition={definition} graphLimits={limits}
    models={[]} tools={[]} grants={[]} onChange={() => {}} onDefinitionChange={() => {}} />)
  assert.match(html, /Step override/)
  assert.match(html, /step deadline \(30 seconds\) is shorter/)
})
