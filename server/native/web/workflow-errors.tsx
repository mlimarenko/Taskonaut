import React from "react"
import { Button } from "@piping-space/ui"
import { validationIssues } from "./api"
import { localizedError, useI18n } from "./i18n"
import type { AgentGraphDefinitionOutput } from "./generated/api"

export function WorkflowErrors({ error, nodes, onSelect, selectionDisabled = false }: {
  error: unknown; nodes?: AgentGraphDefinitionOutput["nodes"]; onSelect?: (id: string) => void; selectionDisabled?: boolean
}) {
  const { t } = useI18n()
  if (!error) return null
  const issues = validationIssues(error)
  return <div role="alert" className="ns-error"><p>{localizedError(error)}</p>
    {issues.length > 0 && <ul>{issues.map((issue, index) => {
      const nodeIndex = issue.loc[issue.loc.indexOf("nodes") + 1]
      const node = typeof nodeIndex === "number" ? nodes?.[nodeIndex] : undefined
      return <li key={index}><code>{issue.loc.join(".")}</code>: {issue.msg}
        {node && onSelect && <Button type="button" variant="ghost" size="sm" disabled={selectionDisabled} onClick={() => { if (!selectionDisabled) onSelect(node.id) }}>{t("editor.showNode", { id: node.id })}</Button>}
      </li>
    })}</ul>}
  </div>
}
