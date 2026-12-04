import React, { useEffect, useId, useRef, useState } from "react"
import { ArrowLeft, Check, Plus, RefreshCw, Save, Settings2, Trash2, Upload, X } from "lucide-react"
import { Tabs as TabsPrimitive } from "radix-ui"
import { Label } from "@/components/ui/label"
import { Button, Checkbox, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Input, Popover, PopoverContent, PopoverTrigger } from "@piping-space/ui"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import {
  createAgentGraph, getAgentGraphDraft, getDefaultAgentGraph, listAgentGraphDrafts, listAgentGraphTools,
  listConnections, listModelCatalog, listProductAutomations, listPublishedAgentGraphs, publishAgentGraph, saveAgentGraphDraft, setDefaultAgentGraph, validateAgentGraph,
  type AgentGraphDefinitionOutput, type AgentNodeOutput, type ConnectionView, type GraphDraft, type GraphLimitsOutput,
  type GraphPublication, type ModelDescriptor, type GraphValidation,
} from "./generated/api"
import { AgentGraphTopology, graphNodeGlyphs } from "./agent-graph-topology"
import { useMutation, useResource } from "./settings-state"
import { ProductList, ProductListEmpty, ProductListRow } from "./product-list"
import { useI18n, formatNumber } from "./i18n"
import { ApiError } from "./api"
import { GraphNodeFields } from "./agent-graph-fields"
import { NodeDataPanel, NodeTransitionsPanel } from "./agent-graph-node-wiring"
import { GraphPlanButton } from "./agent-graph-plan"
import { GraphInputsPanel } from "./agent-graph-inputs"
import { GraphParametersPanel } from "./agent-graph-parameters"
import type { GraphEventChoices } from "./agent-graph-inputs-model"
import { ResultContractFields } from "./agent-graph-result-fields"
import { createGraphNode, graphIdentifierPattern, nodeKindLabelKeys, supportedGraphNodeKinds } from "./agent-graph-fields-model"
import { nodeRemovalBlock, rebaseGraph, removeGraphNode, templateDraft, uneditableNumberPaths } from "./agent-graph-editor-state"
import { clearGraphEditorDraft, readGraphEditorDraft, writeGraphEditorDraft } from "./agent-graph-editor-draft"
import { graphChoices, graphLibraryOrder } from "./agent-graph-selection-state"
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
    limits: { ...graphLimits }, allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
    entries: [], artifact_outputs: [], needs: [], parameters: [] }
}

function NumberField({ label, value, max, onChange }: { label: string; value: number; max: number; onChange: (value: number) => void }) {
  const id = useId()
  return <div className="ns-field"><Label htmlFor={id}>{label}</Label><Input id={id} type="number" required min={1} max={max} value={value} onChange={event => onChange(Number(event.target.value))} /></div>
}

function GraphRouteHeading({ title, headingRef }: {
  title: string; headingRef?: React.RefObject<HTMLHeadingElement | null>
}) {
  useEffect(() => { headingRef?.current?.focus({ preventScroll: true }) }, [headingRef])
  return <h1 ref={headingRef} tabIndex={-1}>{title}</h1>
}

type NodeKind = (typeof supportedGraphNodeKinds)[number]
type BlockTab = "settings" | "data" | "transitions"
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

