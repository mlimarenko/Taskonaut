import React, { useEffect, useId, useRef, useState } from "react"
import { ExternalLink, MessageSquare, Orbit, Pause, Play, Square, Users } from "lucide-react"
import Markdown from "react-markdown"
import remarkGfm from "remark-gfm"
import { Button, Checkbox, Input, useFocusVisibility } from "@/components/ui"
import { Card } from "@/components/ui/card"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { ApiError, csrfToken } from "./api"
import { controlSwarm, getSwarm, type SwarmBoard } from "./generated/api"
import { SwarmSpace, statusLabel, postKindLabel } from "./swarm-space"
import { useI18n, formatDate, formatNumber, localizedError } from "./i18n"
import "./swarm.css"

export type SwarmOptions = { workers: number | null; budget_seconds: number; worker_models: string[] }
export type SwarmView = SwarmBoard

const windowValues = ["0", "300", "1800", "3600", "14400", "86400"]
function windowLabels(t: ReturnType<typeof useI18n>["t"]) {
  return windowValues.map(value => ({ value, label: value === "0" ? t("swarm.noTimeLimit") : value === "300" ? t("swarm.fiveMinutes") : value === "1800" ? t("swarm.thirtyMinutes") : value === "3600" ? t("swarm.oneHour") : value === "14400" ? t("swarm.fourHours") : t("swarm.oneDay") }))
}

export function validWorkerCount(value: number | null): value is number {
  return value !== null && Number.isSafeInteger(value) && value >= 2
}

