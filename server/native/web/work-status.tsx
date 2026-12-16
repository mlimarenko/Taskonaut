import { useCallback, useState, type ReactNode, type RefObject } from "react"
import { AlertCircle, CircleHelp } from "lucide-react"
import { Card } from "@/components/ui/card"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui"
import { ApiError } from "./api"
import { reconcileEffect, type SessionDetail } from "./generated/api"
import { formatNumber, useI18n } from "./i18n"
import { closeDetailsOnEscape } from "./disclosure"
import { toolLabel } from "./tool-labels"
import { numberRuns, type RunTurn } from "./work-timeline"
import {
  classifyActionFailure, currentPlanStep, laneLabelKey, laneTone, workStatus,
  type EffectCheck, type FailureReason, type PlanStepView, type WorkLane, type WorkStatus, type WorkStatusInput,
} from "./work-status-model"
import "./work-status.css"

const tonePriority = { failed: 5, blocked: 4, active: 3, waiting: 2, done: 1, idle: 0 } as const

function primaryLane(lanes: readonly WorkLane[]): WorkLane {
  return lanes.reduce((best, lane) => tonePriority[laneTone(lane)] > tonePriority[laneTone(best)] ? lane : best, lanes[0])
}

export type StatusView = {
  session: WorkStatusInput["session"] &
    Partial<Pick<SessionDetail["session"], "can_manage" | "save_warning">>
  turns: readonly RunTurn[]
  goal?: SessionDetail["goal"] | null
  pending?: SessionDetail["pending"] | null
  effects?: SessionDetail["effects"] | null
}

/**
 * One run region above the composer: observable state, the known current action,
 * the durable lanes, the events journal and the confirmed stop.
 */
