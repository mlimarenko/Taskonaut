import { Button } from "@piping-space/ui"
import { useI18n } from "./i18n"
import { incomingTransitions } from "./agent-graph-editor-state"
import type { AgentGraphDefinitionOutput } from "./generated/api"

type Node = AgentGraphDefinitionOutput["nodes"][number]
type Edge = AgentGraphDefinitionOutput["edges"][number]

export function AgentGraphIncomingTransitions({ node, nodes, edges, onOpen, disabled = false }: {
  node: Node; nodes: readonly Node[]; edges: readonly Edge[]
  /** Without a caller the list stays readable; with one it opens the source route. */
  onOpen?: (sourceId: string, outcome: string) => void
  disabled?: boolean
}) {
  const { t } = useI18n()
  const incoming = incomingTransitions(nodes, edges, node.id)
  if (!incoming.length) return null
  return <section className="agent-graph-incoming">
    <h4>{t("editor.incoming")}</h4>
    <ul>{incoming.map(item => <li key={item.id}>
      {onOpen
        ? <Button type="button" variant="ghost" size="sm" className="agent-graph-incoming-link" disabled={disabled}
          onClick={() => onOpen(item.sourceId, item.outcome)}>
          <span>{item.sourceLabel}</span>
          <span className="agent-graph-next-step-arrow" aria-hidden="true">·</span>
          <span className="agent-graph-next-step-outcome">{item.outcome}</span>
        </Button>
        : <span className="agent-graph-incoming-record">
          <span>{item.sourceLabel}</span>
          <span className="agent-graph-next-step-arrow" aria-hidden="true">·</span>
          <span className="agent-graph-next-step-outcome">{item.outcome}</span>
        </span>}
    </li>)}</ul>
  </section>
}
