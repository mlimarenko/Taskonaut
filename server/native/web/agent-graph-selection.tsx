import React, { useEffect, useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import {
  getDefaultAgentGraph, getSessionAgentGraph, listModelCatalog, listPublishedAgentGraphs, selectSessionAgentGraph,
  type GraphConfigurationInput, type GraphConfigurationOutput, type GraphReference, type ModelSelectionInput,
} from "./generated/api"
import { FixedModelLabel, ModelSelectionControl } from "./model-selection"
import {
  availableGraphDraft, clearGraphDraft, graphChoices, readGraphDraft, resolveEntryChoice, selectGraphEntry, visibleGraphChoices,
  writeGraphDraft, type DraftStorage, type GraphChoice, type GraphDraft,
} from "./agent-graph-selection-state"
import { useResource } from "./settings-state"
import { useI18n, InterfaceError, formatNumber } from "./i18n"

function browserStorage(): DraftStorage | undefined {
  try { return typeof window === "undefined" ? undefined : window.localStorage } catch { return undefined }
}

/**
 * The workspace default and a conversation's stored choice are independent pins.
 */
export async function loadGraphCatalog(sessionId: string | null, signal: AbortSignal) {
  const [models, publications, workspace, session] = await Promise.all([
    listModelCatalog({ signal }), listPublishedAgentGraphs({ signal }), getDefaultAgentGraph({ signal }), sessionId
      ? getSessionAgentGraph({ path: { session_id: sessionId }, signal }) : null,
  ])
  const selected = session?.data ?? workspace.data
  return {
    models: models.data, publications: publications.data, selected: selected.graph, persisted: selected.selection,
    workspaceDefault: workspace.data.graph,
  }
}

/** The workspace chooser rows, for a list that offers the same graphs as the composer. */
export async function loadGraphChoices(signal: AbortSignal): Promise<GraphChoice[]> {
  const catalog = await loadGraphCatalog(null, signal)
  return graphChoices(catalog.publications, catalog.models, null, catalog.workspaceDefault)
}

/**
 * `draftKey` opts a new-session consumer into keeping its choice in browser
 * storage. Sessions keep their choice on the server and pass nothing.
 */
export function useAgentGraphSelection(scope: string, sessionId?: string, enabled = true, initial?: GraphConfigurationInput | null, draftKey?: string | null) {
  const key = `graph-selection:${scope}:${sessionId ?? "new"}`
  const storageKey = sessionId ? null : draftKey ?? null
  const catalogFailure = useRef<{ key: string; reason: unknown } | null>(null)
  const catalog = useResource(enabled ? key : null, async signal => {
    try {
      const data = await loadGraphCatalog(sessionId ?? null, signal)
      if (!signal.aborted) catalogFailure.current = null
      return data
    } catch (reason) {
      if (!signal.aborted) catalogFailure.current = { key, reason }
      throw reason
    }
  })
  const [draft, setDraft] = useState<{ key: string; graph: GraphReference; selection: ModelSelectionInput | null } | null>(null)
  const [stored, setStored] = useState<{ key: string; value: GraphDraft | null }>(() => ({ key, value: readGraphDraft(browserStorage(), storageKey) }))
  const [saveFailure, setSaveFailure] = useState<{ key: string; reason: unknown } | null>(null)
  const [saving, setSaving] = useState(false)
  const saved = stored.key === key ? stored.value : null
  // The catalog is per-account; an unavailable graph or model is not restored.
  const restored = catalog.data && saved ? availableGraphDraft(saved, catalog.data.publications, catalog.data.models) : null
  const chosen = draft?.key === key ? draft : restored ? { key, graph: restored.graph, selection: restored.selection } : null
  const reference = chosen?.graph ?? initial?.graph ?? catalog.data?.selected ?? null
  const publication = catalog.data?.publications.find(item => item.graph.id === reference?.id && item.graph.revision === reference.revision)
  const choices = catalog.data ? graphChoices(catalog.data.publications, catalog.data.models, reference, catalog.data.workspaceDefault) : []
  // Precedence: a local draft, then the session's stored choice, then the graph's entry default.
  const requested = resolveEntryChoice(chosen ? chosen.selection : null, Boolean(chosen),
    catalog.data?.persisted, initial?.selection)
  const selection = selectGraphEntry(publication, catalog.data?.models ?? [], requested)
  const { entry, canOverride, override, effective, supportedEntry, modelAvailable, effortSupported } = selection
  const ready = Boolean(!catalog.loading && !catalog.error && selection.configuration)
  const remember = (value: GraphDraft | null) => {
    setDraft(value ? { key, ...value } : null)
    setStored({ key, value })
    if (!storageKey) return
    if (value) writeGraphDraft(browserStorage(), storageKey, value)
    else clearGraphDraft(browserStorage(), storageKey)
  }
  const choose = (graph: GraphReference) => remember({ graph, selection: null })
  /** A session keeps its own choice; a new session only carries the draft into admission. */
  const persist = async (graph: GraphReference, next: ModelSelectionInput | null) => {
    if (!sessionId) return
    setSaving(true)
    try {
      await selectSessionAgentGraph({ path: { session_id: sessionId }, body: { graph, selection: next } })
      if (draft?.key !== key) return
      setSaveFailure(null)
      catalog.refresh()
    } catch (reason) {
      // A rejected save keeps the visible draft so the failure is not a quiet reset.
      setSaveFailure({ key, reason })
    } finally {
      setSaving(false)
    }
  }
  const selectModel = (next: ModelSelectionInput) => {
    if (!reference || !canOverride) return
    remember({ graph: reference, selection: next })
    void persist(reference, next)
  }
  const clearOverride = () => {
    if (!reference) return
    remember({ graph: reference, selection: null })
    void persist(reference, null)
  }
  /** The started session now owns the choice; the Home draft must not outlive it. */
  const consumeDraft = () => remember(null)
  const admission = (): GraphConfigurationOutput => {
    if (!ready || !reference || !selection.configuration) {
      const failure = catalog.error && catalogFailure.current?.key === key ? catalogFailure.current.reason : null
      if (failure instanceof Error) throw failure
      if (typeof failure === "string" && failure) throw new Error(failure)
      throw new InterfaceError("graphs.chooseBeforeSending")
    }
    return selection.configuration
  }
  // A changed actor/session cannot leave another scope's graph choices rendered.
  useEffect(() => {
    setDraft(previous => previous?.key === key ? previous : null)
    setSaveFailure(previous => previous?.key === key ? previous : null)
    setStored(previous => previous.key === key ? previous : { key, value: readGraphDraft(browserStorage(), storageKey) })
  }, [key, storageKey])
  // Drop a stored choice the current catalog no longer offers, so it cannot return later.
  useEffect(() => {
    if (!storageKey || !saved || draft?.key === key || !catalog.data) return
    if (availableGraphDraft(saved, catalog.data.publications, catalog.data.models)) return
    setStored({ key, value: null })
    clearGraphDraft(browserStorage(), storageKey)
  }, [storageKey, key, draft, saved, catalog.data])
  const saveError = saveFailure?.key === key ? saveFailure.reason : null
  return { catalog, reference, publication, choices, entry, effective, override, canOverride, supportedEntry, modelAvailable, effortSupported, ready, choose, selectModel, admission,
    saving, saveError, clearOverride, consumeDraft, dismissSaveError: () => setSaveFailure(null) }
}

type GraphReadiness = { tone: "status" | "alert"; text: string; action?: React.ReactNode }

/**
 * Why the next graph-admitted request cannot start, with the one recovery it
 * needs: a catalog retry, or the setup path for an empty catalog. The composer
 * renders it once outside the collapsed parameters, so a hidden chooser cannot
 * hide a blocked send; the chooser itself renders inputs only. Server detail is
 * never repeated here.
 */
export function AgentGraphSelectionNotice({ state, admin = false }: {
  state: ReturnType<typeof useAgentGraphSelection>; admin?: boolean
}) {
  const { t } = useI18n()
  const { catalog, reference, publication, choices, supportedEntry, modelAvailable, effortSupported } = state
  const retry = <Button type="button" size="sm" variant="outline" onClick={catalog.refresh}>{t("graphs.retry")}</Button>
  const setup = admin ? <Button type="button" size="sm" variant="outline" asChild>
    <a href="#settings/agent-graphs" title={t("graphs.nonePublished")}>{t("graphs.configure")}</a>
  </Button> : undefined
  let readiness: GraphReadiness | null = null
  const data = catalog.data
  if (catalog.error) readiness = { tone: "alert", text: t("graphs.loadError"), action: retry }
  else if (catalog.loading) readiness = { tone: "status", text: t("graphs.loading") }
  else if (!data) return null
  else if (reference && !publication) readiness = {
    tone: "alert", text: `${t("graphs.selectedUnavailable")} · ${reference.id} · ${t("graphs.revision", { number: formatNumber(reference.revision) })}`,
    action: choices.length ? undefined : setup,
  }
  else if (!choices.length) readiness = data.publications.length
    ? { tone: "alert", text: t("graphs.entryUnavailable"), action: setup }
    : { tone: "alert", text: admin ? t("graphs.nonePublished") : `${t("graphs.nonePublished")} ${t("graphs.askAdmin")}`, action: setup }
  else if (!reference) readiness = { tone: "alert", text: t("graphs.chooseBeforeSending") }
  else if (!supportedEntry) readiness = { tone: "alert", text: t("graphs.entryUnavailable") }
  else if (!modelAvailable) readiness = { tone: "alert", text: t("chat.modelUnavailable") }
  else if (!effortSupported) readiness = { tone: "alert", text: t("chat.effortUnavailableError") }
  if (!readiness && !state.saveError) return null
  return <>
    {readiness ? <div role={readiness.tone} data-tone={readiness.tone} className="graph-selection-notice">
      <span>{readiness.text}</span>{readiness.action}
    </div> : null}
    {state.saveError ? <div role="alert" data-tone="alert" className="graph-selection-notice">
      <span>{t("graphs.saveSelectionFailed")}</span>
      <Button type="button" size="sm" variant="ghost" onClick={state.dismissSaveError}>{t("graphs.dismiss")}</Button>
    </div> : null}
  </>
}

export function AgentGraphSelectionSummary({ state }: { state: ReturnType<typeof useAgentGraphSelection> }) {
  const { t } = useI18n()
  const { publication, reference, catalog } = state
  if (catalog.error || !publication || !reference) return <span>{t("chat.requestOptionsShort")}</span>
  return <span className="model-selection-graph-value model-selection-graph-summary">
    <span className="model-selection-graph-name">{publication.definition.name}</span>
    <small>{t("graphs.revision", { number: formatNumber(reference.revision) })}</small>
  </span>
}

export function AgentGraphSelectionControl({ state, disabled = false, hiddenGraphIds = [] }: {
  state: ReturnType<typeof useAgentGraphSelection>; disabled?: boolean; hiddenGraphIds?: readonly string[]
}) {
  const { t } = useI18n()
  const { catalog, reference, publication, choices, effective } = state
  if (catalog.error || !catalog.data || !choices.length) return null
  const hidden = new Set(hiddenGraphIds)
  // The account's own hidden graphs leave this list; its exact current choice
  // and the workspace default stay, so a live selection is never replaced.
  const offered = visibleGraphChoices(choices, hiddenGraphIds, reference)
  const revision = reference ? t("graphs.revision", { number: formatNumber(reference.revision) }) : null
  const chosen = reference ? choices.find(choice => choice.graph.id === reference.id && choice.graph.revision === reference.revision) : undefined
  const name = publication?.definition.name ?? (reference ? `${t("graphs.selectedUnavailable")} · ${reference.id}` : undefined)
  const version = [revision, chosen?.workspaceDefault ? t("graphs.optionDefault") : null].filter(Boolean).join(" · ")
  return <div className="model-selection model-selection-graph">
    <Select value={reference ? `${reference.id}:${reference.revision}` : "__none__"} disabled={disabled || catalog.loading} onValueChange={value => {
      const next = offered.find(choice => `${choice.graph.id}:${choice.graph.revision}` === value)
      if (next) state.choose(next.graph)
    }}>
      <SelectTrigger className="model-selection-graph-trigger" aria-label={t("graphs.agentGraph")} title={name ? `${name} · ${version}` : undefined}>
        <SelectValue placeholder={t("graphs.choose")}>{name && <span className="model-selection-graph-value">
          <span className="model-selection-graph-name">{name}</span>
          <small>{version}</small>
        </span>}</SelectValue>
      </SelectTrigger>
      <SelectContent className="model-selection-graph-menu">{!publication && <SelectItem value={reference ? `${reference.id}:${reference.revision}` : "__none__"} disabled>{reference ? t("graphs.selectedUnavailable") : t("graphs.choose")}</SelectItem>}
        {offered.map(choice => <SelectItem key={`${choice.graph.id}:${choice.graph.revision}`} value={`${choice.graph.id}:${choice.graph.revision}`}>
           {choice.name} · {t("graphs.revision", { number: formatNumber(choice.graph.revision) })}{choice.workspaceDefault ? ` · ${t("graphs.optionDefault")}` : hidden.has(choice.graph.id) ? ` · ${t("graphs.optionHidden")}` : ""}
        </SelectItem>)}</SelectContent>
    </Select>
    {state.canOverride && effective ? <>
      <ModelSelectionControl models={catalog.data.models} value={effective} onChange={state.selectModel} disabled={disabled || state.saving} compact />
      {state.override && <Button type="button" size="sm" variant="ghost" disabled={disabled || state.saving} onClick={state.clearOverride}>{t("graphs.useModel")}</Button>}
    </> : effective ? <FixedModelLabel models={catalog.data.models} value={effective} /> : null}
  </div>
}
