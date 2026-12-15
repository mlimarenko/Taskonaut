import React, { useEffect, useId, useRef, useState } from "react"
import { SkillMarkdown } from "./skill-markdown"
import { Check, ChevronDown, ChevronRight, Circle, Copy, Terminal, X } from "lucide-react"
import { Button } from "@/components/ui"
import { Card } from "@/components/ui/card"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import type { WorkProgress } from "./use-work-progress"
import type { TurnEvidence } from "./generated/api"
import type { LiveTranscript } from "./live-transcript"
import { AgentAvatar, AgentPanelAction } from "./workspace"
import { currentWorkTool, liveWorkText, workItems, type AgentProgress, type ToolProgress, type WorkSegment } from "./work-timeline"
import type { ActionSelection } from "./workspace-types"
import { useI18n, t, formatDate, formatNumber } from "./i18n"
import { closeDetailsOnEscape, closeLayerOnEscape } from "./disclosure"
import { AgentGraphRun, runInspectorOpenRequested, type RunSource } from "./agent-graph-run"
import { formatDuration } from "./agent-graph-run-presentation"
import type { VisitActivity } from "./agent-graph-timeline-model"
import { toolLabel } from "./tool-labels"
import { TurnFailure, type TurnFailureInput } from "./turn-failure"
import "./turn-progress.css"

const activeStates = ["starting", "running", "saving", "stopping"]
export function ModelEvidence({ turn }: { turn: TurnEvidence }) {
  const { t } = useI18n()
  const usageLabels = { requests: t("workspace.usageRequests"), tool_calls: t("workspace.usageToolCalls"), input_tokens: t("workspace.usageInputTokens"), output_tokens: t("workspace.usageOutputTokens"), cache_read_tokens: t("workspace.usageCachedTokens"), cache_write_tokens: t("workspace.usageCacheWriteTokens") }
  const entries = Object.entries(usageLabels).map(([key, label]) => ({ key, label, value: turn.usage[key] }))
  const available = entries.filter(({ value }) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0)
  const counter = (value: unknown) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? formatNumber(value) : t("workspace.unavailable")
  return <section className="model-evidence" aria-label={t("workspace.modelEvidence")}>
    <div className="model-evidence-head">
      <h3>{t("workspace.modelAndUsage")}</h3>
      <p><code>{turn.model || t("workspace.unavailable")}</code><span aria-hidden="true"> · </span>{statusLabel(turn.status)}</p>
    </div>
    {available.length
      ? <dl className="model-evidence-metrics">{available.map(({ key, label, value }) =>
        <div key={key}><dt>{label}</dt><dd>{counter(value)}</dd></div>)}</dl>
      : <p className="model-evidence-empty">{t("workspace.modelEvidenceEmpty")}</p>}
    <details className="model-evidence-details" onKeyDown={closeDetailsOnEscape}>
      <summary>{t("workspace.modelEvidenceDetails")}</summary>
      <dl>{entries.map(({ key, label, value }) => <React.Fragment key={key}><dt>{label}</dt><dd>{counter(value)}</dd></React.Fragment>)}</dl>
      <p className="muted">{t("workspace.modelEvidenceDescription")}</p>
    </details>
  </section>
}
function statusLabel(status: string) {
  const labels: Record<string, string> = {
    resumed: t("usage.resumed"),
    running: t("workspace.statusWorking"), starting: t("workspace.statusStarting"), completed: t("workspace.statusCompleted"), failed: t("workspace.statusFailed"), interrupted: t("workspace.statusInterrupted"), stopped: t("workspace.statusStopped"), stopping: t("workspace.progressStopping"), waiting: t("workspace.statusWaiting"), queued: t("workspace.statusQueued"), saving: t("workspace.progressSaving"), idle: t("workspace.statusIdle"),
  }
  return labels[status] ?? t("goals.workUnknown")
}
function duration(start?: string | number | null, end?: string | number | null): string {
  const from = typeof start === "number" ? start : Date.parse(start ?? "")
  const to = typeof end === "number" ? end : Date.parse(end ?? "")
  if (!Number.isFinite(from) || !Number.isFinite(to) || to < from) return ""
  return formatDuration(typeof end === "number" ? Math.floor((to - from) / 1000) * 1000 : to - from)
}

type ActionControls = {
  onAction: (turnId: string, tool: ToolProgress, agent?: AgentProgress) => void
  selectedAction?: ActionSelection
  turnId: string
  agent?: AgentProgress
}

