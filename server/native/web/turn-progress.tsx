import React, { useEffect, useRef, useState } from "react"
import { SkillMarkdown } from "./skill-markdown"
import { Check, ChevronDown, ChevronRight, Circle, ExternalLink, Terminal, X } from "lucide-react"
import { Button } from "@piping-space/ui"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import type { Turn } from "./conversation-state"
import type { LiveTranscript } from "./live-transcript"
import { AgentAvatar } from "./workspace"
import { currentWorkTool, liveWorkText, workItems, type AgentProgress, type ToolProgress, type WorkEntry, type WorkSegment } from "./work-timeline"
import type { ActionSelection } from "./workspace-types"
import { useI18n, t, formatNumber } from "./i18n"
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
    <details className="model-evidence-details">
      <summary>{t("workspace.modelEvidenceDetails")}</summary>
      <dl>{entries.map(({ key, label, value }) => <React.Fragment key={key}><dt>{label}</dt><dd>{counter(value)}</dd></React.Fragment>)}</dl>
      <p className="muted">{t("workspace.modelEvidenceDescription")}</p>
    </details>
  </section>
}
function statusLabel(status: string) {
  const labels: Record<string, string> = {
    running: t("workspace.statusWorking"), starting: t("workspace.statusStarting"), completed: t("workspace.statusCompleted"), failed: t("workspace.statusFailed"), interrupted: t("workspace.statusInterrupted"), stopped: t("workspace.statusStopped"), stopping: t("workspace.progressStopping"), waiting: t("workspace.statusWaiting"), queued: t("workspace.statusQueued"), saving: t("workspace.progressSaving"), idle: t("workspace.statusIdle"),
  }
  return labels[status] ?? status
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
  const running = tools.some(tool => tool.status === "running")
  return <Collapsible open={open} onOpenChange={setOpen} className="work-tool-group">
    <CollapsibleTrigger asChild><Button type="button" variant="ghost" className="work-detail-toggle">
      <Terminal size={14} aria-hidden="true" />
      <span>{t("workspace.actionCount", { count: tools.length })}</span>
      {running && <span className="running-dot" aria-hidden="true" />}
      {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
    </Button></CollapsibleTrigger>
    <CollapsibleContent><ToolList tools={tools} {...controls} /></CollapsibleContent>
  </Collapsible>
}

function AgentWork({ agent, now, onOpen, ...controls }: {
  agent: AgentProgress; now: number; onOpen?: (agent: AgentProgress) => void
} & ActionControls) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const working = ["running", "starting", "stopping"].includes(agent.status)
  const elapsed = duration(agent.created_at, working ? now : agent.updated_at)
  const currentTool = agent.tools.filter(tool => tool.status === "running").at(-1)
  return <Collapsible open={open} onOpenChange={setOpen} className="work-agent" data-agent-id={agent.id}>
    <div className="work-agent-heading">
      <CollapsibleTrigger asChild><Button type="button" variant="ghost" className="work-detail-toggle">
        <AgentAvatar avatar={agent.avatar} />
        <strong>{agent.name}</strong>
        <span className="work-agent-state">{statusLabel(agent.status)}{elapsed ? ` · ${elapsed}` : ""}</span>
        {working && <span className="running-dot" aria-hidden="true" />}
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
      </Button></CollapsibleTrigger>
      {onOpen && <Button type="button" variant="ghost" size="icon-sm"
        aria-label={t("workspace.openAgentDetails", { name: agent.name })} onClick={() => onOpen(agent)}><ExternalLink size={13} /></Button>}
    </div>
    <CollapsibleContent className="work-agent-history">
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
export function TurnProgress({ segment, entry, live, visible, request, onSubagent, canOpenChildChat, onContentChange, onAction, selectedAction, runStatusInBar = false, failure }: {
  segment: WorkSegment; entry?: WorkEntry; live?: LiveTranscript; visible: boolean
  request: (turn: Turn) => Promise<void>
  onSubagent?: (agent: AgentProgress) => void
  canOpenChildChat: boolean
  onContentChange?: () => void
  onAction: ActionControls["onAction"]
  selectedAction?: ActionSelection
  runStatusInBar?: boolean
  /** The failed turn this segment belongs to, with its diagnostics entry. */
  failure?: TurnFailureInput
}) {
  const { t } = useI18n()
  const { turn, earlier, hasFinalAnswer } = segment
  const running = !earlier && activeStates.includes(turn.status)
  const statusInBar = runStatusInBar && !earlier
  const preview = visible ? liveWorkText(segment, live) : undefined
  // The preview stays in the thread. Saved activity opens on demand.
  const [open, setOpen] = useState(false)
  const [now, setNow] = useState(Date.now)
  const requested = useRef("")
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
  const elapsed = duration(segment.after ?? turn.created_at, segment.before ?? turn.finished_at ?? now)
  const label = statusInBar ? t("chat.turnLog") : earlier ? t("workspace.progressActivity") : hasFinalAnswer ? t("workspace.progressWorked")
    : running ? t("workspace.statusWorking") : turn.status === "waiting" ? t("workspace.waitingResponse")
      : failure ? t("workspace.progressActivity") : turn.status === "failed" ? t("workspace.workError") : turn.status === "stopped" ? t("workspace.workStopped") : t("workspace.progressActivity")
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
  // A shared background refresh is not new activity in every historical segment.
  const showActivity = !statusInBar || items.length > 0 || Boolean(activeWork || entry?.error)
  if (turn.status === "queued" || (earlier && !items.length) || (!preview && !showActivity)) return null
  return <section className={`turn-progress ${running ? "is-working" : "is-finished"}`}
     aria-label={t("workspace.workProgress")} data-turn-id={turn.id} data-segment-id={segment.id}>
    {failure && <TurnFailure key={failure.turn.id} {...failure} />}
    {preview && <div className="turn-progress-preview">
      <p className="turn-progress-preview-label">{t(preview.draftAnswer ? "chat.answerDraft" : "chat.liveProgress")}</p>
      <div className="message-content">{preview.text}</div>
    </div>}
    {showActivity && <Collapsible open={open} onOpenChange={setOpen}>
      <CollapsibleTrigger asChild><Button type="button" variant="ghost" className="turn-progress-toggle">
        {open ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
        <span>{!earlier && !statusInBar && elapsed ? t("workspace.progressDuration", { label, duration: elapsed }) : label}</span>
        {running && !statusInBar && <span className="running-dot" aria-hidden="true" />}
      </Button></CollapsibleTrigger>
       {!preview && !open && running && latest?.kind === "message" && <div className="turn-progress-latest message-content">
        <SkillMarkdown>{latest.message.text}</SkillMarkdown>
      </div>}
      <CollapsibleContent className="turn-progress-history">
        {items.map(item => item.kind === "message"
          ? <div className="turn-progress-entry message-content" key={item.id}>
            <SkillMarkdown>{item.message.text}</SkillMarkdown>
          </div>
          : item.kind === "tools" ? <ToolGroup key={item.id} tools={item.tools} turnId={turn.id} onAction={onAction} selectedAction={selectedAction} />
            : <AgentWork key={item.id} agent={item.agent} now={running ? now : Date.now()} onOpen={item.agent.session_id && !canOpenChildChat ? undefined : onSubagent} turnId={turn.id} onAction={onAction} selectedAction={selectedAction} />)}
        {activeWork && <p className="muted" role="status">{activeWork}</p>}
        {!items.length && !activeWork && !entry?.error && <p className="muted">{running
          ? segment.after !== null ? t("workspace.continuingTask") : t("workspace.waitingFirstUpdate")
          : entry?.loading ? t("workspace.loadingSavedActivity") : t("workspace.noProgress")}</p>}
        {entry?.error && <p className="error" role="alert">{t("workspace.refreshWorkError")}
          <Button variant="ghost" size="sm" onClick={() => void request(turn)}>{t("workspace.retry")}</Button></p>}
         {(entry?.data?.tools_limited || entry?.data?.subagents_limited) && <p className="muted">{t("workspace.recentWorkDetails")}</p>}
         {!earlier && !statusInBar && (turn.model || recordedUsage) && <details className="turn-evidence">
           <summary>{t("workspace.modelAndUsage")}<span className="turn-evidence-model">{turn.model || t("workspace.unavailable")}</span></summary>
           <ModelEvidence turn={turn} />
         </details>}
       </CollapsibleContent>
    </Collapsible>}
  </section>
}
