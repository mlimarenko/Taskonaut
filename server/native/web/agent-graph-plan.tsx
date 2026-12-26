import { useEffect, useId, useMemo, useRef, useState } from "react"
import { ListChecks } from "lucide-react"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui"
import { previewAgentGraphPlan, type AgentGraphDefinitionOutput } from "./generated/api"
import { ApiError } from "./api"
import { formatNumber, localizedError, useI18n } from "./i18n"
import { PlanToolGapLine } from "./agent-graph-plan-gap"
import "./agent-graph-plan.css"

type Plan = NonNullable<Awaited<ReturnType<typeof previewAgentGraphPlan>>["data"]>
type PlanNode = Plan["nodes"][number]

type PreviewState =
  | { key: string; status: "loading" }
  | { key: string; status: "ready"; plan: Plan }
  | { key: string; status: "error"; reason: unknown }

function outcomeTargets(definition: AgentGraphDefinitionOutput, source: string, outcome: string) {
  return definition.edges.flatMap(edge => edge.source_node_id === source && edge.on_outcome === outcome && edge.target_node_id !== null
    ? [edge.target_node_id]
    : [])
}

// Waits are the server-owned unmet needs. The English reason stays an API
// diagnostic for the engine and is never parsed or shown here.
function PlanNodeWait({ wait, labels, artifactNames }: {
  wait: PlanNode["waits"][number]
  labels: Map<string, string>
  artifactNames: Map<string, string>
}) {
  const { t } = useI18n()
  const name = labels.get(wait.source_node_id) ?? wait.source_node_id
  const artifacts = wait.artifact_ids.map(artifact => artifactNames.get(artifact) ?? artifact)
  return <p className="agent-graph-plan-wait">{artifacts.length
    ? t("editor.planWaitArtifacts", { name, artifacts: artifacts.join(", ") })
    : t("editor.planWaitCompletion", { name })}</p>
}

function PlanNodeRow({ node, labels, artifactNames }: {
  node: PlanNode
  labels: Map<string, string>
  artifactNames: Map<string, string>
}) {
  const { t } = useI18n()
  const occurrences = new Map<string, number>()
  for (const item of node.received) occurrences.set(item.name, (occurrences.get(item.name) ?? 0) + 1)
  return <li className="agent-graph-plan-node">
    <div className="agent-graph-plan-node-head">
      <span className="agent-graph-plan-node-name">{labels.get(node.node_id) ?? node.node_id}</span>
      <code>{node.node_id}</code>
    </div>
    {node.received.length > 0 && <p className="agent-graph-plan-received">
      <span>{t("editor.planReceives")}</span>
      {node.received.map(item => <code key={`${item.node_id}:${item.artifact_id}`} title={labels.get(item.node_id) ?? item.node_id}>
        {item.name}{(occurrences.get(item.name) ?? 0) > 1 ? ` · ${labels.get(item.node_id) ?? item.node_id}` : ""}
      </code>)}
    </p>}
    {node.tool_gaps.map(gap => <PlanToolGapLine key={gap.operation} gap={gap} />)}
    {node.state === "blocked" && (node.waits.length
      ? node.waits.map(wait => <PlanNodeWait key={`${wait.source_node_id}:${wait.artifact_ids.join(",")}`}
        wait={wait} labels={labels} artifactNames={artifactNames} />)
      : <p className="agent-graph-plan-wait">{t("editor.planWaitGeneric")}</p>)}
  </li>
}

/** Only an API failure has an owned localized explanation; anything else keeps the generic notice. */
export function PlanFailure({ reason }: { reason: unknown }) {
  const { t } = useI18n()
  return <p>{reason instanceof ApiError ? localizedError(reason) : t("editor.planError")}</p>
}

/**
 * Read-only plan check for the current draft. It never saves, publishes or runs
 * a node, and it keeps entry and outcome choices local to this dialog.
 */
