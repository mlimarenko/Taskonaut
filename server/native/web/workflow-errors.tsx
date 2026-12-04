import React from "react"
import { Button } from "@piping-space/ui"
import { validationIssues } from "./api"
import { localizedError, useI18n } from "./i18n"
import type { AgentGraphDefinitionOutput } from "./generated/api"

/** Drop transport prefixes so the validation sentence reads as the cause. */
function issueMessage(message: string): string {
  return message.replace(/^(?:Value error|Assertion failed),\s*/i, "")
}

/** Authored cause copy for stable backend diagnostic types; never inferred from a node kind. */
const causes: Partial<Record<string, { field: "editor.field.timeout"; message: "editor.cause.waitTimeout" }>> = {
  wait_timeout_exceeds_deadline: { field: "editor.field.timeout", message: "editor.cause.waitTimeout" },
}

export function WorkflowErrors({ error, nodes, onSelect, selectionDisabled = false }: {
  error: unknown; nodes?: AgentGraphDefinitionOutput["nodes"]; onSelect?: (id: string) => void; selectionDisabled?: boolean
}) {
  const { t } = useI18n()
  if (!error) return null
  const issues = validationIssues(error)
  if (issues.length === 0) return <div role="alert" className="ns-error"><p>{localizedError(error)}</p></div>
  const fieldLabels: Record<string, string> = {
    wait: t("editor.field.wait"),
    timeout_seconds: t("editor.field.timeout"),
    predicate: t("editor.field.predicate"),
    outcomes: t("editor.field.outcomes"),
    selection: t("editor.field.selection"),
    command: t("editor.field.command"),
    inputs: t("editor.field.inputs"),
    outputs: t("editor.field.outputs"),
    edges: t("editor.field.edges"),
    limits: t("editor.field.limits"),
    parameters: t("editor.field.parameters"),
    name: t("editor.field.name"),
    id: t("editor.field.id"),
  }
  const detail = issues.map(issue => `${issue.loc.join(".")}: ${issue.msg}`).join("\n")
  return <div role="alert" className="ns-error agent-graph-issues">
    <p>{t("editor.validationFailed")}</p>
    <ul>{issues.map((issue, index) => {
      const nodeIndex = issue.loc[issue.loc.indexOf("nodes") + 1]
      const node = typeof nodeIndex === "number" ? nodes?.[nodeIndex] : undefined
      const cause = causes[issue.type]
      const field = [...issue.loc].reverse().find(part => typeof part === "string" && part !== "body")
      const fieldLabel = cause ? t(cause.field) : typeof field === "string" ? fieldLabels[field] : undefined
      return <li key={index}>
        <p className="agent-graph-issue-head"><strong>{node ? node.label : t("editor.validationGraph")}</strong>{fieldLabel && <span> · {fieldLabel}</span>}</p>
        <p className="agent-graph-issue-message">{cause ? t(cause.message) : issueMessage(issue.msg)}</p>
        {node && onSelect && <Button type="button" variant="outline" size="sm" disabled={selectionDisabled} onClick={() => { if (!selectionDisabled) onSelect(node.id) }}>{t("editor.showNode", { id: node.label })}</Button>}
      </li>
    })}</ul>
    <details className="agent-graph-issue-detail"><summary>{t("editor.validationDetails")}</summary><pre><code>{detail}</code></pre></details>
  </div>
}
