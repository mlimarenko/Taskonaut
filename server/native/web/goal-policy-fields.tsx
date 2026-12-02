import React, { useId } from "react"
import { Button, Input, Textarea } from "@piping-space/ui"
import { Checkbox } from "@/components/ui/checkbox"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import type { BrowserArtifactInput } from "./generated/api"
import { useI18n } from "./i18n"
import { goalEffects, seededBrowserArtifacts, type GoalPolicyDraft } from "./goal-policy"

export function GoalPolicyFields({ draft, onChange, disabled, existing }: {
  draft: GoalPolicyDraft; onChange: (draft: GoalPolicyDraft) => void; disabled: boolean; existing: boolean
}) {
  const { t } = useI18n(), id = useId()
  const change = (patch: Partial<GoalPolicyDraft>) => onChange({ ...draft, ...patch })
  const text = (name: keyof Pick<GoalPolicyDraft, "grant" | "project" | "ref" | "pipeline" | "runtimeTarget" | "artifact" | "sha">, label: string) =>
    <div className="ns-field"><label htmlFor={`${id}-${name}`}>{label}</label><Input id={`${id}-${name}`} value={draft[name]} disabled={disabled} onChange={event => change({ [name]: event.target.value })} /></div>
  const list = (name: "targets" | "checks" | "coverage", label: string) =>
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
    <label><Checkbox checked={draft.enabled} disabled={disabled || existing} onCheckedChange={value => change({ enabled: value === true })} /> {t("goalPolicy.enable")}</label>
    <p className="muted">{t("goalPolicy.authority")}</p>
    {existing && <p className="muted">{t("goalPolicy.cannotRemove")}</p>}
    {draft.enabled && <>
      {list("targets", t("goalPolicy.targets"))}
      <fieldset><legend>{t("goalPolicy.effects")}</legend>{goalEffects.map(effect => <label key={effect}><Checkbox checked={draft.effects.includes(effect)} disabled={disabled} onCheckedChange={value => change({ effects: value === true ? [...draft.effects, effect] : draft.effects.filter(item => item !== effect) })} /> {t(`goalPolicy.effect.${effect}`)}</label>)}</fieldset>
      <div className="ns-field"><label htmlFor={`${id}-deadline`}>{t("goalPolicy.deadline")}</label><Input id={`${id}-deadline`} value={draft.deadline} placeholder="2030-01-01T12:00:00Z" disabled={disabled} onChange={event => change({ deadline: event.target.value })} /></div>
      <div className="ns-field"><label htmlFor={`${id}-phase`}>{t("goalPolicy.phase")}</label><Select value={draft.phase} disabled={disabled} onValueChange={value => { if (value === "source" || value === "runtime" || value === "research") change({ phase: value }) }}><SelectTrigger id={`${id}-phase`}><SelectValue /></SelectTrigger><SelectContent><SelectItem value="source">{t("goalPolicy.phaseSource")}</SelectItem><SelectItem value="runtime">{t("goalPolicy.phaseRuntime")}</SelectItem><SelectItem value="research">{t("goalPolicy.phaseResearch")}</SelectItem></SelectContent></Select></div>
      <div className="ns-field"><label htmlFor={`${id}-policy`}>{t("goalPolicy.acceptance")}</label><Select value={draft.policy} disabled={disabled} onValueChange={value => { if (value === "none" || value === "git" || value === "research" || value === "browser") change(value === "browser" ? { policy: value, phase: "research", browserPolicySeen: true, browserArtifacts: seededBrowserArtifacts(draft) } : { policy: value }) }}><SelectTrigger id={`${id}-policy`}><SelectValue /></SelectTrigger><SelectContent><SelectItem value="none">{t("goalPolicy.none")}</SelectItem><SelectItem value="git">{t("goalPolicy.git")}</SelectItem><SelectItem value="research">{t("goalPolicy.research")}</SelectItem><SelectItem value="browser">{t("goalPolicy.browser")}</SelectItem></SelectContent></Select></div>
      <p className="muted">{t("goalPolicy.acceptanceHelp")}</p>
      {draft.policy === "git" && <>{text("grant", t("goalPolicy.grant"))}{text("project", t("goalPolicy.project"))}{text("ref", t("goalPolicy.ref"))}{text("pipeline", t("goalPolicy.pipeline"))}{list("checks", t("goalPolicy.checks"))}</>}
      {draft.policy === "research" && list("coverage", t("goalPolicy.coverage"))}
      {draft.policy === "browser" && <>
        <div className="ns-field"><label htmlFor={`${id}-browser-target`}>{t("goalPolicy.browserTarget")}</label><Input id={`${id}-browser-target`} value={draft.browserTarget} placeholder="https://example.com/app" disabled={disabled} onChange={event => change({ browserTarget: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-origins`}>{t("goalPolicy.browserOrigins")}</label><Textarea id={`${id}-browser-origins`} value={draft.browserOrigins} placeholder={"https://example.com"} disabled={disabled} onChange={event => change({ browserOrigins: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-scenario`}>{t("goalPolicy.browserScenario")}</label><Textarea id={`${id}-browser-scenario`} value={draft.browserScenario} disabled={disabled} onChange={event => change({ browserScenario: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-assertions`}>{t("goalPolicy.browserAssertions")}</label><Textarea id={`${id}-browser-assertions`} value={draft.browserAssertions} placeholder={"url: https://example.com/app\ntext: Dashboard"} disabled={disabled} onChange={event => change({ browserAssertions: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-viewport`}>{t("goalPolicy.browserViewport")}</label><Input id={`${id}-browser-viewport`} value={draft.browserViewport} placeholder="1280x720" disabled={disabled} onChange={event => change({ browserViewport: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-browser-deadline`}>{t("goalPolicy.browserDeadline")}</label><Input id={`${id}-browser-deadline`} value={draft.browserDeadline} placeholder="300" disabled={disabled} onChange={event => change({ browserDeadline: event.target.value })} /></div>
        <label><Checkbox checked={draft.browserMutations} disabled={disabled} onCheckedChange={value => change({ browserMutations: value === true })} /> {t("goalPolicy.browserMutations")}</label>
        <div className="ns-field"><label htmlFor={`${id}-browser-actor`}>{t("goalPolicy.browserActorRef")}</label><Input id={`${id}-browser-actor`} maxLength={512} value={draft.browserActorRef} placeholder="owner" disabled={disabled} onChange={event => change({ browserActorRef: event.target.value })} /></div>
        {artifacts(draft.browserArtifacts)}
      </>}
      <label><Checkbox checked={draft.runtime} disabled={disabled} onCheckedChange={value => change({ runtime: value === true })} /> {t("goalPolicy.runtime")}</label>
      {draft.runtime && <>{text("runtimeTarget", t("goalPolicy.runtimeTarget"))}{text("artifact", t("goalPolicy.artifact"))}{text("sha", t("goalPolicy.sha"))}</>}
    </>}
  </fieldset>
}
