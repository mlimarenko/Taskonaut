import { useState, type ReactNode } from "react"
import { AlertCircle, CircleHelp, RefreshCw } from "lucide-react"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@piping-space/ui"
import { ApiError } from "./api"
import { reconcileEffect, type EffectReconcileResult, type SessionDetail } from "./generated/api"
import { useI18n } from "./i18n"
import { closeDetailsOnEscape } from "./disclosure"
import {
  classifyActionFailure, currentPlanStep, laneLabelKey, laneTone, workStatus,
  type FailureReason, type PlanStepView, type WorkLane, type WorkStatusInput,
} from "./work-status-model"
import "./work-status.css"

const tonePriority = { failed: 5, blocked: 4, active: 3, waiting: 2, done: 1, idle: 0 } as const

function primaryLane(lanes: readonly WorkLane[]): WorkLane {
  return lanes.reduce((best, lane) => tonePriority[laneTone(lane)] > tonePriority[laneTone(best)] ? lane : best, lanes[0])
}

export type StatusView = {
  session: Pick<SessionDetail["session"], "status" | "active_turn"> &
    Partial<Pick<SessionDetail["session"], "can_manage" | "save_warning">>
  turns: readonly { id: string; status: string; created_at: string }[]
  goal?: SessionDetail["goal"] | null
  pending?: SessionDetail["pending"] | null
  effects?: SessionDetail["effects"] | null
}

/**
 * One run region above the composer: observable state, the known current action,
 * the durable lanes, the events journal and the confirmed stop.
 */
