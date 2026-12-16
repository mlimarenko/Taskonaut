import React, { useEffect, useId, useRef, useState } from "react"
import { Target, X } from "lucide-react"
import { ActionGroup, Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, Input, Textarea } from "@/components/ui"
import { Badge } from "@/components/ui/badge"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { ApiError, csrfToken } from "./api"
import { getDeliveryReturnOptions, getGoalAcceptanceEvidence, startDeliveryReturn, type AcceptanceEvidence, type AcceptanceEvidenceItem, type DeliveryReturnOptions, type SessionDetail } from "./generated/api"
import { catalogs, useI18n, t, formatDate, formatNumber } from "./i18n"
import { WorkflowErrors } from "./workflow-errors"
import { GoalPolicyFields } from "./goal-policy-fields"
import { goalPolicyDraft, goalPolicyTerms, mergeGoalPolicy, mergeGoalText } from "./goal-policy"
import type { GoalPolicyDraft } from "./goal-policy"
import { equal } from "./draft-rebase"
import { WorkStatusStrip, type StatusView } from "./work-status"
import { goalReason, type PlanStepView } from "./work-status-model"
import { closeDetailsOnEscape } from "./disclosure"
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

export function FirstGoalTerms({ draft, onChange, disabled }: { draft: GoalPolicyDraft; onChange: (draft: GoalPolicyDraft) => void; disabled: boolean }) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)
  return <><Button ref={trigger} type="button" variant="outline" size="sm" disabled={disabled} onClick={() => setOpen(true)}>{t(draft.enabled ? "goalPolicy.selected" : "goalPolicy.title")}</Button>
    <Dialog open={open && !disabled} onOpenChange={setOpen}><DialogContent closeLabel={t("common.close")} onCloseAutoFocus={event => { event.preventDefault(); trigger.current?.focus() }}>
      <DialogHeader><DialogTitle>{t("goalPolicy.title")}</DialogTitle><DialogDescription>{t("goalPolicy.authority")}</DialogDescription></DialogHeader>
      <GoalPolicyFields draft={draft} onChange={onChange} disabled={disabled} existing={false} />
    </DialogContent></Dialog></>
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
      <ActionGroup className="goal-confirm-actions" align="end"><Button type="button" variant="outline" onClick={() => setOpen(false)}>{t("goals.cancel")}</Button><Button type="button" variant="destructive" disabled={disabled} onClick={() => { setOpen(false); onStop() }}>{t("goals.stopWork")}</Button></ActionGroup>
    </DialogContent></Dialog></>
}

function goalText(goal: Goal) {
  return { objective: goal.objective, budget: goal.token_budget?.toString() ?? "" }
}

function goalExplanation(reason: Goal["reason"]) {
  if (!reason || ["Goal updated.", "Goal updated. Resume when ready.", "Paused by you."].includes(reason)) return null
  if (reason === "The engineering goal deadline expired. Owner reauthorization is required.") return t("goalPolicy.expired")
  const known = goalReason(reason)
  return known ? t(`status.reason.${known}.body`) : reason
}

const conflictLabels: Record<string, keyof typeof catalogs.en> = {
  objective: "goals.objective", budget: "goals.tokenBudget", conditions: "goalPolicy.acceptanceGroup",
  policy: "goalPolicy.acceptance", requirement: "goalPolicy.targetRequirement", results: "goalPolicy.deliverablesTitle",
  deliveryIdentity: "goalPolicy.delivery", expectedTargetProtected: "goalPolicy.targetProtected",
  "deployment.target": "goalPolicy.deploymentTarget", "deployment.source_sha": "goalPolicy.sha",
  "deployment.manifest_digest": "goalPolicy.manifestDigest", "deployment.artifact_digest": "goalPolicy.artifactDigest",
  "deployment.minimum_generation": "goalPolicy.minimumGeneration", "deployment.recovery_outcome": "goalPolicy.recoveryOutcome",
  "operation.resource": "goalPolicy.operationResource", "operation.intent_digest": "goalPolicy.intentDigest",
  "operation.observed_state_digest": "goalPolicy.observedStateDigest",
}

function conflictLabel(path: string) {
  const key = conflictLabels[path] ?? `goalPolicy.${path}`
  return t(Object.hasOwn(catalogs.en, key) ? key : "goalPolicy.title")
}