export function SwarmSetup({ value, onChange, models, disabled }: {
  value: SwarmOptions; onChange: (value: SwarmOptions) => void; models: string[]; disabled: boolean
}) {
  const { t } = useI18n()
  const windows = windowLabels(t)
  const workerHint = useId(), windowHint = useId()
  const valid = validWorkerCount(value.workers)
  return <fieldset className="swarm-setup" disabled={disabled}>
    <legend>{t("swarm.teamSettings")}</legend>
    <div className="swarm-settings-row">
      <label><span>{t("swarm.workers")}</span>
        <Input aria-label={t("swarm.swarmWorkers")} type="number" min={2} step={1} required disabled={disabled}
          value={value.workers ?? ""} aria-invalid={!valid} aria-describedby={workerHint}
          onChange={event => onChange({ ...value, workers: event.currentTarget.value === "" ? null : event.currentTarget.valueAsNumber })} />
        <span id={workerHint} className="swarm-field-hint" data-invalid={!valid}>
          {valid ? t("swarm.workerHint") : t("swarm.invalidWorkers")}
        </span>
      </label>
      <label><span>{t("swarm.workWindow")}</span><Select value={String(value.budget_seconds)} disabled={disabled} onValueChange={seconds => onChange({ ...value, budget_seconds: Number(seconds) })}>
        <SelectTrigger aria-label={t("swarm.swarmWindow")} aria-describedby={windowHint}><SelectValue /></SelectTrigger>
        <SelectContent>{windows.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent>
      </Select><span id={windowHint} className="swarm-field-hint">
        {value.budget_seconds ? t("swarm.maximumTime") : t("swarm.untilComplete")}
      </span></label>
    </div>
    <p className="muted">{t("swarm.teamDescription")}</p>
    {models.length > 1 && <details><summary>{t("swarm.workerModels")} · {value.worker_models.length ? formatNumber(value.worker_models.length) : t("swarm.inheritCoordinator")}</summary>
      <div className="swarm-models">{models.map(model => <label key={model}>
        <Checkbox disabled={disabled} checked={value.worker_models.includes(model)} onChange={event => onChange({
          ...value, worker_models: event.target.checked ? [...value.worker_models, model] : value.worker_models.filter(item => item !== model),
        })} />{model}
      </label>)}</div>
    </details>}
  </fieldset>
}

export function SwarmPanel({ sessionId, visible = true, onChanged, space = false, onSpaceChange }: {
  sessionId: string; visible?: boolean; onChanged: () => Promise<unknown>
  space?: boolean; onSpaceChange?: (value: boolean) => void
}) {
  const { t } = useI18n()
  const windows = windowLabels(t)
  const [data, setData] = useState<SwarmView | null>(null)
  const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const [expanded, setExpanded] = useState(true)
  const viewport = useFocusVisibility()
  const chatButton = useRef<HTMLButtonElement>(null)
  const version = useRef(0), mounted = useRef(true), busyNow = useRef(false)
  const changed = useRef(onChanged); changed.current = onChanged
  useEffect(() => {
    mounted.current = true
    setData(null); setError("")
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function load() {
      if (busyNow.current || document.hidden) {
        if (!controller.signal.aborted && visible) timer = setTimeout(() => void load(), 3000)
        return
      }
      const current = ++version.current
      try {
        const { data: value } = await getSwarm({ path: { session_id: sessionId }, signal: controller.signal })
        if (!controller.signal.aborted && current === version.current && !busyNow.current) { setData(value); setError("") }
      } catch (reason) {
        if (!controller.signal.aborted && current === version.current) {
          if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) setData(null)
          setError(reason)
        }
      } finally {
        if (!controller.signal.aborted && visible) timer = setTimeout(() => void load(), 3000)
      }
    }
    if (visible) void load()
    return () => { mounted.current = false; ++version.current; controller.abort(); clearTimeout(timer) }
  }, [sessionId, visible])

  async function control(action: "pause" | "resume" | "stop" | "time", seconds?: number) {
    if (!data || busyNow.current) return
    busyNow.current = true; setBusy(true); setError(""); ++version.current
    const token = csrfToken()
    try {
      const { data: value } = await controlSwarm({ path: { mission_id: data.id }, body: {
        action, revision: data.revision, ...(seconds === undefined ? {} : { budget_seconds: seconds }),
      } })
      if (mounted.current && csrfToken() === token) { ++version.current; setData(value); await changed.current() }
    } catch (reason) {
      if (mounted.current && csrfToken() === token) setError(reason)
    } finally { busyNow.current = false; if (mounted.current) setBusy(false) }
  }

  if (!data) return <p className="swarm-panel notice" role="status">{error ? `${t("swarm.detailsUnavailable")} ${localizedError(error)}` : t("swarm.loading")}</p>
  const active = data.status === "active", workers = data.members.filter(member => !member.coordinator)
  const posts = data.posts.filter(post => post.kind !== "goal")
  const timeOptions = windows.some(option => option.value === String(data.budget_seconds)) ? windows
    : [...windows, { value: String(data.budget_seconds), label: t("swarm.minutes", { count: Math.round(data.budget_seconds / 60) }) }]
  return <section className="swarm-panel" aria-label={t("swarm.mission")} tabIndex={0}
    ref={viewport.setContainer} onFocus={viewport.handleFocus} onBlur={viewport.handleBlur} onScroll={viewport.handleScroll}>
    <div className="swarm-heading">
      <Button variant="ghost" size="sm" aria-expanded={space || expanded} onClick={() => {
        if (space) { onSpaceChange?.(false); setExpanded(false) } else setExpanded(value => !value)
      }}><Users size={16} />{t("swarm.workerCount", { count: workers.length })}</Button>
      <span className={`status ${active ? "running" : ""}`}>{data.status === "attention" ? t("swarm.attention") : data.status === "active" ? t("swarm.active") : data.status === "paused" ? t("swarm.paused") : statusLabel(data.status, false)}</span>
      <span className="muted">{t("swarm.round", { number: formatNumber(data.round) })}</span>
      {onSpaceChange && <div className="swarm-view-switch" role="group" aria-label={t("swarm.view")}>
        <Button variant={space ? "secondary" : "ghost"} size="sm" aria-pressed={space} onClick={() => onSpaceChange(true)}><Orbit size={14} />{t("swarm.space")}</Button>
        <Button ref={chatButton} variant={!space ? "secondary" : "ghost"} size="sm" aria-pressed={!space} onClick={() => { onSpaceChange(false); setExpanded(true) }}><MessageSquare size={14} />{t("swarm.chat")}</Button>
      </div>}
      {sessionId !== data.id && <a href={`#${data.id}`}>{t("swarm.openMission")} <ExternalLink size={12} /></a>}
      {data.can_control && <div className="swarm-controls">
        <Button size="sm" variant="outline" disabled={busy} onClick={() => void control(active ? "pause" : "resume")}>
          {active ? <Pause size={13} /> : <Play size={13} />}{active ? t("swarm.pauseTeam") : t("swarm.resumeTeam")}
        </Button>
        <Button size="sm" variant="ghost" disabled={busy || data.status === "stopped"} onClick={() => void control("stop")}><Square size={12} />{t("swarm.stopTeam")}</Button>
      </div>}
    </div>
    {Boolean(error) && <p className="error" role="alert">{localizedError(error)}</p>}
    {data.reason && <p className="notice" role="status">{data.reason}</p>}
    {!active && data.members.some(member => member.status === "waiting") &&
      <p className="notice">{t(data.can_control ? "swarm.pendingQuestions" : "swarm.waitingForOwner")}</p>}
    {(space || expanded) && <div className={`swarm-details${space ? " swarm-space-details" : ""}`}>
      <div className="swarm-window">
        {data.can_control && <Select disabled={busy} value={String(data.budget_seconds)} onValueChange={value => void control("time", Number(value))}>
          <SelectTrigger aria-label={t("swarm.changeWindow")}><SelectValue /></SelectTrigger>
          <SelectContent>{timeOptions.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent>
        </Select>}
        <span className="muted">{data.ends_at ? t("swarm.windowEnds", { date: formatDate(data.ends_at, { dateStyle: "short", timeStyle: "short" }) }) : t("swarm.worksUntilStopped")}</span>
      </div>
      {space ? <SwarmSpace data={data} posts={posts} sessionId={sessionId} visible={visible} onConversation={() => {
        chatButton.current?.focus()
        setExpanded(true)
        onSpaceChange?.(false)
      }} /> : <>
      <div className="swarm-roster" aria-label={t("swarm.members")}>{data.members.map(member => <Card asChild key={member.session_id}>
        <a href={`#${member.session_id}`} aria-current={member.session_id === sessionId ? "page" : undefined} className="swarm-member">
          <strong>{member.name}{member.session_id === data.leader_id && <span className="swarm-lead">{t("swarm.lead")}</span>}</strong>
          <span>{statusLabel(member.status, member.deleted)}</span>
          <small>{member.model}</small>
        </a>
      </Card>)}</div>
      <details><summary>{t("swarm.sharedGoal")}</summary><p className="swarm-goal">{data.goal}</p></details>
      <details className="swarm-board" open>
        <summary>{t("swarm.teamChat")} · {data.sequence > 50 && posts.length === 50 ? t("swarm.latest50") : t("swarm.updates", { count: posts.length })}</summary>
        <div className="swarm-feed" role="log" aria-live="off">
          {posts.map(post => <article key={post.id} className="swarm-post">
            <div><strong>{post.author}</strong><span className="muted">{postKindLabel(post.kind)}</span>
              <time dateTime={post.created_at}>{formatDate(post.created_at, { hour: "2-digit", minute: "2-digit" })}</time></div>
            <div className="message-content"><Markdown remarkPlugins={[remarkGfm]}>{post.content}</Markdown></div>
            {post.kind === "result" && post.author_session_id && <a href={`#${post.author_session_id}`}>{t("swarm.openFullConversation")}</a>}
          </article>)}
          {!posts.length && <p className="muted">{t("swarm.boardEmpty")}</p>}
        </div>
      </details>
      </>}
    </div>}
  </section>
}
