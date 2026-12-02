import React, { useEffect, useId, useRef, useState } from "react"
import { Maximize2, Pause, Play, Target, Trash2, X } from "lucide-react"
import { Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, Input, Textarea } from "@piping-space/ui"
import { Badge } from "@/components/ui/badge"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { ApiError, csrfToken } from "./api"
import { getGoalAcceptanceEvidence, type AcceptanceEvidence, type AcceptanceEvidenceItem, type SessionDetail } from "./generated/api"
import { useI18n, t, formatDate, formatNumber } from "./i18n"
import { WorkflowErrors } from "./workflow-errors"
import { GoalPolicyFields } from "./goal-policy-fields"
import { goalPolicyDraft, goalPolicyTerms } from "./goal-policy"
import { WorkStatusStrip, type StatusView } from "./work-status"
import type { PlanStepView } from "./work-status-model"
import "./goal.css"

import type { EngineeringGoalTermsInput, GoalView } from "./generated/api"
export type Goal = GoalView

function goalLabel(status: Goal["status"]) {
  return { active: t("goals.active"), paused: t("goals.paused"), complete: t("goals.complete"), blocked: t("goals.blocked"), budget_limited: t("goals.budgetLimited") }[status]
}

export function goalCommandAction(prompt: string): "view" | "set" | "edit" | "pause" | "resume" | "clear" | null {
  if (/^( {4}|\t)/.test(prompt) || !/^\/goal(?:\s|$)/.test(prompt.trimStart())) return null
  const value = prompt.trim().slice(5).trim()
  if (!value) return "view"
  if (value === "pause" || value === "resume" || value === "clear") return value
  return /^edit(?:\s|$)/.test(value) ? "edit" : "set"
}

export function GoalChip({ onRemove, disabled = false, replacing = false }: { onRemove: () => void; disabled?: boolean; replacing?: boolean }) {
  const { t } = useI18n()
  return <Button type="button" variant="ghost" size="sm" className="goal-chip" disabled={disabled} onClick={onRemove}
    aria-label={t("goals.removeMode")} title={replacing ? t("goals.replaceModeHint") : t("goals.modeHint")}>
    <Target size={14} aria-hidden="true" /><span>{t("goals.goal")}</span><X size={12} className="goal-chip-remove" aria-hidden="true" />
  </Button>
}

export function GoalMessageLabel() {
  const { t } = useI18n()
  return <div className="goal-message-label"><Target size={13} aria-hidden="true" />{t("goals.sentAsGoal")}</div>
}

export function StopControl({ onStop, disabled }: { onStop: () => void; disabled: boolean }) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  useEffect(() => { if (disabled) setOpen(false) }, [disabled])
  return <><Button ref={trigger} type="button" variant="ghost" size="sm" disabled={disabled} onClick={() => setOpen(true)}>{t("goals.stop")}</Button>
    <Dialog open={open && !disabled} onOpenChange={setOpen}><DialogContent closeLabel={t("common.close")} onCloseAutoFocus={event => { event.preventDefault(); trigger.current?.focus() }}><DialogHeader><DialogTitle>{t("goals.stopConfirm")}</DialogTitle><DialogDescription>{t("goals.stopDescription")}</DialogDescription></DialogHeader>
      <div className="goal-confirm-actions"><Button type="button" variant="outline" onClick={() => setOpen(false)}>{t("goals.cancel")}</Button><Button type="button" variant="destructive" disabled={disabled} onClick={() => { setOpen(false); onStop() }}>{t("goals.stopWork")}</Button></div>
    </DialogContent></Dialog></>
}

