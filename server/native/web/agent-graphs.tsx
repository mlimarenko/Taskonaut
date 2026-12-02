import React, { useEffect, useId, useRef, useState } from "react"
import { ArrowLeft, Plus, RefreshCw, Save, Trash2, Upload, X } from "lucide-react"
import { Tabs as TabsPrimitive } from "radix-ui"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Popover, PopoverContent, PopoverTrigger } from "@piping-space/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import {
  createAgentGraph, getAgentGraphDraft, getDefaultAgentGraph, listAgentGraphDrafts, listAgentGraphTools,
  listConnections, listModelCatalog, listPublishedAgentGraphs, publishAgentGraph, saveAgentGraphDraft, setDefaultAgentGraph, validateAgentGraph,
  type AgentGraphDefinitionOutput, type AgentNodeOutput, type ConnectionView, type GraphDraft, type GraphLimitsOutput,
  type GraphPublication, type ModelDescriptor, type GraphValidation,
} from "./generated/api"
import { AgentGraphTopology, graphNodeGlyphs } from "./agent-graph-topology"
import { useMutation, useResource } from "./settings-state"
import { ProductList, ProductListRow } from "./product-list"
import { useI18n, formatNumber } from "./i18n"
import { ApiError } from "./api"
import { GraphNodeFields } from "./agent-graph-fields"
import { AgentGraphIncomingTransitions } from "./agent-graph-fields-transitions"
import { ResultContractFields } from "./agent-graph-result-fields"
import { createGraphNode, graphIdentifierPattern, nodeKindLabelKeys, supportedGraphNodeKinds } from "./agent-graph-fields-model"
import { outcomeHintKey, rebaseGraph, templateDraft, uneditableNumberPaths } from "./agent-graph-editor-state"
import { clearGraphEditorDraft, readGraphEditorDraft, writeGraphEditorDraft } from "./agent-graph-editor-draft"
import { exportGraphDocument } from "./agent-graph-portable-data"
import { WorkflowErrors } from "./workflow-errors"
import { GraphImportDialog } from "./agent-graph-portable"
import "./agent-graphs.css"

type Tool = AgentNodeOutput["tools"][number]
const newEdgeId = () => `edge-${crypto.randomUUID().slice(0, 12)}`
const graphLimits: GraphLimitsOutput = { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 }
function emptyGraph(model: string): AgentGraphDefinitionOutput {
  const first = createGraphNode(model ? "agent" : "condition", "entry", model)
  return { id: "", name: "", entry_node_id: first.id, nodes: [first],
    edges: first.outcomes.map(on_outcome => ({ id: newEdgeId(), source_node_id: first.id, on_outcome, target_node_id: null })),
    limits: { ...graphLimits }, allow_entry_override: false, result_contract: null, system_policy: "native-v1" }
}

function NumberField({ label, value, max, onChange }: { label: string; value: number; max: number; onChange: (value: number) => void }) {
  const id = useId()
  return <div className="ns-field"><Label htmlFor={id}>{label}</Label><Input id={id} type="number" required min={1} max={max} value={value} onChange={event => onChange(Number(event.target.value))} /></div>
}

function Destination({ id, value, nodes, onChange, label }: { id?: string; value: string | null; nodes: AgentGraphDefinitionOutput["nodes"]; onChange: (value: string | null) => void; label: string }) {
  const { t } = useI18n()
  const target = value === null ? undefined : nodes.find(item => item.id === value)
  // The row names the destination block; the identifier stays in the list.
  return <Select value={value ?? "__end__"} onValueChange={next => onChange(next === "__end__" ? null : next)}>
    <SelectTrigger id={id} aria-label={label} title={target ? target.label : t("graphs.endRun")} className="agent-graph-destination"><span className="agent-graph-destination-name">{target ? target.label : t("graphs.endRun")}</span></SelectTrigger>
    <SelectContent><SelectItem value="__end__">{t("graphs.endRun")}</SelectItem>{nodes.map(item => <SelectItem key={item.id} value={item.id}>{item.label} · {item.id}</SelectItem>)}</SelectContent>
  </Select>
}

function GraphRouteHeading({ title, headingRef }: {
  title: string; headingRef?: React.RefObject<HTMLHeadingElement | null>
}) {
  useEffect(() => { headingRef?.current?.focus({ preventScroll: true }) }, [headingRef])
  return <h1 ref={headingRef} tabIndex={-1}>{title}</h1>
}

type NodeKind = (typeof supportedGraphNodeKinds)[number]
type BlockTab = "settings" | "transitions"
type InspectorScope = "block" | "graph"
type EditorPane = "stage" | "inspector"

/** One palette entry: the block kind and its one-line use case. */
const blockCatalog = [
  { kind: "agent", useCase: "editor.useCase.agent" },
  { kind: "condition", useCase: "editor.useCase.condition" },
  { kind: "wait", useCase: "editor.useCase.wait" },
  { kind: "deterministic", useCase: "editor.useCase.deterministic" },
  { kind: "workspace", useCase: "editor.useCase.workspace" },
] as const

const workbenchCompact = "(max-width: 1023px)"

/** The workbench keeps the stage and the inspector in one tree, swapping them below the breakpoint. */
function useCompact(breakpoint: string) {
  const subscribe = React.useCallback((onChange: () => void) => {
    const query = window.matchMedia(breakpoint)
    query.addEventListener("change", onChange)
    return () => query.removeEventListener("change", onChange)
  }, [breakpoint])
  return React.useSyncExternalStore(subscribe, () => window.matchMedia(breakpoint).matches, () => false)
}

