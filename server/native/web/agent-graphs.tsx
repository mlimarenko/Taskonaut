import React, { useEffect, useId, useRef, useState } from "react"
import { AlertTriangle, ArrowLeft, Check, Copy, Download, FileInput, Pencil, Plus, RefreshCw, RotateCcw, Save, Settings2, Star, Trash2, Upload, X } from "lucide-react"
import { Tabs as TabsPrimitive } from "radix-ui"
import { Label } from "@/components/ui/label"
import { Button, Checkbox, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Input, TableCell, TableRow, Textarea, TextField } from "@/components/ui"
import { Card } from "@/components/ui/card"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { GraphLoadNotice, useGraphRetry, useMcpCatalogs } from "./agent-graph-retry"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import {
  createAgentGraph, getAgentGraphDraft, getDefaultAgentGraph, listAgentGraphDrafts, listAgentGraphTools,
  listAgentGraphRevisions, listAgentGraphUsers, listConnections, listModelCatalog, listProductAutomations, listPublishedAgentGraphs, publishAgentGraph, retireAgentGraph, saveAgentGraphDraft, setDefaultAgentGraph, validateAgentGraph,
  type AgentGraphDefinitionOutput, type AgentNodeOutput, type ConnectionView, type GraphAccess, type GraphDraft, type GraphLimitsOutput,
  type GraphPublication, type GraphCatalogPublication, type GraphRevisionSummary, type ModelDescriptor, type GraphUser, type GraphValidation,
} from "./generated/api"
import { diffAgentGraphs, type GraphDiff } from "./agent-graph-diff"
import { AgentGraphTopology, graphNodeGlyphs, type TopologyTransition } from "./agent-graph-topology"
import { useMutation, useResource } from "./settings-state"
import { ProductListEmpty, ProductListSearch, ProductRecordTable, ProductStatus, RefreshButton, useListSearch } from "./product-list"
import { useI18n, formatNumber, formatDate } from "./i18n"
import { ApiError, readJson, sendJson } from "./api"
import { DecisionChoices } from "./agent-graph-decision"
import { GraphTaskPreview } from "./agent-graph-task-preview"
import { GraphNodeFields } from "./agent-graph-fields"
import { usePendingFieldReport } from "./agent-graph-pending-fields"
import { GraphConnectorRetry, retainUsedRetryOverrides } from "./agent-graph-connector-retry"
import { GraphNumberField } from "./graph-number-field"
import { GraphStepSettings } from "./agent-graph-step-settings"
import { NodeDataPanel, NodeTransitionsPanel } from "./agent-graph-node-wiring"
import { connectGraphOutcome, linkErrorKeys, maxGraphEdges, newGraphEdgeId, outcomeTransitionState, unconfiguredNodeOutcomes } from "./agent-graph-node-wiring-model"
import { useGraphHistory } from "./agent-graph-history"
import { GraphBlockPalette } from "./agent-graph-palette"
import { GraphPlanButton } from "./agent-graph-plan"
import { GraphInputsPanel } from "./agent-graph-inputs"
import { GraphParametersPanel } from "./agent-graph-parameters"
import type { GraphEventChoices } from "./agent-graph-inputs-model"
import { ResultContractFields } from "./agent-graph-result-fields"
import { createGraphNode, graphIdentifierPattern, nodeKindLabelKeys, supportedGraphNodeKinds } from "./agent-graph-fields-model"
import {
  blankWaitReasonNodeId, copyGraphDraft, describeNodeRemoval, exclusiveBindingFieldId, invalidExclusiveBinding, nodeRemovalBlock, rebaseGraph, removeGraphNode, resolveValidationDisplay,
  templateDraft, uneditableNumberPaths, waitReasonFieldId, withEmbeddedDeliveryTarget, type ValidationRecord,
} from "./agent-graph-editor-state"
import { clearGraphEditorDraft, readGraphEditorDraft, writeGraphEditorDraft } from "./agent-graph-editor-draft"
import { agentModelOptions, defaultAgentModel, supportsStep } from "./model-selection"
import { downloadGraphDocument, readGraphPublication } from "./agent-graph-portable-data"
import { WorkflowErrors } from "./workflow-errors"
import { GraphVisibilityFields } from "./agent-graph-lifecycle"
import { GraphAccessPanel, graphUserLabel } from "./agent-graph-access"
import { GraphExecutionStages } from "./agent-graph-execution"
import { graphLibraryFilters, graphMatchesFilter, graphVisibilityKey, type GraphLibraryFilter } from "./agent-graph-access-model"
import { GraphExportDialog, GraphImportDialog } from "./agent-graph-portable"
import { PROCESS_STARTER_TEMPLATES, duplicateGraphNode, type ProcessStarterTemplate } from "./agent-graph-templates"
import { SubworkflowSummary, SubworkflowViewer } from "./agent-graph-subworkflow"
import "./agent-graph-node-wiring.css"
import "./agent-graphs.css"
import "./product-automations.css"

type Tool = AgentNodeOutput["tools"][number]
const graphLimits: GraphLimitsOutput = { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 }
function emptyGraph(model: string): AgentGraphDefinitionOutput {
  const first = createGraphNode(model ? "agent" : "condition", "entry", model)
  return { id: "", name: "", entry_node_id: first.id, nodes: [first],
    edges: first.outcomes.map(on_outcome => ({ id: newGraphEdgeId(), source_node_id: first.id, on_outcome, target_node_id: null })),
    limits: { ...graphLimits }, allow_entry_override: false, require_youtrack_issue: false, result_contract: null, system_policy: "native-v1",
    entries: [], artifact_outputs: [], needs: [], parameters: [], starters: [], internal: false, retired: false }
}

function GraphRouteHeading({ title, headingRef }: {
  title: string; headingRef?: React.RefObject<HTMLHeadingElement | null>
}) {
  useEffect(() => { headingRef?.current?.focus({ preventScroll: true }) }, [headingRef])
  return <h1 ref={headingRef} tabIndex={-1}>{title}</h1>
}

type GraphRebase = ReturnType<typeof rebaseGraph> & { latest: GraphDraft }

function GraphRebaseReview({ rebase, busy, onApply, onCancel }: {
  rebase: GraphRebase; busy: boolean; onApply: () => void; onCancel: () => void
}) {
  const { t } = useI18n()
  const heading = useRef<HTMLHeadingElement>(null)
  const titleId = useId()
  useEffect(() => { heading.current?.focus() }, [])
  const version = formatNumber(rebase.latest.version)
  const hasConflicts = rebase.conflicts.length > 0
  function valueText(value: unknown) {
    if (value === undefined) return t("editor.rebaseMissingValue")
    if (value === "") return t("editor.rebaseEmptyText")
    if (uneditableNumberPaths(value).length) return t("editor.rebaseInexactValue")
    return typeof value === "string" && value.trim() ? value : JSON.stringify(value, null, 2)
  }
  return <section className="agent-graph-notice agent-graph-rebase" aria-labelledby={titleId}>
    <h3 id={titleId} ref={heading} tabIndex={-1}>{t("editor.rebaseTitle", { version })}</h3>
    <p>{t("editor.rebaseHelp")}</p>
    {hasConflicts && <>
      <ul className="agent-graph-rebase-conflicts">
        {rebase.conflicts.map(({ path, saved, local }) => <li key={path}>
          <code>{path}</code>
          <dl className="agent-graph-rebase-values">
            <div><dt>{t("editor.rebaseSavedValue")}</dt><dd>{valueText(saved)}</dd></div>
            <div><dt>{t("editor.rebaseLocalValue")}</dt><dd>{valueText(local)}</dd></div>
          </dl>
        </li>)}
      </ul>
      <p>{t("editor.overlapping")}</p>
    </>}
    <div className="agent-graph-inline-actions">
      <Button type="button" variant="outline" disabled={busy} onClick={onApply}>{t(hasConflicts ? "editor.keepMyConflicts" : "editor.applyRebase")}</Button>
      <Button type="button" variant="ghost" onClick={onCancel}>{t("editor.cancel")}</Button>
    </div>
  </section>
}

type NodeKind = (typeof supportedGraphNodeKinds)[number]
type BlockTab = "settings" | "data" | "transitions"
type InspectorScope = "block" | "graph"
type EditorPane = "stage" | "inspector"

type EditorFocus = "block" | "stage" | { field: string } | { edge: string } | { node: string }
type PendingLink = { source: string; target: string; outcomes: readonly string[]; withBlock?: AgentGraphDefinitionOutput }

const workbenchCompact = "(max-width: 1023px)"

type GraphLibraryRow = {
  id: string
  name: string
  definition: AgentGraphDefinitionOutput
  nodeCount: number | undefined
  publishedRevision: number | null
  publication?: GraphCatalogPublication
  version: number | null
  isDefault: boolean
  access: GraphAccess | null
  available: boolean
  visibility: GraphAccess["visibility"] | null
  ownerId: string | null
  lastEditorId: string | null
  internal: boolean
  retired: boolean
}

/** The workbench keeps the stage and the inspector in one tree, swapping them below the breakpoint. */
function useCompact(breakpoint: string) {
  const subscribe = React.useCallback((onChange: () => void) => {
    const query = window.matchMedia(breakpoint)
    query.addEventListener("change", onChange)
    return () => query.removeEventListener("change", onChange)
  }, [breakpoint])
  return React.useSyncExternalStore(subscribe, () => window.matchMedia(breakpoint).matches, () => false)
}

