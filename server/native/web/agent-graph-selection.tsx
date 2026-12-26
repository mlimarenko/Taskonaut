import React, { useEffect, useRef, useState } from "react"
import { Button } from "@/components/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import {
  getDefaultAgentGraph, getSessionAgentGraph, listModelCatalog, listPublishedAgentGraphs,
  type GraphConfigurationInput, type GraphConfigurationOutput, type GraphPinnedRevision, type GraphReference, type ModelSelectionInput,
} from "./generated/api"
import { FixedModelLabel } from "./model-selection"
import {
  clearGraphDraft, graphChoices, graphDraftStorageKey, graphRecoveryNeeded, graphSubmission, readGraphDraft, resolveAuthoredSelection,
  resolveGraphSelection, sameGraph, selectGraphEntry, selectPinnedEntry, visibleGraphChoices, visibleGraphReference,
  writeGraphDraft, type DraftStorage, type GraphChoice, type GraphDraft,
} from "./agent-graph-selection-state"
import { useResource } from "./settings-state"
import { useI18n, InterfaceError, formatNumber } from "./i18n"
import { conversationProcessState } from "./process-launch-state"
import { useLoadMoreFocus } from "./use-load-more-focus"

function browserStorage(): DraftStorage | undefined {
  try { return typeof window === "undefined" ? undefined : window.localStorage } catch { return undefined }
}

/**
 * An explicit new chat starts from the live workspace default. Drop the browser
 * draft a previous Home visit left behind; incidental navigation and theme
 * changes keep it so an in-progress Home selection survives.
 */
