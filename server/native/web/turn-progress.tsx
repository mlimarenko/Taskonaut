import React, { useEffect, useId, useRef, useState } from "react"
import { SkillMarkdown } from "./skill-markdown"
import { Check, ChevronDown, ChevronRight, Circle, Copy, ExternalLink, Terminal, X } from "lucide-react"
import { Button } from "@piping-space/ui"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import type { Turn } from "./conversation-state"
import type { LiveTranscript } from "./live-transcript"
import { AgentAvatar } from "./workspace"
import { currentWorkTool, liveWorkText, workItems, type AgentProgress, type ToolProgress, type WorkEntry, type WorkSegment } from "./work-timeline"
import type { ActionSelection } from "./workspace-types"
import { useI18n, t, formatDate, formatNumber } from "./i18n"
import { closeDetailsOnEscape, closeLayerOnEscape } from "./disclosure"
import { runInspectorOpenRequested } from "./agent-graph-run"
import { toolLabel } from "./tool-labels"
import { TurnFailure, type TurnFailureInput } from "./turn-failure"
import "./turn-progress.css"

const activeStates = ["starting", "running", "saving", "stopping"]
export function ModelEvidence({ turn }: { turn: Turn }) {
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
  if (!Number.isFinite(from) || !Number.isFinite(to)) return ""
  const seconds = Math.max(0, Math.floor((to - from) / 1000))
  const unit = (value: number, name: "minute" | "second") => formatNumber(value, { style: "unit", unit: name, unitDisplay: "narrow" })
  return seconds < 60 ? unit(seconds, "second") : `${unit(Math.floor(seconds / 60), "minute")} ${unit(seconds % 60, "second")}`
}

type ActionControls = {
  onAction: (tool: ToolProgress, agent?: AgentProgress) => void
  selectedAction?: ActionSelection
  turnId: string
  agent?: AgentProgress
}

function ToolList({ tools, onAction, selectedAction, turnId, agent }: { tools: ToolProgress[] } & ActionControls) {
  const { t } = useI18n()
  return <ol className="work-tool-list">{tools.map(tool => {
    const Status = tool.status === "completed" ? Check : tool.status === "failed" ? X : Circle
    const selected = selectedAction?.turnId === turnId && selectedAction.toolId === tool.id && selectedAction.agentId === agent?.id
    return <li key={tool.id}><Button type="button" variant="ghost" className="work-tool-action"
      aria-label={t("workspace.openToolAction", { name: toolLabel(tool.name) })} aria-pressed={selected} onClick={() => onAction(tool, agent)}>
      <Status size={13} aria-hidden="true" />
      <span>{toolLabel(tool.name)}</span>
      <small className={tool.status === "failed" ? "error" : ""}>
        {tool.status === "running" ? t("workspace.progressRunning") : statusLabel(tool.status)}
        {tool.finished_at && duration(tool.created_at, tool.finished_at) ? ` · ${duration(tool.created_at, tool.finished_at)}` : ""}
      </small>
      <ChevronRight size={13} aria-hidden="true" />
    </Button></li>
  })}</ol>
}

function ToolGroup({ tools, ...controls }: { tools: ToolProgress[] } & ActionControls) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const running = tools.some(tool => tool.status === "running")
  return <Collapsible open={open} onOpenChange={setOpen} className="work-tool-group" onKeyDown={event => {
    if (open) closeLayerOnEscape(event, () => { setOpen(false); trigger.current?.focus({ preventScroll: true }) })
  }}>
    <CollapsibleTrigger asChild><Button ref={trigger} type="button" variant="ghost" className="work-detail-toggle">
      <Terminal size={14} aria-hidden="true" />
      <span>{t("workspace.actionCount", { count: tools.length })}</span>
      {running && <span className="running-dot" aria-hidden="true" />}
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
  return <Collapsible open={open} onOpenChange={setOpen} className="work-agent" data-agent-id={agent.id} onKeyDown={event => {
    if (open) closeLayerOnEscape(event, () => { setOpen(false); trigger.current?.focus({ preventScroll: true }) })
  }}>
    <div className="work-agent-heading">
      <CollapsibleTrigger asChild><Button ref={trigger} type="button" variant="ghost" className="work-detail-toggle">
        <AgentAvatar avatar={agent.avatar} />
        <strong>{agent.name}</strong>
        {stepLabel && <span className="work-agent-step-badge">{stepLabel}</span>}
        <span className="work-agent-state">{statusLabel(agent.status)}{elapsed ? ` · ${elapsed}` : ""}</span>
        {working && <span className="running-dot" aria-hidden="true" />}
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
      </Button></CollapsibleTrigger>
      {onOpen && agent.messages.length > 0 && <Button type="button" variant="ghost" size="icon-sm"
        aria-label={t("workspace.openAgentDetails", { name: agent.name })} onClick={() => onOpen(agent)}><ExternalLink size={13} /></Button>}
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
      {agent.tools.length > 0 && <ToolGroup tools={agent.tools} agent={agent} {...controls} />}
      {(agent.messages_limited || agent.tools_limited) && <p className="muted">{t("workspace.recentSubagentActivity")}</p>}
    </CollapsibleContent>
  </Collapsible>
}