export function AgentGraphsPage({ graphId, revision, navigate, headingRef, productMode = "standalone", userId, role }: {
  graphId?: string; revision?: string; navigate: (page: string) => void; headingRef?: React.RefObject<HTMLHeadingElement | null>; productMode?: "standalone" | "existing"
  userId: string; role: string
}) {
  const { t } = useI18n()
  const catalog = useResource("agent-graph-catalog", async signal => {
    const connectionQuery = role === "admin" ? { shared: true, agent_catalog: true } : { shared: true }
    const [drafts, tools, publications, grants, deliveryGrants, selected] = await Promise.all([
      listAgentGraphDrafts({ signal }), listAgentGraphTools({ signal }),
      listPublishedAgentGraphs({ signal }),
      listConnections({ query: connectionQuery, signal }),
      listConnections({ signal }), getDefaultAgentGraph({ signal }),
    ])
    return { drafts: drafts.data, tools: tools.data, publications: publications.data, grants: grants.data, deliveryGrants: deliveryGrants.data, selected: selected.data.graph }
  })
  const models = useResource("agent-graph-model-catalog", signal => listModelCatalog({ signal }).then(result => result.data))
  const members = useResource("agent-graph-members", signal => listAgentGraphUsers({ signal }).then(result => result.data))
  const directDraft = useResource(graphId && graphId !== "+new" && revision === undefined ? `graph-draft:${graphId}` : null,
    signal => getAgentGraphDraft({ path: { graph_id: graphId! }, signal }).then(result => result.data))
  const parsedRevision = revision !== undefined && /^[1-9]\d*$/.test(revision) ? Number(revision) : NaN
  const directPublication = useResource(graphId && Number.isSafeInteger(parsedRevision) ? `graph-publication:${graphId}:${parsedRevision}` : null,
    signal => readGraphPublication({ id: graphId!, revision: parsedRevision }, signal))
  const revisionHistory = useResource(graphId && Number.isSafeInteger(parsedRevision) ? `graph-revisions:${graphId}` : null,
    signal => listAgentGraphRevisions({ path: { graph_id: graphId! }, signal }).then(result => result.data))
  const events = useResource(productMode === "existing" ? "agent-graph-event-choices" : null,
    signal => listProductAutomations({ query: { limit: 1, offset: 0, instance_events: true }, signal }).then(result => result.data.event_choices))
  const startedNew = useRef(false)
  const search = useListSearch()
  const [libraryFilter, setLibraryFilter] = useState<GraphLibraryFilter>("available")
  const [pendingDelete, setPendingDelete] = useState<GraphLibraryRow | null>(null)
  const [pendingDefault, setPendingDefault] = useState<string | null>(null)
  const defaultOpener = useRef<HTMLButtonElement>(null)
  const mutation = useMutation()
  const catalogRetry = useGraphRetry(Boolean(catalog.error), catalog.loading, catalog.refresh, graphId ? headingRef : search.input)
  if (catalogRetry) {
    const title = catalog.loading ? t("graphs.loading") : t("graphs.cannotLoad")
    return <div className="ns-empty" role={catalog.loading ? "status" : "alert"}>
      {graphId ? <GraphRouteHeading title={title} headingRef={headingRef} /> : <h2>{title}</h2>}
      {catalog.error && <p>{catalog.error}</p>}{catalogRetry}
    </div>
  }
  if (!catalog.data) return <p role="status">{t("graphs.loading")}</p>
  const data = catalog.data
  if (graphId && revision !== undefined) {
    const publication = directPublication.data
    const hasDraft = data.drafts.some(item => item.definition.id === graphId)
    if (directPublication.loading) return <p role="status">{t("graphs.loading")}</p>
    if (!publication) return <div className="ns-empty" role="alert">
      <GraphRouteHeading title={t("graphs.revisionUnavailableTitle")} headingRef={headingRef} />
      <p>{t("graphs.revisionUnavailableDescription", { id: graphId, number: revision })}</p>
      <div className="agent-graph-inline-actions">
        <Button variant="outline" onClick={() => navigate("agent-graphs")}>{t("graphs.backToGraphs")}</Button>
        {hasDraft && <Button onClick={() => navigate(`agent-graphs/${graphId}`)}><Pencil />{t("graphs.editDraft")}</Button>}
      </div>
    </div>
    const matchedDraft = directDraft.data ?? data.drafts.find(item => item.definition.id === graphId)
    const siblings = [publication]
    return <PublishedRevisionView key={`${graphId}:${publication.graph.revision}`}
      publication={publication} siblings={siblings} revisions={revisionHistory.data ?? []}
      draft={matchedDraft} models={models.data ?? []} grants={data.grants}
      hasDraft={hasDraft} headingRef={headingRef}
      onOpenRevision={rev => navigate(`agent-graphs/${graphId}/revisions/${rev}`)}
      onEditDraft={() => navigate(`agent-graphs/${graphId}`)}
      onRestored={(published, newRevision) => {
        catalog.refresh()
        if (published && newRevision) {
          revisionHistory.refresh()
          navigate(`agent-graphs/${graphId}/revisions/${newRevision}`)
        } else {
          navigate(`agent-graphs/${graphId}`)
        }
      }}
      onBack={() => navigate("agent-graphs")} />
  }
  if (graphId) {
    const isNew = graphId === "+new"
    if (isNew && !startedNew.current && models.loading) return <p role="status">{t("nav.loading")}</p>
    if (isNew) startedNew.current = true
    const draft = directDraft.data ?? data.drafts.find(item => item.definition.id === graphId)
    if (!isNew && !draft && directDraft.loading) return <p role="status">{t("graphs.loading")}</p>
    if (!isNew && !draft) return <div className="ns-empty">
      <GraphRouteHeading title={t("graphs.notFound")} headingRef={headingRef} />
      <Button variant="outline" onClick={() => navigate("agent-graphs")}>{t("graphs.backToGraphs")}</Button>
    </div>
    return <GraphEditor key={graphId} initial={draft} models={models.data ?? []} modelsLoading={models.loading} modelsError={Boolean(models.error)} retryModels={models.refresh}
      eventChoices={events.data ?? {}} eventsLoading={productMode === "existing" && events.loading} eventsUnavailable={productMode === "existing" && Boolean(events.error)} retryEvents={events.refresh}
      tools={data.tools} grants={data.grants} deliveryGrants={data.deliveryGrants} headingRef={headingRef}
      publications={data.publications}
      isDefault={data.selected?.id === graphId}
      userId={userId} role={role}
      users={members.data ?? []} usersLoading={members.loading} usersError={members.error} retryUsers={members.refresh}
      onSaved={id => { catalog.refresh(); directDraft.refresh(); if (isNew) navigate(`agent-graphs/${id}`) }}
      onViewRevision={(id, rev) => navigate(`agent-graphs/${id}/revisions/${rev}`)}
      onBack={() => navigate("agent-graphs")} />
  }
  const query = search.value.trim().toLocaleLowerCase()
  const currentPublications = new Map<string, GraphCatalogPublication>()
  for (const item of data.publications) {
    const previous = currentPublications.get(item.graph.id)
    if (!previous || item.graph.revision > previous.graph.revision) currentPublications.set(item.graph.id, item)
  }
  const allRows: GraphLibraryRow[] = data.drafts.map(item => {
    const id = item.definition.id
    const current = currentPublications.get(id)
    const publication = current && item.published_revision != null && current.graph.revision === item.published_revision ? current : undefined
    const definition = publication?.definition ?? item.definition
    return {
      id, name: definition.name || id, definition,
      nodeCount: definition.nodes.length,
      publishedRevision: item.published_revision,
      publication, version: item.version,
      isDefault: data.selected?.id === id && item.published_revision != null,
      access: item.access,
      available: Boolean(publication),
      visibility: publication?.visibility ?? item.access.visibility,
      ownerId: publication?.owner_id ?? item.access.owner_id,
      lastEditorId: publication?.last_editor_id ?? item.access.last_editor_id,
      internal: definition.internal,
      retired: definition.retired,
    }
  })
  const draftIds = new Set(allRows.map(row => row.id))
  for (const publication of currentPublications.values()) {
    const id = publication.graph.id
    if (draftIds.has(id)) continue
    const definition = publication.definition
    allRows.push({
      id, name: definition.name || id, definition,
      nodeCount: definition.nodes.length,
      publishedRevision: publication.graph.revision,
      publication, version: null,
      isDefault: data.selected?.id === id,
      access: null, available: true,
      visibility: publication.visibility, ownerId: publication.owner_id, lastEditorId: publication.last_editor_id,
      internal: false, retired: false,
    })
  }
  const filters = graphLibraryFilters(role === "admin")
  const filterCount = (filter: GraphLibraryFilter) => allRows.filter(row => graphMatchesFilter(row, filter, userId)).length
  const filtered = allRows.filter(row => {
    if (!`${row.name} ${row.id}`.toLocaleLowerCase().includes(query)) return false
    return graphMatchesFilter(row, libraryFilter, userId)
  })
  const rows = [...filtered].sort((left, right) =>
    Number(right.isDefault) - Number(left.isDefault)
    || Number(right.publishedRevision != null) - Number(left.publishedRevision != null)
    || left.name.localeCompare(right.name))
  const pendingDefaultRow = pendingDefault ? allRows.find(row => row.id === pendingDefault) : undefined
  const currentDefaultPublication = data.selected ? currentPublications.get(data.selected.id) : undefined
  const pendingDefaultPublication = pendingDefaultRow?.publication
  const currentDefaultName = currentDefaultPublication?.definition.name || data.selected?.id || t("graphs.changeDefaultNone")
  const pendingDefaultRevision = pendingDefaultPublication?.graph.revision
  const defaultUnavailable = pendingDefault !== null && !pendingDefaultPublication
  const defaultNotShared = pendingDefaultRow?.visibility != null && pendingDefaultRow.visibility !== "shared"
  const superseded = mutation.reason instanceof ApiError && (
    (mutation.reason.status === 422 && mutation.reason.details === "Select the current published graph revision.") ||
    (mutation.reason.status === 409 && mutation.reason.details === "Select the current published revision.")
  )
  const defaultDialogDescription = defaultNotShared
    ? t("graphs.sharedDefaultRequired")
    : pendingDefaultPublication && pendingDefaultRevision != null
      ? t("graphs.changeDefaultDescription", {
        name: pendingDefaultPublication.definition.name || pendingDefaultPublication.graph.id,
        revision: formatNumber(pendingDefaultRevision), current: currentDefaultName,
      })
      : t("graphs.changeDefaultUnavailable")
  const focusAfterDefault = () => {
    const opener = defaultOpener.current
    if (opener?.isConnected && !opener.disabled && opener.getClientRects().length > 0) opener.focus({ preventScroll: true })
    else search.input.current?.focus()
  }
  const closeDefault = () => {
    setPendingDefault(null)
    mutation.reset()
  }

  const openNewDraft = (id: string) => { catalog.refresh(); navigate(`agent-graphs/${id}`) }
  const copyRow = (row: GraphLibraryRow) => {
    let created = ""
    void mutation.run(async () => {
      const definition = copyGraphDraft(row.definition, t("graphs.copySuffix"))
      const draft = (await createAgentGraph({ body: { expected_version: 0, definition } })).data
      created = draft.definition.id
    }, () => openNewDraft(created))
  }
  const publishRow = (row: GraphLibraryRow) => {
    const version = row.version
    if (row.retired || row.publishedRevision != null || version == null || !row.access?.can_manage) return
    void mutation.run(
      () => publishAgentGraph({ path: { graph_id: row.id }, body: { expected_version: version } }),
      () => { catalog.refresh() },
    )
  }
  const deleteRow = () => {
    if (!pendingDelete?.access?.can_manage) return
    const row = pendingDelete
    void mutation.run(
      () => retireAgentGraph({ path: { graph_id: row.id } }),
      () => { setPendingDelete(null); catalog.refresh() },
    )
  }
  const requestDefault = (row: GraphLibraryRow, opener: HTMLButtonElement) => {
    if (!row.publication || row.visibility !== "shared" || mutation.busy || catalog.loading) return
    defaultOpener.current = opener
    mutation.reset()
    setPendingDefault(row.id)
  }
  const confirmDefault = () => {
    if (catalog.loading || !pendingDefaultPublication || pendingDefaultRow?.isDefault || defaultNotShared) return
    const publication = pendingDefaultPublication
    void mutation.run(
      async () => {
        try {
          await setDefaultAgentGraph({ body: { ...publication.graph, latest: true } })
        } catch (error) {
          catalog.refresh()
          throw error
        }
      },
      () => { defaultOpener.current = null; closeDefault(); catalog.refresh() },
    )
  }
  const filterLabel = (value: GraphLibraryFilter) => value === "all" ? t("graphs.filterAll")
    : value === "available" ? t("graphs.filterAvailable")
      : value === "mine" ? t("graphs.filterMine")
        : value === "shared" ? t("graphs.filterShared")
          : value === "internal" ? t("graphs.filterInternal") : t("graphs.filterArchived")
  const emptyTitle = query ? t("graphs.noMatches")
    : libraryFilter === "available" ? t("graphs.noAvailable")
      : libraryFilter === "mine" ? t("graphs.noMine")
        : libraryFilter === "shared" ? t("graphs.noShared")
          : libraryFilter === "internal" ? t("graphs.noInternal")
            : libraryFilter === "archived" ? t("graphs.noArchived") : t("graphs.noGraphs")
  const emptyDescription = query ? t("graphs.trySearch")
    : libraryFilter === "available" ? t("graphs.noAvailableDescription")
      : libraryFilter === "mine" ? t("graphs.noMineDescription")
        : libraryFilter === "shared" ? t("graphs.noSharedDescription")
          : libraryFilter === "internal" ? t("graphs.noInternalDescription")
            : libraryFilter === "archived" ? t("graphs.noArchivedDescription") : t("graphs.createDescription")
  return <div className="agent-graphs-page agent-graph-library">
    <div className="ns-toolbar agent-graphs-toolbar">
      <ProductListSearch search={search} label={t("graphs.searchGraphs")} placeholder={t("graphs.searchPlaceholder")} />
      <div className="agent-graphs-filters" role="group" aria-label={t("shell.processes")}>
        {filters.map(value => <Button key={value} type="button" variant="ghost" size="sm" aria-pressed={libraryFilter === value} onClick={() => setLibraryFilter(value)}>
          {filterLabel(value)}<span className="agent-graphs-filter-count">{formatNumber(filterCount(value))}</span>
        </Button>)}
      </div>
      <div className="agent-graphs-toolbar-actions">
        <RefreshButton size="icon-sm" aria-label={t("graphs.refresh")} title={t("graphs.refresh")} onClick={catalog.refresh} loading={catalog.loading} />
        <Button onClick={() => navigate("agent-graphs/+new")}><Plus />{t("graphs.create")}</Button>
        <GraphExportDialog rows={allRows.map(row => ({
          id: row.id, name: row.name, publishedRevision: row.publishedRevision,
          internal: row.internal, retired: row.retired, editable: row.access?.can_edit === true,
        }))} admin={role === "admin"} trigger={<Button variant="outline"><Download />{t("graphs.exportShort")}</Button>} />
        <GraphImportDialog drafts={data.drafts} onImported={(draft, asCopy) => {
          if (draft && asCopy) openNewDraft(draft.definition.id)
          else catalog.refresh()
        }} trigger={<Button variant="outline"><FileInput />{t("graphs.importShort")}</Button>} />
      </div>
    </div>
    {mutation.error && pendingDefault === null && pendingDelete === null && <p role="alert" className="error">{mutation.error}</p>}
    {rows.length ? <ProductRecordTable label={t("shell.processes")} className="ns-table agent-graph-table" headings={[t("graphs.tableProcess"), t("graphs.tableAccess"), t("graphs.tableStatus"), t("graphs.tableComposition"), t("graphs.tableActions")]}>
      {rows.map(row => {
        const rowHref = row.publishedRevision != null
          ? `#settings/agent-graphs/${row.id}/revisions/${row.publishedRevision}`
          : `#settings/agent-graphs/${row.id}`
        const editable = row.access?.can_edit === true
        const defaultRevision = row.isDefault && data.selected?.revision ? data.selected.revision : null
        const ownerName = graphUserLabel(members.data ?? [], row.ownerId, t("graphs.ownerUnknown"))
        const editorName = row.lastEditorId ? graphUserLabel(members.data ?? [], row.lastEditorId, t("graphs.ownerUnavailable")) : null
        const sharedDefault = row.visibility === "shared" && row.publication != null
        return <TableRow key={row.id} data-default={row.isDefault ? "true" : undefined}>
          <TableCell className="agent-graph-cell-name">
            {editable ? <a className="agent-graph-table-link" href={rowHref}>{row.name}</a> : <strong>{row.name}</strong>}
            {!editable && <small className="agent-graph-available-note">{t("graphs.availableToRun")}</small>}
          </TableCell>
          <TableCell className="agent-graph-cell-access">
            <span className="agent-graph-access-label">{row.visibility ? t(graphVisibilityKey(row.visibility)) : t("graphs.visibilityShared")}</span>
            <small>{row.ownerId ? t("graphs.ownerNamed", { name: ownerName }) : t("graphs.sharedWithYou")}</small>
            {editorName && <small>{t("graphs.lastEditorNamed", { name: editorName })}</small>}
          </TableCell>
          <TableCell className="agent-graph-cell-status">
            <div className="agent-graph-status-stack">
              <ProductStatus value={row.publishedRevision != null ? { tone: "success", label: t("graphs.statusPublished") } : { tone: "neutral", label: t("graphs.statusDraft") }} />
              {row.isDefault && <span className="ns-badge agent-graph-default-badge">{t("graphs.optionDefault")}</span>}
              {row.internal && <span className="ns-badge">{t("graphs.internalBadge")}</span>}
              {row.retired && <span className="ns-badge">{t("graphs.retiredBadge")}</span>}
              {row.definition.executor && <span className="ns-badge">{t("graphs.executorBadge")}</span>}
            </div>
          </TableCell>
          <TableCell className="agent-graph-cell-composition">
            <span className="agent-graph-composition">{row.nodeCount === undefined ? t("graphs.currentRevisionUnavailable") : t("graphs.nodes", { count: row.nodeCount })}</span>
            <small>{row.publishedRevision != null ? t("graphs.revision", { number: formatNumber(row.publishedRevision) }) : row.version != null ? t("graphs.draftNumber", { number: formatNumber(row.version) }) : t("graphs.notPublished")}{defaultRevision && defaultRevision !== row.publishedRevision ? <> · {t("graphs.revision", { number: formatNumber(defaultRevision) })}</> : null}</small>
          </TableCell>
          <TableCell className="agent-graph-cell-actions">
            <div className="agent-graph-row-actions">
              <Button variant="ghost" size="icon-sm" aria-label={t("graphs.copyProcess")} title={t("graphs.copyProcess")} disabled={mutation.busy} onClick={() => copyRow(row)}><Copy /></Button>
              {row.access?.can_manage && !row.retired && row.publishedRevision == null && <Button variant="ghost" size="icon-sm" className="agent-graph-publish-action" aria-label={t("graphs.publishDraft")} title={t("graphs.publishDraft")} disabled={mutation.busy} onClick={() => publishRow(row)}><Upload /></Button>}
              {role === "admin" && row.publishedRevision != null && <Button variant="ghost" size="icon-sm" aria-label={row.isDefault ? t("graphs.optionDefault") : t("graphs.makeDefault")} title={!sharedDefault ? t("graphs.sharedDefaultRequired") : row.isDefault ? t("graphs.optionDefault") : t("graphs.makeDefault")} aria-pressed={row.isDefault} disabled={mutation.busy || catalog.loading || row.isDefault || !row.publication || !sharedDefault} onClick={event => requestDefault(row, event.currentTarget)}><Star size={16} fill={row.isDefault ? "currentColor" : "none"} /></Button>}
              {editable && <Button variant="ghost" size="sm" className="agent-graph-edit-action" aria-label={row.publishedRevision != null ? t("graphs.editDraft") : t("graphs.edit")} title={row.publishedRevision != null ? t("graphs.editDraft") : t("graphs.edit")} onClick={() => navigate(`agent-graphs/${row.id}`)}><Pencil /><span className="agent-graph-action-label">{row.publishedRevision != null ? t("graphs.editDraft") : t("graphs.edit")}</span></Button>}
              {row.access?.can_manage && <Button variant="ghost" size="icon-sm" aria-label={t("editor.retire")} title={t("editor.retire")} disabled={mutation.busy} onClick={() => setPendingDelete(row)}><Trash2 /></Button>}
            </div>
          </TableCell>
        </TableRow>
      })}
    </ProductRecordTable> : <ProductListEmpty kind={query ? "filter" : "records"}
      title={emptyTitle}
      description={emptyDescription} />}
    <Dialog open={pendingDelete !== null} onOpenChange={open => { if (!open && !mutation.busy) { setPendingDelete(null); mutation.reset() } }}>
      <DialogContent closeLabel={t("common.close")}
        onCloseAutoFocus={event => { event.preventDefault(); search.input.current?.focus({ preventScroll: true }) }}>
        <DialogHeader>
          <DialogTitle>{t("editor.retireConfirm")}</DialogTitle>
          <DialogDescription>{t("editor.retireDescription")}</DialogDescription>
        </DialogHeader>
        {mutation.error && <p role="alert" className="error">{mutation.error}</p>}
        <DialogFooter>
          <Button variant="outline" disabled={mutation.busy} onClick={() => { setPendingDelete(null); mutation.reset() }}>{t("editor.cancel")}</Button>
          <Button variant="destructive" disabled={mutation.busy} onClick={deleteRow}>{t("editor.retire")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
    <Dialog open={pendingDefault !== null} onOpenChange={open => { if (!open && !mutation.busy) closeDefault() }}>
      <DialogContent closeLabel={t("common.close")}
        onCloseAutoFocus={event => {
          event.preventDefault()
          focusAfterDefault()
        }}>
        <DialogHeader>
          <DialogTitle>{t("graphs.changeDefaultTitle")}</DialogTitle>
          <DialogDescription>{defaultDialogDescription}</DialogDescription>
        </DialogHeader>
        {!defaultUnavailable && !defaultNotShared && mutation.error && <p role="alert" className="error">
          {catalog.loading ? t("graphs.loading") : superseded ? t("graphs.defaultSuperseded") : mutation.error}
        </p>}
        <DialogFooter>
          {defaultUnavailable || defaultNotShared
            ? <Button variant="outline" onClick={closeDefault}>{t("graphs.backToGraphs")}</Button>
            : <>
              <Button variant="outline" disabled={mutation.busy} onClick={closeDefault}>{t("editor.cancel")}</Button>
              <Button disabled={mutation.busy || catalog.loading || pendingDefaultRow?.isDefault} onClick={confirmDefault}>{t("graphs.makeDefault")}</Button>
            </>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </div>
}

type EditorAction = "save" | "publish" | "retire" | "validate" | "load" | "export"

function GraphEditor({ initial, models, modelsLoading, modelsError, retryModels, eventChoices, eventsLoading, eventsUnavailable, retryEvents, tools, grants, deliveryGrants, publications, headingRef, isDefault, userId, role, users, usersLoading, usersError, retryUsers, onSaved, onViewRevision, onBack }: {
  initial?: GraphDraft; models: ModelDescriptor[]; tools: Tool[]; grants: ConnectionView[]; deliveryGrants: ConnectionView[]; publications: GraphPublication[]
  modelsLoading: boolean; modelsError: boolean; retryModels: () => void
  eventChoices: GraphEventChoices; eventsLoading: boolean; eventsUnavailable: boolean; retryEvents: () => void
  headingRef?: React.RefObject<HTMLHeadingElement | null>; isDefault: boolean; onSaved: (id: string) => void; onViewRevision: (id: string, revision: number) => void; onBack: () => void
  userId: string; role: string; users: GraphUser[]; usersLoading: boolean; usersError: string; retryUsers: () => void
}) {
  const { t, locale } = useI18n()
  const [openChild, setOpenChild] = useState<Extract<AgentGraphDefinitionOutput["nodes"][number], { kind: "subworkflow" }> | null>(null)
  const catalogs = useMcpCatalogs(grants)
  // A settings route change remounts this editor; keep the authored draft so
  // returning to the graph restores the same work instead of the saved revision.
  const restored = initial ? readGraphEditorDraft(initial.definition.id, initial.version) : null
  const [definition, setDraft] = useState<AgentGraphDefinitionOutput>(() => restored ? structuredClone(restored.definition) : initial ? structuredClone(initial.definition) : emptyGraph(defaultAgentModel(models)))
  const setDefinition = React.useCallback((next: React.SetStateAction<AgentGraphDefinitionOutput>) => {
    setDraft(previous => retainUsedRetryOverrides(typeof next === "function" ? next(previous) : next))
  }, [])
  const [version, setVersion] = useState(restored?.version ?? initial?.version ?? 0)
  const [access, setAccess] = useState<GraphAccess>(() => initial?.access ?? {
    owner_id: userId, last_editor_id: null,
    visibility: role === "admin" ? "shared" : "private",
    viewer_ids: [], editor_ids: [], can_edit: true, can_manage: true,
  })
  const revisions = useResource(version > 0 && access.can_edit ? `graph-revisions:${definition.id}:${version}` : null,
    signal => listAgentGraphRevisions({ path: { graph_id: definition.id }, signal }).then(result => result.data))
  const [baseline, setBaseline] = useState<AgentGraphDefinitionOutput>(restored ? structuredClone(restored.baseline) : initial ? structuredClone(initial.definition) : definition)
  const [selected, setSelected] = useState(restored?.selected && definition.nodes.some(item => item.id === restored.selected) ? restored.selected : definition.entry_node_id)
  const [fieldRevision, setFieldRevision] = useState(0)
  const [pendingField, setPendingField] = useState<{ id: string | null } | null>(null)
  const [pendingLimitField, setPendingLimitField] = useState<{ id: string | null } | null>(null)
  const [pendingParameter, setPendingParameter] = useState<string | null>(null)
  const [pendingRoute, setPendingRoute] = useState<string | null>(null)
  const { report: reportLimitPending } = usePendingFieldReport((pending, id) => setPendingLimitField(pending ? { id } : null))
  const [validation, setValidation] = useState<ValidationRecord>({ status: "idle" })
  const [rebase, setRebase] = useState<GraphRebase | null>(null)
  const [template, setTemplate] = useState<GraphPublication | null>(null)
  const [starterTemplate, setStarterTemplate] = useState<ProcessStarterTemplate | null>(null)
  const [action, setAction] = useState<EditorAction>("save")
  const [scope, setScope] = useState<InspectorScope>(restored?.scope ?? "block")
  const [blockTab, setBlockTab] = useState<BlockTab>(restored?.blockTab ?? "settings")
  const [pane, setPane] = useState<EditorPane>(restored?.pane ?? "stage")
  const [stageView, setStageView] = useState<"transitions" | "data">("transitions")
  const [reveal, setReveal] = useState(0)
  const [requestedTransition, setRequestedTransition] = useState<{ nodeId: string; outcome: string; routeKey?: string; field?: string; nonce: number } | null>(null)
  const [outcomePicker, setOutcomePicker] = useState<TopologyTransition | PendingLink | null>(null)
  const [confirmRemoveNodeId, setConfirmRemoveNodeId] = useState<string | null>(null)
  const form = useRef<HTMLFormElement>(null)
  const dialogOpener = useRef<HTMLButtonElement>(null)
  const removeButtonRef = useRef<HTMLButtonElement>(null)
  const templateOpener = useRef<HTMLButtonElement>(null)
  const paletteTrigger = useRef<HTMLButtonElement>(null)
  const blockTitle = useRef<HTMLHeadingElement>(null)
  const focusAfter = useRef<EditorFocus | null>(null)
  const [focusRequest, setFocusRequest] = useState(0)
  const invalidTarget = useRef<HTMLElement | null>(null)
  const detailsInitiallyOpen = useRef(version === 0)
  const [notice, setNotice] = useState<{ kind: "saved" | "published" | "loaded"; revision?: number | null } | null>(null)
  const [discardAction, setDiscardAction] = useState<"leave" | "reload" | null>(null)
  const [confirmAction, setConfirmAction] = useState<"publish" | "retire" | null>(null)
  const mutation = useMutation()
  const pendingFields = pendingField !== null || pendingLimitField !== null || pendingParameter !== null || pendingRoute !== null
  const invalidExclusive = invalidExclusiveBinding(definition.nodes)
  const dirty = pendingFields || JSON.stringify(definition) !== JSON.stringify(baseline)
  const needsSave = version === 0 || dirty
  const conflict = mutation.reason instanceof ApiError && mutation.reason.status === 409
  const uneditable = uneditableNumberPaths(definition)
  const canEdit = access.can_edit
  const canManage = access.can_manage
  const locked = mutation.busy || Boolean(rebase) || uneditable.length > 0 || !canEdit
  const modelsAvailable = !modelsLoading && !modelsError && models.length > 0
  const agentModelsAvailable = modelsAvailable && agentModelOptions(models).length > 0
  const decisionModels = modelsAvailable ? models.filter(model => model.selectable && supportsStep(model, "decision")) : []
  const missingModels = definition.nodes.flatMap(node => {
    if (node.kind !== "agent" && node.kind !== "decision") return []
    return [node.selection.model, node.kind === "agent" && node.fallback_model].flatMap(alias =>
      alias && !models.some(model => model.alias === alias && supportsStep(model, node.kind)) ? [alias] : [],
    )
  })
  const needsModelRoutes = definition.nodes.some(node => node.kind === "agent" || node.kind === "decision")
  const revisionHeading = useRef<HTMLHeadingElement>(null)
  const inputsHeading = useRef<HTMLHeadingElement>(null)
  const modelRetry = useGraphRetry(!modelsAvailable && !modelsLoading && needsModelRoutes, modelsLoading, retryModels, headingRef)
  const modelSelectionsAvailable = !needsModelRoutes || (modelsAvailable && missingModels.length === 0)
  const compact = useCompact(workbenchCompact)
  const touch = useCompact("(any-pointer: coarse)")
  const requestFocus = (target: EditorFocus) => { focusAfter.current = target; setFocusRequest(value => value + 1) }
  const current = definition.nodes.find(item => item.id === selected) ?? definition.nodes[0]
  const CurrentGlyph = graphNodeGlyphs[current.kind]
  const agentStep = current.kind === "agent"
  const decisionStep = current.kind === "decision"
  // The last external declaration is the fail-closed guard against the legacy
  // "any external source starts at the dialog step" protocol.
  const removalBlocked = nodeRemovalBlock(definition, current.id) !== null
  const removalImpact = confirmRemoveNodeId ? describeNodeRemoval(definition, confirmRemoveNodeId) : null
  const selectNode = (id: string, view: "diagram" | "list") => {
    if (pendingFields) return
    const subprocess = definition.nodes.some(node => node.id === id && node.kind === "subworkflow")
    if (id !== selected || subprocess) { setBlockTab("settings"); setRequestedTransition(null) }
    setSelected(id); setScope("block")
    if (compact && (view === "list" || subprocess)) { setPane("inspector"); requestFocus("block") }
  }
  const revealNode = (id: string) => {
    if (pendingFields) return
    setBlockTab("settings"); setRequestedTransition(null)
    setSelected(id); setScope("block"); setPane("inspector"); requestFocus("block")
  }
  const history = useGraphHistory(definition, pendingFields || locked, (next, id, reveal) => {
    setDefinition(next)
    if (id === null) return
    setRequestedTransition(null)
    if (reveal) revealNode(id)
    else {
      setSelected(id); setScope("block")
      requestFocus(pane === "inspector" && compact ? "block" : { node: id })
    }
  })
  const agentEntry = definition.nodes.find(item => item.id === definition.entry_node_id)?.kind === "agent"
  const formId = useId()
  const openTransition = (source: string, outcome: string, routeKey?: string, field?: string) => {
    const index = definition.nodes.find(node => node.id === source)?.outcomes.indexOf(outcome) ?? -1
    if (pendingFields || locked || index < 0) return
    setSelected(source); setScope("block"); setBlockTab(definition.nodes.find(item => item.id === source)?.kind === "decision" ? "settings" : "transitions"); setPane("inspector")
    setRequestedTransition(prev => ({ nodeId: source, outcome, routeKey, field, nonce: (prev?.nonce ?? 0) + 1 }))
  }
  const returnToCondition = () => {
    if (requestedTransition?.nodeId !== current.id || !requestedTransition.field) return
    setBlockTab("settings")
    requestFocus({ field: requestedTransition.field })
    setRequestedTransition(null)
  }
  const handleTraverse = (transition: TopologyTransition) => {
    const outcomes = transition.outcomes.filter(Boolean)
    if (!outcomes.length || pendingFields || locked) return
    if (outcomes.length === 1) {
      openTransition(transition.source, outcomes[0], transition.key)
    } else {
      setOutcomePicker(transition)
    }
  }
  const returnFocusToEdge = (routeKey?: string) => {
    if (!routeKey) return
    if (compact) setPane("stage")
    requestFocus({ edge: routeKey })
  }
  const closePicker = () => {
    if (outcomePicker) {
      if ("key" in outcomePicker) returnFocusToEdge(outcomePicker.key)
      else requestFocus({ node: outcomePicker.source })
    }
    setOutcomePicker(null)
  }
  const openPendingField = () => {
    if (pendingRoute) {
      setScope("block"); setBlockTab("transitions"); setPane("inspector")
      requestFocus({ field: pendingRoute })
      return
    }
    if (!pendingField && (pendingParameter || pendingLimitField)) {
      setScope("graph"); setPane("inspector")
      const field = pendingParameter ?? pendingLimitField?.id
      requestFocus(field ? { field } : "stage")
      return
    }
    const owner = pendingField?.id && document.getElementById(pendingField.id)?.closest<HTMLElement>("[data-editor-panel]")
    setScope("block"); setBlockTab(owner && owner.dataset.editorPanel === "data" ? "data" : "settings"); setPane("inspector")
    requestFocus(pendingField?.id ? { field: pendingField.id } : "block")
  }
  const unconfiguredRoutes = definition.nodes.flatMap(node => unconfiguredNodeOutcomes(definition, node.id).map(outcome => ({ node, outcome })))
  const stageNodes = definition.nodes.map(item => ({
    step: item,
    inputCount: Object.keys(item.inputs).length + definition.needs.filter(need => need.node_id === item.id).reduce((count, need) => count + need.artifact_ids.length, 0),
    outputCount: new Set([...item.outputs, ...definition.artifact_outputs.filter(output => output.node_id === item.id).map(output => output.id)]).size,
    childSteps: item.kind === "subworkflow" ? publications.find(publication => publication.graph.id === item.graph_id && publication.graph.revision === item.revision)?.definition.nodes.length : undefined,
    id: item.id,
    kind: item.kind,
    label: item.label,
    modelLabel: "selection" in item && item.selection ? (models.find(model => model.alias === item.selection?.model)?.label ?? item.selection.model) : t(nodeKindLabelKeys[item.kind]),
    delivery: item.kind === "evidence_gate" && item.delivery ? item.delivery.process_id : undefined,
    unconfiguredOutcomes: stageView === "transitions" ? unconfiguredNodeOutcomes(definition, item.id) : [],
  }))
  const publishedRevision = initial?.published_revision ?? publications.filter(item => item.graph.id === definition.id).map(item => item.graph.revision).sort((left, right) => right - left)[0]
  const draftState = version
    ? `${t("graphs.draftNumber", { number: formatNumber(version) })} · ${dirty ? t("graphs.unsavedEdits") : t("graphs.saved")}${publishedRevision === undefined ? "" : ` · ${t("graphs.publishedRevision", { number: formatNumber(publishedRevision) })}`}`
    : t("graphs.newUnsaved")
  const updateNode = (next: AgentGraphDefinitionOutput["nodes"][number]) => setDefinition(previous => ({ ...previous, nodes: previous.nodes.map(item => item.id === current.id ? next : item) }))
  const labelOf = (id: string, graph = definition) => graph.nodes.find(node => node.id === id)?.label ?? id
  const linkError = (link: PendingLink, outcome: string) => {
    const { error } = connectGraphOutcome(link.withBlock ?? definition, link.source, outcome, link.target, () => "")
    return error && t(linkErrorKeys[error])
  }
  const connectionError = (source: string, target: string) => {
    const outcomes = definition.nodes.find(node => node.id === source)?.outcomes ?? []
    let reason: string | null = t("editor.linkMissing")
    for (const outcome of outcomes) {
      reason = linkError({ source, target, outcomes }, outcome)
      if (!reason) break
    }
    return reason
  }
  const applyLink = (link: PendingLink, outcome: string) => {
    if (pendingFields || locked) return
    const { source, target, withBlock } = link
    const result = connectGraphOutcome(withBlock ?? definition, source, outcome, target)
    if (!result.next) { history.setError(t(linkErrorKeys[result.error])); requestFocus({ node: source }); return }
    const label = withBlock ? labelOf(target, withBlock) : `${labelOf(source)} · ${outcome} → ${labelOf(target)}`
    history.record({ kind: withBlock ? "add" : "connect", label, after: result.next,
      beforeSelection: source, afterSelection: withBlock ? target : source })
  }
  const connect = (source: string, target: string, withBlock?: AgentGraphDefinitionOutput) => {
    if (pendingFields || locked) return
    const outcomes = definition.nodes.find(node => node.id === source)?.outcomes.filter(Boolean) ?? []
    const link = { source, target, outcomes, withBlock }
    if (source === target || !outcomes.length) {
      history.setError(t(source === target ? "editor.linkSelf" : "editor.linkMissing"))
      requestFocus({ node: source })
    } else if (outcomes.length === 1) applyLink(link, outcomes[0])
    else setOutcomePicker(link)
  }
  const addBlock = (kind: NodeKind, source?: string) => {
    if (pendingFields || locked || definition.nodes.length >= 64 || kind === "agent" && !agentModelsAvailable) return
    if (kind === "decision" && !decisionModels.length) return
    let id: string = kind; for (let index = 2; definition.nodes.some(item => item.id === id); index++) id = `${kind}-${index}`
    const parent = definition.nodes.find(item => item.id === source) ?? current
    const currentModel = "selection" in parent && parent.selection ? parent.selection.model : ""
    const choices = kind === "decision" ? decisionModels : agentModelOptions(models)
    const defaultModel = choices.some(model => model.alias === currentModel) ? currentModel : choices[0]?.alias ?? ""
    const created = createGraphNode(kind, id, defaultModel)
    if (created.kind === "decision") created.choices = { yes: t("task.yes"), no: t("task.no") }
    // A new block starts inside the current whole-run limits and carries its kind as a readable name.
    const next = { ...created, label: t(nodeKindLabelKeys[kind]),
      limits: { visits: Math.min(created.limits.visits, definition.limits.visits),
        inference_requests: Math.min(created.limits.inference_requests, definition.limits.inference_requests),
        deadline_seconds: Math.min(created.limits.deadline_seconds, definition.limits.deadline_seconds) } }
    const after = { ...definition, nodes: [...definition.nodes, next],
      edges: [...definition.edges, ...next.outcomes.map(on_outcome => ({ id: newGraphEdgeId(), source_node_id: id, on_outcome, target_node_id: null }))] }
    if (after.edges.length > maxGraphEdges) { history.setError(t("editor.linkLimit")); return }
    if (source) { connect(source, id, after); return }
    history.record({ kind: "add", label: next.label, after, beforeSelection: current.id, afterSelection: id })
    if (compact) revealNode(id)
  }
  const palette = (source?: string, tabIndex?: number) => <GraphBlockPalette
    trigger={source ? undefined : paletteTrigger} tabIndex={tabIndex} source={source && labelOf(source)}
    disabled={pendingFields || locked} atLimit={definition.nodes.length >= 64} agentAvailable={agentModelsAvailable} decisionAvailable={decisionModels.length > 0}
    modelNotice={modelsAvailable ? null : modelsLoading ? t("nav.loading") : modelsError ? t("chat.modelUnavailable") : t("graphs.noModelRoutes")}
    onPick={kind => addBlock(kind, source)} />
  const removalError = (id: string) => {
    if (definition.nodes.length <= 1) return t("editor.lastNode")
    return nodeRemovalBlock(definition, id) ? t("editor.nodeKeepsLastEntry") : null
  }
  const duplicateBlock = () => {
    if (pendingFields || locked || definition.nodes.length >= 64) return
    const result = duplicateGraphNode(definition, current.id, newGraphEdgeId, t("editor.duplicateSuffix"))
    if (!result) return
    if (result.next.edges.length > maxGraphEdges) { history.setError(t("editor.linkLimit")); return }
    history.record({ kind: "duplicate", label: current.label, after: result.next, beforeSelection: current.id, afterSelection: result.duplicatedId })
    requestFocus("block")
  }
  const applyStarterTemplate = (item: ProcessStarterTemplate) => {
    const model = defaultAgentModel(models)
    const built = item.build(model, locale, newGraphEdgeId)
    history.reset()
    setDefinition(built)
    setSelected(built.entry_node_id)
    setStarterTemplate(null)
  }
  const requestRemoveBlock = (id: string, opener: HTMLButtonElement) => {
    if (pendingFields || locked || removalError(id)) return
    removeButtonRef.current = opener
    setConfirmRemoveNodeId(id)
  }
  const confirmRemoveBlock = () => {
    if (!confirmRemoveNodeId || pendingFields || locked || removalError(confirmRemoveNodeId)) return
    const after = removeGraphNode(definition, confirmRemoveNodeId)
    const inspector = !removeButtonRef.current?.closest("[data-graph-step]")
    removeButtonRef.current = null
    setConfirmRemoveNodeId(null)
    history.record({ kind: "remove", label: labelOf(confirmRemoveNodeId), after, beforeSelection: confirmRemoveNodeId,
      afterSelection: current.id === confirmRemoveNodeId ? after.entry_node_id : current.id })
    if (inspector) requestFocus("block")
  }
  const save = () => {
    let result: GraphDraft
    setAction("save")
    setNotice(null)
    void mutation.run(async () => {
      const body = { expected_version: version, definition }
      result = version ? (await saveAgentGraphDraft({ path: { graph_id: definition.id }, body })).data : (await createAgentGraph({ body })).data
    }, () => { setVersion(result.version); setDefinition(result.definition); setBaseline(result.definition); setAccess(result.access); setRebase(null); setNotice({ kind: "saved" }); onSaved(result.definition.id) })
  }
  const publish = () => {
    setConfirmAction(null)
    if (!canManage || definition.retired) return
    let result: GraphPublication
    setAction("publish")
    setNotice(null)
    void mutation.run(async () => {
      result = (await publishAgentGraph({ path: { graph_id: definition.id }, body: { expected_version: version } })).data
    }, () => { setVersion(version + 1); setNotice({ kind: "published", revision: result.graph.revision }); onSaved(definition.id) })
  }
  const retire = () => {
    setConfirmAction(null)
    setAction("retire")
    void mutation.run(() => retireAgentGraph({ path: { graph_id: definition.id } }), () => {
      clearGraphEditorDraft(definition.id); onBack()
    })
  }
  const reload = () => {
    let result: GraphDraft
    setAction("load")
    setNotice(null)
    void mutation.run(async () => { result = (await getAgentGraphDraft({ path: { graph_id: definition.id } })).data }, () => {
      history.reset()
      setVersion(result.version); setDefinition(result.definition); setBaseline(result.definition); setAccess(result.access); setRebase(null);
      setFieldRevision(value => value + 1)
      setPendingField(null)
      setSelected(result.definition.entry_node_id); setNotice({ kind: "loaded" }); setDiscardAction(null)
    })
  }
  const applyAccessDraft = (draft: GraphDraft) => {
    setVersion(draft.version)
    setAccess(draft.access)
    setBaseline(draft.definition)
    onSaved(draft.definition.id)
  }
  const reloadAccess = async () => {
    const draft = (await getAgentGraphDraft({ path: { graph_id: definition.id } })).data
    applyAccessDraft(draft)
    return draft.access
  }
  const validate = () => {
    let result: GraphValidation
    const source = JSON.stringify(definition)
    const previousPassedSource = validation.status === "passed"
      ? validation.source
      : validation.status === "failed" || validation.status === "running"
        ? validation.previousPassedSource
        : undefined
    setAction("validate")
    setNotice(null)
    setValidation({ status: "running", source, previousPassedSource })
    const request = () => validateAgentGraph({ body: definition })
    void mutation.run(async () => {
      try {
        result = (await request()).data
      } catch (error) {
        // Validation is read-equivalent: the server neither saves, publishes nor
        // runs it. A same-actor session rotation may retry this one request with
        // the refreshed credential; writes are never replayed.
        if (!(error instanceof ApiError && error.sessionRefreshed)) {
          setValidation({ status: "failed", source, previousPassedSource })
          throw error
        }
        try { result = (await request()).data } catch (retry) {
          setValidation({ status: "failed", source, previousPassedSource })
          throw retry
        }
      }
    }, () => setValidation({ status: "passed", source, limit: result.installation_model_steps }))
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
    history.reset()
    setVersion(rebase.latest.version); setBaseline(rebase.latest.definition); setDefinition(rebase.definition); setAccess(rebase.latest.access); setRebase(null)
    setFieldRevision(value => value + 1)
    setPendingField(null)
  }
  const useTemplate = (publication: GraphPublication) => {
    history.reset()
    setDefinition(templateDraft(publication.definition)); setSelected(publication.definition.entry_node_id); setTemplate(null)
    setFieldRevision(value => value + 1)
    setPendingField(null)
  }
  const confirmDiscard = (opener: HTMLButtonElement, next: "leave" | "reload") => {
    dialogOpener.current = opener
    setDiscardAction(next)
  }
  const exportRevision = (graph: GraphPublication["graph"]) => {
    setAction("export")
    setNotice(null)
    void mutation.run(() => downloadGraphDocument(graph), () => {})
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
    else if ("edge" in target || "node" in target) {
      const selector = "edge" in target ? `[data-topology-edge="${CSS.escape(target.edge)}"]` : `[data-topology-node="${CSS.escape(target.node)}"]`
      const button = form.current?.querySelector<HTMLElement>(selector)
      if (!button) return
      button.focus()
      if (typeof button.scrollIntoView === "function") button.scrollIntoView({ block: "nearest", inline: "nearest" })
    } else {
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
  const currentSource = JSON.stringify(definition)
  const validationDisplay = resolveValidationDisplay(validation, currentSource)
  const validateState = validationDisplay.kind === "running" ? t("editor.validating")
    : validationDisplay.kind === "passed" ? t("editor.validated", { limit: validationDisplay.limit ?? 0 })
      : validationDisplay.kind === "failed"
        ? `${t("editor.validationFailedStatus")}${validationDisplay.hadPreviousPass ? ` ${t("editor.validationPreviousPassed")}` : ""}`
        : validationDisplay.kind === "stale" ? t("editor.validationStale")
          : t("editor.validationNotRun")
  const publishHint = conflict || rebase ? t("editor.publishNeedsConflict")
    : t("editor.publishReady", { number: formatNumber(version) })
  const errorTitle = action === "save" ? t("editor.failedSave")
    : action === "publish" ? t("editor.failedPublish")
      : action === "validate" ? t("editor.failedValidate")
        : action === "export" ? t("editor.failedExport") : t("editor.failedLoad")
  const changeStatus = mutation.busy
    ? action === "publish" ? t("editor.publishing") : action === "save" ? t("editor.savingDraft")
      : action === "load" ? t("editor.loadingDraft") : null
    : notice?.kind === "loaded" ? t("graphs.draftLoaded")
      : notice?.kind === "published" && notice.revision != null && !dirty ? t("graphs.revisionPublished", { number: formatNumber(notice.revision) })
        : notice?.kind === "saved" && !dirty ? t("graphs.draftSaved") : null
  const checkStatus = validationDisplay.kind !== "idle" ? validateState : null
  const pendingLink = outcomePicker && !("key" in outcomePicker) ? outcomePicker : null
  return <div className="agent-graphs-page agent-graph-editor" onKeyDown={openChild ? undefined : history.onKeyDown}>
    <div className="agent-graph-parent-view" hidden={openChild !== null}>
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
        {canEdit && <Button type="submit" form={formId} name="action" value="validate" variant="ghost" size="sm" className="agent-graph-validate" title={validateState}
          aria-label={t("editor.validate")} disabled={locked || pendingFields}>
          <Check className="agent-graph-validate-icon" size={16} aria-hidden="true" />
          <span>{t("editor.validateShort")}</span>
        </Button>}
        {canEdit && <Button type={needsSave ? "submit" : "button"} form={needsSave ? formId : undefined}
          name={needsSave ? "action" : undefined} value={needsSave ? "save" : undefined}
          size="sm" title={needsSave ? t("editor.saveHint") : publishHint}
          aria-label={t(needsSave ? "graphs.saveDraft" : "graphs.publishRevision")}
          disabled={locked || pendingFields || conflict || definition.retired || (needsSave ? !dirty : !canManage || !modelSelectionsAvailable)}
          onClick={needsSave ? undefined : event => {
            dialogOpener.current = event.currentTarget
            setConfirmAction("publish")
          }}>
          {needsSave ? <Save /> : <Upload />}<span>{t(needsSave ? "editor.saveShort" : "editor.publishShort")}</span>
        </Button>}
        {canManage && (isDefault ? <Popover>
          <PopoverTrigger asChild>
            <Button type="button" variant="ghost" size="sm" title={t("editor.retireDefaultBlocked")}>
              <Trash2 /><span>{t("editor.retire")}</span>
            </Button>
          </PopoverTrigger>
          <PopoverContent align="end" aria-label={t("editor.retire")}>{t("editor.retireDefaultBlocked")}</PopoverContent>
        </Popover> : <Button type="button" variant="outline" size="sm" disabled={!version || mutation.busy}
          onClick={event => {
            dialogOpener.current = event.currentTarget
            setConfirmAction("retire")
          }}>
          <Trash2 /><span>{t("editor.retire")}</span>
        </Button>)}
      </div>
      {(changeStatus || checkStatus) && <div className="agent-graph-bar-status" role="status">
        {changeStatus && <span>{changeStatus}</span>}{checkStatus && <span>{checkStatus}</span>}
      </div>}
    </header>
    {(!canEdit || mutation.reason || conflict || pendingFields || invalidExclusive || uneditable.length > 0 || rebase || history.removed !== null || history.error || (!modelsAvailable && needsModelRoutes) || (modelsAvailable && !modelSelectionsAvailable)) && <div className="agent-graph-notices">
      {!canEdit && <section className="agent-graph-notice" role="status">
        <p>{t("graphs.readOnlyAccess")}</p>
      </section>}
      {history.error && <div className="agent-graph-inline-actions" role="alert">
        <span className="ns-error">{history.error}</span>
        <Button type="button" variant="ghost" size="icon-sm" aria-label={t("common.close")} onClick={() => history.setError(null)}><X aria-hidden="true" /></Button>
      </div>}
      {history.removed !== null && <section className="agent-graph-notice agent-graph-undo-notice" role="status">
        <p>{t("editor.nodeRemovedNotice", { name: history.removed })}</p>
        <div className="agent-graph-inline-actions">
          <Button type="button" variant="outline" size="sm" disabled={locked || pendingFields} onClick={() => history.replay("undo", true)}><RotateCcw size={14} aria-hidden="true" />{t("editor.undoRemoveNode")}</Button>
          <Button type="button" variant="ghost" size="sm" aria-label={t("common.close")} onClick={history.dismiss}><X size={14} aria-hidden="true" /></Button>
        </div>
      </section>}
      {modelRetry && <section className="agent-graph-notice" role="status">
        <p>{modelsLoading ? t("nav.loading") : modelsError ? t("editor.modelCatalogError") : t("editor.modelRoutesMissing")}</p>
        {!modelsLoading && missingModels.length > 0 && <p><code>{[...new Set(missingModels)].join(", ")}</code></p>}
        {modelRetry}
      </section>}
      {modelsAvailable && !modelSelectionsAvailable && <p role="alert">{t("editor.modelSelectionsMissing")} <code>{[...new Set(missingModels)].join(", ")}</code></p>}
      {Boolean(mutation.reason) && !conflict && <section className="agent-graph-error">
        <h3>{errorTitle}</h3>
        <WorkflowErrors error={mutation.reason} nodes={definition.nodes} selectionDisabled={pendingFields} onSelect={id => revealNode(id)} />
      </section>}
      {conflict && <section className="agent-graph-notice" role="alert"><p>{t("editor.conflict")}</p><Button variant="outline" disabled={mutation.busy || pendingFields} onClick={prepareRebase}>{t("editor.reviewRebase")}</Button></section>}
      {invalidExclusive && <section className="agent-graph-notice" role="alert">
        <p>{t("graphFields.exclusiveInvalid", { node: definition.nodes.find(node => node.id === invalidExclusive.nodeId)?.label ?? invalidExclusive.nodeId, input: invalidExclusive.inputName })}</p>
        <Button type="button" variant="outline" size="sm" onClick={() => {
          setSelected(invalidExclusive.nodeId); setScope("block"); setBlockTab("settings"); setPane("inspector")
          requestFocus({ field: exclusiveBindingFieldId(invalidExclusive.nodeId, invalidExclusive.inputName) })
        }}>{t("editor.pendingField")}</Button>
      </section>}
      {pendingFields && <section className="agent-graph-notice agent-graph-pending">
        <p role="status">{t(pendingRoute ? "editor.pendingRoute" : "editor.pendingFields")}</p>
        <Button type="button" variant="outline" size="sm" onClick={openPendingField}>{t("editor.pendingField")}</Button>
      </section>}
      {uneditable.length > 0 && <section className="agent-graph-notice" role="status"><p>{t("editor.uneditableNumbers")}</p><ul>{uneditable.map(path => <li key={path}><code>{path}</code></li>)}</ul></section>}
      {rebase && <GraphRebaseReview rebase={rebase} busy={mutation.busy} onApply={applyRebase} onCancel={() => setRebase(null)} />}
    </div>}
    <form id={formId} ref={form} className="agent-graph-workbench" data-pane={pane} onSubmit={event => {
      event.preventDefault()
      if (pendingFields || mutation.busy || rebase || uneditable.length > 0) return
      if (invalidExclusive) {
        setSelected(invalidExclusive.nodeId); setScope("block"); setBlockTab("settings"); setPane("inspector")
        requestFocus({ field: exclusiveBindingFieldId(invalidExclusive.nodeId, invalidExclusive.inputName) })
        return
      }
      const blankReason = blankWaitReasonNodeId(definition.nodes)
      if (blankReason) {
        setSelected(blankReason); setScope("block"); setBlockTab("settings"); setPane("inspector")
        requestFocus({ field: waitReasonFieldId(blankReason) })
        return
      }
      const submitter = (event.nativeEvent as SubmitEvent).submitter
      if (submitter instanceof HTMLButtonElement && submitter.value === "save") { if (!conflict) save(); return }
      // Implicit submission and the validate action never write the draft.
      validate()
    }}>
      <section className="agent-graph-stage" aria-labelledby={`${formId}-stage`}>
        <h2 id={`${formId}-stage`} className="visually-hidden">{t("editor.stepStructure")}</h2>
        <AgentGraphTopology nodes={stageNodes}
          mode={stageView}
          toolbarStart={<>
            {palette()}
            <Button type="button" variant="ghost" size="sm" className="agent-graph-stage-open" aria-label={t("editor.openInspector")} title={t("editor.openInspector")}
              onClick={() => { setScope("block"); setPane("inspector"); requestFocus("block") }}><Settings2 aria-hidden="true" size={16} /><span>{t("editor.openInspector")}</span></Button>
          </>}
          toolbarEnd={<>
            <div className="agent-graph-stage-views" role="group" aria-label={t("editor.stepStructure")}>
              <Button type="button" size="sm" variant="outline" aria-pressed={stageView === "transitions"} onClick={() => setStageView("transitions")}>{t("editor.transitions")}</Button>
              <Button type="button" size="sm" variant="outline" aria-pressed={stageView === "data"} onClick={() => setStageView("data")}>{t("graphs.dataView")}</Button>
            </div>
            <span className="agent-graph-stage-meta">{t("graphs.nodes", { count: definition.nodes.length })}</span>
          </>}
          actions={{ touch: compact || touch, add: palette, connect, connectionError, remove: requestRemoveBlock, removalError }}
          historyControls={history.controls}
          edges={stageView === "transitions"
            ? definition.edges.map(edge => ({ id: edge.id, source: edge.source_node_id, target: edge.target_node_id, label: edge.on_outcome }))
            : definition.needs.map(need => ({
              id: `${need.source_node_id}:${need.node_id}`, source: need.source_node_id, target: need.node_id,
              label: need.artifact_ids.map(id => definition.artifact_outputs.find(output => output.id === id)?.name ?? id).join(", "),
            }))}
          entry={definition.entry_node_id} selected={current.id} onSelect={selectNode} workbench
          onTraverse={stageView === "transitions" ? handleTraverse : undefined}
          selectionDisabled={pendingFields || locked} />
        {stageView === "transitions" && unconfiguredRoutes.length > 0 && <details className="agent-graph-route-list agent-graph-route-warnings">
          <summary><AlertTriangle size={14} aria-hidden="true" />{t("editor.unconfiguredRoutes", { count: unconfiguredRoutes.length })}</summary>
          <ul>{unconfiguredRoutes.map(({ node, outcome }) => <li key={`unconfigured:${node.id}:${outcome}`} className="agent-graph-route-list-warning">
            <button type="button" disabled={pendingFields || locked}
              onClick={() => openTransition(node.id, outcome)}>
              <AlertTriangle size={14} aria-hidden="true" /> {node.label} · {outcome} — {t("editor.unconfiguredTransition")}
            </button>
          </li>)}</ul>
        </details>}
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
            <span className="agent-graph-block-glyph" aria-hidden="true"><CurrentGlyph data-block-kind={current.kind} /></span>
            <div className="agent-graph-block-title">
              <h3 ref={blockTitle} tabIndex={-1}>{current.label}</h3>
              <p className="agent-graph-block-meta">{t(nodeKindLabelKeys[current.kind])}{current.id === definition.entry_node_id ? ` · ${t("graphs.entry")}` : ""}</p>
            </div>
            <div className="agent-graph-block-actions">
              {agentStep && <GraphTaskPreview compact node={current} definition={definition} />}
              <Button type="button" variant="ghost" size="icon-sm" aria-label={t("editor.duplicateNode")}
                title={t("editor.duplicateNode")}
                disabled={pendingFields || locked || definition.nodes.length >= 64} onClick={duplicateBlock}><Copy /></Button>
              <Button type="button" variant="ghost" size="icon-sm" aria-label={t("graphs.removeNode")}
                title={removalBlocked ? t("editor.nodeKeepsLastEntry") : t("graphs.removeNodeDescription")}
                aria-describedby={removalBlocked ? `${formId}-removal` : undefined}
                disabled={pendingFields || locked || definition.nodes.length <= 1 || removalBlocked} onClick={event => requestRemoveBlock(current.id, event.currentTarget)}><Trash2 /></Button>
            </div>
          </div>
          {removalBlocked && <p className="ns-error" id={`${formId}-removal`} role="status">{t("editor.nodeKeepsLastEntry")}</p>}
          <TabsPrimitive.Root value={blockTab} onValueChange={value => {
            if (pendingFields) return
            setRequestedTransition(null)
            setBlockTab(value === "transitions" ? "transitions" : value === "data" ? "data" : "settings")
          }} className="agent-graph-block-content">
          <TabsPrimitive.List className="agent-graph-block-tabs" aria-label={t("editor.stepPanel")}>
            <TabsPrimitive.Trigger asChild value="settings"><Button type="button" variant="ghost" size="sm">{t(agentStep || decisionStep ? "task.tab" : "editor.blockSettings")}</Button></TabsPrimitive.Trigger>
            {!agentStep && <TabsPrimitive.Trigger asChild value="data" disabled={pendingFields}><Button type="button" variant="ghost" size="sm">{t("graphs.nodeData")}</Button></TabsPrimitive.Trigger>}
            <TabsPrimitive.Trigger asChild value="transitions" disabled={pendingFields}><Button type="button" variant="ghost" size="sm">{t("graphs.outgoingRoutes")}</Button></TabsPrimitive.Trigger>
            {agentStep && <TabsPrimitive.Trigger asChild value="data" disabled={pendingFields}><Button type="button" variant="ghost" size="sm">{t("editor.blockSettings")}</Button></TabsPrimitive.Trigger>}
          </TabsPrimitive.List>
          <TabsPrimitive.Content forceMount value="settings" hidden={blockTab !== "settings"} tabIndex={-1} data-editor-panel="settings" className="agent-graph-inspector-panel">
            {current.kind === "subworkflow" && <SubworkflowSummary node={current} definition={definition}
              onOpen={() => setOpenChild(current)} onSelect={revealNode} />}
            <fieldset disabled={locked} className="agent-graph-fields">
              <legend className="visually-hidden">{t("editor.stepPanel")}</legend>
              <GraphNodeFields key={`${current.id}:${fieldRevision}`} node={current} nodes={definition.nodes} definition={definition} graphLimits={definition.limits} models={modelsLoading || modelsError ? null : models} tools={tools} grants={grants} deliveryGrants={deliveryGrants} publications={publications} onChange={updateNode}
                catalogs={catalogs} eventChoices={eventChoices} disabled={locked}
                onOpenTransition={(outcome, opener) => openTransition(current.id, outcome, undefined, opener.id)}
                onDefinitionChange={setDefinition} onPendingChange={(pending, id) => setPendingField(pending ? { id } : null)} />
            </fieldset>

            {decisionStep && <DecisionChoices key={current.id} node={current} definition={definition} disabled={locked || pendingFields}
              requested={requestedTransition?.nodeId === current.id ? requestedTransition : null}
              onClose={() => { returnFocusToEdge(requestedTransition?.routeKey); setRequestedTransition(null) }}
              onChange={after => history.record({ kind: "transition", label: current.label, after, beforeSelection: current.id, afterSelection: current.id })} />}
          </TabsPrimitive.Content>
          <TabsPrimitive.Content forceMount value="data" hidden={blockTab !== "data"} tabIndex={-1} data-editor-panel="data" className="agent-graph-inspector-panel">
            {agentStep ? <fieldset disabled={locked} className="agent-graph-fields">
              <legend className="visually-hidden">{t("editor.blockSettings")}</legend>
              <GraphNodeFields key={`${current.id}:${fieldRevision}`} node={current} nodes={definition.nodes} definition={definition} graphLimits={definition.limits}
                models={modelsLoading || modelsError ? null : models} tools={tools} grants={grants} catalogs={catalogs} onChange={updateNode} agentSettings
                onDefinitionChange={setDefinition} onPendingChange={(pending, id) => setPendingField(pending ? { id } : null)} />
            </fieldset> : <NodeDataPanel definition={definition} nodeId={current.id} onChange={setDefinition} disabled={locked || pendingFields} />}
          </TabsPrimitive.Content>
          <TabsPrimitive.Content forceMount value="transitions" hidden={blockTab !== "transitions"} tabIndex={-1} id={`${formId}-transitions-panel`} data-editor-panel="transitions" className="agent-graph-inspector-panel">
            {decisionStep ? <DecisionChoices node={current} definition={definition} disabled={locked || pendingFields}
              onChange={after => history.record({ kind: "transition", label: current.label, after, beforeSelection: current.id, afterSelection: current.id })} /> : <NodeTransitionsPanel key={`${current.id}:${fieldRevision}`} definition={definition} nodeId={current.id}
              onChange={after => {
                if (locked || pendingField || pendingLimitField || JSON.stringify(after) === currentSource) return
                history.record({ kind: "transition", label: current.label, after, beforeSelection: current.id, afterSelection: current.id })
              }}
              disabled={locked || Boolean(pendingField || pendingLimitField)} onPending={setPendingRoute}
              onOpenTransition={(sourceId, outcome) => openTransition(sourceId, outcome)}
              requestedOutcome={requestedTransition && requestedTransition.nodeId === current.id ? { outcome: requestedTransition.outcome, nonce: requestedTransition.nonce } : null}
              onCloseRoute={requestedTransition?.field ? returnToCondition : undefined}
              onEscapeRoute={requestedTransition?.field ? returnToCondition : requestedTransition?.routeKey
                ? () => returnFocusToEdge(requestedTransition.routeKey) : undefined} />}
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
                <div className="ns-field"><Label htmlFor={`${formId}-id`}>{t("graphs.graphId")}</Label><Input id={`${formId}-id`} required pattern={graphIdentifierPattern} maxLength={64} disabled={version > 0} value={definition.id} onChange={event => setDefinition(withEmbeddedDeliveryTarget({ ...definition, id: event.target.value }, event.target.value))} /></div></div>
              <div className="ns-field"><Label htmlFor={`${formId}-entry`}>{t("graphs.entryNode")}</Label><Select value={definition.entry_node_id} onValueChange={entry_node_id => setDefinition({ ...definition, entry_node_id, allow_entry_override: definition.nodes.find(item => item.id === entry_node_id)?.kind === "agent" && definition.allow_entry_override })}><SelectTrigger id={`${formId}-entry`}><SelectValue /></SelectTrigger><SelectContent>{definition.nodes.map(item => <SelectItem key={item.id} value={item.id}>{item.label} · {item.id}</SelectItem>)}</SelectContent></Select></div>
              <label className="agent-graph-check"><Checkbox checked={agentEntry && definition.allow_entry_override} disabled={!agentEntry} onChange={event => { if (agentEntry) setDefinition({ ...definition, allow_entry_override: event.target.checked }) }} />{t("graphs.allowOverride")}</label>
              <label className="agent-graph-check"><Checkbox checked={definition.require_youtrack_issue} onChange={event => setDefinition({ ...definition, require_youtrack_issue: event.target.checked })} />{t("graphs.requireYouTrackIssue")}</label>
              {role === "admin" && <GraphVisibilityFields internal={definition.internal} retired={definition.retired} disabled={locked || pendingFields}
                internalLabel={t("editor.internal")} retiredLabel={t("editor.retired")}
                onChange={(field, value) => setDefinition({ ...definition, [field]: value })} />}
              {!agentEntry && <p className="ns-muted">{t("graphs.onlyAgentOverride")}</p>}
              <p className="ns-muted">{t("graphs.executionDescription")}</p>
            </fieldset>
          </section>
          <fieldset disabled={locked} className="agent-graph-fields"><legend className="visually-hidden">{t("retry.title")}</legend><GraphConnectorRetry definition={definition} grants={grants} onChange={setDefinition} report={reportLimitPending} /></fieldset>
          <GraphExecutionStages definition={definition} />
          <GraphAccessPanel access={access} users={users} usersLoading={usersLoading} usersError={usersError} retryUsers={retryUsers}
            graphId={definition.id} graphVersion={version} canManage={canManage} isDefault={isDefault} busy={mutation.busy}
            onSaved={applyAccessDraft} reloadAccess={reloadAccess} />
          <section className="agent-graph-panel">
            <div className="agent-graph-panel-head"><h3>{t("parameters.title")}</h3><GraphPlanButton definition={definition} disabled={locked || pendingFields} /></div>
            <GraphParametersPanel definition={definition} onChange={setDefinition} onPending={setPendingParameter}
              disabled={locked || (pendingFields && !pendingParameter)} />
          </section>
          <section className="agent-graph-panel">
            <h3 ref={inputsHeading} id={`${formId}-inputs`} tabIndex={-1}>{t("graphFields.inputs")}</h3>
            <GraphLoadNotice error={eventsUnavailable ? t("graphInputs.eventsUnavailable") : ""} loading={eventsLoading} refresh={retryEvents} target={inputsHeading} />
            <GraphInputsPanel definition={definition} onChange={setDefinition} disabled={locked || pendingFields} connections={grants} eventChoices={eventChoices} />
          </section>
          {!version && <section className="agent-graph-panel"><h3>{t("editor.starterGalleryTitle")}</h3>
            <p role="status">{agentModelsAvailable ? t("editor.starterGalleryHelp") : modelsLoading ? t("nav.loading")
              : modelsError ? t("editor.modelCatalogError") : t("editor.starterModelRequired")}</p>
            <div className="agent-graph-template-grid">
              {PROCESS_STARTER_TEMPLATES.map(item => (
                <Card key={item.id} asChild className="agent-graph-template-card">
                  <button type="button" disabled={locked || pendingFields || !agentModelsAvailable}
                    onClick={() => dirty ? setStarterTemplate(item) : applyStarterTemplate(item)}>
                    <strong>{t(item.titleKey)}</strong>
                    <span>{t(item.descriptionKey)}</span>
                  </button>
                </Card>
              ))}
            </div>
          </section>}
          {!version && publications.length > 0 && <section className="agent-graph-panel"><h3>{t("editor.template")}</h3><p>{t("editor.templateHelp")}</p>
            <Select value="" onValueChange={value => { const item = publications.find(item => `${item.graph.id}:${item.graph.revision}` === value); if (item) dirty ? setTemplate(item) : useTemplate(item) }}>
              <SelectTrigger ref={templateOpener} aria-label={t("editor.template")}><SelectValue placeholder={t("graphs.chooseRevision")} /></SelectTrigger>
              <SelectContent>{publications.map(item => <SelectItem disabled={uneditableNumberPaths(item.definition).length > 0} key={`${item.graph.id}:${item.graph.revision}`} value={`${item.graph.id}:${item.graph.revision}`}>{item.definition.name} · {item.graph.revision}{uneditableNumberPaths(item.definition).length > 0 ? ` · ${t("editor.preciseExportOnly")}` : ""}</SelectItem>)}</SelectContent>
            </Select></section>}
          <details className="agent-graph-panel agent-graph-disclosure" open={detailsInitiallyOpen.current}>
            <summary>{t("editor.limitsPanel")}</summary>
            <div className="agent-graph-panel-body">
              <fieldset disabled={locked} className="agent-graph-fields"><legend>{t("graphs.wholeRunLimits")}</legend><p>{t("editor.boundsHelp")}</p><div className="agent-graph-form-grid">
                <GraphNumberField report={reportLimitPending} label={t("graphs.totalVisits")} value={definition.limits.visits} max={256} onChange={visits => setDefinition({ ...definition, limits: { ...definition.limits, visits } })} />
                <GraphNumberField report={reportLimitPending} label={t("graphs.transitions")} value={definition.limits.transitions} max={256} onChange={transitions => setDefinition({ ...definition, limits: { ...definition.limits, transitions } })} />
                <GraphNumberField report={reportLimitPending} label={t("graphs.modelSteps")} value={definition.limits.model_steps} max={1024} onChange={model_steps => setDefinition({ ...definition, limits: { ...definition.limits, model_steps } })} />
                <GraphNumberField report={reportLimitPending} label={t("graphs.physicalInference")} value={definition.limits.inference_requests} max={1024} onChange={inference_requests => setDefinition({ ...definition, limits: { ...definition.limits, inference_requests } })} />
                <GraphNumberField report={reportLimitPending} label={t("graphs.toolCalls")} value={definition.limits.tool_calls} max={4096} onChange={tool_calls => setDefinition({ ...definition, limits: { ...definition.limits, tool_calls } })} />
                <GraphNumberField report={reportLimitPending} label={t("graphs.deadlineSeconds")} value={definition.limits.deadline_seconds} max={86400} onChange={deadline_seconds => setDefinition({ ...definition, limits: { ...definition.limits, deadline_seconds } })} />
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
          <details className="agent-graph-panel agent-graph-disclosure" onInvalidCapture={event => { event.currentTarget.open = true }}>
            <summary>{t("editor.startersTitle")}{definition.starters?.length ? ` (${definition.starters.length})` : ""}</summary>
            <div className="agent-graph-panel-body">
              <p className="ns-muted">{t("editor.startersDescription")}</p>
              {(definition.starters ?? []).map((starter, index) => (
                <div key={index} className="agent-graph-starter-row">
                  <TextField
                    label={t("editor.starterLabel")}
                    required
                    value={starter.label}
                    maxLength={80}
                    disabled={locked}
                    onChange={event => setDefinition(previous => ({
                      ...previous,
                      starters: (previous.starters ?? []).map((item, i) => i === index ? { ...item, label: event.target.value } : item),
                    }))}
                  />
                  <div className="ns-field">
                    <Label htmlFor={`${formId}-action-${index}`}>{t("editor.starterPrompt")}</Label>
                    <Textarea id={`${formId}-action-${index}`} rows={3} required value={starter.prompt}
                      maxLength={1000} disabled={locked}
                      onChange={event => {
                        const prompt = event.currentTarget.value
                        setDefinition(previous => ({
                          ...previous,
                          starters: (previous.starters ?? []).map((item, i) => i === index ? { ...item, prompt } : item),
                        }))
                      }} />
                  </div>
                  <Button type="button" variant="ghost" size="sm" disabled={locked}
                    onClick={() => setDefinition(previous => ({
                      ...previous,
                      starters: (previous.starters ?? []).filter((_, i) => i !== index),
                    }))}>
                    <Trash2 size={14} aria-hidden="true" /><span>{t("editor.removeStarter")}</span>
                  </Button>
                </div>
              ))}
              {(definition.starters?.length ?? 0) < 6 && <Button type="button" variant="outline" size="sm" disabled={locked}
                onClick={() => setDefinition(previous => ({
                  ...previous,
                  starters: [...(previous.starters ?? []), { label: "", prompt: "" }],
                }))}>
                <Plus size={14} aria-hidden="true" /><span>{t("editor.addStarter")}</span>
              </Button>}
            </div>
          </details>
          {definition.id && version > 0 && canEdit && <section className="agent-graph-panel">
            <h3 ref={revisionHeading} tabIndex={-1}>{t("graphs.publishedRevisions")}</h3>
            <p>{t("graphs.revisionsDescription")}</p>
            <GraphLoadNotice error={revisions.error} loading={revisions.loading} refresh={revisions.refresh} target={revisionHeading} />
            {revisions.data && revisions.data.length > 0
              ? <ul className="agent-graph-revisions">
                {revisions.data.map(item => <li key={item.graph.revision}>
                  <strong>{t("graphs.revision", { number: formatNumber(item.graph.revision) })}</strong>
                  <small>{t("graphs.revisionAuthor", { name: graphUserLabel(users, item.author_id, t("graphs.ownerUnavailable")) })} · {formatDate(item.created_at, { dateStyle: "medium", timeStyle: "short" })}</small>
                  <div className="agent-graph-inline-actions">
                    <Button type="button" variant="outline" size="sm" onClick={() => onViewRevision(definition.id, item.graph.revision)}>{t("graphs.viewRevision")}</Button>
                    <Button type="button" variant="outline" size="sm" disabled={mutation.busy} onClick={() => exportRevision({ id: definition.id, revision: item.graph.revision })}>{t("editor.export")}</Button>
                  </div>
                </li>)}
              </ul>
              : !revisions.loading && !revisions.error && <p className="ns-muted">{t("graphs.noRevisions")}</p>}
          </section>}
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
    <Dialog open={starterTemplate !== null} onOpenChange={open => { if (!open) setStarterTemplate(null) }}><DialogContent closeLabel={t("common.close")}>
      <DialogHeader><DialogTitle>{t("editor.replaceTemplate")}</DialogTitle><DialogDescription>{t("graphs.discardDescription")}</DialogDescription></DialogHeader>
      <DialogFooter><Button variant="outline" onClick={() => setStarterTemplate(null)}>{t("graphs.keepEditing")}</Button><Button variant="destructive" onClick={() => { if (starterTemplate) applyStarterTemplate(starterTemplate) }}>{t("editor.useTemplate")}</Button></DialogFooter>
    </DialogContent></Dialog>
    <Dialog open={confirmAction !== null} onOpenChange={open => { if (!open) setConfirmAction(null) }}><DialogContent closeLabel={t("common.close")}
      onCloseAutoFocus={event => { event.preventDefault(); if (dialogOpener.current?.isConnected) dialogOpener.current.focus({ preventScroll: true }) }}>
      <DialogHeader><DialogTitle>{confirmAction === "publish" ? t("editor.publishConfirm") : t("editor.retireConfirm")}</DialogTitle><DialogDescription>{confirmAction === "publish" ? t("editor.publishHint") : t("editor.retireDescription")}</DialogDescription></DialogHeader>
      <DialogFooter><Button variant="outline" onClick={() => setConfirmAction(null)}>{t("graphs.keepEditing")}</Button><Button variant={confirmAction === "retire" ? "destructive" : "default"} onClick={confirmAction === "publish" ? publish : retire}>{confirmAction === "publish" ? t("editor.publishShort") : t("editor.retire")}</Button></DialogFooter>
    </DialogContent></Dialog>
    <Dialog open={discardAction !== null} onOpenChange={open => { if (!open && !mutation.busy) setDiscardAction(null) }}><DialogContent closeLabel={t("common.close")}
      onCloseAutoFocus={event => { event.preventDefault(); if (dialogOpener.current?.isConnected) dialogOpener.current.focus({ preventScroll: true }) }}>
      <DialogHeader><DialogTitle>{t("graphs.discardTitle")}</DialogTitle><DialogDescription>{t("graphs.discardDescription")}</DialogDescription></DialogHeader>
      <DialogFooter><Button variant="outline" disabled={mutation.busy} onClick={() => setDiscardAction(null)}>{t("graphs.keepEditing")}</Button><Button variant="destructive" disabled={mutation.busy} onClick={() => { if (discardAction === "leave") { clearGraphEditorDraft(definition.id); onBack() } else reload() }}>{discardAction === "leave" ? t("graphs.discardLeave") : t("graphs.discardReload")}</Button></DialogFooter>
    </DialogContent></Dialog>
    <Dialog open={outcomePicker !== null} onOpenChange={open => { if (!open) closePicker() }}>
      <DialogContent closeLabel={t("common.close")} onCloseAutoFocus={event => event.preventDefault()}>
        <DialogHeader>
          <DialogTitle>{t(pendingLink ? "editor.linkChoose" : "editor.chooseOutcomeTitle")}</DialogTitle>
          <DialogDescription>
            {outcomePicker && t(pendingLink ? "editor.linkChooseHelp" : "editor.chooseOutcomeHelp", {
              source: labelOf(outcomePicker.source),
              target: outcomePicker.target === null ? t("graphs.end") : labelOf(outcomePicker.target, pendingLink?.withBlock),
            })}
          </DialogDescription>
        </DialogHeader>
        {outcomePicker && <ul className="agent-graph-outcome-picker-list">
          {outcomePicker.outcomes.filter(Boolean).map(outcome => {
            const error = pendingLink && linkError(pendingLink, outcome)
            const state = pendingLink && outcomeTransitionState(definition, pendingLink.source, outcome)
            return <li key={outcome}>
              <Button type="button" variant="outline" className="agent-graph-outcome-picker-btn"
                disabled={Boolean(error) || locked || pendingFields}
                onClick={() => {
                  setOutcomePicker(null)
                  if ("key" in outcomePicker) openTransition(outcomePicker.source, outcome, outcomePicker.key)
                  else applyLink(outcomePicker, outcome)
                }}>
                <code>{outcome}</code>
                {state && <span>{error ?? t(state === "targets" ? "editor.linkBranch" : state === "end" ? "editor.linkReplaceEnd" : "editor.linkFirst")}</span>}
              </Button>
            </li>
          })}
        </ul>}
        <DialogFooter>
          <Button type="button" variant="ghost" onClick={closePicker}>{t("editor.cancel")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
    <Dialog open={removalImpact !== null} onOpenChange={open => { if (!open) setConfirmRemoveNodeId(null) }}>
      <DialogContent closeLabel={t("common.close")}
        onCloseAutoFocus={event => {
          event.preventDefault()
          const button = removeButtonRef.current
          if (!button?.isConnected) return
          button.closest("[data-graph-step]")?.querySelector<HTMLElement>("[data-topology-node]")?.focus({ preventScroll: true })
          button.focus({ preventScroll: true })
        }}>
        <DialogHeader>
          <DialogTitle>{t("editor.removeNodeConfirmTitle", { name: removalImpact?.nodeLabel ?? "" })}</DialogTitle>
          <DialogDescription>{t("editor.removeNodeConfirmDescription")}</DialogDescription>
        </DialogHeader>
        {removalImpact && <div className="agent-graph-remove-impact">
          {removalImpact.nextEntryNode && <p className="agent-graph-impact-item"><strong>{t("editor.removeNodeEntryChanges", { name: removalImpact.nextEntryNode.label })}</strong></p>}
          {removalImpact.becomesTerminal.length > 0 && <div className="agent-graph-impact-group">
            <p>{t("editor.removeNodeBecomesTerminal")}</p>
            <ul>{removalImpact.becomesTerminal.map(item => <li key={`${item.sourceId}:${item.outcome}`}>{item.sourceLabel} · <code>{item.outcome}</code> → {t("graphs.endRun")}</li>)}</ul>
          </div>}
          {removalImpact.dropsBranch.length > 0 && <div className="agent-graph-impact-group">
            <p>{t("editor.removeNodeDropsBranch")}</p>
            <ul>{removalImpact.dropsBranch.map(item => <li key={`${item.sourceId}:${item.outcome}`}>{item.sourceLabel} · <code>{item.outcome}</code></li>)}</ul>
          </div>}
          {removalImpact.removedArtifacts.length > 0 && <div className="agent-graph-impact-group">
            <p>{t("editor.removeNodeRemovedArtifacts")}</p>
            <ul>{removalImpact.removedArtifacts.map(item => <li key={item.id}>{item.name} (<code>{item.id}</code>)</li>)}</ul>
          </div>}
          {removalImpact.removedInputRefs.length > 0 && <div className="agent-graph-impact-group">
            <p>{t("editor.removeNodeRemovedInputRefs")}</p>
            <ul>{removalImpact.removedInputRefs.map(item => <li key={`${item.nodeId}:${item.inputName}`}>{item.nodeLabel} · <code>{item.inputName}</code></li>)}</ul>
          </div>}
          {removalImpact.clearsResultContract
            ? <p className="agent-graph-impact-item">{t("editor.removeNodeClearsResultContract")}</p>
            : removalImpact.removedResultEdgesCount > 0 && <p className="agent-graph-impact-item">{t("editor.removeNodeRemovedResultEdges", { count: removalImpact.removedResultEdgesCount })}</p>}
          {!removalImpact.nextEntryNode && removalImpact.becomesTerminal.length === 0 && removalImpact.dropsBranch.length === 0 && removalImpact.removedArtifacts.length === 0 && removalImpact.removedInputRefs.length === 0 && removalImpact.removedResultEdgesCount === 0
            && <p className="ns-muted">{t("editor.removeNodeNoSideEffects")}</p>}
        </div>}
        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => setConfirmRemoveNodeId(null)}>{t("editor.cancel")}</Button>
          <Button type="button" variant="destructive" onClick={confirmRemoveBlock}>{t("editor.removeNodeAction")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
    </div>
    {openChild && <SubworkflowViewer node={openChild} parent={definition} models={models} grants={grants}
      onBack={() => { setOpenChild(null); requestFocus("block") }}
      onParentSelect={id => { setOpenChild(null); revealNode(id) }} />}
  </div>
}

/** Data dependencies are a list, not a second node map with no visible edges. */
function RevisionDataView({ definition, onSelect }: {
  definition: AgentGraphDefinitionOutput
  onSelect: (id: string) => void
}) {
  const { t } = useI18n()
  return <div className="agent-graph-data-view">
    <h3>{t("editor.dataDependenciesList")}</h3>
    {definition.needs.length > 0
      ? <ul className="agent-graph-readonly-list">{definition.needs.map(need => {
        const source = definition.nodes.find(node => node.id === need.source_node_id)
        const target = definition.nodes.find(node => node.id === need.node_id)
        const artifacts = need.artifact_ids.map(id => definition.artifact_outputs.find(output => output.id === id)?.name ?? id)
        return <li key={`${need.source_node_id}:${need.node_id}`}>
          <button type="button" className="agent-graph-data-row" onClick={() => onSelect(need.source_node_id)}>
            <span>{source?.label ?? need.source_node_id}</span>
            <span aria-hidden="true">→</span>
            <span>{target?.label ?? need.node_id}</span>
            <span className="ns-muted">{artifacts.length ? artifacts.join(", ") : t("graphFields.waitOnly")}</span>
          </button>
        </li>
      })}</ul>
      : <p className="ns-muted">{t("editor.noDataDependencies")}</p>}
    {definition.artifact_outputs.length > 0 && <section className="agent-graph-panel">
      <h3>{t("graphs.visitArtifacts")}</h3>
      <ul className="agent-graph-readonly-list">{definition.artifact_outputs.map(output => {
        const node = definition.nodes.find(item => item.id === output.node_id)
        return <li key={output.id}>{output.name} · {node?.label ?? output.node_id} (<code>{output.id}</code>)</li>
      })}</ul>
    </section>}
  </div>
}

/**
 * Immutable read-only viewer for a specific published revision `rN`.
 * Never mutates or falls back to the draft; provides an explicit action to open
 * the mutable draft when authorized.
 */
function PublishedRevisionView({
  publication, siblings, revisions, draft, models, grants, hasDraft, headingRef, onOpenRevision, onEditDraft, onRestored, onBack,
}: {
  publication: GraphPublication
  siblings: readonly GraphPublication[]
  revisions: readonly GraphRevisionSummary[]
  draft?: GraphDraft
  models: readonly ModelDescriptor[]
  grants: readonly ConnectionView[]
  hasDraft: boolean
  headingRef?: React.RefObject<HTMLHeadingElement | null>
  onOpenRevision: (revision: number) => void
  onEditDraft: () => void
  onRestored?: (published: boolean, newRevision?: number) => void
  onBack: () => void
}) {
  const { t } = useI18n()
  const { definition, graph } = publication
  const [openChild, setOpenChild] = useState<Extract<AgentGraphDefinitionOutput["nodes"][number], { kind: "subworkflow" }> | null>(null)
  const [selected, setSelected] = useState(definition.entry_node_id)
  const [view, setView] = useState<"diagram" | "list" | "data">("diagram")
  const [pane, setPane] = useState<EditorPane>("stage")
  const [compareRevision, setCompareRevision] = useState<number | null>(null)
  const [compareResult, setCompareResult] = useState<{ revision: number; diff: GraphDiff } | null>(null)
  const [compareError, setCompareError] = useState("")
  const [compareLoading, setCompareLoading] = useState(false)
  const [rollbackNotice, setRollbackNotice] = useState("")
  const [rollbackError, setRollbackError] = useState("")
  const compact = useCompact(workbenchCompact)
  const inspectorTitle = useRef<HTMLHeadingElement>(null)
  const inspectorBody = useRef<HTMLDivElement>(null)
  const openButton = useRef<HTMLButtonElement>(null)
  const returnFocus = useRef<HTMLElement | null>(null)
  const mutation = useMutation()
  const current = definition.nodes.find(item => item.id === selected) ?? definition.nodes[0]
  const CurrentGlyph = graphNodeGlyphs[current.kind]
  const stageNodes = definition.nodes.map(item => ({
    step: item,
    childSteps: item.kind === "subworkflow" ? siblings.find(publication => publication.graph.id === item.graph_id && publication.graph.revision === item.revision)?.definition.nodes.length : undefined,
    id: item.id,
    kind: item.kind,
    label: item.label,
    modelLabel: "selection" in item && item.selection
        ? (models.find(model => model.alias === item.selection?.model)?.label ?? item.selection.model)
        : t(nodeKindLabelKeys[item.kind]),
    delivery: item.kind === "evidence_gate" && item.delivery ? item.delivery.process_id : undefined,
  }))
  const entryLabel = definition.nodes.find(item => item.id === definition.entry_node_id)?.label ?? definition.entry_node_id
  const nodeOutgoing = definition.edges.filter(edge => edge.source_node_id === current.id)
  const nodeNeeds = definition.needs.filter(need => need.node_id === current.id)
  const nodeArtifacts = definition.artifact_outputs.filter(output => output.node_id === current.id)

  useEffect(() => { inspectorBody.current?.scrollTo(0, 0) }, [current.id, pane])
  useEffect(() => {
    if (!compact) return
    if (pane === "inspector") {
      inspectorTitle.current?.focus({ preventScroll: true })
    } else if (returnFocus.current) {
      const target = returnFocus.current.isConnected ? returnFocus.current : openButton.current
      returnFocus.current = null
      target?.focus({ preventScroll: true })
    }
  }, [compact, pane])

  const openInspector = () => {
    if (!compact) return
    const active = document.activeElement
    returnFocus.current = active instanceof HTMLElement && active.closest(".agent-graph-stage") ? active : openButton.current
    setPane("inspector")
  }
  const selectStep = (id: string) => {
    setSelected(id)
    if (view !== "diagram") openInspector()
  }

  const exportCurrent = () => {
    void mutation.run(() => downloadGraphDocument(graph), () => {})
  }

  const otherRevisions = revisions.filter(item => item.graph.revision !== graph.revision)

  useEffect(() => {
    if (compareRevision === null) {
      setCompareResult(null)
      setCompareError("")
      return
    }
    const controller = new AbortController()
    setCompareLoading(true)
    setCompareError("")
    void readGraphPublication({ id: graph.id, revision: compareRevision }, controller.signal)
      .then(other => {
        if (controller.signal.aborted) return
        setCompareResult({ revision: compareRevision, diff: diffAgentGraphs(other.definition, definition) })
      })
      .catch(reason => {
        if (controller.signal.aborted) return
        setCompareResult(null)
        setCompareError(reason instanceof Error ? reason.message : t("editor.diff.loadFailed"))
      })
      .finally(() => {
        if (!controller.signal.aborted) setCompareLoading(false)
      })
    return () => controller.abort()
  }, [compareRevision, definition, graph.id, t])

  const restoreRevision = async (publish: boolean) => {
    if (!draft) return
    const prompt = publish
      ? t("editor.rollback.confirmPublish", { revision: graph.revision })
      : t("editor.rollback.confirmDraft", { revision: graph.revision })
    if (!window.confirm(prompt)) return
    setRollbackNotice("")
    setRollbackError("")
    let outcome: { draft: GraphDraft; publication?: GraphPublication | null } | null = null
    await mutation.run(
      async () => {
        const response = await sendJson(
          `/api/settings/agent-graphs/${encodeURIComponent(graph.id)}/revisions/${graph.revision}/rollback`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ expected_version: draft.version, publish }),
          },
        )
        outcome = await readJson(response) as { draft: GraphDraft; publication?: GraphPublication | null }
      },
      () => {
        const result = outcome
        if (publish && result?.publication) {
          setRollbackNotice(t("editor.rollback.donePublish", { revision: graph.revision, newRevision: result.publication.graph.revision }))
          onRestored?.(true, result.publication.graph.revision)
        } else {
          setRollbackNotice(t("editor.rollback.doneDraft", { revision: graph.revision }))
          onRestored?.(false)
        }
      },
    )
    if (mutation.error) {
      setRollbackError(mutation.error)
    }
  }

  return <div className="agent-graphs-page agent-graph-editor agent-graph-revision-view">
    <div className="agent-graph-parent-view" hidden={openChild !== null}>
    <header className="agent-graph-bar">
      <div className="agent-graph-bar-id">
        <Button variant="ghost" size="sm" className="agent-graph-back" title={t("graphs.back")} aria-label={t("graphs.back")}
          onClick={() => { if (window.history.length > 1) window.history.back(); else onBack() }}><ArrowLeft /><span>{t("graphs.back")}</span></Button>
        <div className="agent-graph-bar-title">
          <GraphRouteHeading title={definition.name.trim() || graph.id} headingRef={headingRef} />
          <p className="agent-graph-editor-state">
            {t("graphs.revision", { number: formatNumber(graph.revision) })} · {t("graphs.readOnlyRevision")} · <code>{graph.id}</code>
          </p>
        </div>
      </div>
      <div className="agent-graph-bar-actions">
        {otherRevisions.length > 0 && (
          <label className="agent-graph-compare-picker">
            <span className="sr-only">{t("editor.diff.compareWith")}</span>
            <select
              aria-label={t("editor.diff.compareWith")}
              value={compareRevision ?? ""}
              onChange={event => {
                const raw = event.target.value
                setCompareRevision(raw ? Number(raw) : null)
              }}
            >
              <option value="">{t("editor.diff.compareWith")}</option>
              {otherRevisions.map(item => (
                <option key={item.graph.revision} value={item.graph.revision}>
                  {t("graphs.revision", { number: formatNumber(item.graph.revision) })}
                </option>
              ))}
            </select>
          </label>
        )}
        <Button type="button" variant="outline" size="sm" disabled={mutation.busy} onClick={exportCurrent}>{t("editor.export")}</Button>
        {draft && draft.access.can_edit && (
          <Button type="button" variant="outline" size="sm" disabled={mutation.busy} onClick={() => void restoreRevision(false)}>
            <RotateCcw size={14} aria-hidden="true" /><span>{t("editor.rollback.toDraft")}</span>
          </Button>
        )}
        {draft && draft.access.can_manage && (
          <Button type="button" variant="outline" size="sm" disabled={mutation.busy} onClick={() => void restoreRevision(true)}>
            <RotateCcw size={14} aria-hidden="true" /><span>{t("editor.rollback.andPublish")}</span>
          </Button>
        )}
        {hasDraft && <Button type="button" size="sm" onClick={onEditDraft}><Pencil size={14} aria-hidden="true" /><span>{t("graphs.editDraft")}</span></Button>}
      </div>
    </header>
    {rollbackNotice && <p className="agent-graph-editor-state" role="status">{rollbackNotice}</p>}
    {(rollbackError || mutation.error) && <p className="error" role="alert">{rollbackError || mutation.error}</p>}
    {compareRevision !== null && (
      <section className="agent-graph-diff-panel" aria-label={t("editor.diff.compareWith")}>
        {compareLoading && <p role="status">{t("graphs.loading")}</p>}
        {compareError && <p className="error" role="alert">{compareError}</p>}
        {compareResult && !compareResult.diff.hasChanges && <p>{t("editor.diff.noChanges")}</p>}
        {compareResult && compareResult.diff.hasChanges && (
          <div className="agent-graph-diff-body">
            {compareResult.diff.metadata.length > 0 && (
              <div>
                <strong>{t("editor.diff.metadata")}:</strong>{" "}
                {compareResult.diff.metadata.map(item => item.field).join(", ")}
              </div>
            )}
            {compareResult.diff.nodes.length > 0 && (
              <div>
                <strong>{t("editor.diff.nodes")}:</strong>
                <ul>
                  {compareResult.diff.nodes.map(node => (
                    <li key={node.id}>
                      <code>{node.id}</code> ({node.label}) — {t(`editor.diff.${node.status}`)}
                      {node.changes.length > 0 ? `: ${node.changes.map(c => c.field).join(", ")}` : ""}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {compareResult.diff.edges.length > 0 && (
              <div>
                <strong>{t("editor.diff.edges")}:</strong>{" "}
                {compareResult.diff.edges.map(edge => `${edge.source_node_id}:${edge.on_outcome} (${t(`editor.diff.${edge.status}`)})`).join(", ")}
              </div>
            )}
            {compareResult.diff.needs.length > 0 && (
              <div>
                <strong>{t("editor.diff.needs")}:</strong>{" "}
                {compareResult.diff.needs.map(item => `${item.key} (${t(`editor.diff.${item.status}`)})`).join(", ")}
              </div>
            )}
            {compareResult.diff.artifact_outputs.length > 0 && (
              <div>
                <strong>{t("editor.diff.artifacts")}:</strong>{" "}
                {compareResult.diff.artifact_outputs.map(item => `${item.key} (${t(`editor.diff.${item.status}`)})`).join(", ")}
              </div>
            )}
          </div>
        )}
      </section>
    )}
    <div className="agent-graph-workbench" data-pane={pane}>
      <section className="agent-graph-stage" aria-label={t("editor.stepStructure")}>
        <div className="agent-graph-stage-bar">
          <h2>{t("editor.stepStructure")}</h2>
          <Button ref={openButton} type="button" variant="ghost" size="sm" className="agent-graph-stage-open"
            aria-label={t("graphs.stepSettings")} onClick={openInspector}>
            <Settings2 aria-hidden="true" /><span>{t("graphs.stepSettings")}</span>
          </Button>
          <p className="agent-graph-stage-meta">{t("graphs.nodes", { count: definition.nodes.length })} · {t("graphs.entry")}: {entryLabel}</p>
          <div className="agent-graph-stage-views" role="group" aria-label={t("editor.stepStructure")}>
            <Button type="button" size="sm" variant="outline" aria-pressed={view === "diagram"} onClick={() => setView("diagram")}>{t("graphs.viewDiagram")}</Button>
            <Button type="button" size="sm" variant="outline" aria-pressed={view === "list"} onClick={() => setView("list")}>{t("graphs.viewList")}</Button>
            <Button type="button" size="sm" variant="outline" aria-pressed={view === "data"} onClick={() => setView("data")}>{t("graphs.dataView")}</Button>
          </div>
        </div>
        {view === "data"
          ? <RevisionDataView definition={definition} onSelect={selectStep} />
          : <AgentGraphTopology
            nodes={stageNodes}
            mode="transitions"
            view={view}
            showViewToggle={false}
            edges={definition.edges.map(edge => ({ id: edge.id, source: edge.source_node_id, target: edge.target_node_id, label: edge.on_outcome }))}
            entry={definition.entry_node_id}
            selected={current.id}
            onSelect={selectStep}
            workbench />}
      </section>
      <aside className="agent-graph-inspector" aria-label={t("editor.inspector")} onKeyDown={event => {
        if (compact && event.key === "Escape" && !event.defaultPrevented) {
          event.preventDefault()
          setPane("stage")
        }
      }}>
        {compact && <div className="agent-graph-inspector-bar">
          <Button type="button" variant="ghost" size="sm" className="agent-graph-inspector-back"
            aria-label={t("editor.backToStage")} onClick={() => setPane("stage")}>
            <ArrowLeft aria-hidden="true" /><span>{t("editor.backToStage")}</span>
          </Button>
        </div>}
        <div ref={inspectorBody} className="agent-graph-inspector-body agent-graph-inspector-panel">
          <div className="agent-graph-block-head">
            <span className="agent-graph-block-glyph" aria-hidden="true"><CurrentGlyph data-block-kind={current.kind} /></span>
            <div className="agent-graph-block-title">
              <h3 ref={inspectorTitle} tabIndex={-1}>{current.label}</h3>
              <p className="agent-graph-block-meta">{t(nodeKindLabelKeys[current.kind])} · <code>{current.id}</code>{current.id === definition.entry_node_id ? ` · ${t("graphs.entry")}` : ""}</p>
            </div>
          </div>
          {current.kind === "subworkflow" ? <SubworkflowSummary node={current} definition={definition}
            onOpen={() => setOpenChild(current)} onSelect={id => { setSelected(id); setPane("inspector") }} /> : <>
          <GraphStepSettings key={current.id} step={current} definition={definition} models={models} grants={grants} />
          <section className="agent-graph-panel">
            <h3>{t("graphs.outgoingRoutes")}</h3>
            {nodeOutgoing.length > 0
              ? <ul className="agent-graph-readonly-list">{nodeOutgoing.map(edge => {
                const target = definition.nodes.find(node => node.id === edge.target_node_id)
                return <li key={edge.id}><code>{edge.on_outcome}</code> → {edge.target_node_id === null ? t("graphs.endRun") : target?.label ?? edge.target_node_id}</li>
              })}</ul>
              : <p className="ns-muted">{t("graphs.noOutgoingRoutes")}</p>}
          </section>
          </>}
          <section className="agent-graph-panel">
            <h3>{t("graphs.nodeData")}</h3>
            {nodeNeeds.length > 0
              ? <ul className="agent-graph-readonly-list">{nodeNeeds.map(need => {
                const source = definition.nodes.find(node => node.id === need.source_node_id)
                const names = need.artifact_ids.map(id => definition.artifact_outputs.find(output => output.id === id)?.name ?? id)
                return <li key={need.source_node_id}>{source?.label ?? need.source_node_id}: {names.length ? names.join(", ") : t("graphFields.waitOnly")}</li>
              })}</ul>
              : <p className="ns-muted">{t("graphFields.noDependencies")}</p>}
            {nodeArtifacts.length > 0 && <ul className="agent-graph-readonly-list">{nodeArtifacts.map(item => (
              <li key={item.id}><strong>{item.name}</strong> (<code>{item.id}</code>)</li>
            ))}</ul>}
          </section>
          <GraphExecutionStages definition={definition} />
          {siblings.length > 1 && <section className="agent-graph-panel">
            <h3>{t("graphs.otherRevisions")}</h3>
            <ul className="agent-graph-revisions">
              {siblings.map(item => <li key={item.graph.revision}>
                <strong>{t("graphs.revision", { number: formatNumber(item.graph.revision) })}</strong>
                <span>{t("graphs.nodes", { count: item.definition.nodes.length })}</span>
                {item.graph.revision !== graph.revision && <Button type="button" variant="outline" size="sm"
                  onClick={() => onOpenRevision(item.graph.revision)}>{t("graphs.viewRevision")}</Button>}
              </li>)}
            </ul>
          </section>}
        </div>
      </aside>
    </div>
    </div>
    {openChild && <SubworkflowViewer node={openChild} parent={definition} models={models} grants={grants}
      onBack={() => { setOpenChild(null); requestAnimationFrame(() => inspectorTitle.current?.focus()) }}
      onParentSelect={id => { setOpenChild(null); setSelected(id); setPane("inspector"); requestAnimationFrame(() => inspectorTitle.current?.focus()) }} />}
  </div>
}