export function GoalEditor({ goal, canControl, busy, onSubmit, sessionId, active = true, onDenied }: {
  goal: Goal; canControl: boolean; busy: boolean
  sessionId: string; active?: boolean; onDenied: () => void
  onSubmit: (command: string, onSaved: (goal: Goal) => void, expected: Goal, terms: EngineeringGoalTermsInput | null) => Promise<void>
}) {
  const { t } = useI18n()
  const id = useId()
  const [saved, setSaved] = useState(goal)
  const [objective, setObjective] = useState(goal.objective), [budget, setBudget] = useState(goal.token_budget?.toString() ?? "")
  const [policy, setPolicy] = useState(() => goalPolicyDraft(goal.contract?.terms))
  const [saving, setSaving] = useState(false), [error, setError] = useState<unknown>(null), [conflict, setConflict] = useState(false)
  const changed = objective !== saved.objective || budget !== (saved.token_budget?.toString() ?? "") || JSON.stringify(policy) !== JSON.stringify(goalPolicyDraft(saved.contract?.terms))
  const stale = saved.generation !== goal.generation || saved.status !== goal.status
  function reset() { setSaved(goal); setObjective(goal.objective); setBudget(goal.token_budget?.toString() ?? ""); setPolicy(goalPolicyDraft(goal.contract?.terms)); setError(""); setConflict(false) }
  useEffect(() => { if (!changed && stale) reset() }, [goal.generation, changed, stale])
  return <form className="goal-editor" aria-label={t("goals.editGoal")} onSubmit={event => {
    event.preventDefault()
    if (!canControl || busy || saving || stale || conflict) return
    let terms: EngineeringGoalTermsInput | null
    try { terms = goalPolicyTerms(policy, Date.now()) } catch (reason) { setError(reason); return }
    setSaving(true); setError("")
    const command = `/goal edit --budget ${budget || "none"} ${objective.trim()}`
    void onSubmit(command, updated => {
      setSaved(updated); setObjective(updated.objective); setBudget(updated.token_budget?.toString() ?? ""); setPolicy(goalPolicyDraft(updated.contract?.terms))
    }, saved, terms)
      .catch(reason => { setError(reason); if (reason instanceof ApiError && reason.status === 409) setConflict(true) }).finally(() => setSaving(false))
  }}>
    <div className="goal-editor-toolbar"><span>{saving ? t("goals.saving") : changed ? t("goals.unsaved") : t("goals.saved")}</span>
      {canControl && <div><Button type="button" variant="ghost" size="sm" disabled={busy || saving || (!changed && !stale)} onClick={reset}>{t("goals.reset")}</Button>
        <Button type="submit" size="sm" disabled={busy || saving || stale || conflict || !changed || !objective.trim()}>{t("goals.save")}</Button></div>}
    </div>
    {stale && <p className="notice" role="alert">{t("goals.changed")} <Button type="button" variant="ghost" size="sm" onClick={reset}>{t("goals.loadCurrent")}</Button></p>}
    {conflict && <p className="notice" role="alert">{t("goals.conflict")} {goal.objective} {t("goalPolicy.conflictHelp")}<Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => { if (JSON.stringify(policy) === JSON.stringify(goalPolicyDraft(saved.contract?.terms))) setPolicy(goalPolicyDraft(goal.contract?.terms)); setSaved(goal); setConflict(false); setError("") }}>{t("goals.retryBasis")}</Button></p>}
    <WorkflowErrors error={error} />
    <label className="visually-hidden" htmlFor={`${id}-objective`}>{t("goals.objective")}</label>
    <Textarea id={`${id}-objective`} className="goal-editor-objective" value={objective} onChange={event => setObjective(event.target.value)} maxLength={4000} required readOnly={!canControl} disabled={saving} placeholder={t("goals.objectivePlaceholder")} />
    <details className="goal-editor-options"><summary>{t("goals.details")}</summary>
      <p>{goalLabel(goal.status)} · {t("goals.tokens", { count: goal.tokens_used })} · {t("goals.turns", { count: goal.turns })}</p>
      {goal.reason && <p>{goal.reason}</p>}
      <label htmlFor={`${id}-budget`}>{t("goals.tokenBudget")}</label>
      <Input id={`${id}-budget`} type="number" min={1} max={999999999} step={1} value={budget} onChange={event => setBudget(event.target.value)} readOnly={!canControl} disabled={saving} placeholder={t("goals.noTokenLimit")} />
      <p className="muted">{goal.status === "active" ? t("goals.saveActive") : t("goals.savePaused")}</p>
      <GoalPolicyFields draft={policy} onChange={setPolicy} disabled={!canControl || saving} existing={Boolean(saved.contract)} />
    </details>
    <GoalEvidence key={`${sessionId}:${goal.generation}:${goal.acceptance?.submission_id ?? ""}:${csrfToken()}:${active}`} goal={goal} sessionId={sessionId} active={active} onDenied={onDenied} />
  </form>
}

