import React, { useId } from "react"
import { Button, Checkbox, Input, Textarea } from "@/components/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { BrowserArtifactInput } from "./generated/api"
import { useI18n } from "./i18n"
import {
  applyPolicy, canRemoveResult, goalEffects, MAX_DELIVERABLES, phaseAllowed, policyAllowed, selectPhase,
  selectTargetRequirement, targetRequirementKind, targetRequirementOptions,
  type DeploymentDraft, type GoalPolicyDraft, type TargetRequirementKind,
} from "./goal-policy"

export function ExternalDecisionFields({ marker, approvers, onMarkerChange, onApproversChange, disabled = false }: {
  marker: string; approvers: string; onMarkerChange: (value: string) => void; onApproversChange: (value: string) => void; disabled?: boolean
}) {
  const { t } = useI18n(), id = useId()
  return <>
    <div className="ns-field"><label htmlFor={`${id}-marker`}>{t("goalPolicy.externalMarker")}</label><Input id={`${id}-marker`} value={marker} disabled={disabled} onChange={event => onMarkerChange(event.target.value)} /></div>
    <div className="ns-field"><label htmlFor={`${id}-approvers`}>{t("goalPolicy.externalApprovers")}</label><Textarea id={`${id}-approvers`} value={approvers} disabled={disabled} onChange={event => onApproversChange(event.target.value)} /></div>
  </>
}