export function AgentGraphsPage({ graphId, navigate, headingRef }: {
  graphId?: string; navigate: (page: string) => void; headingRef?: React.RefObject<HTMLHeadingElement | null>
}) {
  const { t } = useI18n()
  const catalog = useResource("agent-graph-catalog", async signal => {
    const [drafts, models, tools, publications, grants, selected] = await Promise.all([
      listAgentGraphDrafts({ signal }), listModelCatalog({ signal }), listAgentGraphTools({ signal }),
      listPublishedAgentGraphs({ signal }), listConnections({ query: { shared: true }, signal }), getDefaultAgentGraph({ signal }),
    ])
    return { drafts: drafts.data, models: models.data, tools: tools.data, publications: publications.data, grants: grants.data, selected: selected.data.graph }
  })
  const [search, setSearch] = useState("")
  const mutation = useMutation()
  if (catalog.error) return <div className="ns-empty" role="alert">
    {graphId ? <GraphRouteHeading title={t("graphs.cannotLoad")} headingRef={headingRef} /> : <h2>{t("graphs.cannotLoad")}</h2>}
    <p>{catalog.error}</p><Button variant="outline" onClick={catalog.refresh}><RefreshCw />{t("graphs.tryAgain")}</Button>
  </div>
  if (!catalog.data) return <p role="status">{t("graphs.loading")}</p>
  const data = catalog.data
  if (graphId) {
    const isNew = graphId === "+new"
    const draft = data.drafts.find(item => item.definition.id === graphId)
    if (!isNew && !draft) return <div className="ns-empty">
      <GraphRouteHeading title={t("graphs.notFound")} headingRef={headingRef} />
      <Button variant="outline" onClick={() => navigate("agent-graphs")}>{t("graphs.backToGraphs")}</Button>
    </div>
    return <GraphEditor key={graphId} initial={draft} models={data.models} tools={data.tools} grants={data.grants} headingRef={headingRef}
      publications={data.publications}
      onSaved={id => { catalog.refresh(); if (isNew) navigate(`agent-graphs/${id}`) }}
      onBack={() => navigate("agent-graphs")} />
  }
  const rows = data.drafts.filter(item => `${item.definition.name} ${item.definition.id}`.toLocaleLowerCase().includes(search.toLocaleLowerCase().trim()))
  return <div className="agent-graphs-page">
    <div className="ns-toolbar"><Input className="agent-graphs-search" type="search" aria-label={t("graphs.searchGraphs")} placeholder={t("graphs.searchPlaceholder")} value={search} onChange={event => setSearch(event.target.value)} />
      <Button variant="outline" onClick={catalog.refresh} disabled={catalog.loading}><RefreshCw />{t("graphs.refresh")}</Button>
      <Button onClick={() => navigate("agent-graphs/+new")}><Plus />{t("graphs.create")}</Button>
      <GraphImportDialog drafts={data.drafts} onImported={() => catalog.refresh()} /></div>
    {mutation.error && <p role="alert" className="error">{mutation.error}</p>}
    <section className="agent-graph-default"><h2>{t("graphs.workspaceDefault")}</h2>
      <p>{t("graphs.defaultDescription")}</p>
      <Select value={data.selected ? `${data.selected.id}:${data.selected.revision}` : "__none__"} disabled={mutation.busy} onValueChange={value => {
        const publication = data.publications.find(item => `${item.graph.id}:${item.graph.revision}` === value)
        if (publication) void mutation.run(() => setDefaultAgentGraph({ body: publication.graph }), catalog.refresh)
      }}>
        <SelectTrigger aria-label={t("graphs.workspaceDefaultGraph")}><SelectValue placeholder={t("graphs.chooseRevision")} /></SelectTrigger>
        <SelectContent>{!data.selected && <SelectItem value="__none__" disabled>{t("graphs.noSelected")}</SelectItem>}{data.publications.map(item => <SelectItem key={`${item.graph.id}:${item.graph.revision}`} value={`${item.graph.id}:${item.graph.revision}`}>{item.definition.name} · {t("graphs.revision", { number: formatNumber(item.graph.revision) })}</SelectItem>)}</SelectContent>
      </Select>
      {!data.selected && <p role="status">{t("graphs.publishAndSelect")}</p>}
    </section>
    {rows.length ? <ProductList label={t("settings.navGraphs")}>{rows.map(item => <ProductListRow key={item.definition.id}
      title={item.definition.name}
      href={`#settings/agent-graphs/${item.definition.id}`}
      status={item.published_revision ? { tone: "success", label: t("graphs.statusPublished") } : { tone: "neutral", label: t("graphs.statusDraft") }}
      meta={<>{t("graphs.nodes", { count: item.definition.nodes.length })} · {t("graphs.draftNumber", { number: formatNumber(item.version) })}{item.published_revision ? ` · ${t("graphs.publishedRevision", { number: formatNumber(item.published_revision) })}` : ""}</>}
      actions={<Button variant="outline" onClick={() => navigate(`agent-graphs/${item.definition.id}`)}>{t("graphs.edit")}</Button>} />)}</ProductList> : <div className="ns-empty"><h2>{search ? t("graphs.noMatches") : t("graphs.noGraphs")}</h2><p>{search ? t("graphs.trySearch") : t("graphs.createDescription")}</p>{search && <Button variant="outline" onClick={() => setSearch("")}>{t("graphs.clearSearch")}</Button>}</div>}
  </div>
}

type EditorAction = "save" | "publish" | "validate" | "load" | "export"