function GoalEvidence({ goal, sessionId, active, onDenied }: { goal: Goal; sessionId: string; active: boolean; onDenied: () => void }) {
  const { t } = useI18n()
  const summary = goal.acceptance
  const contract = goal.contract
  const [open, setOpen] = useState(false)
  const [evidence, setEvidence] = useState<AcceptanceEvidence | null>(null)
  const [error, setError] = useState("")
  const [loading, setLoading] = useState(false)
  const [stale, setStale] = useState(false)
  const [query, setQuery] = useState<{ receipt?: AcceptanceEvidenceItem; records?: number; retry?: number }>({})
  const submission = summary?.submission_id
  useEffect(() => {
    if (!active || !open || !submission) return
    const controller = new AbortController()
    const token = csrfToken()
    setLoading(true); setError("")
    void getGoalAcceptanceEvidence({ path: { session_id: sessionId }, query: {
      submission_id: submission,
      ...(query.receipt ? { receipt_id: query.receipt.id, offset: query.receipt.next_offset ?? 0,
        revision: query.receipt.revision ?? undefined } : {}),
      record_offset: query.records ?? 0,
    }, signal: controller.signal }).then(({ data }) => {
      if (controller.signal.aborted || token !== csrfToken()) return
      if (data.submission_id !== submission || data.generation !== goal.generation || (query.receipt && (
        data.items.length !== 1 || data.items[0].id !== query.receipt.id || data.items[0].offset !== query.receipt.next_offset
      ))) {
        setEvidence(null); setStale(true); return
      }
      setEvidence(previous => query.receipt && previous ? { ...data, next_record_offset: previous.next_record_offset, limited: previous.limited,
        items: previous.items.map(item => item.id === query.receipt?.id ? { ...data.items[0], text: (item.text ?? "") + (data.items[0]?.text ?? "") } : item),
      } : query.records && previous ? { ...data, items: [...previous.items, ...data.items] } : data)
    }, reason => {
      if (controller.signal.aborted || token !== csrfToken()) return
      setEvidence(null); setError(reason instanceof ApiError && reason.status === 409 ? "changed" : "unavailable")
      if (reason instanceof ApiError && reason.status === 409) setStale(true)
      if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) onDenied()
    }).finally(() => { if (!controller.signal.aborted && token === csrfToken()) setLoading(false) })
    return () => controller.abort()
  }, [sessionId, submission, active, open, query])
  if (!active || (!contract && !summary)) return null
  if (stale) return <Alert><AlertDescription>{t("goals.evidenceStale")}</AlertDescription></Alert>
  const subject = summary?.candidate.subject
  const report = summary?.research_report
  const reportUrl = summary?.report_artifact_id && summary.report_download_url === `/api/files/${encodeURIComponent(summary.report_artifact_id)}` ? summary.report_download_url : null
  return <section className="goal-evidence" aria-label={t("goals.evidence")}>
    <h2>{t("goals.contractAcceptance")}</h2>
    <dl><dt>{t("goals.owner")}</dt><dd>{goal.owner_id}</dd><dt>{t("goals.generation")}</dt><dd>{formatNumber(goal.generation)}</dd>
      {contract && <><dt>{t("goals.acceptancePhase")}</dt><dd>{contract.terms.acceptance_phase}</dd><dt>{t("goals.requiredDeliverables")}</dt><dd>{contract.terms.required_deliverables.map(item => item.code).join(", ") || t("goals.none")}</dd><dt>{t("goals.allowedTargets")}</dt><dd>{contract.terms.allowed_targets.join(", ") || t("goals.none")}</dd><dt>{t("goals.allowedEffects")}</dt><dd>{contract.terms.allowed_effects.join(", ") || t("goals.none")}</dd><dt>{t("goals.deadline")}</dt><dd>{contract.terms.deadline ? formatDate(contract.terms.deadline, { dateStyle: "short", timeStyle: "short" }) : t("goals.none")}</dd>
        {contract.terms.acceptance_policy?.kind === "git" && <><dt>{t("goalPolicy.grant")}</dt><dd>{contract.terms.acceptance_policy.grant_id}</dd><dt>{t("goalPolicy.project")}</dt><dd>{contract.terms.acceptance_policy.project_id}</dd><dt>{t("goals.requiredRef")}</dt><dd>{contract.terms.acceptance_policy.ref}</dd><dt>{t("goals.pipelineSource")}</dt><dd>{contract.terms.acceptance_policy.pipeline_source}</dd><dt>{t("goals.additionalChecks")}</dt><dd>{contract.terms.acceptance_policy.extra_required_checks.join(", ") || t("goals.none")}</dd></>}
        {contract.terms.acceptance_policy?.kind === "research" && <><dt>{t("goals.requiredCoverage")}</dt><dd>{contract.terms.acceptance_policy.coverage.join(", ")}</dd></>}
        {contract.terms.runtime_requirement && <><dt>{t("goals.runtimeTarget")}</dt><dd>{contract.terms.runtime_requirement.target}</dd><dt>{t("goals.runtimeArtifact")}</dt><dd>{contract.terms.runtime_requirement.artifact_id} / {contract.terms.runtime_requirement.source_sha}</dd></>}
      </>}
    </dl>
    <Badge variant="outline">{!summary ? t("goals.noSubmission") : summary.pending ? t("goals.acceptancePending") : summary.outcome === "accepted" ? t("goals.accepted") : summary.outcome === "failed" ? t("goals.acceptanceFailed") : summary.outcome === "cancelled" ? t("goals.acceptanceCancelled") : summary.outcome === "blocked" ? t("goals.acceptanceBlocked") : t("goals.acceptanceUnsettled")}</Badge>
    {summary && <><dl><dt>{t("goals.submission")}</dt><dd>{summary.submission_id}</dd><dt>{t("goals.candidatePhase")}</dt><dd>{summary.candidate.phase}</dd><dt>{t("goals.settlementDecision")}</dt><dd>{summary.decision_id ?? t("goals.none")}</dd>
      {subject?.kind === "git" ? <><dt>{t("goals.repository")}</dt><dd>{subject.origin} · {subject.project_id}</dd><dt>{t("goals.exactSha")}</dt><dd>{subject.sha}</dd></> : subject?.kind === "research" ? <><dt>{t("goals.reportReference")}</dt><dd>{subject.report_object}</dd><dt>{t("goals.evidenceReferences")}</dt><dd>{subject.evidence_objects.join(", ")}</dd></> : null}
    </dl>{summary.gaps.map(gap => <p key={gap.code} className="error">{t("goals.gap")}: {gap.code} · {t("goals.nextAction")}: {gap.next_action}</p>)}{summary.advisories.map((text, i) => <p key={`a${i}`}>{t("goals.advisory")}: {text}</p>)}</>}
    {report && <Collapsible><CollapsibleTrigger asChild><Button type="button" variant="outline" size="sm">{t("goals.researchReport")}</Button></CollapsibleTrigger><CollapsibleContent>
      <p>{report.summary}</p><h3>{t("goals.facts")}</h3>{report.facts.map((fact, i) => <p key={i}>{fact.statement} <small>{t("goals.sources")}: {fact.source_ids.join(", ")} · {t("goals.coverage")}: {fact.coverage_items.join(", ")}</small></p>)}
      <h3>{t("goals.hypotheses")}</h3>{report.hypotheses.map((item, i) => <p key={i}>{item.statement} <small>{t("goals.uncertainty")}: {item.uncertainty}</small></p>)}
      <h3>{t("goals.gaps")}</h3>{report.gaps.length ? report.gaps.map((item, i) => <p key={i}>{item.reason} · {item.coverage_items.join(", ")}</p>) : <p>{t("goals.noGaps")}</p>}
      <h3>{t("goals.claimedSources")}</h3>{report.sources.map(source => <p key={source.id}>{source.id}: {source.claimed_locator}<small>{source.claimed_provenance} · {source.unavailable_reason ?? source.evidence_object ?? t("goals.noRetainedReference")}</small></p>)}
      <h3>{t("goals.limits")}</h3><p>{report.limits}</p>
      {reportUrl && <Button asChild variant="outline" size="sm"><a href={reportUrl}>{t("goals.downloadReport")}</a></Button>}
    </CollapsibleContent></Collapsible>}
    {summary && <Collapsible open={open} onOpenChange={value => { setOpen(value); if (!value) { setEvidence(null); setQuery({}) } }}>
      <CollapsibleTrigger asChild><Button type="button" variant="outline" size="sm">{t("goals.acceptanceReceipts")}</Button></CollapsibleTrigger><CollapsibleContent>
        <p>{t("goals.receiptExplanation")}</p>
        {loading && <p role="status">{t("goals.loadingEvidence")}</p>}
        {error && <Alert variant="destructive"><AlertDescription>{error === "changed" ? t("goals.submissionChanged") : t("goals.evidenceUnavailable")}<Button type="button" variant="outline" size="sm" onClick={() => setQuery({ retry: (query.retry ?? 0) + 1 })}>{t("goals.retryEvidence")}</Button></AlertDescription></Alert>}
        {evidence?.items.map(item => <section key={item.id} aria-label={t("goals.receiptLabel", { kind: item.kind })}><h3>{item.kind}</h3><small>{item.id}</small>
          {item.text !== null ? <pre tabIndex={0} aria-label={t("goals.evidenceLabel", { kind: item.kind })}>{item.text}</pre> : <p role="status">{t("goals.receiptUnavailable", { state: item.state })}</p>}
          {item.next_offset !== null && <Button type="button" variant="outline" size="sm" disabled={loading} onClick={() => setQuery({ receipt: item })}>{t("goals.loadMoreEvidence", { kind: item.kind })}</Button>}
          <p>{item.next_offset !== null ? t("goals.charactersLoaded", { loaded: formatNumber(item.next_offset), total: item.total_chars === null ? "?" : formatNumber(item.total_chars) }) : item.state === "available" ? t("goals.receiptComplete") : t("goals.receiptIncomplete")}</p>
        </section>)}
        {evidence && !evidence.items.length && <p>{t("goals.noReceipts")}</p>}
        {evidence?.missing_references.map(ref => <p key={ref}>{t("goals.missingReceipt", { ref })}</p>)}
        {evidence?.next_record_offset !== null && evidence?.next_record_offset !== undefined && <Button type="button" variant="outline" size="sm" disabled={loading} onClick={() => { if (evidence.next_record_offset !== null) setQuery({ records: evidence.next_record_offset }) }}>{t("goals.loadMoreReceipts")}</Button>}
      </CollapsibleContent></Collapsible>}
  </section>
}