export function resetHomeGraphDraft(userId: string): void {
  clearGraphDraft(browserStorage(), graphDraftStorageKey(userId))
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
    workspaceDefault: workspace.data.graph, instance: session?.data.instance ?? false,
    parameters: session?.data.parameters ?? {}, youtrackIssue: session?.data.youtrack_issue ?? null,
    pinned: session?.data.pinned_graph ?? null,
    withdrawn: session?.data.process_withdrawn ?? false,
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
export function useAgentGraphSelection(scope: string, sessionId?: string, enabled = true, initial?: GraphConfigurationInput | null, draftKey?: string | null, contextPin?: GraphPinnedRevision | null, offerLatestRevisions = false) {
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
  const controlRef = useRef<HTMLButtonElement>(null)
  const noticeRef = useRef<HTMLDivElement>(null)
  const retryFocus = useLoadMoreFocus({
    loading: catalog.loading, disabled: !enabled, snapshot: () => key, onMore: catalog.refresh,
    resolve: previous => {
      if (previous !== key || !catalog.data) return null
      const control = controlRef.current
      return control && !control.disabled ? control : noticeRef.current
    },
  })
  const retry = catalog.error || retryFocus.before === key ? retryFocus.buttonProps : null
  const [draft, setDraft] = useState<{ key: string; graph: GraphReference; selection: ModelSelectionInput | null } | null>(null)
  const [stored, setStored] = useState<{ key: string; value: GraphDraft | null }>(() => ({ key, value: readGraphDraft(browserStorage(), storageKey) }))
  const saved = stored.key === key ? stored.value : null
  // Keep the exact draft even when its graph or model has disappeared.
  const restored = saved
  const chosen = catalog.data?.instance ? null : draft?.key === key ? draft : restored ? { key, graph: restored.graph, selection: restored.selection } : null
  const reference = visibleGraphReference(Boolean(catalog.data?.instance), catalog.data?.selected, chosen?.graph, initial?.graph)
  const publication = catalog.data?.publications.find(item => item.graph.id === reference?.id && item.graph.revision === reference.revision)
  // A catalog row wins; otherwise the stored pin's authorized projection keeps
  // an exact hidden revision usable without adding a discovery row.
  const pin = publication ? null : [catalog.data?.pinned, contextPin].find(item => sameGraph(item?.graph, reference)) ?? null
  const retained = catalog.data
    ? [catalog.data.selected, initial?.graph].filter((graph): graph is GraphReference => Boolean(graph))
    : []
  const contextPins = [catalog.data?.pinned, contextPin].filter((item): item is GraphPinnedRevision => Boolean(item))
  const choices = catalog.data ? graphChoices(catalog.data.publications, catalog.data.models, reference, catalog.data.workspaceDefault, retained, contextPins, offerLatestRevisions) : []
  // Precedence: an explicit draft selection, then the stored choice for its own
  // exact graph, then the graph's entry default. A default is not a stored pin.
  const requested = catalog.data?.instance ? catalog.data.persisted : resolveGraphSelection(reference, chosen, catalog.data?.selected ?? null, catalog.data?.persisted, initial)
  const authored = catalog.data?.instance ? null : resolveAuthoredSelection(reference, chosen, initial)
  // Only the browser draft authors a new, unretained model. Server-retained and
  // form-supplied initial choices keep their exact saved route.
  const requestedFromDraft = Boolean(!catalog.data?.instance && chosen?.selection)
  const selection = pin
    ? selectPinnedEntry(pin, catalog.data?.models ?? [], requested, requestedFromDraft)
    : selectGraphEntry(publication, catalog.data?.models ?? [], requested, requestedFromDraft)
  const { entry, canOverride, override, effective, supportedEntry, modelAvailable, effortSupported, overrideSelectable } = selection
  // A graph-only conversation request sends no explicit model; the backend keeps
  // the stored pin's override and does not re-pin the session.
  const submission = graphSubmission(selection.configuration, selection.canOverride, authored)
  const ready = Boolean(!catalog.loading && !catalog.error && submission)
  const processState = conversationProcessState(catalog.data, ready)
  // An unavailable revision stays visible, but cannot supply a connection preview.
  const connectionGraph = processState === "unavailable-pin" ? null : publication?.graph ?? pin?.graph ?? null
  const remember = (value: GraphDraft | null) => {
    setDraft(value ? { key, ...value } : null)
    setStored({ key, value })
    if (!storageKey) return
    if (value) writeGraphDraft(browserStorage(), storageKey, value)
    else clearGraphDraft(browserStorage(), storageKey)
  }
  const choose = (graph: GraphReference) => remember({ graph, selection: null })
  const chooseModel = (selection: ModelSelectionInput) => { if (reference) remember({ graph: reference, selection }) }
  const consumeDraft = () => remember(null)
  const admission = (): GraphConfigurationOutput => {
    if (!ready || !reference || !submission) {
      const failure = catalog.error && catalogFailure.current?.key === key ? catalogFailure.current.reason : null
      if (failure instanceof Error) throw failure
      if (typeof failure === "string" && failure) throw new Error(failure)
      throw new InterfaceError("graphs.choose")
    }
    return submission
  }
  // A changed actor/session cannot leave another scope's graph choices rendered.
  useEffect(() => {
    setDraft(previous => previous?.key === key ? previous : null)
    setStored(previous => previous.key === key ? previous : { key, value: readGraphDraft(browserStorage(), storageKey) })
  }, [key, storageKey])
  return {
    catalog, reference, publication, pin, connectionGraph, choices, entry, effective, override, canOverride,
    supportedEntry, modelAvailable, effortSupported, overrideSelectable, ready, processState, choose, chooseModel,
    admission, dialogEntry: Boolean(sessionId || draftKey), consumeDraft, controlRef, noticeRef, retry,
  }
}

type GraphReadiness = { tone: "status" | "alert"; text: string; action?: React.ReactNode }

function GraphModelResetButton({ onClick, disabled }: { onClick: () => void; disabled?: boolean }) {
  const { t } = useI18n()
  return <Button type="button" className="graph-model-reset" size="sm" variant="outline" disabled={disabled}
    onClick={onClick}>{t("graphs.useModel")}</Button>
}

export function AgentGraphSelectionNotice({ state, admin = false, hiddenGraphIds = [] }: {
  state: ReturnType<typeof useAgentGraphSelection>; admin?: boolean; hiddenGraphIds?: readonly string[]
}) {
  const { t } = useI18n()
  const { catalog, reference, publication, pin, choices, supportedEntry, modelAvailable, effortSupported, overrideSelectable } = state
  // The notice and the selector must judge the same visible rows, so hidden
  // plain alternatives cannot hide the admin recovery action.
  const offered = visibleGraphChoices(choices, hiddenGraphIds, reference)
  const retry = state.retry && <Button type="button" size="sm" variant="outline" {...state.retry}>{t("graphs.retry")}</Button>
  const setup = admin ? <Button type="button" size="sm" asChild>
    <a href="#settings/agent-graphs" title={t("graphs.nonePublished")}>{t("graphs.configure")}</a>
  </Button> : undefined
  const useGraphModel = reference ? <GraphModelResetButton onClick={() => state.choose(reference)} /> : undefined
  let readiness: GraphReadiness | null = null
  const data = catalog.data
  if (catalog.error && (!data || state.processState === "unavailable-pin")) readiness = { tone: "alert", text: t("graphs.loadError"), action: retry }
  else if (state.processState === "unavailable-pin") readiness = {
    tone: "status", text: data?.withdrawn ? t("graphs.withdrawn") : t("graphs.pinnedUnavailable"),
    action: <Button size="sm" variant="outline" asChild><a href="#">{t("nav.newSession")}</a></Button>,
  }
  else if (catalog.loading) readiness = { tone: "status", text: t("graphs.loading"), action: retry }
  else if (!data) return null
  else if (reference && !publication && !pin) readiness = {
    tone: "alert", text: `${t("graphs.selectedUnavailable")} · ${reference.id} · ${t("graphs.revision", { number: formatNumber(reference.revision) })}`,
    action: graphRecoveryNeeded(reference, publication ?? pin ?? undefined, offered) ? setup : undefined,
  }
  else if (!offered.length && choices.length) readiness = {
    tone: "status", text: t("graphs.allHidden"),
    action: <Button type="button" size="sm" variant="outline" asChild>
      <a href="#settings/general">{t("connections.generalPreferences")}</a>
    </Button>,
  }
  else if (!offered.length) readiness = {
    tone: "alert", text: admin ? t("graphs.nonePublished") : `${t("graphs.nonePublished")} ${t("graphs.askAdmin")}`, action: setup,
  }
  else if (!reference) return null
  else if (!supportedEntry) readiness = { tone: "alert", text: t("graphs.entryUnavailable") }
  else if (!modelAvailable) readiness = { tone: "alert", text: t("chat.modelUnavailable") }
  else if (!overrideSelectable) readiness = { tone: "alert", text: t("graphs.selectableModelRequired"), action: useGraphModel }
  else if (!effortSupported) readiness = { tone: "alert", text: t("chat.effortUnavailableError") }
  return readiness ? <div ref={state.noticeRef} tabIndex={-1} role={readiness.tone} data-tone={readiness.tone} className="graph-selection-notice">
    <span>{readiness.text}</span>{readiness.action}
  </div> : null
}

export function AgentGraphSelectionControl({ state, disabled = false, hiddenGraphIds = [], compact = false, onResetSavedModel }: {
  state: ReturnType<typeof useAgentGraphSelection>; disabled?: boolean; hiddenGraphIds?: readonly string[]; compact?: boolean
  onResetSavedModel?: () => void
}) {
  const { t } = useI18n()
  const { catalog, reference, publication, pin, choices, entry, effective } = state
  if (!catalog.data) return null
  const hidden = new Set(hiddenGraphIds)
  // The account's own hidden graphs leave this list; its exact current choice
  // and the workspace default stay, so a live selection is never replaced.
  const offered = visibleGraphChoices(choices, hiddenGraphIds, reference)
  if (!reference && !offered.length) return null
  const current = reference
    ? offered.find(choice => choice.graph.id === reference.id && choice.graph.revision === reference.revision)
    : undefined
  const selectable = offered.some(choice => choice.available)
  const revision = reference ? `r${reference.revision}` : ""
  const resolved = publication ?? pin
  const name = publication?.definition.name ?? pin?.name ?? reference?.id
  const title = reference ? [name, revision, current?.workspaceDefault ? t("graphs.optionDefault") : null, resolved ? null : t("graphs.unavailableShort")].filter(Boolean).join(" · ") : undefined
  return <div className="model-selection model-selection-graph">
    <Select value={reference ? `${reference.id}:${reference.revision}` : ""} disabled={disabled || catalog.loading || !selectable} onValueChange={value => {
      const next = offered.find(choice => `${choice.graph.id}:${choice.graph.revision}` === value)
      if (next) state.choose(next.graph)
    }}>
      <SelectTrigger className="model-selection-graph-trigger" ref={compact ? undefined : state.controlRef}
        aria-label={title ? `${t("graphs.process")}: ${title}` : t("graphs.choose")}
        title={title}>
        <SelectValue placeholder={t("graphs.choose")}>{reference && <span className="model-selection-graph-value">
          <span className="model-selection-graph-name">{compact ? name : `${t("graphs.process")}: ${name}`}</span>
          <small>{revision}
            {!compact && current?.workspaceDefault ? <span className="model-selection-default">
              {t("graphs.optionDefault")}
            </span> : null}
            {resolved ? null : <span className="model-selection-unavailable">{t("graphs.unavailableShort")}</span>}
          </small>
        </span>}</SelectValue>
      </SelectTrigger>
      <SelectContent className="model-selection-graph-menu">
        {offered.map(choice => <SelectItem key={`${choice.graph.id}:${choice.graph.revision}`} value={`${choice.graph.id}:${choice.graph.revision}`} disabled={!choice.available}>
          <span className="model-selection-graph-option">
            <span>{choice.name}</span>
            <span className="model-selection-graph-option-meta">
              {t("graphs.revision", { number: formatNumber(choice.graph.revision) })}
              {choice.workspaceDefault
                ? <span className="model-selection-default">{t("graphs.optionDefault")}</span>
                : null}
              {choice.available ? null : <span className="model-selection-unavailable">{t("graphs.unavailableShort")}</span>}
              {choice.available && hidden.has(choice.graph.id) ? <span>{t("graphs.optionHidden")}</span> : null}
            </span>
          </span>
        </SelectItem>)}
      </SelectContent>
    </Select>
    {!compact && state.dialogEntry && entry ? <span className="model-selection-fixed" title={entry.id}>
      {t("graphs.entryNode")}: {entry.label || entry.id}
    </span> : null}
    {!compact && entry?.kind === "decision" && entry.selection ? <FixedModelLabel models={catalog.data.models} value={entry.selection} /> : null}
    {!compact && effective ? <FixedModelLabel models={catalog.data.models} value={effective} /> : null}
    {onResetSavedModel && <GraphModelResetButton disabled={disabled} onClick={() => {
      onResetSavedModel()
      state.controlRef.current?.focus()
    }} />}
  </div>
}
