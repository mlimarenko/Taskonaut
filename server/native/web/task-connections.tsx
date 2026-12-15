import React, { useEffect, useRef, useState } from "react"
import { Button, Input } from "@/components/ui"
import { getAgentGraphConnections, type GraphReference, type NewMessage } from "./generated/api"
import { useResource } from "./settings-state"
import { useI18n } from "./i18n"
import { activeProcessConnections, processConnectionsReady } from "./process-launch-state"

export type TaskConnectionsPersistence = {
  initial?: { graphKey: string; value: string } | null
  onChange?: (next: { graphKey: string; value: string } | null) => void
}

export function useTaskConnections(
  scope: string,
  graph: GraphReference | null,
  visibility: "private" | "shared",
  sessionId?: string,
  persistence?: TaskConnectionsPersistence,
) {
  const graphKey = graph ? `${graph.id}:${graph.revision}` : ""
  const key = graph ? JSON.stringify([scope, graph.id, graph.revision, sessionId ?? null, visibility]) : null
  const issueScopeKey = graph ? JSON.stringify([scope, graph.id, graph.revision, sessionId ?? null]) : null
  const preview = useResource(key, async signal => {
    if (!graph) throw new Error("Missing graph")
    const { data } = await getAgentGraphConnections({
      path: { graph_id: graph.id, revision: graph.revision },
      query: sessionId ? { session_id: sessionId } : { visibility }, signal,
    })
    if (data.graph.id !== graph.id || data.graph.revision !== graph.revision) throw new Error("Graph revision mismatch")
    return data
  })
  const [issueDraft, setIssueDraft] = useState<{ key: string | null; value: string }>({ key: null, value: "" })
  const hydrated = useRef(false)
  const previousGraphKey = useRef("")
  const onChangeRef = useRef(persistence?.onChange)
  onChangeRef.current = persistence?.onChange

  useEffect(() => {
    if (!graphKey) return
    if (!hydrated.current) {
      hydrated.current = true
      previousGraphKey.current = graphKey
      if (persistence?.initial && persistence.initial.graphKey === graphKey) {
        setIssueDraft({ key: issueScopeKey, value: persistence.initial.value })
      }
      return
    }
    if (previousGraphKey.current && previousGraphKey.current !== graphKey) {
      previousGraphKey.current = graphKey
      setIssueDraft({ key: issueScopeKey, value: "" })
      onChangeRef.current?.(null)
    }
  }, [graphKey, issueScopeKey, persistence?.initial])

  const restored = !hydrated.current && persistence?.initial && persistence.initial.graphKey === graphKey
    ? persistence.initial.value
    : ""
  const issueText = issueDraft.key === issueScopeKey ? issueDraft.value : restored
  const eligible = preview.data?.connections.filter(row => row.kind === "youtrack" && row.supports_youtrack_issue_scope) ?? []
  const grant = eligible.length === 1 ? eligible[0].id : null
  const issueId = issueText.trim()
  const issueValid = !issueId || Boolean(grant && /^[A-Z][A-Z0-9_]*-[1-9]\d*$/.test(issueId) && issueId.length <= 200)
  const issue: NewMessage["youtrack_issue"] = grant && issueId && issueValid ? { grant_id: grant, issue_id: issueId } : undefined
  return { preview, issueText, issue, issueValid, grant, issueConnection: eligible.length === 1 ? eligible[0] : null,
    setIssue: (value: string) => {
      setIssueDraft({ key: issueScopeKey, value })
      if (graphKey) onChangeRef.current?.(value ? { graphKey, value } : null)
    } }
}

function RequiredConnectionNotice({ excluded }: { excluded?: boolean }) {
  const { t } = useI18n()
  return <p role="alert">{excluded ? <>
    {t("graphs.excludedRequiredConnection")} <Button size="sm" variant="outline" asChild>
      <a href="#settings/general">{t("connections.generalPreferences")}</a>
    </Button>
  </> : t("graphs.missingRequiredConnections")}</p>
}

export function TaskConnectionsSettings({ state, pinned, pinnedIssue, issueScoped }: {
  state: ReturnType<typeof useTaskConnections>; pinned: boolean; pinnedIssue?: NewMessage["youtrack_issue"]; issueScoped: boolean
}) {
  const { t } = useI18n()
  const { preview } = state
  const required = preview.data?.issue_required ?? false
  const issue = pinned ? pinnedIssue : state.issue
  const active = activeProcessConnections(preview.data?.connections ?? [], issue, issueScoped)
  return <section className="process-launch-connections">
    <h3>{t("settings.connections")}</h3>
    {preview.loading ? <p role="status">{t("connections.loading")}</p>
      : preview.error ? <div role="alert">{t("connections.loadFailed")} <Button type="button" size="sm" variant="outline" onClick={preview.refresh}>{t("connections.retry")}</Button></div>
      : active.length ? <ul>{active.map(row => <li key={row.id}>{row.name}</li>)}</ul>
      : <p>{t("graphs.noDeclaredConnections")}</p>}
    {preview.data?.missing_required ? <RequiredConnectionNotice excluded={preview.data.required_excluded} /> : null}
    {preview.data?.missing_optional ? <p role="status">{t("graphs.missingOptionalConnections")}</p> : null}
    {!pinned && state.grant && <label className="process-launch-field">
      <span>{t("connections.onlyIssue")} · {state.issueConnection?.name}{required ? " *" : ""}</span>
      <Input data-launch-field="youtrack-issue" value={state.issueText} onChange={event => state.setIssue(event.target.value)} autoComplete="off" spellCheck={false}
        placeholder="PROJECT-123" maxLength={200} aria-invalid={!state.issueValid} />
      <span>{t(required ? "connections.issueRequired" : "graphs.issueScopeHelp")}</span>
      {!state.issueValid && <span className="error">{t("connections.issueIdNeeded")}</span>}
    </label>}
  </section>
}

export function TaskConnectionsNotice({ state }: {
  state: ReturnType<typeof useTaskConnections>
}) {
  const { t } = useI18n()
  const { preview } = state
  const required = preview.data?.issue_required ?? false
  if (preview.loading) return <p role="status">{t("connections.loading")}</p>
  if (preview.error) return <div role="alert">{t("connections.loadFailed")} <Button type="button" size="sm" variant="outline" onClick={preview.refresh}>{t("connections.retry")}</Button></div>
  if (preview.data?.missing_required) return <RequiredConnectionNotice excluded={preview.data.required_excluded} />
  if (required && !state.grant) return <p role="alert">{t("connections.issueUnavailable")}</p>
  if (required && !state.issue) return <p role="status">{t("connections.issueRequired")}</p>
  if (!state.issueValid) return <p role="status">{t("connections.issueIdNeeded")}</p>
  if (preview.data?.missing_optional) return <p role="status">{t("graphs.missingOptionalConnections")}</p>
  return null
}

export function taskConnectionsReady(state: ReturnType<typeof useTaskConnections>) {
  const { preview } = state
  return processConnectionsReady(Boolean(!preview.loading && !preview.error && preview.data), preview.data?.missing_required ?? 0,
    preview.data?.issue_required ?? false, state.issueValid, state.issue)
}
