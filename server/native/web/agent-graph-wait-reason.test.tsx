import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { AgentGraphDefinitionOutput, GraphLimitsOutput } from "./generated/api"
import { createGraphNode } from "./agent-graph-fields-model"
import { externalEventWaitDraft, waitReasonFieldId } from "./agent-graph-editor-state"
import { GraphNodeFields } from "./agent-graph-fields"
import { setLocale } from "./i18n"

const limits: GraphLimitsOutput = { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 }

function waitNode(kind: "timer" | "read_predicate" | "question" | "approval" | "external_event", reason: string) {
  const node = createGraphNode("wait", kind, "")
  if (node.kind !== "wait") throw new Error("expected wait")
  const waits = {
    timer: { kind: "timer", duration_seconds: 1 },
    read_predicate: { kind: "read_predicate", operation: "read", grant_id: "grant", predicate: "true", interval_seconds: 1, max_attempts: 1 },
    question: { kind: "question", question: "Continue?" },
    approval: { kind: "approval", message: "Approve" },
    external_event: externalEventWaitDraft(),
  } as const
  return { ...node, reason, wait: structuredClone(waits[kind]) } as typeof node
}

function definition(node: AgentGraphDefinitionOutput["nodes"][number]): AgentGraphDefinitionOutput {
  return {
    id: "process", name: "Process", internal: false, retired: false, entry_node_id: node.id, nodes: [node],
    edges: node.outcomes.map(on_outcome => ({ id: `end-${on_outcome}`, source_node_id: node.id, on_outcome, target_node_id: null })),
    limits: { ...limits }, allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
    artifact_outputs: [], needs: [], entries: [], parameters: [], starters: [],
  }
}

function render(node: AgentGraphDefinitionOutput["nodes"][number]) {
  return renderToStaticMarkup(<GraphNodeFields node={node} nodes={[node]} definition={definition(node)}
    graphLimits={limits} models={[]} tools={[]} grants={[]} onChange={() => {}} onDefinitionChange={() => {}} />)
}

test("every wait kind exposes one programmatic and visible required reason field", () => {
  for (const kind of ["timer", "read_predicate", "question", "approval", "external_event"] as const) {
    for (const [locale, label] of [["en", "Reason"], ["ru", "Причина"]] as const) {
      setLocale(locale)
      const node = waitNode(kind, "Wait for the synthetic event")
      const markup = render(node)
      const field = waitReasonFieldId(kind)
      assert.ok(markup.includes(label), `${locale} ${kind} label`)
      assert.ok(markup.includes(`<span class="ns-required" aria-hidden="true"> *</span>`), `${locale} ${kind} visible required state`)
      assert.match(markup, new RegExp(`id="${field}"[^>]*required`), `${locale} ${kind} programmatic required state`)
      assert.match(markup, new RegExp(`id="${field}"[^>]*value="Wait for the synthetic event"`), `${locale} ${kind} value`)
    }
  }
  setLocale("en")
})

test("a nonempty reason keeps the field valid and blank reason remains the only rejected value", () => {
  setLocale("en")
  const filled = render(waitNode("timer", "Wait for the synthetic event"))
  assert.match(filled, /id="wait-reason-timer"[^>]*required/)
  assert.match(filled, /id="wait-reason-timer"[^>]*value="Wait for the synthetic event"/)
  const blank = render(waitNode("timer", ""))
  assert.match(blank, /id="wait-reason-timer"[^>]*required/)
  assert.match(blank, /id="wait-reason-timer"[^>]*value=""/)
})