export function WorkStatusStrip({ view, plan, onRequests, onEditBudget, onResume, stopControl, onChanged, returnFocus, onActivity, runDetail, failureOwned, busy, requestClosed }: {
  view: StatusView
  plan?: readonly PlanStepView[]
  onRequests?: () => void
  onEditBudget?: () => void
  onResume?: () => void
  stopControl?: ReactNode
  onChanged?: (trigger: HTMLButtonElement) => void
  returnFocus?: RefObject<HTMLElement | null>
  onActivity?: () => void
  /** Recorded current action, never a computed estimate or percentage. */
  runDetail?: string
  /** The failed turn's inline state already states the run failure. */
  failureOwned?: boolean
  busy?: boolean
  requestClosed?: boolean
}) {
  const { t } = useI18n()
  const input: WorkStatusInput = {
    session: view.session, turns: view.turns, goal: view.goal, pending: view.pending,
    effects: view.effects, plan,
  }
  const [checks, setChecks] = useState<Record<string, EffectCheck>>({})
  const status = workStatus(input, checks)
  const requesterOnly = Boolean(view.pending) && !onRequests && !requestClosed
  const quiet = status.lanes.every(lane => laneTone(lane) === "idle")
  const hasSignal = status.reasons.length > 0 || status.actions.length > 0 || status.stopAcknowledged || requesterOnly
  if (quiet && !hasSignal && !status.completedTurnNotAccepted) return null
  const primary = primaryLane(status.lanes.filter(lane => lane.key !== "task"))
  const failureSummaryOwned = Boolean(failureOwned && primary.key === "turn" && laneTone(primary) === "failed")
  const settled = laneTone(primary) === "done" && !view.goal && !view.session.active_turn && !hasSignal
  const laneLabel = status.stopAcknowledged && laneTone(primary) === "idle" ? t("status.lane.turn.stopped") : t(laneLabelKey(primary))
  const completedSteps = plan?.filter(step => step.status === "completed").length ?? 0
  const progress = plan?.length ? t("status.steps", { done: completedSteps, total: plan.length }) : null
  const step = currentPlanStep(plan)
  const stepText = step?.status === "in_progress" ? step.active_form || step.content
    : step?.status === "pending" || step?.status === "blocked" ? step.content : undefined
  const detail = runDetail || (status.awaitingEffect ? t("status.effect.waiting") : stepText)
  // A stop is only offered where the advertised actions scope it; its own guards stay unchanged.
  const stop = stopControl && status.actions.some(action => action.kind === "cancel_run") ? stopControl : undefined
  // Effect observation is presented by its own row; the action list never renders an empty holder.
  const requests = onRequests && status.actions.some(action => action.kind === "provide_input" || action.kind === "confirm_effect")
    ? <Button type="button" size="sm" variant="outline" onClick={onRequests}>{t("status.action.reviewRequest")}</Button> : null
  const resume = onResume && status.actions.some(action => action.kind === "resume_task")
    ? <Button type="button" size="sm" disabled={busy} onClick={onResume}>{t("goals.resume")}</Button> : null
  const budget = onEditBudget && status.actions.some(action => action.kind === "adjust_budget")
    ? <Button type="button" size="sm" variant="outline" onClick={onEditBudget}>{t("status.action.adjustBudget")}</Button> : null
  const completionNote = status.completedTurnNotAccepted
    ? <p className="work-status-note">{t("status.completedNotAccepted")}</p>
    : null
  const summary = !settled && !failureSummaryOwned && !(requestClosed && primary.state === "waiting")
    && (laneTone(primary) !== "idle" || status.stopAcknowledged)
    && (!view.goal || laneTone(primary) !== "done")
  const inlineDetail = Boolean(detail && summary && view.session.active_turn)
  // Keep the durable model intact; only omit empty or already presented rows.
  const lanes = status.lanes.filter(lane =>
    !["none", "idle", "not_configured", "no_submission"].includes(lane.state)
    && !(summary && (lane.key === primary.key
      || lane.key === "turn" && primary.key === "run" && lane.state === primary.state))
    && !(lane.key === "run" && status.lanes.some(other => other.key === "turn" && other.state === lane.state)))
  return <div className="work-status">
    <div className="work-status-main">
      {summary && <p className="work-status-summary" role="status">
        <span className={`work-status-dot is-${laneTone(primary)}`} aria-hidden="true" />
        <span className="work-status-state">{laneLabel}</span>
      </p>}
      {inlineDetail && <span className="work-status-detail">{detail}</span>}
      <div className="work-status-tools">
        {requests ?? resume ?? budget}
        {stop && <span className="work-status-stop">{stop}</span>}
      </div>
    </div>
    {requesterOnly && <p className="work-status-note">{t("status.requesterOnly")}</p>}
    {status.reasons.map(reason => <ReasonCard key={reason} reason={reason}
      deferred={reason === "unknown_effect" && Boolean(view.session.active_turn)} />)}
    {status.unresolvedEffects.length > 0 && <EffectChecks status={status} turns={view.turns} onChanged={onChanged}
      checks={checks} onResult={(id, result) => setChecks(previous => ({ ...previous, [id]: result }))} returnFocus={returnFocus} />}
    <details className="work-status-details" onKeyDown={closeDetailsOnEscape} onToggle={event => {
      const details = event.currentTarget
      const summary = details.querySelector("summary")
      if (summary && summary === document.activeElement) summary.scrollIntoView({ block: details.open ? "start" : "nearest" })
    }}>
      <summary>{t("status.title")}</summary>
      {status.stopAcknowledged && <p className="work-status-note">{t("status.stopAcknowledged")}</p>}
      {detail && !inlineDetail && <p className="work-status-note">{detail}</p>}
      {progress && <p className="work-status-note">{progress}</p>}
      {lanes.length > 0 && <dl className="work-status-lanes">
        {lanes.map(lane => <div className={`work-status-lane is-${laneTone(lane)}`} key={lane.key}>
          <dt>{t(`status.lane.${lane.key}.name`)}</dt>
          <dd>{t(laneLabelKey(lane))}</dd>
        </div>)}
      </dl>}
      {completionNote}
      {requests && (resume ?? budget)}
      {onActivity && <Button type="button" variant="ghost" size="sm" onClick={onActivity}>{t("chat.activity")}</Button>}
      {failureOwned && view.session.save_warning && <>
        <h3>{t("workspace.saveWarningTechnical")}</h3>
        <pre className="turn-failure-record" tabIndex={0}>{view.session.save_warning}</pre>
      </>}
    </details>
  </div>
}