/** Show the live preview in the thread and the saved activity on demand. */
export function TurnProgress({ segment, runNumber, entry, live, visible, request, onSubagent, canOpenChildChat, onContentChange, onAction, selectedAction, runStatusInBar = false, failure, trace, currentTrace, linkedVisit, onOpenVisit, onOpenRunInspector }: {
  segment: WorkSegment; entry?: WorkEntry; live?: LiveTranscript; visible: boolean
  runNumber: number
  request: (turn: Turn) => Promise<void>
  onSubagent?: (agent: AgentProgress) => void
  canOpenChildChat: boolean
  onContentChange?: () => void
  onAction: ActionControls["onAction"]
  selectedAction?: ActionSelection
  runStatusInBar?: boolean
  /** The failed turn this segment belongs to, with its diagnostics entry. */
  failure?: TurnFailureInput
  trace?: (show: boolean, onHideFocus: () => void, openRequested: boolean, onOpenConsumed: () => void, collapseRevision: number) => React.ReactNode
  currentTrace: boolean
  linkedVisit: number | null
  onOpenVisit?: (turnId: string, ordinal: number) => void
  onOpenRunInspector?: () => void
}) {
  const { t } = useI18n()
  const { turn, earlier, hasFinalAnswer } = segment
  const running = !earlier && activeStates.includes(turn.status)
  const statusInBar = runStatusInBar && !earlier
  const preview = visible ? liveWorkText(segment, live) : undefined
  // The preview stays in the thread. Saved activity opens on demand.
  const [disclosure, setDisclosure] = useState({ linked: linkedVisit, open: linkedVisit !== null })
  const [inspectorRequested, setInspectorRequested] = useState(false)
  const [collapseRevision, setCollapseRevision] = useState(0)
  const open = disclosure.open || (linkedVisit !== null && linkedVisit !== disclosure.linked)
  if (disclosure.linked !== linkedVisit) setDisclosure({ linked: linkedVisit, open })
  const disclosureId = useId()
  const trigger = useRef<HTMLButtonElement>(null)
  const [copyState, setCopyState] = useState<"copied" | "failed">()
  const [now, setNow] = useState(Date.now)
  const requested = useRef("")
  useEffect(() => {
    if (!trace || earlier) return
    const onOpenRequested = (event: Event) => {
      const detail = (event as CustomEvent<{ turnId?: string }>).detail
      if (detail?.turnId !== turn.id) return
      setDisclosure({ linked: linkedVisit, open: true })
      setInspectorRequested(true)
    }
    window.addEventListener(runInspectorOpenRequested, onOpenRequested)
    return () => window.removeEventListener(runInspectorOpenRequested, onOpenRequested)
  }, [trace, earlier, linkedVisit, turn.id])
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
  return <Collapsible asChild open={open} onOpenChange={open => {
    setDisclosure({ linked: linkedVisit, open })
    if (!open) {
      setInspectorRequested(false)
      setCollapseRevision(revision => revision + 1)
    }
  }}
    onKeyDown={event => {
      if (open) closeLayerOnEscape(event, () => {
        setDisclosure({ linked: linkedVisit, open: false })
        setInspectorRequested(false)
        setCollapseRevision(revision => revision + 1)
        trigger.current?.focus({ preventScroll: true })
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
    <CollapsibleTrigger asChild aria-controls={`${disclosureId}-log`}>
      <Button ref={trigger} type="button" variant="ghost" className="turn-progress-toggle">
        {open ? <ChevronDown size={15} aria-hidden="true" /> : <ChevronRight size={15} aria-hidden="true" />}
        <span className="turn-progress-caption"><span>{label}</span>
          <span className="turn-progress-meta">
            {!earlier && !statusInBar && <span>{statusLabel(turn.status)}</span>}
            {date && <time dateTime={new Date(started).toISOString()}>{date}</time>}
            {elapsed && <span>{elapsed}</span>}
          </span>
        </span>
      </Button>
    </CollapsibleTrigger>
    {trace && (currentTrace || open) && trace(running || open, () => trigger.current?.focus({ preventScroll: true }),
      inspectorRequested, () => setInspectorRequested(false), collapseRevision)}
    {!trace && onOpenRunInspector && open && <div className="turn-progress-inspector-link">
      <Button type="button" variant="outline" size="sm" onClick={onOpenRunInspector}>{t("graphRun.openRunInspector")}</Button>
    </div>}
    <CollapsibleContent forceMount hidden={!open} className="turn-progress-history" id={`${disclosureId}-log`}>
        {open && <>
        {items.map(item => item.kind === "message"
          ? <div className="turn-progress-entry message-content" key={item.id}>
            <SkillMarkdown>{item.message.text}</SkillMarkdown>
          </div>
          : item.kind === "tools" ? <ToolGroup key={item.id} tools={item.tools} turnId={turn.id} onAction={onAction} selectedAction={selectedAction} />
            : <AgentWork key={item.id} agent={item.agent} now={running ? now : Date.now()} onOpen={item.agent.session_id && !canOpenChildChat ? undefined : onSubagent} onOpenVisit={onOpenVisit} turnId={turn.id} onAction={onAction} selectedAction={selectedAction} />)}
        {activeWork && <p className="muted" role="status">{activeWork}</p>}
        {!items.length && !activeWork && !entry?.error && <p className="muted" role="status">{entry?.loading || !entry?.data && !running
          ? t("workspace.loadingSavedActivity") : running
            ? segment.after !== null ? t("workspace.continuingTask") : t("workspace.waitingFirstUpdate")
            : t("workspace.noProgress")}</p>}
        {entry?.error && <p className="error" role="alert">{t("workspace.refreshWorkError")}
          <Button variant="ghost" size="sm" onClick={() => void request(turn)}>{t("workspace.retry")}</Button></p>}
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
        </>}
    </CollapsibleContent>
  </section></Collapsible>
}