export function GraphPlanButton({ definition, disabled = false }: { definition: AgentGraphDefinitionOutput; disabled?: boolean }) {
  const { t } = useI18n()
  const id = useId()
  const [open, setOpen] = useState(false)
  const [inspect, setInspect] = useState("")
  const [outcomes, setOutcomes] = useState<Record<string, string>>({})
  const [attempt, setAttempt] = useState(0)
  const [preview, setPreview] = useState<PreviewState>({ key: "", status: "loading" })
  const opener = useRef<HTMLButtonElement>(null)
  const firstOutcome = useRef<HTMLButtonElement>(null)
  const dryRunSummary = useRef<HTMLElement>(null)
  const labels = useMemo(() => new Map(definition.nodes.map(node => [node.id, node.label] as const)), [definition])
  const artifactNames = useMemo(() => new Map(definition.artifact_outputs.map(item => [item.id, item.name] as const)), [definition])
  // Allowed entries join this field when the inputs owner exposes them. Until
  // then the saved entry is the only normal starting point; inspecting another
  // step stays an explicit administrator dry run.
  const savedEntry = definition.nodes.some(node => node.id === definition.entry_node_id)
    ? definition.entry_node_id
    : definition.nodes[0]?.id ?? ""
  const activeEntry = inspect && definition.nodes.some(node => node.id === inspect) ? inspect : savedEntry
  const choiceNodes = definition.nodes.filter(node => node.outcomes.length > 1)
  const requestOutcomes = useMemo(() => {
    const accepted: Record<string, string> = {}
    for (const node of definition.nodes) {
      const chosen = outcomes[node.id]
      if (chosen && node.outcomes.includes(chosen)) accepted[node.id] = chosen
    }
    return accepted
  }, [outcomes, definition.nodes])
  const definitionKey = useMemo(() => JSON.stringify({
    entry: definition.entry_node_id,
    nodes: definition.nodes.map(node => [node.id, node.label, node.outcomes]),
    edges: definition.edges.map(edge => [edge.source_node_id, edge.on_outcome, edge.target_node_id]),
    needs: definition.needs.map(need => [need.node_id, need.source_node_id, need.artifact_ids]),
    artifacts: definition.artifact_outputs.map(item => [item.node_id, item.id, item.name]),
  }), [definition])
  const requestKey = useMemo(() => JSON.stringify({ definition: definitionKey, entry: activeEntry, outcomes: requestOutcomes }),
    [definitionKey, activeEntry, requestOutcomes])
  const current = preview.key === requestKey ? preview : { key: requestKey, status: "loading" as const }
  const plan = current.status === "ready" ? current.plan : null
  const planned = plan ? plan.nodes.filter(node => node.state === "planned") : []
  const blocked = plan ? plan.nodes.filter(node => node.state === "blocked") : []
  const skipped = plan ? plan.nodes.filter(node => node.state === "skipped") : []
  const waves = useMemo(() => {
    const groups = new Map<number, PlanNode[]>()
    for (const node of plan?.nodes ?? []) {
      if (node.state !== "planned" || node.wave === null) continue
      const wave = groups.get(node.wave) ?? []
      wave.push(node)
      groups.set(node.wave, wave)
    }
    return [...groups.entries()].sort(([left], [right]) => left - right)
  }, [plan])

  useEffect(() => {
    if (!open || !activeEntry) return
    const controller = new AbortController()
    setPreview({ key: requestKey, status: "loading" })
    void previewAgentGraphPlan({
      body: { definition, entry_node_id: activeEntry, outcomes: requestOutcomes },
      signal: controller.signal,
    }).then(({ data }) => {
      if (controller.signal.aborted) return
      setPreview(data
        ? { key: requestKey, status: "ready", plan: data }
        : { key: requestKey, status: "error", reason: null })
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) setPreview({ key: requestKey, status: "error", reason })
    })
    return () => controller.abort()
  }, [open, activeEntry, definition, requestOutcomes, requestKey, attempt])

  const openPlan = () => {
    setInspect("")
    setOutcomes({})
    setAttempt(0)
    setPreview({ key: "", status: "loading" })
    setOpen(true)
  }
  const chooseOutcome = (nodeId: string, value: string, first: string) => {
    setOutcomes(previous => {
      const next = { ...previous }
      if (value === first) delete next[nodeId]
      else next[nodeId] = value
      return next
    })
  }
  const retry = () => {
    setPreview({ key: requestKey, status: "loading" })
    setAttempt(value => value + 1)
  }

  return <>
    <Button ref={opener} type="button" variant="outline" disabled={disabled} onClick={openPlan}
      title={t("editor.planCheck")} aria-label={t("editor.planCheck")}>
      <ListChecks aria-hidden="true" />
      <span className="agent-graph-action-full">{t("editor.planCheck")}</span>
      <span className="agent-graph-action-short" aria-hidden="true">{t("editor.planCheckShort")}</span>
    </Button>
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent className="native-settings-dialog agent-graph-plan" data-slot="dialog-content" closeLabel={t("common.close")}
        onOpenAutoFocus={event => {
          const target = firstOutcome.current ?? dryRunSummary.current
          if (!target) return
          event.preventDefault()
          target.focus({ preventScroll: true })
        }}
        onCloseAutoFocus={event => {
          event.preventDefault()
          if (opener.current?.isConnected) opener.current.focus({ preventScroll: true })
        }}>
        <DialogHeader>
          <DialogTitle>{t("editor.planCheck")}</DialogTitle>
          <DialogDescription>{t("editor.planLead")}</DialogDescription>
        </DialogHeader>
        <div className="agent-graph-plan-layout">
          <div className="agent-graph-plan-controls">
            {savedEntry ? <div className="ns-field">
              <p className="agent-graph-plan-field-label">{t("editor.planEntry")}</p>
              <p className="agent-graph-plan-entry" id={`${id}-entry`}>
                <span>{labels.get(savedEntry) ?? savedEntry}</span> <code>{savedEntry}</code>
              </p>
              <p id={`${id}-entry-help`} className="agent-graph-plan-hint">{t("editor.planEntryHelp")}</p>
            </div> : <p className="agent-graph-plan-empty" role="status">{t("editor.planUnavailable")}</p>}
            {definition.nodes.length > 1 && <details className="agent-graph-plan-dry-run">
              <summary ref={dryRunSummary}>{t("editor.planDryRun")}</summary>
              <p className="agent-graph-plan-hint">{t("editor.planDryRunHelp")}</p>
              <div className="ns-field">
                <Label htmlFor={`${id}-inspect`}>{t("editor.planInspectEntry")}</Label>
                <Select value={activeEntry} onValueChange={value => setInspect(value === savedEntry ? "" : value)}>
                  <SelectTrigger id={`${id}-inspect`}><SelectValue /></SelectTrigger>
                  <SelectContent>{definition.nodes.map(node => <SelectItem key={node.id} value={node.id}>
                    {node.label} · {node.id}{node.id === savedEntry ? ` · ${t("editor.planUseSavedEntry")}` : ""}
                  </SelectItem>)}</SelectContent>
                </Select>
              </div>
            </details>}
            {choiceNodes.length > 0 && <fieldset className="agent-graph-plan-outcomes">
              <legend>{t("editor.planOutcomes")}</legend>
              <p className="agent-graph-plan-hint">{t("editor.planOutcomesHelp")}</p>
              {choiceNodes.map((node, index) => {
                const value = requestOutcomes[node.id] ?? node.outcomes[0]
                const targets = outcomeTargets(definition, node.id, value).map(target => labels.get(target) ?? target)
                return <div className="ns-field" key={node.id}>
                  <Label htmlFor={`${id}-outcome-${node.id}`}>{node.label}</Label>
                  <Select value={value} onValueChange={next => chooseOutcome(node.id, next, node.outcomes[0])}>
                    <SelectTrigger id={`${id}-outcome-${node.id}`} ref={index === 0 ? firstOutcome : undefined}><SelectValue /></SelectTrigger>
                    <SelectContent>{node.outcomes.map(outcome => <SelectItem key={outcome} value={outcome}>{outcome}</SelectItem>)}</SelectContent>
                  </Select>
                  <p className="agent-graph-plan-hint">{targets.length ? `→ ${targets.join(", ")}` : t("editor.planEndBranch")}</p>
                </div>
              })}
            </fieldset>}
          </div>
          <section className="agent-graph-plan-result" aria-label={t("editor.planOrder")}>
            <h3>{t("editor.planOrder")}</h3>
            {!savedEntry ? <p className="agent-graph-plan-empty" role="status">{t("editor.planUnavailable")}</p>
              : current.status === "loading" ? <p className="agent-graph-plan-loading" role="status">{t("editor.planLoading")}</p>
                : current.status === "error" ? <div className="agent-graph-plan-error" role="alert">
                  <PlanFailure reason={current.reason} />
                  <Button type="button" variant="outline" size="sm" onClick={retry}>{t("editor.planRetry")}</Button>
                </div>
                  : <>{activeEntry !== savedEntry && <p className="agent-graph-plan-dry-run-note" role="status">
                    {t("editor.planDryRunResult", { name: labels.get(activeEntry) ?? activeEntry })}
                  </p>}
                    {waves.length ? <ol className="agent-graph-plan-waves" aria-label={t("editor.planOrder")}>
                    {waves.map(([wave, nodes]) => <li className="agent-graph-plan-wave" key={wave}>
                      <span className="agent-graph-plan-wave-number" aria-label={t("editor.planWave", { number: formatNumber(wave) })}>
                        {formatNumber(wave)}
                      </span>
                      <div className="agent-graph-plan-wave-body">
                        {nodes.length > 1 && <p className="agent-graph-plan-parallel">{t("editor.planParallel")}</p>}
                        <ul className="agent-graph-plan-nodes">{nodes.map(node => <PlanNodeRow key={node.node_id} node={node} labels={labels} artifactNames={artifactNames} />)}</ul>
                      </div>
                    </li>)}
                  </ol> : <p className="agent-graph-plan-empty" role="status">{t("editor.planEmpty")}</p>}
                    {blocked.length > 0 && <section className="agent-graph-plan-blocked" aria-labelledby={`${id}-blocked`}>
                      <h4 id={`${id}-blocked`}>{t("editor.planBlocked")}</h4>
                      <ul>{blocked.map(node => <PlanNodeRow key={node.node_id} node={node} labels={labels} artifactNames={artifactNames} />)}</ul>
                    </section>}
                    {skipped.length > 0 && <details className="agent-graph-plan-skipped">
                      <summary>{t("editor.planSkipped", { total: formatNumber(skipped.length) })}</summary>
                      <ul>{skipped.map(node => <li key={node.node_id}>
                        <span>{labels.get(node.node_id) ?? node.node_id}</span> <code>{node.node_id}</code>
                      </li>)}</ul>
                    </details>}
                    <p className="agent-graph-plan-summary" role="status">{t("editor.planSummary", {
                      planned: formatNumber(planned.length), blocked: formatNumber(blocked.length), skipped: formatNumber(skipped.length),
                    })}</p>
                  </>}
          </section>
        </div>
        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => setOpen(false)}>{t("common.close")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </>
}
