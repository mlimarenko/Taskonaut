import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import type { GraphParameterOutput, GraphPublication, ModelDescriptor } from "./generated/api"
import { LaunchBlockerNotice, ProcessLaunchControl, ProcessLaunchSettingsBody, useLaunchParameters } from "./process-launch"
import { launchBlocker, parseLaunchParameters } from "./process-launch-state"
import type { useAgentGraphSelection } from "./agent-graph-selection"
import { TaskConnectionsNotice, type useTaskConnections } from "./task-connections"
import { setLocale } from "./i18n"
import { SessionUpdates } from "./session-updates"

const model: ModelDescriptor = {
  alias: "gpt-5",
  provider: "openai",
  protocol: "responses",
  selectable: true,
  supported_efforts: ["low", "medium", "high"],
  default_effort: "medium",
}

function makePublication(id: string, name: string, revision: number, parameters: GraphParameterOutput[] = []): GraphPublication {
  return {
    author_id: "user-1",
    created_at: "2026-01-01T00:00:00Z",
    digest: "sha256:abc",
    graph: { id, revision },
    definition: {
      id,
      name,
      entry_node_id: "entry",
      entries: [],
      nodes: [{
        id: "entry",
        kind: "agent",
        label: "Entry",
        selection: { model: "gpt-5", effort: "medium" },
        outcomes: ["done"],
        connector_reads_only: false,
        instructions: "",
        skills: [],
        tools: [],
        artifact_outputs: [],
      }],
      edges: [{ id: "e1", source_node_id: "entry", on_outcome: "done", target_node_id: null }],
      artifact_outputs: [],
      needs: [],
      parameters,
      limits: { visits: 32, transitions: 32, model_steps: 100, inference_requests: 100, tool_calls: 256, deadline_seconds: 3600 },
      allow_entry_override: false,
      require_youtrack_issue: false,
      result_contract: null,
      system_policy: "native-v1",
    },
  }
}

function makeGraphState(options: { pinned?: boolean; publications?: GraphPublication[]; selectedIndex?: number } = {}): ReturnType<typeof useAgentGraphSelection> {
  const publications = options.publications ?? [
    makePublication("long-process-id", "Very Long Process Name That Should Not Appear Directly In Composer Toolbar", 5),
    makePublication("second-process", "Second Process", 2),
  ]
  const current = publications[options.selectedIndex ?? 0]
  return {
    catalog: {
      data: {
        models: [model],
        publications,
        selected: current.graph,
        persisted: null,
        workspaceDefault: publications[0].graph,
        instance: Boolean(options.pinned),
        parameters: options.pinned ? { target: "prod" } : {},
        youtrackIssue: null,
      },
      loading: false,
      error: null,
      refresh: () => {},
    },
    reference: current.graph,
    connectionGraph: current.graph,
    controlRef: React.createRef(), noticeRef: React.createRef(), retry: null,
    publication: current,
    choices: publications.map((pub, idx) => ({
      graph: pub.graph,
      name: pub.definition.name,
      latestRevision: pub.graph.revision,
      workspaceDefault: idx === 0,
      retained: idx === 0,
      available: true,
    })),
    entry: current.definition.nodes[0],
    effective: { model: "gpt-5", effort: "medium" },
    override: null,
    canOverride: false,
    supportedEntry: true,
    modelAvailable: true,
    effortSupported: true,
    ready: true,
    choose: () => {},
    chooseModel: () => {},
    admission: () => ({ graph: current.graph, selection: null }),
    dialogEntry: true,
    consumeDraft: () => {},
  }
}

function makeParameters(declarations: GraphParameterOutput[] = [], raw: Record<string, string> = {}): ReturnType<typeof useLaunchParameters> {
  const parsed = parseLaunchParameters(declarations, raw)
  return { declarations, raw, values: parsed.values, valid: parsed.valid, issues: parsed.issues, setValue: () => {} }
}

function makeConnections(): ReturnType<typeof useTaskConnections> {
  return {
    preview: {
      data: { graph: { id: "long-process-id", revision: 5 }, connections: [], missing_required: 0, missing_optional: 0, issue_required: false, required_excluded: false },
      loading: false,
      error: "",
      refresh: () => {},
    },
    issueText: "",
    issue: undefined,
    issueValid: true,
    grant: null,
    issueConnection: null,
    setIssue: () => {},
  }
}