function duration(seconds: number) {
  const value = Math.max(0, Math.floor(seconds))
  const unit = (number: number, name: "second" | "minute" | "hour") => formatNumber(number, { style: "unit", unit: name, unitDisplay: "narrow" })
  return value < 60 ? unit(value, "second") : value < 3600 ? `${unit(Math.floor(value / 60), "minute")} ${unit(value % 60, "second")}` : `${unit(Math.floor(value / 3600), "hour")} ${unit(Math.floor(value % 3600 / 60), "minute")}`
}

export function ConversationLifecycle({ view, plan, onPending, onEditBudget, onResume, stopControl, onChanged, onActivity, runDetail, failureOwned }: {
  view: StatusView
  plan?: readonly PlanStepView[]
  onPending?: () => void
  onEditBudget?: () => void
  onResume?: () => void
  stopControl?: React.ReactNode
  onChanged?: () => void
  /** The composer hands the live and durable events journal to the run region. */
  onActivity?: () => void
  /** Recorded current action for the run region; empty when no action is known. */
  runDetail?: string
  /** The failed turn's inline state already states the run failure. */
  failureOwned?: boolean
}) {
  return <WorkStatusStrip view={view} plan={plan} onRequests={onPending} onEditBudget={onEditBudget}
    onResume={onResume} stopControl={stopControl} onChanged={onChanged} onActivity={onActivity}
    runDetail={runDetail} failureOwned={failureOwned} />
}