export function GoalEditor({ goal, canControl, busy, onSubmit, onCommand, sessionId, active = true, onDenied }: {
  goal: Goal; canControl: boolean; busy: boolean
  sessionId: string; active?: boolean; onDenied: () => void
  onSubmit: (command: string, onSaved: (goal: Goal) => void, expected: Goal, terms: EngineeringGoalTermsInput | null) => Promise<void>
  onCommand: (command: string, expected: Goal) => void
}) {
  const { t } = useI18n()
  const id = useId()
  const [saved, setSaved] = useState(goal)
  const [objective, setObjective] = useState(goal.objective), [budget, setBudget] = useState(goal.token_budget?.toString() ?? "")
  const [policy, setPolicy] = useState(() => goalPolicyDraft(goal.contract?.terms))
  const [saving, setSaving] = useState(false), [error, setError] = useState<unknown>(null)
  const [compare, setCompare] = useState(false)
  const toolbar = useRef<HTMLDivElement>(null)
  const base = goalPolicyDraft(saved.contract?.terms)
  const changed = !equal({ objective, budget }, goalText(saved)) || !equal(policy, base)
  const stale = saved.generation !== goal.generation || saved.status !== goal.status
  function loadDraft(current: Goal, text = goalText(current), terms = goalPolicyDraft(current.contract?.terms)) {
    setObjective(text.objective)
    setBudget(text.budget)
    setPolicy(terms)
    setSaved(current)
    setError("")
    setCompare(false)
  }
  function merge(preferSaved: boolean) {
    const mine = { objective, budget }, current = goalText(goal), latest = goalPolicyDraft(goal.contract?.terms)
    const text = mergeGoalText(goalText(saved), preferSaved ? current : mine, preferSaved ? mine : current)
    const terms = mergeGoalPolicy(base, preferSaved ? latest : policy, preferSaved ? policy : latest)
    return { text: text.draft, terms: terms.draft, conflicts: [...text.conflicts, ...terms.conflicts] }
  }
  const review = canControl && changed && stale ? merge(false) : null
  const overlapping = Boolean(review?.conflicts.length)
  const explanation = goalExplanation(goal.reason)
  function apply(result: ReturnType<typeof merge>) {
    loadDraft(goal, result.text, result.terms)
    toolbar.current?.focus()
  }
  useEffect(() => { if (!changed && stale) loadDraft(goal) }, [changed, stale, goal])
  return <form className="goal-editor" aria-label={t("goals.editGoal")} onSubmit={event => {
    event.preventDefault()
    if (!canControl || busy || saving || stale || !changed || !objective.trim()) return
    let terms: EngineeringGoalTermsInput | null
    try { terms = goalPolicyTerms(policy, Date.now(), saved.contract?.terms) } catch (reason) { setError(reason); return }
    setSaving(true); setError("")
    const command = `/goal edit --budget ${budget || "none"} ${objective.trim()}`
    void onSubmit(command, updated => loadDraft(updated), saved, terms).catch(setError).finally(() => setSaving(false))
  }}>
    <div className="goal-editor-toolbar" ref={toolbar} tabIndex={-1}><span>{saving ? t("goals.saving") : changed ? t("goals.unsaved") : t("goals.saved")}</span>
      {canControl && <ActionGroup align="end"><Button type="button" variant="ghost" size="sm" disabled={busy || saving || (!changed && !stale)} onClick={() => loadDraft(goal)}>{t("goals.reset")}</Button>
        <Button type="submit" size="sm" disabled={busy || saving || stale || !changed || !objective.trim()}>{t("goals.save")}</Button></ActionGroup>}
    </div>
    {review ? <div className="goal-review">
      <p role="alert">{t("goals.changed")} {overlapping
        ? t("goalPolicy.conflictFields", { fields: review.conflicts.map(c => conflictLabel(c.path)).join("; ") })
        : t("goalPolicy.conflictHelp")}</p>
      <details onToggle={event => setCompare(event.currentTarget.open)} onKeyDown={closeDetailsOnEscape}>
        <summary>{t("goalPolicy.reviewSaved")}</summary>
        {compare && <>
          <p>{goal.objective}</p>
          <p>{t("goals.tokenBudget")}: {goal.token_budget ?? t("goals.noTokenLimit")}</p>
          {goal.contract && <GoalPolicyFields disabled existing draft={goalPolicyDraft(goal.contract.terms)} />}
        </>}
      </details>
      <ActionGroup align="start">
        <Button type="button" variant="outline" disabled={busy || saving} onClick={() => apply(review)}>{t(overlapping ? "goalPolicy.keepMine" : "goals.retryBasis")}</Button>
        {overlapping && <Button type="button" variant="outline" disabled={busy || saving} onClick={() => apply(merge(true))}>{t("goalPolicy.useCurrent")}</Button>}
      </ActionGroup>
    </div> : <WorkflowErrors error={error} />}
    <div className="goal-editor-fields">
      <label htmlFor={`${id}-objective`}>{t("goals.objective")}</label>
      <Textarea id={`${id}-objective`} className="goal-editor-objective" value={objective} onChange={event => setObjective(event.target.value)} maxLength={8000} required readOnly={!canControl} disabled={saving} placeholder={t("goals.objectivePlaceholder")} />
      <label htmlFor={`${id}-budget`}>{t("goals.tokenBudget")}</label>
      <Input id={`${id}-budget`} type="number" min={1} max={999999999} step={1} value={budget} onChange={event => setBudget(event.target.value)} readOnly={!canControl} disabled={saving} placeholder={t("goals.noTokenLimit")} />
      {canControl && (goal.status === "active" || goal.status === "paused") && <p className="muted">{t(goal.status === "active" ? "goals.saveActive" : "goals.savePaused")}</p>}
    </div>
    <details className="goal-editor-options" onKeyDown={closeDetailsOnEscape}><summary>{t("goals.details")}</summary>
      <p>{goalLabel(goal.status)}</p>
      <dl className="goal-editor-metrics">
        <div><dt>{t("goals.timeSpent")}</dt><dd>{duration(goal.elapsed_seconds)}</dd></div>
        <div><dt>{t("goals.resourceUse")}</dt><dd>
          {goal.token_budget ? t("goals.tokenBudgetUsage", { used: formatNumber(goal.tokens_used), budget: formatNumber(goal.token_budget) }) : t("goals.tokens", { count: goal.tokens_used })}
          {" · "}{t("goals.turns", { count: goal.turns })}
        </dd></div>
      </dl>
      {explanation && <p>{explanation}</p>}
      <GoalPolicyFields draft={policy} onChange={setPolicy} disabled={!canControl || saving} existing={Boolean(saved.contract)} />
    </details>
    <GoalEvidence key={`${sessionId}:${goal.generation}:${goal.acceptance?.submission_id ?? ""}:${csrfToken()}:${active}`} goal={goal} sessionId={sessionId} active={active} canControl={canControl} onDenied={onDenied} />
    {canControl && active && <GoalManagement goal={goal} busy={busy || saving} onCommand={onCommand} />}
  </form>
}