function GraphEditor({ initial, models, tools, grants, publications, headingRef, onSaved, onBack }: {
  initial?: GraphDraft; models: ModelDescriptor[]; tools: Tool[]; grants: ConnectionView[]; publications: GraphPublication[]
  headingRef?: React.RefObject<HTMLHeadingElement | null>; onSaved: (id: string) => void; onBack: () => void
}) {
  const { t } = useI18n()
  // A settings route change remounts this editor; keep the authored draft so
  // returning to the graph restores the same work instead of the saved revision.
  const restored = initial ? readGraphEditorDraft(initial.definition.id, initial.version) : null
  const [definition, setDefinition] = useState<AgentGraphDefinitionOutput>(() => restored ? structuredClone(restored.definition) : initial ? structuredClone(initial.definition) : emptyGraph(models[0]?.alias ?? ""))
  const [version, setVersion] = useState(restored?.version ?? initial?.version ?? 0)
  const [baseline, setBaseline] = useState<AgentGraphDefinitionOutput>(restored ? structuredClone(restored.baseline) : initial ? structuredClone(initial.definition) : definition)
  const [selected, setSelected] = useState(restored?.selected && definition.nodes.some(item => item.id === restored.selected) ? restored.selected : definition.entry_node_id)
  const [fieldRevision, setFieldRevision] = useState(0)
  const [pendingField, setPendingField] = useState<{ id: string | null } | null>(null)
  const [validation, setValidation] = useState<{ source: string; result: GraphValidation } | null>(null)
  const [rebase, setRebase] = useState<{ latest: GraphDraft; definition: AgentGraphDefinitionOutput; conflicts: string[] } | null>(null)
  const [template, setTemplate] = useState<GraphPublication | null>(null)
  const [action, setAction] = useState<EditorAction>("save")
  const [scope, setScope] = useState<InspectorScope>(restored?.scope ?? "block")
  const [blockTab, setBlockTab] = useState<BlockTab>(restored?.blockTab ?? "settings")
  const [pane, setPane] = useState<EditorPane>(restored?.pane ?? "stage")
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [paletteQuery, setPaletteQuery] = useState("")
  const [reveal, setReveal] = useState(0)
  const form = useRef<HTMLFormElement>(null)
  const dialogOpener = useRef<HTMLButtonElement>(null)
  const templateOpener = useRef<HTMLButtonElement>(null)
  const paletteTrigger = useRef<HTMLButtonElement>(null)
  const paletteSearch = useRef<HTMLInputElement>(null)
  const blockTitle = useRef<HTMLHeadingElement>(null)
  const focusAfter = useRef<"block" | "stage" | { field: string } | null>(null)
  const [focusRequest, setFocusRequest] = useState(0)
  const invalidTarget = useRef<HTMLElement | null>(null)
  const detailsInitiallyOpen = useRef(version === 0)
  const [notice, setNotice] = useState<{ kind: "saved" | "published" | "loaded"; revision?: number | null } | null>(null)
  const [discardAction, setDiscardAction] = useState<"leave" | "reload" | null>(null)
  const mutation = useMutation()
  const pendingFields = pendingField !== null
  const dirty = pendingFields || JSON.stringify(definition) !== JSON.stringify(baseline)
  const conflict = mutation.reason instanceof ApiError && mutation.reason.status === 409
  const uneditable = uneditableNumberPaths(definition)
  const locked = mutation.busy || Boolean(rebase) || uneditable.length > 0
  const compact = useCompact(workbenchCompact)
  const requestFocus = (target: "block" | "stage" | { field: string }) => { focusAfter.current = target; setFocusRequest(value => value + 1) }
  const current = definition.nodes.find(item => item.id === selected) ?? definition.nodes[0]
  const CurrentGlyph = graphNodeGlyphs[current.kind]
  const selectNode = (id: string) => {
    if (pendingFields) return
    setSelected(id); setScope("block")
    if (compact) { setPane("inspector"); requestFocus("block") }
  }
  const revealNode = (id: string) => {
    if (pendingFields) return
    setSelected(id); setScope("block"); setPane("inspector"); requestFocus("block")
  }
  const agentEntry = definition.nodes.find(item => item.id === definition.entry_node_id)?.kind === "agent"
  const formId = useId()
  const openTransition = (source: string, outcome: string) => {
    const index = definition.nodes.find(node => node.id === source)?.outcomes.indexOf(outcome) ?? -1
    if (pendingFields || locked || index < 0) return
    setSelected(source); setScope("block"); setBlockTab("transitions"); setPane("inspector")
    requestFocus({ field: `${formId}-destination-${index}` })
  }
  const openPendingField = () => {
    setScope("block"); setBlockTab("settings"); setPane("inspector")
    requestFocus(pendingField?.id ? { field: pendingField.id } : "block")
  }
  const entryLabel = definition.nodes.find(item => item.id === definition.entry_node_id)?.label ?? definition.entry_node_id
  const stageNodes = definition.nodes.map(item => ({ id: item.id, kind: item.kind, label: item.label,
    modelLabel: "selection" in item && item.selection ? (models.find(model => model.alias === item.selection?.model)?.label ?? item.selection.model) : t(nodeKindLabelKeys[item.kind]) }))
  const publishedRevision = publications.filter(item => item.graph.id === definition.id).map(item => item.graph.revision).sort((left, right) => right - left)[0]
  const draftState = version
    ? `${t("graphs.draftNumber", { number: formatNumber(version) })} · ${dirty ? t("graphs.unsavedEdits") : t("graphs.saved")}${publishedRevision === undefined ? "" : ` · ${t("graphs.publishedRevision", { number: formatNumber(publishedRevision) })}`}`
    : t("graphs.newUnsaved")
  const updateNode = (next: AgentGraphDefinitionOutput["nodes"][number]) => setDefinition(previous => ({ ...previous, nodes: previous.nodes.map(item => item.id === current.id ? next : item) }))
  const updateOutcome = (index: number, value: string) => setDefinition(previous => ({ ...previous,
    nodes: previous.nodes.map(item => item.id === current.id ? { ...item, outcomes: item.outcomes.map((outcome, at) => at === index ? value : outcome) } : item),
    edges: previous.edges.map(edge => edge.source_node_id === current.id && edge.on_outcome === current.outcomes[index] ? { ...edge, on_outcome: value } : edge) }))
  const addOutcome = () => {
    let name = "outcome"; for (let index = 2; current.outcomes.includes(name); index++) name = `outcome-${index}`
    setDefinition(previous => ({ ...previous, nodes: previous.nodes.map(item => item.id === current.id ? { ...item, outcomes: [...item.outcomes, name] } : item),
      edges: [...previous.edges, { id: newEdgeId(), source_node_id: current.id, on_outcome: name, target_node_id: null }] }))
  }
  const addBlock = (kind: NodeKind) => {
    if (pendingFields || locked || definition.nodes.length >= 64) return
    let id: string = kind; for (let index = 2; definition.nodes.some(item => item.id === id); index++) id = `${kind}-${index}`
    const defaultModel = "selection" in current && current.selection ? current.selection.model : models[0]?.alias ?? ""
    const created = createGraphNode(kind, id, defaultModel)
    // A new block starts inside the current whole-run limits and carries its kind as a readable name.
    const next = { ...created, label: t(nodeKindLabelKeys[kind]),
      limits: { visits: Math.min(created.limits.visits, definition.limits.visits),
        inference_requests: Math.min(created.limits.inference_requests, definition.limits.inference_requests),
        deadline_seconds: Math.min(created.limits.deadline_seconds, definition.limits.deadline_seconds) } }
    setDefinition(previous => ({ ...previous, nodes: [...previous.nodes, next],
      edges: [...previous.edges, ...next.outcomes.map(on_outcome => ({ id: newEdgeId(), source_node_id: id, on_outcome, target_node_id: null }))] }))
    setSelected(id); setScope("block"); setPaletteOpen(false); setPaletteQuery("")
    if (compact) { setPane("inspector"); requestFocus("block") }
    else paletteTrigger.current?.focus({ preventScroll: true })
  }
  const closePalette = () => { setPaletteOpen(false); paletteTrigger.current?.focus({ preventScroll: true }) }
  const removeBlock = () => {
    if (pendingFields || locked || definition.nodes.length <= 1) return
    const remaining = definition.nodes.filter(item => item.id !== current.id)
    setDefinition({ ...definition, nodes: remaining, entry_node_id: definition.entry_node_id === current.id ? remaining[0].id : definition.entry_node_id,
      edges: definition.edges.filter(edge => edge.source_node_id !== current.id).map(edge => edge.target_node_id === current.id ? { ...edge, target_node_id: null } : edge) })
    setSelected(remaining[0].id)
  }
  const paletteFilter = paletteQuery.trim().toLocaleLowerCase()
  const paletteMatches = blockCatalog
    .map(item => ({ kind: item.kind, Glyph: graphNodeGlyphs[item.kind], label: t(nodeKindLabelKeys[item.kind]), useCase: t(item.useCase) }))
    .filter(item => `${item.label} ${item.useCase} ${item.kind}`.toLocaleLowerCase().includes(paletteFilter))
  const save = () => {
    let result: GraphDraft
    setAction("save")
    setNotice(null)
    void mutation.run(async () => {
      const body = { expected_version: version, definition }
      result = version ? (await saveAgentGraphDraft({ path: { graph_id: definition.id }, body })).data : (await createAgentGraph({ body })).data
    }, () => { setVersion(result.version); setDefinition(result.definition); setBaseline(result.definition); setRebase(null); setNotice({ kind: "saved" }); onSaved(result.definition.id) })
  }
  const publish = () => {
    let result: GraphPublication
    setAction("publish")
    setNotice(null)
    void mutation.run(async () => {
      result = (await publishAgentGraph({ path: { graph_id: definition.id }, body: { expected_version: version } })).data
    }, () => { setNotice({ kind: "published", revision: result.graph.revision }); onSaved(definition.id) })
  }
  const reload = () => {
    let result: GraphDraft
    setAction("load")
    setNotice(null)
    void mutation.run(async () => { result = (await getAgentGraphDraft({ path: { graph_id: definition.id } })).data }, () => {
      setVersion(result.version); setDefinition(result.definition); setBaseline(result.definition); setRebase(null);
      setFieldRevision(value => value + 1)
      setPendingField(null)
      setSelected(result.definition.entry_node_id); setNotice({ kind: "loaded" }); setDiscardAction(null)
    })
  }
  const validate = () => {
    let result: GraphValidation
    const source = JSON.stringify(definition)
    setAction("validate")
    setNotice(null)
    void mutation.run(async () => { result = (await validateAgentGraph({ body: definition })).data }, () => setValidation({ source, result }))
  }
  const prepareRebase = () => {
    let latest: GraphDraft
    setAction("load")
    setNotice(null)
    void mutation.run(async () => { latest = (await getAgentGraphDraft({ path: { graph_id: definition.id } })).data }, () => {
      setRebase({ latest, ...rebaseGraph(baseline, definition, latest.definition) })
    })
  }
  const applyRebase = () => {
    if (!rebase) return
    setVersion(rebase.latest.version); setBaseline(rebase.latest.definition); setDefinition(rebase.definition); setRebase(null)
    setFieldRevision(value => value + 1)
    setPendingField(null)
  }
  const useTemplate = (publication: GraphPublication) => {
    setDefinition(templateDraft(publication.definition)); setSelected(publication.definition.entry_node_id); setTemplate(null)
    setFieldRevision(value => value + 1)
    setPendingField(null)
  }
  const confirmDiscard = (opener: HTMLButtonElement, next: "leave" | "reload") => {
    dialogOpener.current = opener
    setDiscardAction(next)
  }
  const exportRevision = (publication: GraphPublication) => {
    setAction("export")
    setNotice(null)
    void mutation.run(async () => {
      const documentBlob = await exportGraphDocument(publication.graph)
      const url = URL.createObjectURL(documentBlob)
      const link = document.createElement("a")
      link.href = url; link.download = `${publication.graph.id}-${publication.graph.revision}.json`; link.click(); URL.revokeObjectURL(url)
    }, () => {})
  }
  useEffect(() => {
    const element = form.current
    if (!element) return
    const capture = (event: Event) => {
      const target = event.target
      if (!(target instanceof HTMLElement) || invalidTarget.current) return
      const owner = target.closest<HTMLElement>("[data-editor-panel]")?.dataset.editorPanel
      if (owner === "graph") setScope("graph")
      else { setScope("block"); setBlockTab(owner === "transitions" ? "transitions" : "settings") }
      setPane("inspector")
      const panel = target.closest("details")
      if (panel instanceof HTMLDetailsElement) panel.open = true
      invalidTarget.current = target
      setReveal(value => value + 1)
    }
    element.addEventListener("invalid", capture, true)
    return () => element.removeEventListener("invalid", capture, true)
  }, [])
  useEffect(() => {
    const target = invalidTarget.current
    if (!target) return
    invalidTarget.current = null
    target.focus({ preventScroll: false })
  }, [reveal])
  useEffect(() => {
    const target = focusAfter.current
    if (!target) return
    focusAfter.current = null
    if (target === "block") blockTitle.current?.focus({ preventScroll: false })
    else if (target === "stage") paletteTrigger.current?.focus({ preventScroll: true })
    else {
      const field = document.getElementById(target.field)
      if (!field || !form.current?.contains(field)) return
      for (let parent = field.parentElement; parent && parent !== form.current; parent = parent.parentElement) {
        if (parent instanceof HTMLDetailsElement) parent.open = true
      }
      field.focus()
    }
  }, [focusRequest])
  useEffect(() => {
    writeGraphEditorDraft(definition.id, { definition, baseline, version, selected, scope, blockTab, pane })
  }, [definition, baseline, version, selected, scope, blockTab, pane])
  const validationCurrent = validation?.source === JSON.stringify(definition)
  const validateState = mutation.busy && action === "validate" ? t("editor.validating")
    : validation && validationCurrent ? t("editor.validated", { limit: validation.result.installation_model_steps })
      : validation ? t("editor.validationStale") : t("editor.validationNotRun")
  const publishState = mutation.busy && action === "publish" ? t("editor.publishing")
    : notice?.kind === "published" && !dirty ? t("graphs.revisionPublished", { number: notice.revision == null ? "—" : formatNumber(notice.revision) })
      : !version ? t("editor.publishNeedsFirstSave")
        : conflict || rebase ? t("editor.publishNeedsConflict")
          : dirty ? t("editor.publishNeedsSave")
            : t("editor.publishReady", { number: formatNumber(version) })
  const errorTitle = action === "save" ? t("editor.failedSave")
    : action === "publish" ? t("editor.failedPublish")
      : action === "validate" ? t("editor.failedValidate")
        : action === "export" ? t("editor.failedExport") : t("editor.failedLoad")
  const changeStatus = mutation.busy
    ? action === "publish" ? t("editor.publishing") : action === "save" ? t("editor.savingDraft")
      : action === "load" ? t("editor.loadingDraft") : null
    : notice?.kind === "loaded" ? t("graphs.draftLoaded")
      : notice?.kind === "published" && !dirty ? publishState
        : notice?.kind === "saved" && !dirty ? t("graphs.draftSaved") : null
  const checkStatus = validation || mutation.busy && action === "validate" ? validateState : null
  return <div className="agent-graphs-page agent-graph-editor">
    <header className="agent-graph-bar">
      <div className="agent-graph-bar-id">
        <Button variant="ghost" size="sm" className="agent-graph-back" title={t("graphs.allGraphs")} aria-label={t("graphs.allGraphs")}
          onClick={event => dirty ? confirmDiscard(event.currentTarget, "leave") : onBack()}><ArrowLeft /><span>{t("graphs.allGraphs")}</span></Button>
        <div className="agent-graph-bar-title">
          <GraphRouteHeading title={definition.name.trim() || t("editor.untitledGraph")} headingRef={headingRef} />
          <p className="agent-graph-editor-state">{draftState}</p>
        </div>
      </div>
      <div className="agent-graph-bar-actions">
        <Button type="submit" form={formId} name="action" value="validate" variant="ghost" title={validateState}
          aria-label={t("editor.validate")} disabled={locked || pendingFields}>
          <span className="agent-graph-action-full">{t("editor.validate")}</span><span className="agent-graph-action-short" aria-hidden="true">{t("editor.validateShort")}</span>
        </Button>
        <Button type="submit" form={formId} name="action" value="save" title={t("editor.saveHint")}
          aria-label={t("graphs.saveDraft")} disabled={locked || pendingFields || conflict || !dirty}>
          <Save /><span className="agent-graph-action-full">{t("graphs.saveDraft")}</span><span className="agent-graph-action-short" aria-hidden="true">{t("editor.saveShort")}</span>
        </Button>
        <Button type="button" variant="outline" title={publishState} aria-label={t("graphs.publishRevision")}
          disabled={mutation.busy || conflict || Boolean(rebase) || !version || dirty} onClick={publish}>
          <Upload /><span className="agent-graph-action-full">{t("graphs.publishRevision")}</span><span className="agent-graph-action-short" aria-hidden="true">{t("editor.publishShort")}</span>
        </Button>
      </div>
      {(changeStatus || checkStatus) && <div className="agent-graph-bar-status" role="status">
        {changeStatus && <span>{changeStatus}</span>}{checkStatus && <span>{checkStatus}</span>}
      </div>}
    </header>
    {(mutation.reason || conflict || pendingFields || uneditable.length > 0 || rebase) && <div className="agent-graph-notices">
      {Boolean(mutation.reason) && <section className="agent-graph-error">
        <h3>{errorTitle}</h3>
        <WorkflowErrors error={mutation.reason} nodes={definition.nodes} selectionDisabled={pendingFields} onSelect={id => revealNode(id)} />
      </section>}
      {conflict && <section className="agent-graph-notice" role="alert"><p>{t("editor.conflict")}</p><Button variant="outline" disabled={mutation.busy || pendingFields} onClick={prepareRebase}>{t("editor.reviewRebase")}</Button></section>}
      {pendingFields && <section className="agent-graph-notice agent-graph-pending">
        <p role="status">{t("editor.pendingFields")}</p>
        <Button type="button" variant="outline" size="sm" onClick={openPendingField}>{t("editor.pendingField")}</Button>
      </section>}
      {uneditable.length > 0 && <section className="agent-graph-notice" role="status"><p>{t("editor.uneditableNumbers")}</p><ul>{uneditable.map(path => <li key={path}><code>{path}</code></li>)}</ul></section>}
      {rebase && <section className="agent-graph-notice"><h3>{t("editor.rebaseTitle", { version: rebase.latest.version })}</h3><p>{t("editor.rebaseHelp")}</p>
        {rebase.conflicts.length > 0 && <><p>{t("editor.overlapping")}</p><ul>{rebase.conflicts.map(path => <li key={path}><code>{path}</code></li>)}</ul></>}
        <div className="agent-graph-inline-actions"><Button variant="outline" disabled={mutation.busy} onClick={applyRebase}>{rebase.conflicts.length ? t("editor.keepMyConflicts") : t("editor.applyRebase")}</Button>
          <Button variant="ghost" onClick={() => setRebase(null)}>{t("editor.cancel")}</Button></div></section>}
    </div>}
    <form id={formId} ref={form} className="agent-graph-workbench" data-pane={pane} onSubmit={event => {
      event.preventDefault()
      if (pendingFields || mutation.busy || rebase || uneditable.length > 0) return
      const submitter = (event.nativeEvent as SubmitEvent).submitter
      if (submitter instanceof HTMLButtonElement && submitter.value === "save") { if (!conflict) save(); return }
      // Implicit submission and the validate action never write the draft.
      validate()
    }}>
      <section className="agent-graph-stage" aria-labelledby={`${formId}-stage`}>
        <h2 id={`${formId}-stage`} className="visually-hidden">{t("editor.stepStructure")}</h2>
        <div className="agent-graph-stage-bar">
          <Popover open={paletteOpen} onOpenChange={open => { setPaletteOpen(open); if (open) setPaletteQuery("") }}>
            <PopoverTrigger asChild><Button ref={paletteTrigger} type="button" variant="outline" aria-label={t("editor.addBlockLabel")}
              title={definition.nodes.length >= 64 ? t("editor.blockLimit") : undefined}
              disabled={pendingFields || locked || definition.nodes.length >= 64}>
              <Plus aria-hidden="true" />{t("editor.addBlock")}
            </Button></PopoverTrigger>
            <PopoverContent className="agent-graph-palette" role="dialog" aria-label={t("editor.palette")} align="start" collisionPadding={8}
              onOpenAutoFocus={event => { event.preventDefault(); paletteSearch.current?.focus() }}
              onCloseAutoFocus={event => { if (!paletteTrigger.current?.offsetParent) event.preventDefault() }}>
              <div className="agent-graph-palette-head">
                <Input ref={paletteSearch} type="search" aria-label={t("editor.paletteSearch")} placeholder={t("editor.paletteSearch")} value={paletteQuery}
                  onChange={event => setPaletteQuery(event.target.value)} onKeyDown={event => { if (event.key === "Enter") event.preventDefault() }} />
                <Button type="button" variant="ghost" size="icon" aria-label={t("editor.closePalette")} onClick={closePalette}><X /></Button>
              </div>
              <p>{t("editor.addBlockHelp")}</p>
              {!models.length && <p>{t("graphs.noModelRoutes")}</p>}
              {paletteMatches.length
                ? <ul className="agent-graph-palette-list">{paletteMatches.map(item => <li key={item.kind}>
                  <Button type="button" variant="ghost" disabled={item.kind === "agent" && !models.length} onClick={() => addBlock(item.kind)}>
                    <item.Glyph aria-hidden="true" /><span className="agent-graph-palette-name">{item.label}</span><span className="agent-graph-palette-use">{item.useCase}</span>
                  </Button></li>)}</ul>
                : <p role="status">{t("editor.paletteEmpty")}</p>}
            </PopoverContent>
          </Popover>
          <p className="agent-graph-stage-meta">{t("graphs.nodes", { count: definition.nodes.length })} · {t("graphs.entry")}: {entryLabel}</p>
          <Button type="button" variant="outline" size="sm" className="agent-graph-stage-open" onClick={() => { setScope("block"); setPane("inspector"); requestFocus("block") }}>{t("editor.openInspector")}</Button>
        </div>
        <AgentGraphTopology nodes={stageNodes}
          edges={definition.edges.map(edge => ({ id: edge.id, source: edge.source_node_id, target: edge.target_node_id, label: edge.on_outcome }))}
          entry={definition.entry_node_id} selected={current.id} onSelect={selectNode} workbench
          onTraverse={({ source, outcomes }) => { if (outcomes.length) openTransition(source, outcomes[0]) }}
          selectionDisabled={pendingFields || locked} />
      </section>
      <TabsPrimitive.Root asChild value={scope} onValueChange={value => setScope(value === "graph" ? "graph" : "block")}>
      <aside className="agent-graph-inspector" aria-label={t("editor.inspector")}>
        <div className="agent-graph-inspector-bar">
          <Button type="button" variant="ghost" size="sm" className="agent-graph-inspector-back" onClick={() => { setPane("stage"); requestFocus("stage") }}><ArrowLeft />{t("editor.backToStage")}</Button>
          <TabsPrimitive.List className="agent-graph-scopes" aria-label={t("editor.inspector")}>
            <TabsPrimitive.Trigger asChild value="block"><Button type="button" variant="ghost" size="sm">{t("editor.scopeBlock")}</Button></TabsPrimitive.Trigger>
            <TabsPrimitive.Trigger asChild value="graph"><Button type="button" variant="ghost" size="sm">{t("editor.scopeGraph")}</Button></TabsPrimitive.Trigger>
          </TabsPrimitive.List>
        </div>
        <TabsPrimitive.Content forceMount value="block" hidden={scope !== "block"} tabIndex={-1} className="agent-graph-inspector-body" data-editor-panel="block">
          <div className="agent-graph-block-head">
            <span className="agent-graph-block-glyph" aria-hidden="true"><CurrentGlyph /></span>
            <div className="agent-graph-block-title">
              <h3 ref={blockTitle} tabIndex={-1}>{current.label}</h3>
              <p className="agent-graph-block-meta">{t(nodeKindLabelKeys[current.kind])}{current.id === definition.entry_node_id ? ` · ${t("graphs.entry")}` : ""}</p>
            </div>
            <Button type="button" variant="ghost" size="icon-sm" aria-label={t("graphs.removeNode")}
              title={t("graphs.removeNodeDescription")} disabled={pendingFields || locked || definition.nodes.length <= 1} onClick={removeBlock}><Trash2 /></Button>
          </div>
          <TabsPrimitive.Root value={blockTab} onValueChange={value => setBlockTab(value === "transitions" ? "transitions" : "settings")} className="agent-graph-block-content">
          <TabsPrimitive.List className="agent-graph-block-tabs" aria-label={t("editor.stepPanel")}>
            <TabsPrimitive.Trigger asChild value="settings"><Button type="button" variant="ghost" size="sm">{t("editor.blockSettings")}</Button></TabsPrimitive.Trigger>
            <TabsPrimitive.Trigger asChild value="transitions"><Button type="button" variant="ghost" size="sm">{t("editor.transitions")}</Button></TabsPrimitive.Trigger>
          </TabsPrimitive.List>
          <TabsPrimitive.Content forceMount value="settings" hidden={blockTab !== "settings"} tabIndex={-1} data-editor-panel="settings" className="agent-graph-inspector-panel">
            <fieldset disabled={locked} className="agent-graph-fields">
              <legend className="visually-hidden">{t("editor.stepPanel")}</legend>
              <GraphNodeFields key={`${current.id}:${fieldRevision}`} node={current} nodes={definition.nodes} graphLimits={definition.limits} models={models} tools={tools} grants={grants} onChange={updateNode}
                onPendingChange={(pending, id) => setPendingField(pending ? { id } : null)} />
            </fieldset>
          </TabsPrimitive.Content>
          <TabsPrimitive.Content forceMount value="transitions" hidden={blockTab !== "transitions"} tabIndex={-1} data-editor-panel="transitions" className="agent-graph-inspector-panel">
            <fieldset disabled={locked || pendingFields} className="agent-graph-fields agent-graph-transitions">
              <legend className="visually-hidden">{t("editor.transitions")}</legend>
              <p className="ns-muted">{t("editor.transitionsHelp")}</p>
              <div className="agent-graph-outcomes">{current.outcomes.map((outcome, index) => {
                const edge = definition.edges.find(item => item.source_node_id === current.id && item.on_outcome === outcome)
                const hintKey = outcomeHintKey(current, outcome)
                const hint = hintKey ? t(hintKey) : null
                const hintId = `${formId}-outcome-help-${index}`
                return <div className="agent-graph-outcome" key={index}>
                  <div className="ns-field"><Label htmlFor={`${formId}-outcome-${index}`}>{t("editor.outcomeLabel")}</Label><Input id={`${formId}-outcome-${index}`} aria-describedby={hint ? hintId : undefined} required pattern={graphIdentifierPattern} maxLength={64} placeholder="success" value={outcome} onChange={event => updateOutcome(index, event.target.value)} /></div>
                  <span className="agent-graph-outcome-arrow" aria-hidden="true">→</span>
                  <div className="ns-field"><Label htmlFor={`${formId}-destination-${index}`}>{t("graphs.destination")}</Label>
                    <Destination id={`${formId}-destination-${index}`} label={t("graphs.outcomeDestination", { number: formatNumber(index + 1) })} value={edge?.target_node_id ?? null} nodes={definition.nodes} onChange={target_node_id => setDefinition({ ...definition, edges: definition.edges.map(item => item === edge ? { ...item, target_node_id } : item) })} /></div>
                  <Button type="button" variant="ghost" size="icon-sm" className="agent-graph-outcome-remove" aria-label={t("graphs.removeOutcome", { number: formatNumber(index + 1) })} disabled={current.outcomes.length <= 1} onClick={() => setDefinition({ ...definition, nodes: definition.nodes.map(item => item.id === current.id ? { ...item, outcomes: item.outcomes.filter((_, at) => at !== index) } : item), edges: definition.edges.filter(item => item !== edge) })}><Trash2 /></Button>
                  {hint && <p id={hintId} className="ns-field-hint agent-graph-outcome-hint">{hint}</p>}
                </div>
              })}</div>
              <Button type="button" variant="outline" disabled={current.outcomes.length >= 32} onClick={addOutcome}><Plus />{t("graphs.addOutcome")}</Button>
            </fieldset>
            <AgentGraphIncomingTransitions node={current} nodes={definition.nodes} edges={definition.edges}
              onOpen={openTransition} disabled={locked || pendingFields} />
          </TabsPrimitive.Content>
          </TabsPrimitive.Root>
        </TabsPrimitive.Content>
        <TabsPrimitive.Content forceMount value="graph" hidden={scope !== "graph"} tabIndex={-1} className="agent-graph-inspector-body" data-editor-panel="graph">
          <section className="agent-graph-panel">
            <h3>{t("editor.graphDetails")}</h3>
            <p>{t("editor.graphDetailsHelp")}</p>
            <fieldset disabled={locked || pendingFields} className="agent-graph-fields">
              <legend className="visually-hidden">{t("editor.graphDetails")}</legend>
              <div className="agent-graph-form-grid"><div className="ns-field"><Label htmlFor={`${formId}-name`}>{t("graphs.graphName")}</Label><Input id={`${formId}-name`} required maxLength={200} value={definition.name} onChange={event => setDefinition({ ...definition, name: event.target.value })} /></div>
                <div className="ns-field"><Label htmlFor={`${formId}-id`}>{t("graphs.graphId")}</Label><Input id={`${formId}-id`} required pattern={graphIdentifierPattern} maxLength={64} disabled={version > 0} value={definition.id} onChange={event => setDefinition({ ...definition, id: event.target.value })} /></div></div>
              <div className="ns-field"><Label htmlFor={`${formId}-entry`}>{t("graphs.entryNode")}</Label><Select value={definition.entry_node_id} onValueChange={entry_node_id => setDefinition({ ...definition, entry_node_id, allow_entry_override: definition.nodes.find(item => item.id === entry_node_id)?.kind === "agent" && definition.allow_entry_override })}><SelectTrigger id={`${formId}-entry`}><SelectValue /></SelectTrigger><SelectContent>{definition.nodes.map(item => <SelectItem key={item.id} value={item.id}>{item.label} · {item.id}</SelectItem>)}</SelectContent></Select></div>
              <label className="agent-graph-check"><Checkbox checked={agentEntry && definition.allow_entry_override} disabled={!agentEntry} onCheckedChange={value => { if (agentEntry) setDefinition({ ...definition, allow_entry_override: value === true }) }} />{t("graphs.allowOverride")}</label>
              {!agentEntry && <p className="ns-muted">{t("graphs.onlyAgentOverride")}</p>}
              <p className="ns-muted">{t("graphs.executionDescription")}</p>
            </fieldset>
          </section>
          {!version && publications.length > 0 && <section className="agent-graph-panel"><h3>{t("editor.template")}</h3><p>{t("editor.templateHelp")}</p>
            <Select value="" onValueChange={value => { const item = publications.find(item => `${item.graph.id}:${item.graph.revision}` === value); if (item) dirty ? setTemplate(item) : useTemplate(item) }}>
              <SelectTrigger ref={templateOpener} aria-label={t("editor.template")}><SelectValue placeholder={t("graphs.chooseRevision")} /></SelectTrigger>
              <SelectContent>{publications.map(item => <SelectItem disabled={uneditableNumberPaths(item.definition).length > 0} key={`${item.graph.id}:${item.graph.revision}`} value={`${item.graph.id}:${item.graph.revision}`}>{item.definition.name} · {item.graph.revision}{uneditableNumberPaths(item.definition).length > 0 ? ` · ${t("editor.preciseExportOnly")}` : ""}</SelectItem>)}</SelectContent>
            </Select></section>}
          <details className="agent-graph-panel agent-graph-disclosure" open={detailsInitiallyOpen.current}>
            <summary>{t("editor.limitsPanel")}</summary>
            <div className="agent-graph-panel-body">
              <fieldset disabled={locked} className="agent-graph-fields"><legend>{t("graphs.wholeRunLimits")}</legend><p>{t("editor.boundsHelp")}</p><div className="agent-graph-form-grid">
                <NumberField label={t("graphs.totalVisits")} value={definition.limits.visits} max={256} onChange={visits => setDefinition({ ...definition, limits: { ...definition.limits, visits } })} />
                <NumberField label={t("graphs.transitions")} value={definition.limits.transitions} max={256} onChange={transitions => setDefinition({ ...definition, limits: { ...definition.limits, transitions } })} />
                <NumberField label={t("graphs.modelSteps")} value={definition.limits.model_steps} max={1024} onChange={model_steps => setDefinition({ ...definition, limits: { ...definition.limits, model_steps } })} />
                <NumberField label={t("graphs.physicalInference")} value={definition.limits.inference_requests} max={1024} onChange={inference_requests => setDefinition({ ...definition, limits: { ...definition.limits, inference_requests } })} />
                <NumberField label={t("graphs.toolCalls")} value={definition.limits.tool_calls} max={4096} onChange={tool_calls => setDefinition({ ...definition, limits: { ...definition.limits, tool_calls } })} />
                <NumberField label={t("graphs.deadlineSeconds")} value={definition.limits.deadline_seconds} max={86400} onChange={deadline_seconds => setDefinition({ ...definition, limits: { ...definition.limits, deadline_seconds } })} />
              </div></fieldset>
              <fieldset disabled={locked} className="agent-graph-result-contract">
                <ResultContractFields
                  contract={definition.result_contract}
                  nodes={definition.nodes}
                  terminalEdges={definition.edges.filter(edge => edge.target_node_id === null).map(edge => ({
                    id: edge.id, label: `${edge.source_node_id} · ${edge.on_outcome} · ${t("graphs.endRun")}`,
                  }))}
                  onChange={result_contract => setDefinition({ ...definition, result_contract })}
                />
              </fieldset>
            </div>
          </details>
          {definition.id && publications.some(item => item.graph.id === definition.id) && <details className="agent-graph-panel agent-graph-disclosure">
            <summary>{t("graphs.publishedRevisions")}</summary>
            <div className="agent-graph-panel-body">
              <p>{t("graphs.revisionsDescription")}</p>
              <ul className="agent-graph-revisions">{publications.filter(item => item.graph.id === definition.id).map(item => <li key={item.graph.revision}><strong>{t("graphs.revision", { number: formatNumber(item.graph.revision) })}</strong><span>{t("graphs.nodes", { count: item.definition.nodes.length })}</span><Button type="button" variant="outline" disabled={mutation.busy} onClick={() => exportRevision(item)}>{t("editor.export")}</Button><code>{item.digest}</code></li>)}</ul>
            </div>
          </details>}
          {version > 0 && <section className="agent-graph-panel">
            <h3>{t("editor.draftActions")}</h3>
            <p>{t("editor.reloadHelp")}</p>
            <Button type="button" variant="outline" disabled={mutation.busy} onClick={event => dirty ? confirmDiscard(event.currentTarget, "reload") : reload()}><RefreshCw />{t("graphs.reloadDraft")}</Button>
            <p>{t("editor.publishHint")}</p>
          </section>}
        </TabsPrimitive.Content>
      </aside>
      </TabsPrimitive.Root>
    </form>
    <Dialog open={template !== null} onOpenChange={open => { if (!open) setTemplate(null) }}><DialogContent
      onCloseAutoFocus={event => { event.preventDefault(); templateOpener.current?.focus({ preventScroll: true }) }}>
      <DialogHeader><DialogTitle>{t("editor.replaceTemplate")}</DialogTitle><DialogDescription>{t("graphs.discardDescription")}</DialogDescription></DialogHeader>
      <DialogFooter><Button variant="outline" onClick={() => setTemplate(null)}>{t("graphs.keepEditing")}</Button><Button onClick={() => { if (template) useTemplate(template) }}>{t("editor.useTemplate")}</Button></DialogFooter>
    </DialogContent></Dialog>
    <Dialog open={discardAction !== null} onOpenChange={open => { if (!open && !mutation.busy) setDiscardAction(null) }}><DialogContent
      onCloseAutoFocus={event => { event.preventDefault(); if (dialogOpener.current?.isConnected) dialogOpener.current.focus({ preventScroll: true }) }}>
      <DialogHeader><DialogTitle>{t("graphs.discardTitle")}</DialogTitle><DialogDescription>{t("graphs.discardDescription")}</DialogDescription></DialogHeader>
      <DialogFooter><Button variant="outline" disabled={mutation.busy} onClick={() => setDiscardAction(null)}>{t("graphs.keepEditing")}</Button><Button disabled={mutation.busy} onClick={() => { if (discardAction === "leave") { clearGraphEditorDraft(definition.id); onBack() } else reload() }}>{discardAction === "leave" ? t("graphs.discardLeave") : t("graphs.discardReload")}</Button></DialogFooter>
    </DialogContent></Dialog>
  </div>
}