export function AgentGraphsPage({ graphId, navigate, headingRef, productMode = "standalone" }: {
  graphId?: string; navigate: (page: string) => void; headingRef?: React.RefObject<HTMLHeadingElement | null>; productMode?: "standalone" | "existing"
}) {
  const { t } = useI18n()
  const catalog = useResource("agent-graph-catalog", async signal => {
    const [drafts, tools, publications, grants, deliveryGrants, selected] = await Promise.all([
      listAgentGraphDrafts({ signal }), listAgentGraphTools({ signal }),
      listPublishedAgentGraphs({ signal }), listConnections({ query: { shared: true }, signal }), listConnections({ signal }), getDefaultAgentGraph({ signal }),
    ])
    return { drafts: drafts.data, tools: tools.data, publications: publications.data, grants: grants.data, deliveryGrants: deliveryGrants.data, selected: selected.data.graph }
  })
  const models = useResource("agent-graph-model-catalog", signal => listModelCatalog({ signal }).then(result => result.data))
  const events = useResource(productMode === "existing" ? "agent-graph-event-choices" : null,
    signal => listProductAutomations({ query: { limit: 1, offset: 0, instance_events: true }, signal }).then(result => result.data.event_choices))
  const startedNew = useRef(false)
  const [search, setSearch] = useState("")
  const [libraryView, setLibraryView] = useState<"published" | "drafts">("published")
  const mutation = useMutation()
  if (catalog.error) return <div className="ns-empty" role="alert">
    {graphId ? <GraphRouteHeading title={t("graphs.cannotLoad")} headingRef={headingRef} /> : <h2>{t("graphs.cannotLoad")}</h2>}
    <p>{catalog.error}</p><Button variant="outline" onClick={catalog.refresh}><RefreshCw />{t("graphs.tryAgain")}</Button>
  </div>
  if (!catalog.data) return <p role="status">{t("graphs.loading")}</p>
  const data = catalog.data
  if (graphId) {
    const isNew = graphId === "+new"
    if (isNew && !startedNew.current && models.loading) return <p role="status">{t("graphs.loading")}</p>
    if (isNew) startedNew.current = true
    const draft = data.drafts.find(item => item.definition.id === graphId)
    if (!isNew && !draft) return <div className="ns-empty">
      <GraphRouteHeading title={t("graphs.notFound")} headingRef={headingRef} />
      <Button variant="outline" onClick={() => navigate("agent-graphs")}>{t("graphs.backToGraphs")}</Button>
    </div>
    return <GraphEditor key={graphId} initial={draft} models={models.data ?? []} modelsLoading={models.loading} modelsError={Boolean(models.error)} retryModels={models.refresh}
      eventChoices={events.data ?? {}} eventsLoading={productMode === "existing" && events.loading} eventsUnavailable={productMode === "existing" && Boolean(events.error)} retryEvents={events.refresh}
      tools={data.tools} grants={data.grants} deliveryGrants={data.deliveryGrants} headingRef={headingRef}
      publications={data.publications}
      onSaved={id => { catalog.refresh(); if (isNew) navigate(`agent-graphs/${id}`) }}
      onBack={() => navigate("agent-graphs")} />
  }
  const query = search.trim().toLocaleLowerCase()
  const publications = new Map(data.publications.map(item => [`${item.graph.id}:${item.graph.revision}`, item]))
  const canonical = graphChoices(data.publications, models.data ?? [], null, data.selected)
  const authored = data.drafts
    .filter(item => (item.published_revision != null) === (libraryView === "published"))
    .map(item => {
      const { id } = item.definition
      const definition = item.published_revision == null
        ? item.definition : publications.get(`${id}:${item.published_revision}`)?.definition
      return { item, id, name: definition?.name ?? id, nodeCount: definition?.nodes.length }
    })
    .filter(row => `${row.name} ${row.id}`.toLocaleLowerCase().includes(query))
  // The published library follows the chooser's canonical order, so the exact
  // workspace default process leads; drafts keep their authored order.
  const rows = libraryView === "published" ? graphLibraryOrder(authored, canonical, data.selected?.id) : authored
  // The admin revision selector leads with the exact current default.
  const selectedGraphId = data.selected?.id
  const selectedGraphRevision = data.selected?.revision
  const revisionRows = data.selected
    ? [...data.publications].sort((left, right) => {
      const rank = (item: GraphPublication) =>
        item.graph.id === selectedGraphId && item.graph.revision === selectedGraphRevision ? 0 : 1
      return rank(left) - rank(right)
        || left.graph.id.localeCompare(right.graph.id)
        || left.graph.revision - right.graph.revision
    })
    : data.publications
  return <div className="agent-graphs-page">
    <div className="ns-toolbar"><Input className="agent-graphs-search" type="search" aria-label={t("graphs.searchGraphs")} placeholder={t("graphs.searchPlaceholder")} value={search} onChange={event => setSearch(event.target.value)} />
      <Button variant="outline" onClick={catalog.refresh} disabled={catalog.loading}><RefreshCw />{t("graphs.refresh")}</Button>
      <Button onClick={() => navigate("agent-graphs/+new")}><Plus />{t("graphs.create")}</Button>
      <GraphImportDialog drafts={data.drafts} onImported={() => catalog.refresh()} /></div>
    {mutation.error && <p role="alert" className="error">{mutation.error}</p>}
    <section className="agent-graph-default"><h2>{t("graphs.workspaceDefault")}</h2>
      <p>{t("graphs.defaultDescription")}</p>
      <Select value={data.selected ? `${data.selected.id}:${data.selected.revision}` : "__none__"} disabled={mutation.busy} onValueChange={value => {
        const publication = publications.get(value)
        if (publication) void mutation.run(() => setDefaultAgentGraph({ body: publication.graph }), catalog.refresh)
      }}>
        <SelectTrigger aria-label={t("graphs.workspaceDefaultGraph")}><SelectValue placeholder={t("graphs.chooseRevision")} /></SelectTrigger>
        <SelectContent>{!data.selected && <SelectItem value="__none__" disabled>{t("graphs.noSelected")}</SelectItem>}
          {data.selected && !publications.has(`${data.selected.id}:${data.selected.revision}`) && <SelectItem value={`${data.selected.id}:${data.selected.revision}`} disabled>
            {t("graphs.selectedUnavailable")} · {data.selected.id} · {t("graphs.revision", { number: formatNumber(data.selected.revision) })}
          </SelectItem>}
          {revisionRows.map(item => <SelectItem key={`${item.graph.id}:${item.graph.revision}`} value={`${item.graph.id}:${item.graph.revision}`}>{item.definition.name} · {t("graphs.revision", { number: formatNumber(item.graph.revision) })}</SelectItem>)}</SelectContent>
      </Select>
      {!data.selected && <p role="status">{t("graphs.publishAndSelect")}</p>}
    </section>
    <TabsPrimitive.Root value={libraryView} onValueChange={value => setLibraryView(value === "drafts" ? "drafts" : "published")}>
      <TabsPrimitive.List className="agent-graph-block-tabs" aria-label={t("shell.processes")}>
        <TabsPrimitive.Trigger asChild value="published"><Button type="button" variant="ghost" size="sm">{t("graphs.libraryPublished")}</Button></TabsPrimitive.Trigger>
        <TabsPrimitive.Trigger asChild value="drafts"><Button type="button" variant="ghost" size="sm">{t("graphs.libraryDrafts")}</Button></TabsPrimitive.Trigger>
      </TabsPrimitive.List>
      <TabsPrimitive.Content value={libraryView}>
        {rows.length ? <ProductList label={t("shell.processes")}>{rows.map(({ item, id, name, nodeCount }) => {
          const defaultRevision = libraryView === "published" && data.selected?.id === id ? data.selected?.revision ?? null : null
          return <ProductListRow key={id}
            title={name}
            href={`#settings/agent-graphs/${id}`}
            status={item.published_revision != null
              ? { tone: "success", label: t("graphs.statusPublished") } : { tone: "neutral", label: t("graphs.statusDraft") }}
            tags={defaultRevision != null ? <span className="ns-badge">{t("graphs.optionDefault")}</span> : undefined}
            meta={<>{nodeCount === undefined
              ? t("graphs.currentRevisionUnavailable") : t("graphs.nodes", { count: nodeCount })}
              {" · "}{item.published_revision != null
                ? t("graphs.revision", { number: formatNumber(item.published_revision) })
                : t("graphs.draftNumber", { number: formatNumber(item.version) })}
              {defaultRevision != null && defaultRevision !== item.published_revision
                ? <>{" · "}{t("graphs.workspaceDefault")} · {t("graphs.revision", { number: formatNumber(defaultRevision) })}</> : null}</>}
            actions={<Button variant="outline" onClick={() => navigate(`agent-graphs/${id}`)}>{t("graphs.edit")}</Button>} />
        })}</ProductList>
          : <ProductListEmpty kind={query ? "filter" : "records"}
            title={query ? t("graphs.noMatches") : t(libraryView === "published" ? "graphs.noPublished" : "graphs.noDrafts")}
            description={query ? t("graphs.trySearch") : t(libraryView === "published" ? "graphs.noPublishedDescription" : "graphs.noDraftsDescription")}
            action={query ? <Button variant="outline" onClick={() => setSearch("")}>{t("graphs.clearSearch")}</Button> : undefined} />}
      </TabsPrimitive.Content>
    </TabsPrimitive.Root>
  </div>
}

