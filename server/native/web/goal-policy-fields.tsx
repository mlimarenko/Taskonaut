import React, { useId } from "react"
import { Button, Checkbox, Input, Textarea } from "@piping-space/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { BrowserArtifactInput } from "./generated/api"
import { useI18n } from "./i18n"
import { goalEffects, seededBrowserArtifacts, type GoalPolicyDraft } from "./goal-policy"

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
  draft: GoalPolicyDraft; onChange: (draft: GoalPolicyDraft) => void; disabled: boolean; existing: boolean
}) {
  const { t } = useI18n(), id = useId()
  const change = (patch: Partial<GoalPolicyDraft>) => onChange({ ...draft, ...patch })
  const text = (name: "grant" | "project" | "ref" | "pipeline" | "runtimeTarget" | "artifact" | "sha" | "standGrant" | "standResultSha" | "externalMarker", label: string) =>
    <div className="ns-field"><label htmlFor={`${id}-${name}`}>{label}</label><Input id={`${id}-${name}`} value={draft[name]} disabled={disabled} onChange={event => change({ [name]: event.target.value })} /></div>
  const list = (name: "targets" | "checks" | "coverage" | "externalApprovers", label: string) =>
    <div className="ns-field"><label htmlFor={`${id}-${name}`}>{label}</label><Textarea id={`${id}-${name}`} value={draft[name]} disabled={disabled} onChange={event => change({ [name]: event.target.value })} /></div>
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
    <label><Checkbox checked={draft.enabled} disabled={disabled || existing} onChange={event => change({ enabled: event.target.checked })} /> {t("goalPolicy.enable")}</label>
    <p className="muted">{t("goalPolicy.authority")}</p>
    {existing && <p className="muted">{t("goalPolicy.cannotRemove")}</p>}
    {(draft.deployment || draft.operation) && <p className="notice" role="status">{t("goalPolicy.preservedTargetTerms")}</p>}
    {draft.enabled && <>
      {list("targets", t("goalPolicy.targets"))}
      <fieldset><legend>{t("goalPolicy.effects")}</legend>{goalEffects.map(effect => <label key={effect}><Checkbox checked={draft.effects.includes(effect)} disabled={disabled} onChange={event => change({ effects: event.target.checked ? [...draft.effects, effect] : draft.effects.filter(item => item !== effect) })} /> {t(`goalPolicy.effect.${effect}`)}</label>)}</fieldset>
      <div className="ns-field"><label htmlFor={`${id}-deadline`}>{t("goalPolicy.deadline")}</label><Input id={`${id}-deadline`} value={draft.deadline} placeholder="2030-01-01T12:00:00Z" disabled={disabled} onChange={event => change({ deadline: event.target.value })} /></div>
      <div className="ns-field"><label htmlFor={`${id}-phase`}>{t("goalPolicy.phase")}</label><Select value={draft.phase} disabled={disabled} onValueChange={value => { if (value === "source" || value === "runtime" || value === "research") change({ phase: value }) }}><SelectTrigger id={`${id}-phase`}><SelectValue /></SelectTrigger><SelectContent><SelectItem value="source">{t("goalPolicy.phaseSource")}</SelectItem><SelectItem value="runtime">{t("goalPolicy.phaseRuntime")}</SelectItem><SelectItem value="research">{t("goalPolicy.phaseResearch")}</SelectItem></SelectContent></Select></div>
      <div className="ns-field"><label htmlFor={`${id}-policy`}>{t("goalPolicy.acceptance")}</label><Select value={draft.policy} disabled={disabled} onValueChange={value => { if (value === "none" || value === "git" || value === "delivery" || value === "research" || value === "browser") change(value === "browser" ? { policy: value, phase: "research", browserPolicySeen: true, browserArtifacts: seededBrowserArtifacts(draft) } : value === "delivery" ? { policy: value, phase: "source", runtime: false, pipeline: draft.pipeline || "merge_request_event" } : { policy: value }) }}><SelectTrigger id={`${id}-policy`}><SelectValue /></SelectTrigger><SelectContent><SelectItem value="none">{t("goalPolicy.none")}</SelectItem><SelectItem value="git">{t("goalPolicy.git")}</SelectItem><SelectItem value="delivery">{t("goalPolicy.delivery")}</SelectItem><SelectItem value="research">{t("goalPolicy.research")}</SelectItem><SelectItem value="browser">{t("goalPolicy.browser")}</SelectItem></SelectContent></Select></div>
      <p className="muted">{t("goalPolicy.acceptanceHelp")}</p>
      {(draft.policy === "git" || draft.policy === "delivery") && <>{text("grant", t("goalPolicy.grant"))}{text("project", t("goalPolicy.project"))}{text("ref", t(draft.policy === "delivery" ? "goalPolicy.targetBranch" : "goalPolicy.ref"))}{text("pipeline", t("goalPolicy.pipeline"))}{list("checks", t("goalPolicy.checks"))}
        {draft.policy === "delivery" && <>
          <label><Checkbox checked={draft.expectedTargetProtected} disabled={disabled} onChange={event => change({ expectedTargetProtected: event.target.checked })} /> {t("goalPolicy.targetProtected")}</label>
          <p className="muted">{t("goalPolicy.deliveryHelp")}</p>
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
      {draft.policy !== "delivery" && <>
        <label><Checkbox checked={draft.runtime} disabled={disabled} onChange={event => change({ runtime: event.target.checked })} /> {t("goalPolicy.runtime")}</label>
        {draft.runtime && <>{text("runtimeTarget", t("goalPolicy.runtimeTarget"))}{text("artifact", t("goalPolicy.artifact"))}{text("sha", t("goalPolicy.sha"))}</>}
      </>}
    </>}
  </fieldset>
}