test("private chat previews folder defaults without submitting them or changing the publication", () => {
  const fields: GraphParameterOutput[] = [
    { key: "project", label: "Project", type: "string", required: true, default: null, choices: [], folder_defaults: { Reports: "0-15" } },
    { key: "count", label: "Count", type: "integer", required: true, default: 1, choices: [], folder_defaults: { Reports: 0 } },
    { key: "active", label: "Active", type: "boolean", required: true, default: true, choices: [], folder_defaults: { Reports: false } },
  ]
  const publications = [makePublication("report", "Report", 1, fields)]
  const chat = { id: "c", title: "", archived: false, status: "running", model: "", active_turn: null,
    visibility: "private", surface: "web", owner_id: "u", folder: "Reports" }
  function Preview({ session = chat, pinned = false }) {
    const graph = makeGraphState({ publications, pinned })
    const params = useLaunchParameters(graph, "c", { session, userId: "u" })
    assert.deepEqual(params.values, {})
    if (!params.valid) return <>blocked</>
    assert.deepEqual(params.declarations.map(field => field.default), ["0-15", 0, false])
    assert.deepEqual(parseLaunchParameters(params.declarations, { project: "0-16" }).values, { project: "0-16" })
    return <ProcessLaunchSettingsBody graph={graph} parameters={params} connections={makeConnections()} />
  }
  assert.match(renderToStaticMarkup(<Preview />), /value="0-15"/)
  assert.equal(fields[0].default, null)
  for (const patch of [{ visibility: "shared" }, { owner_id: "other" }, { surface: "slack" },
    { folder: "reports" }, { folder: "constructor" }, { folder: "" }]) {
    assert.equal(renderToStaticMarkup(<Preview session={{ ...chat, ...patch }} />), "blocked")
  }
  assert.equal(renderToStaticMarkup(<Preview pinned />), "blocked")
})

test("launch waits for queued moves and rolls back a failed folder change", async () => {
  const session = { id: "c", title: "", archived: false, status: "running", owner_id: "u", folder: "" }
  const updates = new SessionUpdates(async (_, patch) => {
    if (patch.folder === "Other") throw new Error("move rejected")
  }, () => {})
  const first = updates.update(session, { folder: "Reports" })
  const second = updates.update(session, { folder: "Other" })
  assert.equal(updates.moving(session.id), true)
  await first
  assert.equal(updates.moving(session.id), true)
  await assert.rejects(second, /move rejected/)
  assert.equal(updates.moving(session.id), false)
  assert.equal(updates.apply(session).folder, "Reports")
})