type EditorAction = "save" | "publish" | "validate" | "load" | "export"

function GraphEditor({ initial, models, modelsLoading, modelsError, retryModels, eventChoices, eventsLoading, eventsUnavailable, retryEvents, tools, grants, deliveryGrants, publications, headingRef, onSaved, onBack }: {
  initial?: GraphDraft; models: ModelDescriptor[]; tools: Tool[]; grants: ConnectionView[]; deliveryGrants: ConnectionView[]; publications: GraphPublication[]
  modelsLoading: boolean; modelsError: boolean; retryModels: () => void
  eventChoices: GraphEventChoices; eventsLoading: boolean; eventsUnavailable: boolean; retryEvents: () => void
  headingRef?: React.RefObject<HTMLHeadingElement | null>; onSaved: (id: string) => void; onBack: () => void
}) {
  const { t } = useI18n()
  // A settings route change remounts this editor; keep the authored draft so
  // returning to the graph restores the same work instead of the saved revision.
  const restored = initial ? readGraphEditorDraft(initial.definition.id, initial.version) : null
  const [definition, setDefinition] = useState<AgentGraphDefinitionOutput>(() => restored ? structuredClone(restored.definition) : initial ? structuredClone(initial.definition) : emptyGraph(models.find(model => model.protocol !== "decisions")?.alias ?? ""))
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
  const [stageView, setStageView] = useState<"transitions" | "data">("transitions")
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
  const modelsAvailable = !modelsLoading && !modelsError && models.length > 0
  const agentModelsAvailable = modelsAvailable && models.some(model => model.protocol !== "decisions")
  const missingModels = definition.nodes.flatMap(node => {
    const alias = node.kind === "agent" ? node.selection.model : undefined
    return alias && !models.some(model => model.alias === alias && model.protocol !== "decisions") ? [alias] : []
  })
  // Only agent steps consume model routes. A condition, wait, workspace or
  // deterministic process stays editable and publishable while the catalog is down.
  const needsModelRoutes = definition.nodes.some(node => node.kind === "agent")
  const modelSelectionsAvailable = missingModels.length === 0
  const compact = useCompact(workbenchCompact)
  const requestFocus = (target: "block" | "stage" | { field: string }) => { focusAfter.current = target; setFocusRequest(value => value + 1) }
  const current = definition.nodes.find(item => item.id === selected) ?? definition.nodes[0]
  const CurrentGlyph = graphNodeGlyphs[current.kind]
  // The last external declaration is the fail-closed guard against the legacy
  // "any external source starts at the dialog step" protocol.
  const removalBlocked = nodeRemovalBlock(definition, current.id) !== null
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
    requestFocus({ field: `${formId}-transitions-panel` })
  }
  const openPendingField = () => {
    setScope("block"); setBlockTab("settings"); setPane("inspector")
    requestFocus(pendingField?.id ? { field: pendingField.id } : "block")
  }
  const entryLabel = definition.nodes.find(item => item.id === definition.entry_node_id)?.label ?? definition.entry_node_id
  const stageNodes = definition.nodes.map(item => ({ id: item.id, kind: item.kind, label: item.label,
    modelLabel: item.kind === "decision" ? item.selection.model : "selection" in item && item.selection ? (models.find(model => model.alias === item.selection?.model)?.label ?? item.selection.model) : t(nodeKindLabelKeys[item.kind]) }))
  const publishedRevision = publications.filter(item => item.graph.id === definition.id).map(item => item.graph.revision).sort((left, right) => right - left)[0]
  const draftState = version
    ? `${t("graphs.draftNumber", { number: formatNumber(version) })} · ${dirty ? t("graphs.unsavedEdits") : t("graphs.saved")}${publishedRevision === undefined ? "" : ` · ${t("graphs.publishedRevision", { number: formatNumber(publishedRevision) })}`}`
    : t("graphs.newUnsaved")
  const updateNode = (next: AgentGraphDefinitionOutput["nodes"][number]) => setDefinition(previous => ({ ...previous, nodes: previous.nodes.map(item => item.id === current.id ? next : item) }))
  const addBlock = (kind: NodeKind) => {
    if (pendingFields || locked || definition.nodes.length >= 64 || kind === "agent" && !agentModelsAvailable) return
    let id: string = kind; for (let index = 2; definition.nodes.some(item => item.id === id); index++) id = `${kind}-${index}`
    const currentModel = "selection" in current && current.selection ? current.selection.model : ""
    const defaultModel = models.some(model => model.alias === currentModel && model.protocol !== "decisions") ? currentModel : models.find(model => model.protocol !== "decisions")?.alias ?? ""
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
    const next = removeGraphNode(definition, current.id)
    if (next === definition) return
    setDefinition(next)
    setSelected(next.nodes[0].id)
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
      else { setScope("block"); setBlockTab(owner === "transitions" ? "transitions" : owner === "data" ? "data" : "settings") }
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
        <Button type="submit" form={formId} name="action" value="validate" variant="ghost" size="sm" className="agent-graph-validate" title={validateState}
          aria-label={t("editor.validate")} disabled={locked || pendingFields}>
          <Check className="agent-graph-validate-icon" size={16} aria-hidden="true" />
          <span>{t("editor.validateShort")}</span>
        </Button>
        <Button type="submit" form={formId} name="action" value="save" variant="ghost" size="sm" title={t("editor.saveHint")}
          aria-label={t("graphs.saveDraft")} disabled={locked || pendingFields || conflict || !dirty}>
          <Save /><span>{t("editor.saveShort")}</span>
        </Button>
        <Button type="button" size="sm" className="agent-graph-publish" title={publishState} aria-label={t("graphs.publishRevision")}
          disabled={mutation.busy || conflict || Boolean(rebase) || !version || dirty || !modelSelectionsAvailable} onClick={publish}>
          <Upload /><span>{t("editor.publishShort")}</span>
        </Button>
      </div>
      {(changeStatus || checkStatus) && <div className="agent-graph-bar-status" role="status">
        {changeStatus && <span>{changeStatus}</span>}{checkStatus && <span>{checkStatus}</span>}
      </div>}
    </header>
    {(mutation.reason || conflict || pendingFields || uneditable.length > 0 || rebase || (!modelsAvailable && needsModelRoutes) || (modelsAvailable && !modelSelectionsAvailable)) && <div className="agent-graph-notices">
      {!modelsAvailable && !modelsLoading && needsModelRoutes && <section className="agent-graph-notice" role="status">
        <p>{modelsError ? t("editor.modelCatalogError") : t("editor.modelRoutesMissing")}</p>
        {missingModels.length > 0 && <p><code>{[...new Set(missingModels)].join(", ")}</code></p>}
        <Button type="button" variant="outline" size="sm" onClick={retryModels}><RefreshCw />{t("graphs.tryAgain")}</Button>
      </section>}
      {modelsAvailable && !modelSelectionsAvailable && <p role="alert">{t("editor.modelSelectionsMissing")} <code>{[...new Set(missingModels)].join(", ")}</code></p>}
      {Boolean(mutation.reason) && !conflict && <section className="agent-graph-error">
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
        <div className="agent-graph-stage-bar">
          <h2 id={`${formId}-stage`}>{t("editor.stepStructure")}</h2>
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
              {!modelsAvailable && <p>{modelsLoading ? t("graphs.loading") : modelsError ? t("chat.modelUnavailable") : t("graphs.noModelRoutes")}</p>}
              {paletteMatches.length
                ? <ul className="agent-graph-palette-list">{paletteMatches.map(item => <li key={item.kind}>
                  <Button type="button" variant="ghost" disabled={item.kind === "agent" && !agentModelsAvailable} onClick={() => addBlock(item.kind)}>
                    <item.Glyph aria-hidden="true" /><span className="agent-graph-palette-name">{item.label}</span><span className="agent-graph-palette-use">{item.useCase}</span>
                  </Button></li>)}</ul>
                : <p role="status">{t("editor.paletteEmpty")}</p>}
            </PopoverContent>
          </Popover>
          <p className="agent-graph-stage-meta">{t("graphs.nodes", { count: definition.nodes.length })} · {t("graphs.entry")}: {entryLabel}</p>
          <div className="agent-graph-stage-views" role="group" aria-label={t("editor.stepStructure")}>
            <Button type="button" size="sm" variant="outline" aria-pressed={stageView === "transitions"} onClick={() => setStageView("transitions")}>{t("editor.transitions")}</Button>
            <Button type="button" size="sm" variant="outline" aria-pressed={stageView === "data"} onClick={() => setStageView("data")}>{t("graphs.visitData")}</Button>
          </div>
          <Button type="button" variant="ghost" size="sm" className="agent-graph-stage-open" aria-label={t("editor.openInspector")} title={t("editor.openInspector")}
            onClick={() => { setScope("block"); setPane("inspector"); requestFocus("block") }}><Settings2 aria-hidden="true" size={16} /><span>{t("editor.openInspector")}</span></Button>
        </div>
        <AgentGraphTopology nodes={stageNodes}
          edges={stageView === "transitions"
            ? definition.edges.map(edge => ({ id: edge.id, source: edge.source_node_id, target: edge.target_node_id, label: edge.on_outcome }))
            : definition.needs.map(need => ({
              id: `${need.source_node_id}:${need.node_id}`, source: need.source_node_id, target: need.node_id,
              label: need.artifact_ids.map(id => definition.artifact_outputs.find(output => output.id === id)?.name ?? id).join(", "),
            }))}
          entry={definition.entry_node_id} selected={current.id} onSelect={selectNode} workbench
          onTraverse={stageView === "transitions" ? ({ source, outcomes }) => { if (outcomes.length) openTransition(source, outcomes[0]) } : undefined}
          selectionDisabled={pendingFields || locked} />
        <details className="agent-graph-route-list">
          <summary>{t("editor.transitions")}</summary>
          <ul>{definition.edges.map(edge => {
            const source = definition.nodes.find(node => node.id === edge.source_node_id)
            const target = definition.nodes.find(node => node.id === edge.target_node_id)
            return <li key={edge.id}>
              <button type="button" disabled={pendingFields || locked || !source}
                onClick={() => openTransition(edge.source_node_id, edge.on_outcome)}>
                {source?.label ?? edge.source_node_id} · {edge.on_outcome} → {edge.target_node_id === null ? t("graphs.endRun") : target?.label ?? edge.target_node_id}
              </button>
            </li>
          })}</ul>
        </details>
      </section>
      <TabsPrimitive.Root asChild value={scope} onValueChange={value => { if (!pendingFields) setScope(value === "graph" ? "graph" : "block") }}>
      <aside className="agent-graph-inspector" aria-label={t("editor.inspector")}>
        <div className="agent-graph-inspector-bar">
          <Button type="button" variant="ghost" size="sm" className="agent-graph-inspector-back" aria-label={t("editor.backToStage")} title={t("editor.backToStage")} onClick={() => { setPane("stage"); requestFocus("stage") }}><ArrowLeft aria-hidden="true" /><span>{t("editor.backToStage")}</span></Button>
          <TabsPrimitive.List className="agent-graph-scopes" aria-label={t("editor.inspector")}>
            <TabsPrimitive.Trigger asChild value="block"><Button type="button" variant="ghost" size="sm">{t("editor.scopeBlock")}</Button></TabsPrimitive.Trigger>
            <TabsPrimitive.Trigger asChild value="graph" disabled={pendingFields}><Button type="button" variant="ghost" size="sm">{t("editor.scopeGraph")}</Button></TabsPrimitive.Trigger>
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
              title={removalBlocked ? t("editor.nodeKeepsLastEntry") : t("graphs.removeNodeDescription")}
              aria-describedby={removalBlocked ? `${formId}-removal` : undefined}
              disabled={pendingFields || locked || definition.nodes.length <= 1 || removalBlocked} onClick={removeBlock}><Trash2 /></Button>
          </div>
          {removalBlocked && <p className="ns-error" id={`${formId}-removal`} role="status">{t("editor.nodeKeepsLastEntry")}</p>}
          <TabsPrimitive.Root value={blockTab} onValueChange={value => { if (!pendingFields) setBlockTab(value === "transitions" ? "transitions" : value === "data" ? "data" : "settings") }} className="agent-graph-block-content">
          <TabsPrimitive.List className="agent-graph-block-tabs" aria-label={t("editor.stepPanel")}>
             <TabsPrimitive.Trigger asChild value="settings"><Button type="button" variant="ghost" size="sm">{t("editor.blockSettings")}</Button></TabsPrimitive.Trigger>
             <TabsPrimitive.Trigger asChild value="data" disabled={pendingFields}><Button type="button" variant="ghost" size="sm">{t("graphs.visitData")}</Button></TabsPrimitive.Trigger>
             <TabsPrimitive.Trigger asChild value="transitions" disabled={pendingFields}><Button type="button" variant="ghost" size="sm">{t("editor.transitions")}</Button></TabsPrimitive.Trigger>
          </TabsPrimitive.List>
          <TabsPrimitive.Content forceMount value="settings" hidden={blockTab !== "settings"} tabIndex={-1} data-editor-panel="settings" className="agent-graph-inspector-panel">
            <fieldset disabled={locked} className="agent-graph-fields">
              <legend className="visually-hidden">{t("editor.stepPanel")}</legend>
              <GraphNodeFields key={`${current.id}:${fieldRevision}`} node={current} nodes={definition.nodes} definition={definition} graphLimits={definition.limits} models={models} tools={tools} grants={grants} deliveryGrants={deliveryGrants} publications={publications} onChange={updateNode}
                onDefinitionChange={setDefinition} onPendingChange={(pending, id) => setPendingField(pending ? { id } : null)} />
            </fieldset>
          </TabsPrimitive.Content>
          <TabsPrimitive.Content forceMount value="data" hidden={blockTab !== "data"} tabIndex={-1} data-editor-panel="data" className="agent-graph-inspector-panel">
            <NodeDataPanel definition={definition} nodeId={current.id} onChange={setDefinition} disabled={locked || pendingFields} />
          </TabsPrimitive.Content>
          <TabsPrimitive.Content forceMount value="transitions" hidden={blockTab !== "transitions"} tabIndex={-1} id={`${formId}-transitions-panel`} data-editor-panel="transitions" className="agent-graph-inspector-panel">
            <NodeTransitionsPanel definition={definition} nodeId={current.id} onChange={setDefinition} disabled={locked || pendingFields} />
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
              <label className="agent-graph-check"><Checkbox checked={agentEntry && definition.allow_entry_override} disabled={!agentEntry} onChange={event => { if (agentEntry) setDefinition({ ...definition, allow_entry_override: event.target.checked }) }} />{t("graphs.allowOverride")}</label>
              <label className="agent-graph-check"><Checkbox checked={definition.require_youtrack_issue} onChange={event => setDefinition({ ...definition, require_youtrack_issue: event.target.checked })} />{t("graphs.requireYouTrackIssue")}</label>
              {!agentEntry && <p className="ns-muted">{t("graphs.onlyAgentOverride")}</p>}
              <p className="ns-muted">{t("graphs.executionDescription")}</p>
            </fieldset>
          </section>
          <section className="agent-graph-panel">
            <div className="agent-graph-panel-head"><h3>{t("parameters.title")}</h3><GraphPlanButton definition={definition} disabled={locked || pendingFields} /></div>
            <GraphParametersPanel definition={definition} onChange={setDefinition} disabled={locked || pendingFields} />
          </section>
          <section className="agent-graph-panel">
            <h3 id={`${formId}-inputs`} tabIndex={-1}>{t("graphFields.inputs")}</h3>
            {eventsLoading && <p role="status">{t("graphs.loading")}</p>}
            {eventsUnavailable && <div role="alert"><p>{t("graphInputs.kindEvent")}: {t("settings.endpointUnavailable")}</p><Button type="button" variant="outline" size="sm" onClick={retryEvents}><RefreshCw />{t("graphs.tryAgain")}</Button></div>}
            <GraphInputsPanel definition={definition} onChange={setDefinition} disabled={locked || pendingFields} connections={grants} eventChoices={eventChoices} eventsLoading={eventsLoading} eventsUnavailable={eventsUnavailable} retryEvents={retryEvents} />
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
    <Dialog open={template !== null} onOpenChange={open => { if (!open) setTemplate(null) }}><DialogContent closeLabel={t("common.close")}
      onCloseAutoFocus={event => { event.preventDefault(); templateOpener.current?.focus({ preventScroll: true }) }}>
      <DialogHeader><DialogTitle>{t("editor.replaceTemplate")}</DialogTitle><DialogDescription>{t("graphs.discardDescription")}</DialogDescription></DialogHeader>
      <DialogFooter><Button variant="outline" onClick={() => setTemplate(null)}>{t("graphs.keepEditing")}</Button><Button variant="destructive" onClick={() => { if (template) useTemplate(template) }}>{t("editor.useTemplate")}</Button></DialogFooter>
    </DialogContent></Dialog>
    <Dialog open={discardAction !== null} onOpenChange={open => { if (!open && !mutation.busy) setDiscardAction(null) }}><DialogContent closeLabel={t("common.close")}
      onCloseAutoFocus={event => { event.preventDefault(); if (dialogOpener.current?.isConnected) dialogOpener.current.focus({ preventScroll: true }) }}>
      <DialogHeader><DialogTitle>{t("graphs.discardTitle")}</DialogTitle><DialogDescription>{t("graphs.discardDescription")}</DialogDescription></DialogHeader>
      <DialogFooter><Button variant="outline" disabled={mutation.busy} onClick={() => setDiscardAction(null)}>{t("graphs.keepEditing")}</Button><Button variant="destructive" disabled={mutation.busy} onClick={() => { if (discardAction === "leave") { clearGraphEditorDraft(definition.id); onBack() } else reload() }}>{discardAction === "leave" ? t("graphs.discardLeave") : t("graphs.discardReload")}</Button></DialogFooter>
    </DialogContent></Dialog>
  </div>
}