function ToolList({ tools, onAction, selectedAction, turnId, agent }: { tools: ToolProgress[] } & ActionControls) {
  const { t } = useI18n()
  const statusId = useId()
  return <ol className="work-tool-list">{tools.map((tool, index) => {
    const Status = tool.status === "completed" ? Check : tool.status === "failed" ? X : Circle
    const selected = selectedAction?.turnId === turnId && selectedAction.toolId === tool.id && selectedAction.agentId === agent?.id
    const elapsed = duration(tool.created_at, tool.finished_at)
    return <li key={tool.id}><Button type="button" variant="ghost" className="work-tool-action"
      aria-label={t("workspace.openToolAction", { name: toolLabel(tool.name) })} aria-describedby={`${statusId}-${index}`}
      aria-pressed={selected} onClick={() => onAction(turnId, tool, agent)}>
      <Status size={13} aria-hidden="true" />
      <span>{toolLabel(tool.name)}</span>
      <small id={`${statusId}-${index}`} className={tool.status === "failed" ? "work-tool-error" : undefined}>
        {tool.status === "running" ? t("workspace.progressRunning") : statusLabel(tool.status)}
        {elapsed && ` · ${elapsed}`}
      </small>
      <ChevronRight size={13} aria-hidden="true" />
    </Button></li>
  })}</ol>
}

function ToolGroup({ tools, name, ...controls }: { tools: ToolProgress[]; name?: string } & ActionControls) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const counts = { failed: 0, interrupted: 0, running: 0, completed: 0 }
  for (const tool of tools) counts[tool.status]++
  return <Collapsible open={open} onOpenChange={setOpen} className="work-tool-group" onKeyDown={event => {
    if (open) closeLayerOnEscape(event, () => { setOpen(false); trigger.current?.focus() })
  }}>
    <CollapsibleTrigger asChild><Button ref={trigger} type="button" variant="ghost" className="work-detail-toggle">
      <Terminal size={14} aria-hidden="true" />
      {name && <span>{toolLabel(name)}</span>}
      <span>{t("workspace.actionCount", { count: tools.length })}</span>
      {counts.failed > 0 && <span className="work-tool-error">{t("chat.failedActions", { total: formatNumber(counts.failed) })}</span>}
      {counts.interrupted > 0 && <span>{t("chat.interruptedActions", { total: formatNumber(counts.interrupted) })}</span>}
      {counts.running > 0 && <span>{t("chat.runningActions", { total: formatNumber(counts.running) })}</span>}
      {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
    </Button></CollapsibleTrigger>
    <CollapsibleContent><ToolList tools={tools} {...controls} /></CollapsibleContent>
  </Collapsible>
}

function AgentWork({ agent, now, onOpen, onOpenVisit, ...controls }: {
  agent: AgentProgress; now: number; onOpen?: (agent: AgentProgress) => void
  onOpenVisit?: (turnId: string, ordinal: number) => void
} & ActionControls) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const working = ["running", "starting", "stopping"].includes(agent.status)
  const elapsed = duration(agent.created_at, working ? now : agent.updated_at)
  const currentTool = agent.tools.filter(tool => tool.status === "running").at(-1)
  const stepOrdinal = agent.source_step_ordinal ?? null
  const stepLabel = stepOrdinal !== null
    ? agent.source_node_name
      ? t("graphRun.spawnedByStep", { number: formatNumber(stepOrdinal), node: agent.source_node_name })
      : t("graphRun.spawnedByStepShort", { number: formatNumber(stepOrdinal) })
    : null
  const stepTurnId = agent.source_turn_id ?? controls.turnId
  return <Card asChild inset><Collapsible open={open} onOpenChange={setOpen} className="work-agent" data-agent-id={agent.id} onKeyDown={event => {
    if (open) closeLayerOnEscape(event, () => { setOpen(false); trigger.current?.focus() })
  }}>
    <div className="work-agent-heading">
      <CollapsibleTrigger asChild><Button ref={trigger} type="button" variant="ghost" className="work-detail-toggle">
        <AgentAvatar avatar={agent.avatar} />
        <strong>{agent.name}</strong>
        {stepLabel && <span className="work-agent-step-badge">{stepLabel}</span>}
        <span className="work-agent-state" data-status={agent.status}>{statusLabel(agent.status)}{elapsed ? ` · ${elapsed}` : ""}</span>
        {working && <span className="running-dot" aria-hidden="true" />}
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
      </Button></CollapsibleTrigger>
      {onOpen && <AgentPanelAction agent={agent} onOpen={() => onOpen(agent)} />}
    </div>
    <CollapsibleContent className="work-agent-history">
      {stepOrdinal !== null
        ? <p className="work-agent-step">
          <span>{stepLabel}</span>
          {onOpenVisit && <Button type="button" variant="ghost" size="xs"
            onClick={() => onOpenVisit(stepTurnId, stepOrdinal)}>
            {t("graphRun.openSpawningStep", { number: formatNumber(stepOrdinal) })}
          </Button>}
        </p>
        : <p className="work-agent-step muted">{t("graphRun.stepNotRecorded")}</p>}
      {agent.parent_name && <p className="work-agent-parent">{t("workspace.delegatedBy", { name: agent.parent_name })}</p>}
      {!agent.messages.length && <p className="muted">{working ? t("workspace.waitingFirstUpdate") : t("workspace.noPublicUpdateRecorded")}</p>}
      {currentTool && <p className="work-agent-action" role="status">{toolLabel(currentTool.name)}…</p>}
      {agent.messages.map(message => <div key={message.id} className="turn-progress-entry message-content">
        {message.phase === "final_answer" && <small className="work-result-label">{t("workspace.agentResult", { name: agent.name })}</small>}
        <SkillMarkdown>{message.text}</SkillMarkdown>
      </div>)}
      {(agent.messages_limited || agent.tools_limited) && <p className="muted">{t("workspace.recentSubagentActivity")}</p>}
      {agent.tools.length > 0 && <ToolGroup tools={agent.tools} agent={agent} {...controls} />}
    </CollapsibleContent>
  </Collapsible></Card>
}