export function ReasonCard({ reason, deferred = false, refreshFailed }: {
  reason: FailureReason; deferred?: boolean; refreshFailed?: boolean
}) {
  const { t } = useI18n()
  return <Alert className="work-status-reason" variant={reason === "stale_approval" ? "default" : "destructive"}>
    <AlertCircle aria-hidden="true" />
    <AlertTitle>{t(`status.reason.${reason}.title`)}</AlertTitle>
    <AlertDescription>{refreshFailed ? t("chat.answerRefreshFailed") : deferred ? t("status.effect.deferred") : t(`status.reason.${reason}.body`)}
    </AlertDescription>
  </Alert>
}

function EffectChecks({ status, turns, onChanged, checks, onResult, returnFocus }: {
  status: WorkStatus; turns: StatusView["turns"]; onChanged?: (trigger: HTMLButtonElement) => void
  checks: Record<string, EffectCheck>; onResult: (id: string, result: EffectCheck) => void
  returnFocus?: RefObject<HTMLElement | null>
}) {
  const { t } = useI18n()
  const runs = numberRuns(turns)
  const available = new Set(status.actions.filter(action => action.kind === "reconcile_effect").map(action => action.effectId))
  const restoreFocus = useCallback((button: HTMLButtonElement | null) => {
    if (button) return () => { if (button === document.activeElement) returnFocus?.current?.focus() }
  }, [returnFocus])
  const [busy, setBusy] = useState<string | null>(null)
  async function check(effectId: string, trigger: HTMLButtonElement) {
    if (busy || !available.has(effectId)) return
    setBusy(effectId)
    try {
      const { data } = await reconcileEffect({ path: { effect_id: effectId } })
      onResult(effectId, { outcome: data.observation.outcome })
      onChanged?.(trigger)
    } catch (error) {
      onResult(effectId, { failure: classifyActionFailure(error, "reconcile") })
      if (error instanceof ApiError && [401, 403, 409].includes(error.status)) onChanged?.(trigger)
    } finally {
      setBusy(null)
    }
  }
  return <div className="work-status-effects">
    {status.unresolvedEffects.map(effect => {
      const canCheck = available.has(effect.id)
      const result = canCheck && busy !== effect.id && checks[effect.id]
      const disabled = Boolean(busy || (result && "outcome" in result))
      const tool = toolLabel(effect.tool_name)
      const run = runs.get(effect.turn_id)
      const turn = run ? t("workspace.runNumber", { number: formatNumber(run) }) : t("status.effect.turn", { turn: effect.turn_id })
      const action = busy === effect.id ? t("status.effect.checking") : t("status.action.reconcile")
      return <Card inset className="work-status-effect" key={effect.id}>
        <span className="work-status-effect-name"><CircleHelp size={13} aria-hidden="true" />{tool}</span>
        <small>{turn}</small>
        {canCheck && <Button ref={restoreFocus} type="button" size="sm" variant="outline" aria-disabled={disabled} aria-busy={busy === effect.id}
          aria-label={`${action}: ${tool}, ${turn}`} onClick={disabled ? undefined : event => void check(effect.id, event.currentTarget)}>{action}</Button>}
        {result && ("outcome" in result
          ? <p role="status">{t(`status.effect.outcome.${result.outcome}`)}</p>
          : <p role="alert">{result.failure ? t(`status.reason.${result.failure}.body`) : t("status.effect.checkFailed")}</p>)}
      </Card>
    })}
  </div>
}