export function WorkStatusStrip({ view, plan, onRequests, onEditBudget, onResume, stopControl, onChanged, onActivity, runDetail, failureOwned, busy, requestsSubmitted }: {
  view: StatusView
  plan?: readonly PlanStepView[]
  onRequests?: () => void
  onEditBudget?: () => void
  onResume?: () => void
  stopControl?: ReactNode
  onChanged?: () => void
  onActivity?: () => void
  /** Recorded current action, never a computed estimate or percentage. */
  runDetail?: string
  /** The failed turn's inline state already states the run failure. */
  failureOwned?: boolean
  busy?: boolean
  requestsSubmitted?: boolean
}) {
  const { t } = useI18n()
  const input: WorkStatusInput = {
    session: view.session, turns: view.turns, goal: view.goal, pending: view.pending,
    effects: view.effects, plan,
  }
  const status = workStatus(input)
  const requesterOnly = Boolean(view.pending) && !onRequests && !requestsSubmitted
  const quiet = status.lanes.every(lane => laneTone(lane) === "idle")
  const hasSignal = status.reasons.length > 0 || status.actions.length > 0 || Boolean(view.effects?.length)
    || status.stopAcknowledged || requesterOnly
  if (quiet && !hasSignal && !status.completedTurnNotAccepted) return null
  const primary = primaryLane(status.lanes.filter(lane => lane.key !== "task"))
  const failureSummaryOwned = Boolean(failureOwned && primary.key === "turn" && laneTone(primary) === "failed")
  const settled = laneTone(primary) === "done" && !view.goal && !view.session.active_turn && !hasSignal
  const laneLabel = t(laneLabelKey(primary))
  const completedSteps = plan?.filter(step => step.status === "completed").length ?? 0
  const progress = plan?.length ? t("status.steps", { done: completedSteps, total: plan.length }) : null
  const step = currentPlanStep(plan)
  const stepText = step?.status === "in_progress" ? step.active_form || step.content
    : step?.status === "pending" || step?.status === "blocked" ? step.content : undefined
  const detail = runDetail || stepText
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
  const summary = !settled && !failureSummaryOwned && laneTone(primary) !== "idle"
    && (!view.goal || laneTone(primary) !== "done")
  return <div className="work-status">
    <div className="work-status-main">
      {summary && <p className="work-status-summary" role="status">
        <span className={`work-status-dot is-${laneTone(primary)}`} aria-hidden="true" />
        <span className="work-status-state">{laneLabel}</span>
      </p>}
      {detail && summary && view.session.active_turn && <span className="work-status-detail" title={detail}>{detail}</span>}
      <div className="work-status-tools">
        {requests ?? resume ?? budget}
        {stop && <span className="work-status-stop">{stop}</span>}
      </div>
    </div>
    {status.stopAcknowledged && <p className="work-status-note" role="status">{t("status.stopAcknowledged")}</p>}
    {requesterOnly && <p className="work-status-note">{t("status.requesterOnly")}</p>}
    {status.reasons.map(reason => <ReasonCard key={reason} reason={reason}
      onRefresh={reason === "stale_approval" ? onChanged : undefined} />)}
    {view.effects?.length ? <EffectChecks effects={view.effects} onChanged={onChanged} /> : null}
    <details className="work-status-details" onKeyDown={closeDetailsOnEscape}>
      <summary>{t("status.title")}</summary>
      {detail && <p className="work-status-note">{detail}</p>}
      {progress && <p className="work-status-note">{progress}</p>}
      <dl className="work-status-lanes">
        {status.lanes.map(lane => <div className={`work-status-lane is-${laneTone(lane)}`} key={lane.key}>
          <dt>{t(`status.lane.${lane.key}.name`)}</dt>
          <dd>{t(laneLabelKey(lane))}</dd>
        </div>)}
      </dl>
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

function ReasonCard({ reason, onRefresh }: {
  reason: FailureReason; onRefresh?: () => void
}) {
  const { t } = useI18n()
  return <Alert className="work-status-reason" variant={reason === "stale_approval" ? "default" : "destructive"}>
    <AlertCircle aria-hidden="true" />
    <AlertTitle>{t(`status.reason.${reason}.title`)}</AlertTitle>
    <AlertDescription>{t(`status.reason.${reason}.body`)}
      {onRefresh && reason === "stale_approval" && <Button type="button" size="sm" variant="outline" onClick={onRefresh}><RefreshCw size={13} aria-hidden="true" />{t("status.action.refresh")}</Button>}
    </AlertDescription>
  </Alert>
}

type Check = { outcome: EffectReconcileResult["observation"]["outcome"] } | { failure: FailureReason | null }

function EffectChecks({ effects, onChanged }: {
  effects: NonNullable<StatusView["effects"]>; onChanged?: () => void
}) {
  const { t } = useI18n()
  const [checks, setChecks] = useState<Record<string, Check>>({})
  const [busy, setBusy] = useState<string | null>(null)
  async function check(effectId: string) {
    if (busy) return
    setBusy(effectId)
    try {
      const { data } = await reconcileEffect({ path: { effect_id: effectId } })
      setChecks(previous => ({ ...previous, [effectId]: { outcome: data.observation.outcome } }))
      onChanged?.()
    } catch (error) {
      setChecks(previous => ({ ...previous, [effectId]: { failure: classifyActionFailure(error, "reconcile") } }))
      if (error instanceof ApiError && [401, 403].includes(error.status)) onChanged?.()
    } finally {
      setBusy(null)
    }
  }
  return <div className="work-status-effects">
    {effects.map(effect => {
      const result = checks[effect.id]
      return <div className="work-status-effect" key={effect.id}>
        <span className="work-status-effect-name"><CircleHelp size={13} aria-hidden="true" />{effect.tool_name}</span>
        <small>{t("status.effect.turn", { turn: effect.turn_id })}</small>
        <Button type="button" size="sm" variant="outline" disabled={busy === effect.id || Boolean(result && "outcome" in result)}
          onClick={() => void check(effect.id)}>{busy === effect.id ? t("status.effect.checking") : t("status.action.reconcile")}</Button>
        {result && ("outcome" in result
          ? <p role="status">{t(`status.effect.outcome.${result.outcome}`)}</p>
          : <p role="alert">{result.failure ? t(`status.reason.${result.failure}.body`) : t("status.effect.checkFailed")}</p>)}
      </div>
    })}
  </div>
}