/** Show the live preview in the thread and the saved activity on demand. */
export function TurnProgress({ segment, runNumber, work, live, visible, onSubagent, canOpenChildChat, onContentChange, onAction, selectedAction, runStatusInBar = false, failure, trace, currentTrace, linkedVisit, onOpenVisit, onOpenRunInspector }: {
  segment: WorkSegment; work: WorkProgress; live?: LiveTranscript; visible: boolean
  runNumber: number
  onSubagent?: (agent: AgentProgress) => void
  canOpenChildChat: (turnId: string) => boolean
  onContentChange?: () => void
  onAction: ActionControls["onAction"]
  selectedAction?: ActionSelection
  runStatusInBar?: boolean
  /** The failed turn this segment belongs to, with its diagnostics entry. */
  failure?: TurnFailureInput
  trace?: RunSource
  currentTrace: boolean
  linkedVisit: number | null
  onOpenVisit?: (turnId: string, ordinal: number) => void
  onOpenRunInspector?: () => void
}) {
  const { t } = useI18n()
  const { turn, earlier, hasFinalAnswer } = segment
  const entry = work.entries[turn.id], request = work.load
  const running = !earlier && activeStates.includes(turn.status)
  const statusInBar = runStatusInBar && !earlier
  const preview = visible ? liveWorkText(segment, live) : undefined
  // The preview stays in the thread. Saved activity opens on demand.
  const [disclosure, setDisclosure] = useState({ linked: linkedVisit, open: linkedVisit !== null })
  const [inspectorRequested, setInspectorRequested] = useState(!earlier && linkedVisit !== null)
  const open = disclosure.open || (linkedVisit !== null && linkedVisit !== disclosure.linked)
  if (disclosure.linked !== linkedVisit) setDisclosure({ linked: linkedVisit, open })
  const disclosureId = useId()
  const trigger = useRef<HTMLButtonElement>(null)
  const [copyState, setCopyState] = useState<"copied" | "failed">()
  const [now, setNow] = useState(Date.now)
  const requested = useRef("")
  useEffect(() => {
    // A file can request its origin while the source side chat is still hidden.
    if (earlier) return
    const onOpenRequested = (event: Event) => {
      const detail = (event as CustomEvent<{ turnId?: string }>).detail
      if (detail?.turnId !== turn.id) return
      setDisclosure({ linked: linkedVisit, open: true })
      setInspectorRequested(true)
    }
    window.addEventListener(runInspectorOpenRequested, onOpenRequested)
    return () => window.removeEventListener(runInspectorOpenRequested, onOpenRequested)
  }, [earlier, linkedVisit, turn.id])
  useEffect(() => {
    if (!running || !visible || statusInBar) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [running, visible, statusInBar])
  useEffect(() => {
    if (!visible || (!open && !running && !requested.current) || requested.current === turn.status) return
    requested.current = turn.status
    if (entry?.status !== turn.status || !entry.data) void request(turn)
  }, [visible, open, running, turn, entry?.status, entry?.data, request])
  const items = workItems(segment, entry?.data, live)
  const signature = items.map(item => item.kind === "message" ? `${item.id}:${item.message.text}`
    : item.kind === "tools" ? item.tools.map(tool => `${tool.id}:${tool.status}`).join(",")
      : `${item.id}:${item.agent.status}:${item.agent.updated_at}`).join("|")
  useEffect(() => { if (visible) onContentChange?.() }, [signature, visible, onContentChange])
  const started = segment.after ?? Date.parse(turn.created_at)
  const date = Number.isFinite(started) ? formatDate(started, { dateStyle: "medium", timeStyle: "medium" }) : undefined
  const elapsed = duration(started, segment.before ?? turn.finished_at ?? (running && !statusInBar ? now : undefined))
  const runLabel = t("workspace.runNumber", { number: formatNumber(runNumber) })
  const label = earlier ? t("workspace.runBeforeGuidance", { run: runLabel })
    : segment.after !== null ? t("workspace.runAfterGuidance", { run: runLabel })
      : hasFinalAnswer ? t("workspace.runForAnswer", { run: runLabel }) : runLabel
  const latest = items.filter(item => item.kind === "message").at(-1)
  // Steering splits history, but an earlier action or subagent can still be
  // running. Describe that work in the current segment without moving its card.
  const continuingAgents = running && !entry?.error ? (entry?.data?.subagents ?? []).filter(agent =>
    activeStates.includes(agent.status) && !items.some(item => item.kind === "agent" && item.agent.id === agent.id)) : []
  const currentTool = running ? currentWorkTool(entry) : undefined
  // Recorded counters stay available; with no model and no counters the technical disclosure is dropped.
  const recordedUsage = Object.values(turn.usage).some(value =>
    typeof value === "number" && Number.isSafeInteger(value) && value >= 0)
  const activeWork = continuingAgents.length
    ? t("workspace.agentsWorking", { count: continuingAgents.length, names: continuingAgents.map(agent => agent.name).join(", ") })
    : !items.length && currentTool ? `${toolLabel(currentTool.name)}…` : undefined
  if (turn.status === "queued") return null
  const controls = { turnId: turn.id, onAction, selectedAction }
  const agentCard = (agent: AgentProgress, actionTurnId?: string) => <AgentWork key={`${actionTurnId ?? turn.id}:${agent.id}`} agent={agent}
    now={running ? now : Date.now()} onOpen={agent.session_id && !canOpenChildChat(actionTurnId ?? turn.id) ? undefined : onSubagent}
    onOpenVisit={actionTurnId ? undefined : onOpenVisit} {...controls} turnId={actionTurnId ?? turn.id} />
  function stepActivity({ tools, agents }: VisitActivity) {
    const groups = new Map<string, VisitActivity["tools"]>()
    for (const tool of tools) {
      const key = JSON.stringify([tool.actionTurnId, tool.name])
      const calls = groups.get(key)
      if (calls) calls.push(tool)
      else groups.set(key, [tool])
    }
    return <>
      {tools.length > 0 && <section className="run-step-calls" aria-label={t("graphs.toolCalls")}>
        {[...groups].map(([key, calls]) => calls.length > 1
          ? <ToolGroup key={key} name={calls[0].name} tools={calls} {...controls} turnId={calls[0].actionTurnId} />
          : <ToolList key={key} tools={calls} {...controls} turnId={calls[0].actionTurnId} />)}
      </section>}
      {agents.map(agent => agentCard(agent, agent.actionTurnId))}
    </>
  }
  const activity = open && <>
    {items.map(item => item.kind === "message"
      ? <div className="turn-progress-entry message-content" key={item.id}>
        <SkillMarkdown>{item.message.text}</SkillMarkdown>
      </div>
      : item.kind === "tools" ? <ToolGroup key={item.id} tools={item.tools} {...controls} />
        : agentCard(item.agent))}
    {activeWork && <p className="muted" role="status">{activeWork}</p>}
    {!items.length && !activeWork && !entry?.error && <p className="muted" role="status">{entry?.loading || !entry?.data && !running
      ? t("workspace.loadingSavedActivity") : running
        ? segment.after !== null ? t("workspace.continuingTask") : t("workspace.waitingFirstUpdate")
        : t("workspace.noProgress")}</p>}
    {(entry?.data?.tools_limited || entry?.data?.subagents_limited) && <p className="muted">{t("workspace.recentWorkDetails")}</p>}
    {!earlier && (turn.model || recordedUsage) && <details className="turn-evidence" onKeyDown={closeDetailsOnEscape}>
      <summary>{t("workspace.modelAndUsage")}<span className="turn-evidence-model">{turn.model || t("workspace.unavailable")}</span></summary>
      <ModelEvidence turn={turn} />
    </details>}
    <details className="turn-evidence" onKeyDown={closeDetailsOnEscape}>
      <summary>{t("workspace.diagnostics")}</summary>
      <dl className="turn-progress-identifiers"><div><dt>{t("workspace.turnId")}</dt><dd><code>{turn.id}</code>
        <Button type="button" size="sm" variant="ghost" onClick={async () => {
          try { await navigator.clipboard.writeText(turn.id); setCopyState("copied") }
          catch { setCopyState("failed") }
        }}><Copy size={14} aria-hidden="true" />{t("workspace.copyTurnId")}</Button>
        <span role="status">{copyState ? t(copyState === "copied" ? "workspace.copiedTurnId" : "workspace.copyTurnIdFailed") : null}</span>
      </dd></div></dl>
    </details>
  </>
  const content = (summary?: React.ReactNode, inspector?: React.ReactNode, hasPath = false, continued = false) => <>
    <CollapsibleTrigger asChild aria-controls={`${disclosureId}-log`}>
      <Button ref={trigger} type="button" variant="ghost" className="turn-progress-toggle">
        {open ? <ChevronDown size={15} aria-hidden="true" /> : <ChevronRight size={15} aria-hidden="true" />}
        <span className="turn-progress-caption"><span>{label}</span>
          <span className="turn-progress-meta">
            {!earlier && !statusInBar && <span>{statusLabel(turn.status)}</span>}
            {date && <time dateTime={new Date(started).toISOString()}>{date}</time>}
            {elapsed && <span>{continued ? t("graphRun.turnDuration", { time: elapsed }) : elapsed}</span>}
          </span>
          {summary}
        </span>
      </Button>
    </CollapsibleTrigger>
    <CollapsibleContent forceMount hidden={!open} className="turn-progress-history" id={`${disclosureId}-log`}>
      {open && <>
        {!trace && onOpenRunInspector && <div className="turn-progress-inspector-link">
          <Button type="button" variant="outline" size="sm" onClick={onOpenRunInspector}>{t("graphRun.openRunInspector")}</Button>
        </div>}
        {inspector}
        {entry?.error && <p className="error" role="alert">{t("workspace.refreshWorkError")}
          <Button variant="ghost" size="sm" onClick={() => void request(turn)}>{t("workspace.retry")}</Button></p>}
        {hasPath ? <details className="turn-evidence" onKeyDown={closeDetailsOnEscape}>
          <summary>{t("graphRun.activity")}</summary>
          <div className="turn-activity">{activity}</div>
        </details> : activity}
      </>}
    </CollapsibleContent>
  </>
  return <Collapsible asChild open={open} onOpenChange={open => {
    setDisclosure({ linked: linkedVisit, open })
    if (!open) setInspectorRequested(false)
  }}
    onKeyDown={event => {
      if (open) closeLayerOnEscape(event, () => {
        setDisclosure({ linked: linkedVisit, open: false })
        setInspectorRequested(false)
        trigger.current?.focus()
      })
    }}><section className={`turn-progress ${running ? "is-working" : "is-finished"}`}
     aria-label={label} data-turn-id={turn.id} data-segment-id={segment.id}>
    {failure && <TurnFailure key={failure.turn.id} {...failure} />}
    {preview && <div className="turn-progress-preview">
      <p className="turn-progress-preview-label">{t(preview.draftAnswer ? "chat.answerDraft" : "chat.liveProgress")}</p>
      <div className="message-content">{preview.text}</div>
    </div>}
    {!preview && !open && running && latest?.kind === "message" && <div className="turn-progress-latest message-content">
        <SkillMarkdown>{latest.message.text}</SkillMarkdown>
    </div>}
    {trace ? <AgentGraphRun {...trace} turnId={currentTrace || open ? turn.id : undefined}
      open={open} linkedVisit={linkedVisit} openRequested={inspectorRequested} onOpenConsumed={() => setInspectorRequested(false)}
      onProgress={onContentChange} progress={work}
      renderActivity={stepActivity}
      render={content} /> : content()}
  </section></Collapsible>
}