export function GoalPolicyFields({ draft, onChange, disabled, existing }: {
  draft: GoalPolicyDraft; existing: boolean
} & ({ onChange: (draft: GoalPolicyDraft) => void; disabled: boolean } | { onChange?: never; disabled: true })) {
  const { t } = useI18n(), id = useId()
  const change = (patch: Partial<GoalPolicyDraft>) => {
    const resetCI = patch.externalDecision || ["grant", "project", "ref", "pipeline"].some(key => key in patch)
    onChange?.({ ...draft, ...patch, ...(resetCI ? { advisoryCI: false } : {}) })
  }
  const text = (name: "grant" | "project" | "ref" | "pipeline" | "runtimeTarget" | "artifact" | "sha" | "standGrant" | "standResultSha" | "externalMarker", label: string) =>
    <div className="ns-field"><label htmlFor={`${id}-${name}`}>{label}</label><Input id={`${id}-${name}`} value={draft[name]} disabled={disabled} onChange={event => change({ [name]: event.target.value })} /></div>
  const list = (name: "targets" | "checks" | "coverage" | "externalApprovers", label: string) =>
    <div className="ns-field"><label htmlFor={`${id}-${name}`}>{label}</label><Textarea id={`${id}-${name}`} value={draft[name]} disabled={disabled} onChange={event => change({ [name]: event.target.value })} /></div>
  const deployment = draft.deployment, operation = draft.operation
  const overLimit = draft.deliverables.length > MAX_DELIVERABLES
  function results(key: "deliverables" | "deliverableConflicts") {
    const items = draft[key]
    return <ul className="goal-editor-deliverables">
      {items.map((item, index) => {
        const code = item.code || item.kind
        const label = `${id}-${key}-${index}`
        return <li key={code}>
          <span id={label}>{code}{code !== item.kind && <> <span className="muted">{item.kind}</span></>}</span>
          {(key === "deliverableConflicts" || (overLimit && canRemoveResult(draft, item.kind))) &&
            <Button type="button" variant="outline" aria-describedby={label} disabled={disabled}
              onClick={() => change({ [key]: items.filter((_, at) => at !== index) })}>{t("goalPolicy.deliverableDiscard")}</Button>}
        </li>
      })}
    </ul>
  }
  const deploymentChange = (patch: Partial<DeploymentDraft>) => {
    if (draft.deployment) change({ deployment: { ...draft.deployment, ...patch } })
  }
  const operationChange = (patch: Partial<NonNullable<GoalPolicyDraft["operation"]>>) => {
    if (draft.operation) change({ operation: { ...draft.operation, ...patch } })
  }
  const targetOptions = targetRequirementOptions(draft.phase)
  const targetKind = targetRequirementKind(draft)
  const selectedTarget = targetKind && targetOptions.includes(targetKind) ? targetKind : ""
  const targetMismatch = targetKind !== null && !targetOptions.includes(targetKind)
  const isTargetKind = (value: string): value is TargetRequirementKind =>
    value === "runtime" || value === "deployment" || value === "operation"
  const artifacts = (values: BrowserArtifactInput[]) => <section className="goal-editor-artifacts">
    <p className="muted">{t("goalPolicy.browserArtifacts")}</p>
    {values.map((item, index) => <div className="goal-editor-artifact-row" key={index}>
      <div className="ns-field"><label htmlFor={`${id}-artifact-name-${index}`}>{t("goalPolicy.browserArtifactName")}</label><Input id={`${id}-artifact-name-${index}`} maxLength={128} value={item.name} disabled={disabled} onChange={event => change({ browserArtifacts: values.map((value, at) => at === index ? { ...value, name: event.target.value } : value) })} /></div>
      <div className="ns-field"><label htmlFor={`${id}-artifact-media-${index}`}>{t("goalPolicy.browserArtifactMediaType")}</label><Input id={`${id}-artifact-media-${index}`} maxLength={150} value={item.media_type} disabled={disabled} onChange={event => change({ browserArtifacts: values.map((value, at) => at === index ? { ...value, media_type: event.target.value } : value) })} /></div>
      <div className="ns-field"><label htmlFor={`${id}-artifact-bytes-${index}`}>{t("goalPolicy.browserArtifactMinBytes")}</label><Input id={`${id}-artifact-bytes-${index}`} type="number" min={1} max={20971520} step={1} value={item.min_bytes ?? 1} disabled={disabled} onChange={event => { const next = event.target.valueAsNumber; if (Number.isFinite(next)) change({ browserArtifacts: values.map((value, at) => at === index ? { ...value, min_bytes: next } : value) }) }} /></div>
      <Button type="button" variant="outline" disabled={disabled} onClick={() => change({ browserArtifacts: values.filter((_, at) => at !== index) })}>{t("goalPolicy.browserArtifactRemove")}</Button>
    </div>)}
    <Button type="button" variant="outline" disabled={disabled || values.length >= 16} onClick={() => change({ browserArtifacts: [...values, { name: "", media_type: "", min_bytes: 1 }] })}>{t("goalPolicy.browserArtifactAdd")}</Button>
  </section>
  return <fieldset className="goal-editor-options"><legend>{t("goalPolicy.title")}</legend>
    {!existing && <label><Checkbox checked={draft.enabled} disabled={disabled} onChange={event => change({ enabled: event.target.checked })} /> {t("goalPolicy.enable")}</label>}
    {draft.enabled && <>
      {!disabled && <p className="muted">{t("goalPolicy.authority")}</p>}
      {list("targets", t("goalPolicy.targets"))}
      <fieldset><legend>{t("goalPolicy.effects")}</legend>{goalEffects.map(effect => <label key={effect}><Checkbox checked={draft.effects.includes(effect)} disabled={disabled} onChange={event => change({ effects: event.target.checked ? [...draft.effects, effect] : draft.effects.filter(item => item !== effect) })} /> {t(`goalPolicy.effect.${effect}`)}</label>)}</fieldset>
      <div className="ns-field"><label htmlFor={`${id}-deadline`}>{t("goalPolicy.deadline")}</label><Input id={`${id}-deadline`} value={draft.deadline} placeholder="2030-01-01T12:00:00Z" disabled={disabled} onChange={event => change({ deadline: event.target.value })} /></div>
      <div className="ns-field"><label htmlFor={`${id}-phase`}>{t("goalPolicy.phase")}</label><Select value={draft.phase} disabled={disabled} onValueChange={value => { if (value === "source" || value === "runtime" || value === "runnable" || value === "operation" || value === "research") onChange?.(selectPhase(draft, value)) }}><SelectTrigger id={`${id}-phase`}><SelectValue /></SelectTrigger><SelectContent>
        <SelectItem value="source" disabled={!phaseAllowed(draft.policy, "source") || targetKind !== null}>{t("goalPolicy.phaseSource")}</SelectItem>
        <SelectItem value="runtime" disabled={!phaseAllowed(draft.policy, "runtime")}>{t("goalPolicy.phaseRuntime")}</SelectItem>
        <SelectItem value="runnable" disabled={!phaseAllowed(draft.policy, "runnable")}>{t("goalPolicy.phaseRunnable")}</SelectItem>
        <SelectItem value="operation" disabled={!phaseAllowed(draft.policy, "operation")}>{t("goalPolicy.phaseOperation")}</SelectItem>
        <SelectItem value="research" disabled={!phaseAllowed(draft.policy, "research") || targetKind !== null}>{t("goalPolicy.phaseResearch")}</SelectItem>
      </SelectContent></Select></div>
      <div className="ns-field"><label htmlFor={`${id}-policy`}>{t("goalPolicy.acceptance")}</label><Select value={draft.policy} disabled={disabled} onValueChange={value => { if (value === "none" || value === "git" || value === "delivery" || value === "research" || value === "browser") onChange?.(applyPolicy(draft, value)) }}><SelectTrigger id={`${id}-policy`}><SelectValue /></SelectTrigger><SelectContent>
        <SelectItem value="none" disabled={!policyAllowed(draft, "none")}>{t("goalPolicy.none")}</SelectItem>
        <SelectItem value="git" disabled={!policyAllowed(draft, "git")}>{t("goalPolicy.git")}</SelectItem>
        <SelectItem value="delivery" disabled={!policyAllowed(draft, "delivery")}>{t("goalPolicy.delivery")}</SelectItem>
        <SelectItem value="research" disabled={!policyAllowed(draft, "research")}>{t("goalPolicy.research")}</SelectItem>
        <SelectItem value="browser" disabled={!policyAllowed(draft, "browser")}>{t("goalPolicy.browser")}</SelectItem>
      </SelectContent></Select></div>
      {(draft.policy === "git" || draft.policy === "delivery") && !disabled && <p className="muted">{t("goalPolicy.acceptanceHelp")}</p>}
      {(draft.policy === "git" || draft.policy === "delivery") && <>{text("grant", t("goalPolicy.grant"))}{text("project", t("goalPolicy.project"))}{text("ref", t(draft.policy === "delivery" ? "goalPolicy.targetBranch" : "goalPolicy.ref"))}{text("pipeline", t("goalPolicy.pipeline"))}{list("checks", t("goalPolicy.checks"))}
        {draft.policy === "delivery" && <>
          <label><Checkbox checked={draft.expectedTargetProtected} disabled={disabled} onChange={event => change({ expectedTargetProtected: event.target.checked })} /> {t("goalPolicy.targetProtected")}</label>
          <p className="muted">{t("goalPolicy.deliveryHelp")}</p>
          <label><Checkbox checked={draft.deliveryIdentity.tracker_completion_stage === "review"} disabled={disabled} onChange={event => change({ deliveryIdentity: { ...draft.deliveryIdentity, tracker_completion_stage: event.target.checked ? "review" : null } })} /> {t("goalPolicy.reviewOnly")}</label>
          {!draft.externalDecision && draft.pipeline === "merge_request_event" && <label>
            <Checkbox checked={draft.advisoryCI} disabled={disabled} onChange={event => change({ advisoryCI: event.target.checked })} />
            {t("goalPolicy.advisoryCI")}
          </label>}
          <label><Checkbox checked={draft.externalDecision} disabled={disabled} onChange={event => change({ externalDecision: event.target.checked, verifyStand: event.target.checked ? false : draft.verifyStand, structuredReview: event.target.checked ? draft.structuredReview : false })} /> {t("goalPolicy.externalDecision")}</label>
          {draft.externalDecision && <>
            <p className="muted">{t("goalPolicy.externalHelp")}</p>
            <ExternalDecisionFields marker={draft.externalMarker} approvers={draft.externalApprovers} disabled={disabled}
              onMarkerChange={externalMarker => change({ externalMarker })} onApproversChange={externalApprovers => change({ externalApprovers })} />
            <label><Checkbox checked={draft.structuredReview} disabled={disabled} onChange={event => change({ structuredReview: event.target.checked })} /> {t("goalPolicy.structuredReview")}</label>
            <p className="muted">{t("goalPolicy.structuredHelp")}</p>
          </>}
          <label><Checkbox checked={draft.verifyStand} disabled={disabled} onChange={event => change({ verifyStand: event.target.checked, externalDecision: event.target.checked ? false : draft.externalDecision, structuredReview: event.target.checked ? false : draft.structuredReview })} /> {t("goalPolicy.verifyStand")}</label>
          {draft.verifyStand && <>
            <p className="muted">{t("goalPolicy.standHelp")}</p>
            {text("standGrant", t("goalPolicy.standGrant"))}
            {text("standResultSha", t("goalPolicy.standResultSha"))}
          </>}
        </>}
      </>}
      {draft.policy === "research" && list("coverage", t("goalPolicy.coverage"))}
      {draft.policy === "browser" && <>
        <div className="ns-field"><label htmlFor={`${id}-browser-target`}>{t("goalPolicy.browserTarget")}</label><Input id={`${id}-browser-target`} value={draft.browserTarget} placeholder="https://example.com/app" disabled={disabled} onChange={event => change({ browserTarget: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-origins`}>{t("goalPolicy.browserOrigins")}</label><Textarea id={`${id}-browser-origins`} value={draft.browserOrigins} placeholder={"https://example.com"} disabled={disabled} onChange={event => change({ browserOrigins: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-scenario`}>{t("goalPolicy.browserScenario")}</label><Textarea id={`${id}-browser-scenario`} value={draft.browserScenario} disabled={disabled} onChange={event => change({ browserScenario: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-assertions`}>{t("goalPolicy.browserAssertions")}</label><Textarea id={`${id}-browser-assertions`} value={draft.browserAssertions} placeholder={"url: https://example.com/app\ntext: Dashboard"} disabled={disabled} onChange={event => change({ browserAssertions: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-viewport`}>{t("goalPolicy.browserViewport")}</label><Input id={`${id}-browser-viewport`} value={draft.browserViewport} placeholder="1280x720" disabled={disabled} onChange={event => change({ browserViewport: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-deadline`}>{t("goalPolicy.browserDeadline")}</label><Input id={`${id}-browser-deadline`} value={draft.browserDeadline} placeholder="300" disabled={disabled} onChange={event => change({ browserDeadline: event.target.value })} /></div>
        <label><Checkbox checked={draft.browserMutations} disabled={disabled} onChange={event => change({ browserMutations: event.target.checked })} /> {t("goalPolicy.browserMutations")}</label>
        <div className="ns-field"><label htmlFor={`${id}-browser-actor`}>{t("goalPolicy.browserActorRef")}</label><Input id={`${id}-browser-actor`} maxLength={512} value={draft.browserActorRef} placeholder="owner" disabled={disabled} onChange={event => change({ browserActorRef: event.target.value })} /></div>
        {artifacts(draft.browserArtifacts)}
      </>}
      {targetOptions.length > 0 && <div className="ns-field"><label htmlFor={`${id}-target`}>{t("goalPolicy.targetRequirement")}</label><Select value={selectedTarget} disabled={disabled} onValueChange={value => { if (isTargetKind(value) && targetOptions.includes(value)) onChange?.(selectTargetRequirement(draft, value)) }}><SelectTrigger id={`${id}-target`}><SelectValue placeholder={t("goalPolicy.targetPlaceholder")} /></SelectTrigger><SelectContent>
        {targetOptions.map(kind => <SelectItem key={kind} value={kind}>{t(`goalPolicy.target.${kind}`)}</SelectItem>)}
      </SelectContent></Select></div>}
      {targetMismatch && <p className="notice" role="status">{t("goalPolicy.targetMismatch")}</p>}
      {draft.runtime && <section className="goal-editor-target-terms">
        <h4>{t("goalPolicy.runtimeTitle")}</h4>
        {text("runtimeTarget", t("goalPolicy.runtimeTarget"))}
        {text("artifact", t("goalPolicy.artifact"))}
        {text("sha", t("goalPolicy.sha"))}
        <Button type="button" variant="outline" disabled={disabled} onClick={() => change({ runtime: false })}>{t("goalPolicy.targetRemove")}</Button>
      </section>}
      {deployment && <section className="goal-editor-target-terms">
        <h4>{t("goalPolicy.deploymentTitle")}</h4>
        {draft.policy !== "git" && <p className="notice" role="status">{t("goalPolicy.deploymentRequiresGitHelp")}</p>}
        <div className="ns-field"><label htmlFor={`${id}-deployment-target`}>{t("goalPolicy.deploymentTarget")}</label><Input id={`${id}-deployment-target`} value={deployment.target} disabled={disabled} onChange={event => deploymentChange({ target: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-deployment-source-sha`}>{t("goalPolicy.sha")}</label><Input id={`${id}-deployment-source-sha`} value={deployment.source_sha} disabled={disabled} onChange={event => deploymentChange({ source_sha: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-deployment-manifest`}>{t("goalPolicy.manifestDigest")}</label><Input id={`${id}-deployment-manifest`} value={deployment.manifest_digest} disabled={disabled} onChange={event => deploymentChange({ manifest_digest: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-deployment-artifact`}>{t("goalPolicy.artifactDigest")}</label><Input id={`${id}-deployment-artifact`} value={deployment.artifact_digest} disabled={disabled} onChange={event => deploymentChange({ artifact_digest: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-deployment-generation`}>{t("goalPolicy.minimumGeneration")}</label><Input id={`${id}-deployment-generation`} inputMode="numeric" pattern="[0-9]*" autoComplete="off" value={deployment.minimum_generation} disabled={disabled} onChange={event => deploymentChange({ minimum_generation: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-deployment-recovery`}>{t("goalPolicy.recoveryOutcome")}</label><Select value={deployment.recovery_outcome} disabled={disabled} onValueChange={value => { if (value === "rollback_ready" || value === "restore_verified") deploymentChange({ recovery_outcome: value }) }}><SelectTrigger id={`${id}-deployment-recovery`}><SelectValue /></SelectTrigger><SelectContent><SelectItem value="rollback_ready">{t("goalPolicy.recoveryRollbackReady")}</SelectItem><SelectItem value="restore_verified">{t("goalPolicy.recoveryRestoreVerified")}</SelectItem></SelectContent></Select></div>
        <Button type="button" variant="outline" disabled={disabled} onClick={() => change({ deployment: null })}>{t("goalPolicy.targetRemove")}</Button>
      </section>}
      {operation && <section className="goal-editor-target-terms">
        <h4>{t("goalPolicy.operationTitle")}</h4>
        <div className="ns-field"><label htmlFor={`${id}-operation-resource`}>{t("goalPolicy.operationResource")}</label><Input id={`${id}-operation-resource`} value={operation.resource} disabled={disabled} onChange={event => operationChange({ resource: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-operation-intent`}>{t("goalPolicy.intentDigest")}</label><Input id={`${id}-operation-intent`} value={operation.intent_digest} disabled={disabled} onChange={event => operationChange({ intent_digest: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-operation-observed`}>{t("goalPolicy.observedStateDigest")}</label><Input id={`${id}-operation-observed`} value={operation.observed_state_digest} disabled={disabled} onChange={event => operationChange({ observed_state_digest: event.target.value })} /></div>
        <Button type="button" variant="outline" disabled={disabled} onClick={() => change({ operation: null })}>{t("goalPolicy.targetRemove")}</Button>
      </section>}
      {(draft.deliverables.length > 0 || draft.deliverableConflicts.length > 0) && <section className="goal-editor-target-terms">
        <h4>{t("goalPolicy.deliverablesTitle")}</h4>
        {overLimit && <p className="notice" role="status">{t("goalPolicy.tooManyResults", { limit: MAX_DELIVERABLES })}</p>}
        {draft.deliverables.length > 0 && results("deliverables")}
        {draft.deliverableConflicts.length > 0 && <>
          <p className="notice" role="status">{t("goalPolicy.deliverableConflicts")}</p>
          {results("deliverableConflicts")}
        </>}
      </section>}
    </>}
  </fieldset>
}