export function GoalPanel({ goal, canControl, busy, onCommand, onEdit, lifecycle }: {
  goal: Goal; canControl: boolean; busy: boolean
  onCommand: (command: string, expected: Goal) => void; onEdit: () => void; lifecycle?: React.ReactNode
}) {
  const { t } = useI18n()
  const [clearing, setClearing] = useState<Goal | null>(null)
  const clearTrigger = useRef<HTMLButtonElement>(null)
  useEffect(() => { if (!canControl) setClearing(null) }, [canControl])
  const usage = goal.token_budget ? t("goals.tokenBudgetUsage", { used: formatNumber(goal.tokens_used), budget: formatNumber(goal.token_budget) }) : t("goals.tokens", { count: goal.tokens_used })
  const usageSummary = `${usage} · ${t("goals.turns", { count: goal.turns })}`
  return <section className="goal-panel" aria-label={t("goals.conversationGoal")}>
    <div className="goal-bar">
      <Target size={14} aria-hidden="true" />
      <button type="button" className="goal-summary" onClick={onEdit} title={`${goal.objective}\n${usageSummary}`} aria-label={t("goals.viewDetails")}>
        <span role="status">{goalLabel(goal.status)}</span><span className="goal-objective">{goal.objective}</span>
      </button>
      <span className="goal-elapsed" title={t("goals.timeSpent")}>{duration(goal.elapsed_seconds)}</span>
      <span className="goal-usage" title={usageSummary}>{usageSummary}</span>
      <div className="goal-actions">
        {canControl && <>
          <Button ref={clearTrigger} type="button" size="icon-sm" variant="ghost" disabled={busy} aria-label={t("goals.clear")} title={t("goals.clearAndStop")} onClick={() => setClearing(goal)}><Trash2 size={14} /></Button>
          {goal.status !== "complete" && <Button type="button" size="icon-sm" variant="ghost" disabled={busy} aria-label={goal.status === "active" ? t("goals.pause") : goal.status === "budget_limited" ? t("goals.editBudget") : t("goals.resume")}
            title={goal.status === "active" ? t("goals.pause") : goal.status === "budget_limited" ? t("goals.increaseBudget") : t("goals.resume")}
            onClick={() => goal.status === "budget_limited" ? onEdit() : onCommand(goal.status === "active" ? "/goal pause" : "/goal resume", goal)}>
            {goal.status === "active" ? <Pause size={14} /> : <Play size={14} />}
          </Button>}
        </>}
        <Button type="button" size="icon-sm" variant="ghost" aria-label={t("goals.expand")} title={canControl ? t("goals.editGoal") : t("goals.viewGoal")} onClick={onEdit}><Maximize2 size={14} /></Button>
      </div>
    </div>
    {lifecycle ?? (goal.reason && <p className="goal-reason" role="status">{goal.reason}</p>)}
    <Dialog open={Boolean(clearing) && canControl} onOpenChange={open => { if (!open) setClearing(null) }}><DialogContent onCloseAutoFocus={event => { event.preventDefault(); clearTrigger.current?.focus() }}>
      <DialogHeader><DialogTitle>{t("goals.clearConfirm")}</DialogTitle><DialogDescription>{t("goals.clearDescription")}</DialogDescription></DialogHeader>
      <p className="goal-confirm-objective">{clearing?.objective}</p>
      <div className="goal-confirm-actions"><Button type="button" variant="outline" onClick={() => setClearing(null)}>{t("goals.cancel")}</Button><Button type="button" variant="destructive" disabled={busy} onClick={() => { if (clearing) onCommand("/goal clear", clearing); setClearing(null) }}>{t("goals.clearAndStop")}</Button></div>
    </DialogContent></Dialog>
  </section>
}