function GoalEvidence({ goal, sessionId, active, canControl, onDenied }: { goal: Goal; sessionId: string; active: boolean; canControl: boolean; onDenied: () => void }) {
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
  const acceptance = contract?.terms.acceptance_policy
  const stand = acceptance?.kind === "delivery" ? acceptance.stand : null
  const awaitingStand = summary?.pending && summary.gaps.some(gap => gap.code === "delivery_stand_pending")
  const report = summary?.research_report
  const reportUrl = summary?.report_artifact_id && summary.report_download_url === `/api/files/${encodeURIComponent(summary.report_artifact_id)}` ? summary.report_download_url : null
  return <section className="goal-evidence" aria-label={t("goals.evidence")}>
    <h2>{t("goals.contractAcceptance")}</h2>
    <dl><dt>{t("goals.owner")}</dt><dd>{goal.owner_id}</dd><dt>{t("goals.generation")}</dt><dd>{formatNumber(goal.generation)}</dd>
      {contract && <><dt>{t("goals.acceptancePhase")}</dt><dd>{contract.terms.acceptance_phase}</dd><dt>{t("goals.requiredDeliverables")}</dt><dd>{contract.terms.required_deliverables.map(item => item.code).join(", ") || t("goals.none")}</dd><dt>{t("goals.allowedTargets")}</dt><dd>{contract.terms.allowed_targets.join(", ") || t("goals.none")}</dd><dt>{t("goals.allowedEffects")}</dt><dd>{contract.terms.allowed_effects.join(", ") || t("goals.none")}</dd><dt>{t("goals.deadline")}</dt><dd>{contract.terms.deadline ? formatDate(contract.terms.deadline, { dateStyle: "short", timeStyle: "short" }) : t("goals.none")}</dd>
        {contract.terms.acceptance_policy?.kind === "git" && <><dt>{t("goalPolicy.grant")}</dt><dd>{contract.terms.acceptance_policy.grant_id}</dd><dt>{t("goalPolicy.project")}</dt><dd>{contract.terms.acceptance_policy.project_id}</dd><dt>{t("goals.requiredRef")}</dt><dd>{contract.terms.acceptance_policy.ref}</dd><dt>{t("goals.pipelineSource")}</dt><dd>{contract.terms.acceptance_policy.pipeline_source}</dd><dt>{t("goals.additionalChecks")}</dt><dd>{contract.terms.acceptance_policy.extra_required_checks.join(", ") || t("goals.none")}</dd></>}
        {contract.terms.acceptance_policy?.kind === "delivery" && <><dt>{t("goalPolicy.grant")}</dt><dd>{contract.terms.acceptance_policy.grant_id}</dd><dt>{t("goalPolicy.project")}</dt><dd>{contract.terms.acceptance_policy.project_id}</dd><dt>{t("goals.targetBranch")}</dt><dd>{contract.terms.acceptance_policy.target_branch}</dd><dt>{t("goals.pipelineSource")}</dt><dd>{contract.terms.acceptance_policy.pipeline_source}</dd><dt>{t("goals.additionalChecks")}</dt><dd>{contract.terms.acceptance_policy.extra_required_checks.join(", ") || t("goals.none")}</dd><dt>{t("goals.expectedProtection")}</dt><dd>{contract.terms.acceptance_policy.expected_target_protected ? t("goals.protected") : t("goals.notProtected")}</dd></>}
        {stand && <><dt>{t("goalPolicy.standGrant")}</dt><dd>{stand.grant_id}</dd><dt>{t("goalPolicy.standResultSha")}</dt><dd>{stand.result_sha256}</dd></>}
        {contract.terms.acceptance_policy?.kind === "research" && <><dt>{t("goals.requiredCoverage")}</dt><dd>{contract.terms.acceptance_policy.coverage.join(", ")}</dd></>}
        {contract.terms.runtime_requirement && <><dt>{t("goals.runtimeTarget")}</dt><dd>{contract.terms.runtime_requirement.target}</dd><dt>{t("goals.runtimeArtifact")}</dt><dd>{contract.terms.runtime_requirement.artifact_id} / {contract.terms.runtime_requirement.source_sha}</dd></>}
      </>}
    </dl>
    <Badge variant="outline">{!summary ? t("goals.noSubmission") : awaitingStand ? t("goalPolicy.awaitingStand") : summary.pending ? t("goals.acceptancePending") : summary.outcome === "accepted" ? t("goals.accepted") : summary.outcome === "failed" ? t("goals.acceptanceFailed") : summary.outcome === "cancelled" ? t("goals.acceptanceCancelled") : summary.outcome === "blocked" ? t("goals.acceptanceBlocked") : t("goals.acceptanceUnsettled")}</Badge>
    {summary && <><dl><dt>{t("goals.submission")}</dt><dd>{summary.submission_id}</dd><dt>{t("goals.candidatePhase")}</dt><dd>{summary.candidate.phase}</dd><dt>{t("goals.settlementDecision")}</dt><dd>{summary.decision_id ?? t("goals.none")}</dd><dt>{t("goals.requiredCheckResults")}</dt><dd>{summary.required_checks.length ? summary.required_checks.map(item => `${item.name}: ${item.state}`).join(", ") : t("goals.none")}</dd>
      {subject?.kind === "git" ? <><dt>{t("goals.repository")}</dt><dd>{subject.origin} · {subject.project_id}</dd><dt>{t("goals.exactSha")}</dt><dd>{subject.sha}</dd></> : subject?.kind === "delivery" ? <><dt>{t("goals.repository")}</dt><dd>{subject.origin} · {subject.project_id}</dd><dt>{t("goals.mergeRequest")}</dt><dd>{subject.web_url ? <a href={subject.web_url} target="_blank" rel="noreferrer">{t("goals.openMergeRequest")}</a> : <>!{subject.iid} · {subject.mr_id}</>}</dd><dt>{t("goals.sourceBranch")}</dt><dd>{subject.source_branch}</dd><dt>{t("goals.targetBranch")}</dt><dd>{subject.target_branch}</dd><dt>{t("goals.exactSha")}</dt><dd>{subject.sha}</dd><dt>{t("goals.pipeline")}</dt><dd>#{subject.pipeline_id} · {subject.pipeline_source}</dd><dt>{t("goals.observedProtection")}</dt><dd>{subject.target_protected ? t("goals.protected") : t("goals.notProtected")}</dd></> : subject?.kind === "research" ? <><dt>{t("goals.reportReference")}</dt><dd>{subject.report_object}</dd><dt>{t("goals.evidenceReferences")}</dt><dd>{subject.evidence_objects.join(", ")}</dd></> : null}
    </dl>{summary.review_judgments.length > 0 && <dl aria-label={t("goals.reviewJudgments")}><dt>{t("goals.reviewJudgments")}</dt><dd>
      {summary.review_judgments.map(item => <p key={item.area}><strong>{item.area === "technical" ? t("goals.reviewTechnical") : t("goals.reviewProduct")}</strong>: {item.verdict === "accepted" ? t("goals.reviewAccepted") : t("goals.reviewChangesRequested")} · {item.rationale}</p>)}
    </dd></dl>}{summary.gaps.map(gap => <p key={gap.code} className="error">{t("goals.gap")}: {gap.code} · {t("goals.nextAction")}: {gap.next_action}</p>)}{summary.advisories.map((text, i) => <p key={`a${i}`}>{t("goals.advisory")}: {text}</p>)}</>}
    {canControl && goal.status === "blocked" && subject?.kind === "delivery" && summary && !summary.pending && summary.gaps.some(
      gap => gap.code === "review_changes_requested" || gap.code === "external_decision_changes_requested",
    ) && <DeliveryReturn sessionId={sessionId} submission={summary.submission_id} head={subject.sha} />}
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

function DeliveryReturn({ sessionId, submission, head }: { sessionId: string; submission: string; head: string }) {
  const { t } = useI18n()
  const id = useId()
  const [open, setOpen] = useState(false)
  const [options, setOptions] = useState<DeliveryReturnOptions | null>(null)
  const [step, setStep] = useState("")
  const [reason, setReason] = useState("")
  const [error, setError] = useState(false)
  const [sending, setSending] = useState(false)
  const [returned, setReturned] = useState("")
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  useEffect(() => {
    if (!open) return
    const controller = new AbortController()
    setError(false)
    setOptions(null)
    void getDeliveryReturnOptions({ path: { session_id: sessionId }, query: { submission_id: submission }, signal: controller.signal })
      .then(({ data }) => {
        if (controller.signal.aborted) return
        if (data.head === head) setOptions(data)
        else setError(true)
      }, () => { if (!controller.signal.aborted) setError(true) })
    return () => controller.abort()
  }, [open, sessionId, submission, head])
  const start = () => {
    if (sending || !options?.steps.includes(step) || !reason.trim()) return
    const controller = new AbortController()
    request.current = controller
    setSending(true)
    setError(false)
    void startDeliveryReturn({ path: { session_id: sessionId },
      body: { submission_id: submission, head, step, reason: reason.trim() }, signal: controller.signal })
      .then(({ data }) => { if (!controller.signal.aborted) setReturned(data.session_id) },
        () => { if (!controller.signal.aborted) setError(true) })
      .finally(() => { if (!controller.signal.aborted) setSending(false) })
  }
  return <Collapsible open={open} onOpenChange={setOpen}>
    <CollapsibleTrigger asChild><Button type="button" variant="secondary" size="sm">{t("goals.returnForChanges")}</Button></CollapsibleTrigger>
    <CollapsibleContent>
      {error && <Alert variant="destructive"><AlertDescription>{t("goals.returnUnavailable")}</AlertDescription></Alert>}
      {!error && !options && <p role="status">{t("goals.loadingEvidence")}</p>}
      {returned ? <Button asChild variant="outline" size="sm"><a href={`#${encodeURIComponent(returned)}`}>{t("goals.openReturn")}</a></Button> : options && <>
        <p>{t("goals.returnHelp")}</p>
        <div className="ns-field">
          <label htmlFor={`${id}-step`}>{t("goals.returnStep")}</label>
          <Select value={step} onValueChange={setStep} disabled={sending}>
            <SelectTrigger id={`${id}-step`}><SelectValue placeholder={t("goals.returnChoose")} /></SelectTrigger>
            <SelectContent>{options.steps.map(item => <SelectItem key={item} value={item}>{item}</SelectItem>)}</SelectContent>
          </Select>
        </div>
        <div className="ns-field">
          <label htmlFor={`${id}-reason`}>{t("goals.returnReason")}</label>
          <Textarea id={`${id}-reason`} value={reason} onChange={event => setReason(event.target.value)} maxLength={4000} disabled={sending} rows={3} />
        </div>
        <Button type="button" size="sm" onClick={start} disabled={sending || !step || !reason.trim()}>
          {t(sending ? "goals.returnStarting" : "goals.startReturn")}
        </Button>
      </>}
    </CollapsibleContent>
  </Collapsible>
}

function duration(seconds: number) {
  const value = Math.max(0, Math.floor(seconds))
  const unit = (number: number, name: "second" | "minute" | "hour") => formatNumber(number, { style: "unit", unit: name, unitDisplay: "narrow" })
  return value < 60 ? unit(value, "second") : value < 3600 ? `${unit(Math.floor(value / 60), "minute")} ${unit(value % 60, "second")}` : `${unit(Math.floor(value / 3600), "hour")} ${unit(Math.floor(value % 3600 / 60), "minute")}`
}

export function ConversationLifecycle({ view, plan, onPending, onEditBudget, onResume, stopControl, onChanged, returnFocus, onActivity, runDetail, failureOwned, busy, requestClosed }: {
  view: StatusView
  plan?: readonly PlanStepView[]
  onPending?: () => void
  onEditBudget?: () => void
  onResume?: () => void
  stopControl?: React.ReactNode
  onChanged?: (trigger: HTMLButtonElement) => void
  returnFocus?: React.RefObject<HTMLElement | null>
  /** The composer hands the live and durable events journal to the run region. */
  onActivity?: () => void
  /** Recorded current action for the run region; empty when no action is known. */
  runDetail?: string
  /** The failed turn's inline state already states the run failure. */
  failureOwned?: boolean
  busy?: boolean
  requestClosed?: boolean
}) {
  return <WorkStatusStrip view={view} plan={plan} onRequests={onPending} onEditBudget={onEditBudget}
    onResume={onResume} stopControl={stopControl} onChanged={onChanged} returnFocus={returnFocus} onActivity={onActivity}
    runDetail={runDetail} failureOwned={failureOwned} busy={busy} requestClosed={requestClosed} />
}

export function GoalPanel({ goal, onEdit, lifecycle }: {
  goal: Goal; onEdit: () => void; lifecycle: React.ReactNode
}) {
  const { t } = useI18n()
  return <section className="goal-panel" aria-label={t("goals.conversationGoal")}>
    <div className="goal-bar">
      <Button type="button" variant="ghost" className="goal-summary" onClick={onEdit} aria-label={`${t("goals.viewDetails")}: ${goalLabel(goal.status)}. ${goal.objective}`} title={goal.objective}>
        <Target size={16} aria-hidden="true" />
        <span className="goal-summary-text">
          <strong role="status">{goalLabel(goal.status)}</strong>
          <span className="goal-objective">{goal.objective}</span>
        </span>
      </Button>
    </div>
    {lifecycle}
  </section>
}

function GoalManagement({ goal, busy, onCommand }: {
  goal: Goal; busy: boolean; onCommand: (command: string, expected: Goal) => void
}) {
  const { t } = useI18n()
  const [clearing, setClearing] = useState<Goal | null>(null)
  const clearTrigger = useRef<HTMLButtonElement>(null)
  return <>
    <ActionGroup className="goal-management" align="start">
      {goal.status === "active" && <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => onCommand("/goal pause", goal)}>{t("goals.pause")}</Button>}
      {goal.status === "blocked" && <Button type="button" size="sm" disabled={busy} onClick={() => onCommand("/goal resume", goal)}>{t("goals.resume")}</Button>}
      <Button ref={clearTrigger} type="button" variant="ghost" size="sm" disabled={busy} onClick={() => setClearing(goal)}>{t("goals.clear")}</Button>
    </ActionGroup>
    <Dialog open={Boolean(clearing)} onOpenChange={open => { if (!open) setClearing(null) }}><DialogContent closeLabel={t("common.close")} onCloseAutoFocus={event => { event.preventDefault(); clearTrigger.current?.focus() }}>
      <DialogHeader><DialogTitle>{t("goals.clearConfirm")}</DialogTitle><DialogDescription>{t("goals.clearDescription")}</DialogDescription></DialogHeader>
      <p className="goal-confirm-objective">{clearing?.objective}</p>
      <ActionGroup className="goal-confirm-actions" align="end"><Button type="button" variant="outline" onClick={() => setClearing(null)}>{t("goals.cancel")}</Button><Button type="button" variant="destructive" disabled={busy} onClick={() => { if (clearing) onCommand("/goal clear", clearing); setClearing(null) }}>{t("goals.clearAndStop")}</Button></ActionGroup>
    </DialogContent></Dialog>
  </>
}