test("only a selection blocker links to general settings", () => {
  const state = makeConnections()
  state.preview.data!.missing_required = 1
  assert.doesNotMatch(renderToStaticMarkup(<TaskConnectionsNotice state={state} />), /#settings\/general/)
  state.preview.data!.required_excluded = true
  assert.match(renderToStaticMarkup(<TaskConnectionsNotice state={state} />), /href="#settings\/general"/)
})

test("composer renders only one launch settings button without inline combobox, process name, or revision badge", () => {
  for (const [locale, expectedLabel] of [["en", "Process settings"], ["ru", "Настройки процесса"]] as const) {
    setLocale(locale)
    for (const pinned of [false, true]) {
      const markup = renderToStaticMarkup(
        <ProcessLaunchControl graph={makeGraphState({ pinned })} parameters={makeParameters()} connections={makeConnections()} />,
      )
      assert.match(markup, new RegExp(expectedLabel))
      assert.doesNotMatch(markup, /role="combobox"/)
      assert.doesNotMatch(markup, /Very Long Process Name/)
      assert.doesNotMatch(markup, /\br5\b/)
      const buttonMatches = markup.match(/<button\b/g) ?? []
      assert.equal(buttonMatches.length, 1, `expected exactly one button in composer (${locale}, pinned=${pinned})`)
    }
  }
})

test("the composer offers a visible process choice before there is anything to configure", () => {
  const graph = makeGraphState()
  graph.reference = null
  graph.connectionGraph = null
  graph.publication = undefined
  graph.effective = null
  graph.choices = graph.choices.filter(choice => !choice.workspaceDefault)
  const props = { graph, parameters: makeParameters(), connections: makeConnections() }
  for (const [locale, label] of [["en", "Choose a process"], ["ru", "Выберите процесс"]] as const) {
    setLocale(locale)
    assert.ok(renderToStaticMarkup(<ProcessLaunchControl {...props} />).includes(`>${label}<`))
    const body = renderToStaticMarkup(<ProcessLaunchSettingsBody {...props} />)
    assert.match(body, /role="combobox"/)
    assert.doesNotMatch(body, /process-launch-connections|process-launch-details/)
  }
  const hidden = graph.choices.map(choice => choice.graph.id)
  assert.equal(renderToStaticMarkup(<ProcessLaunchControl {...props} hiddenGraphIds={hidden} />), "")
})

test("an unavailable revision keeps its identity without showing connection settings", () => {
  setLocale("en")
  const graph = makeGraphState()
  graph.publication = undefined
  graph.connectionGraph = null
  graph.effective = null
  graph.choices[0].available = false
  const body = renderToStaticMarkup(<ProcessLaunchSettingsBody graph={graph} parameters={makeParameters()} connections={makeConnections()} />)
  assert.match(body, /model-selection-unavailable/)
  assert.match(body, /<details[^>]*>[\s\S]*r5[\s\S]*long-process-id/)
  assert.doesNotMatch(body, /process-launch-connections/)
})

test("launch settings body shows process selector first, parameters below, and revision inside details", () => {
  setLocale("en")
  const params: GraphParameterOutput[] = [
    { key: "target", label: "Target Environment", type: "string", required: true, default: null, choices: [] },
    { key: "retries", label: "Retries", type: "integer", required: false, default: 0, choices: [] },
  ]
  const pub = makePublication("deploy-graph", "Deploy Service", 7, params)
  const markup = renderToStaticMarkup(
    <ProcessLaunchSettingsBody
      graph={makeGraphState({ pinned: false, publications: [pub] })}
      parameters={makeParameters(params)}
      connections={makeConnections()}
    />,
  )
  const processIndex = markup.indexOf('role="combobox"')
  const paramsIndex = markup.indexOf("Target Environment")
  const detailsIndex = markup.indexOf("<details")
  assert.ok(processIndex >= 0, "expected process combobox inside launch settings")
  assert.ok(paramsIndex > processIndex, "expected parameters below process selector")
  assert.ok(detailsIndex > paramsIndex, "expected revision details after parameters")
  assert.match(markup, /process-launch-connections/)
  assert.match(markup, /<details[^>]*>[\s\S]*r7[\s\S]*deploy-graph[\s\S]*<\/details>/)
})

test("started conversation renders chosen process and parameters as read-only", () => {
  setLocale("ru")
  const params: GraphParameterOutput[] = [
    { key: "target", label: "Среда", type: "string", required: true, default: null, choices: [] },
  ]
  const pub = makePublication("deploy-graph", "Деплой", 3, params)
  const markup = renderToStaticMarkup(
    <ProcessLaunchSettingsBody
      graph={makeGraphState({ pinned: true, publications: [pub] })}
      parameters={makeParameters(params)}
      connections={makeConnections()}
    />,
  )
  assert.doesNotMatch(markup, /role="combobox"/)
  assert.match(markup, /class="process-launch-readonly"[^>]*>Деплой</)
  assert.match(markup, /<input[^>]*disabled/)
  assert.match(markup, /r3/)
})

test("launch blocker notice names missing parameter and exposes clickable settings action in EN and RU", () => {
  const params: GraphParameterOutput[] = [
    { key: "branch", label: "Target branch", type: "string", required: true, default: null, choices: [] },
  ]
  const parsed = parseLaunchParameters(params, {})
  const blocker = launchBlocker(parsed.issues, {
    loading: false, error: false, hasData: true, missingRequired: 0,
    issueRequired: false, hasGrant: false, issueValid: true, hasIssue: false,
  })
  for (const [locale, actionLabel] of [["en", "Fill in settings"], ["ru", "Заполнить в настройках"]] as const) {
    setLocale(locale)
    const markup = renderToStaticMarkup(
      <LaunchBlockerNotice blocker={blocker} connections={makeConnections()} onOpenSettings={() => {}} />,
    )
    assert.match(markup, /Target branch/)
    assert.match(markup, new RegExp(`<button[^>]*>${actionLabel}</button>`))
  }
  const bodyMarkup = renderToStaticMarkup(
    <ProcessLaunchSettingsBody
      graph={makeGraphState({ pinned: false, publications: [makePublication("p", "P", 1, params)] })}
      parameters={makeParameters(params)}
      connections={makeConnections()}
    />,
  )
  assert.match(bodyMarkup, /data-launch-field="param:branch"/)
})

test("multiline parameters render textarea and large optional sets collapse into details", () => {
  setLocale("ru")
  const params: GraphParameterOutput[] = [
    { key: "issue_key", label: "Задача", type: "string", required: true, default: null, choices: [] },
    { key: "files", label: "Файлы", type: "string", required: false, multiline: true, default: "", choices: [] },
    { key: "opt_a", label: "Опция A", type: "string", required: false, default: "a", choices: [] },
    { key: "opt_b", label: "Опция B", type: "string", required: false, default: "b", choices: [] },
    { key: "opt_c", label: "Опция C", type: "string", required: false, default: "c", choices: [] },
    { key: "opt_d", label: "Опция D", type: "string", required: false, default: "d", choices: [] },
    { key: "opt_e", label: "Опция E", type: "string", required: false, default: "e", choices: [] },
  ]
  const markup = renderToStaticMarkup(
    <ProcessLaunchSettingsBody
      graph={makeGraphState({ pinned: false, publications: [makePublication("p", "P", 1, params)] })}
      parameters={makeParameters(params, { files: "a.py\nb.py" })}
      connections={makeConnections()}
    />,
  )
  assert.match(markup, /<textarea[^>]*data-launch-field="param:files"[^>]*>a\.py\nb\.py<\/textarea>/)
  assert.match(markup, /class="process-launch-advanced"/)
  assert.match(markup, /Дополнительные параметры \(5\)/)
})
