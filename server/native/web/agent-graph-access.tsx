import React, { useEffect, useId, useMemo, useState } from "react"
import { Check } from "lucide-react"
import { GraphLoadNotice } from "./agent-graph-retry"
import { Button, Checkbox } from "@/components/ui"
import { Card } from "@/components/ui/card"
import { ProductListSearch, useListSearch } from "./product-list"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { ApiError } from "./api"
import { updateAgentGraphAccess, type GraphAccess, type GraphDraft, type GraphUser } from "./generated/api"
import { useI18n } from "./i18n"
import { useMutation } from "./settings-state"
import {
  graphAccessChanged, graphAccessDraft, graphUserRole, normalizeGraphAccess, setGraphUserRole, setGraphVisibility,
  graphVisibilityHelpKey, graphVisibilityKey, type GraphAccessDraft, type GraphUserRole,
} from "./agent-graph-access-model"

export function graphUserLabel(users: readonly GraphUser[], id: string | null | undefined, fallback: string): string {
  if (!id) return fallback
  const user = users.find(item => item.id === id)
  return user?.display_name || user?.username || id
}

/**
 * Sharing belongs to the draft. The owner can change it without editing the
 * definition, so a successful change advances only the draft version.
 */
export function GraphAccessPanel({ access, users, usersLoading, usersError, retryUsers, graphId, graphVersion, canManage, isDefault, busy, onSaved, reloadAccess }: {
  access: GraphAccess
  users: readonly GraphUser[]
  usersLoading: boolean
  usersError: string
  retryUsers: () => void
  graphId: string
  graphVersion: number
  canManage: boolean
  isDefault: boolean
  busy: boolean
  onSaved: (draft: GraphDraft) => void
  reloadAccess: () => Promise<GraphAccess>
}) {
  const { t } = useI18n()
  const [draft, setDraft] = useState<GraphAccessDraft>(() => graphAccessDraft(access))
  const search = useListSearch()
  const peopleHeading = React.useRef<HTMLHeadingElement>(null)
  const mutation = useMutation()
  const titleId = useId()
  const visibilityHelpId = useId()
  const ownerHelpId = useId()

  useEffect(() => { setDraft(graphAccessDraft(access)) }, [access])

  const owner = users.find(user => user.id === draft.owner_id)
  const changed = graphAccessChanged(access, draft)
  const disabled = !canManage || busy || mutation.busy || graphVersion < 1
  const filtered = useMemo(() => {
    const query = search.value.trim().toLocaleLowerCase()
    return users
      .filter(user => user.id !== draft.owner_id)
      .filter(user => !query || `${user.display_name} ${user.username}`.toLocaleLowerCase().includes(query))
      .sort((left, right) => (left.display_name || left.username).localeCompare(right.display_name || right.username))
  }, [users, draft.owner_id, search.value])
  const conflict = mutation.reason instanceof ApiError && mutation.reason.status === 409

  const update = (next: GraphAccessDraft) => setDraft(next)
  const roleOf = (userId: string): GraphUserRole => graphUserRole(draft, userId)
  const setRole = (userId: string, role: GraphUserRole) => update(setGraphUserRole(draft, userId, role))
  const save = () => {
    const body = normalizeGraphAccess(draft)
    const ownerId = body.owner_id
    if (!ownerId) return
    let result: GraphDraft
    void mutation.run(
      async () => {
        result = (await updateAgentGraphAccess({ path: { graph_id: graphId }, body: {
          expected_version: graphVersion, owner_id: ownerId, visibility: body.visibility,
          viewer_ids: body.viewer_ids, editor_ids: body.editor_ids,
        } })).data
      },
      () => onSaved(result),
    )
  }
  const reload = () => {
    let next: GraphAccess
    void mutation.run(async () => { next = await reloadAccess() }, () => setDraft(graphAccessDraft(next)))
  }

  const ownerName = access.owner_id ? graphUserLabel(users, access.owner_id, t("graphs.ownerUnavailable")) : t("graphs.ownerUnknown")
  const lastEditor = access.last_editor_id ? graphUserLabel(users, access.last_editor_id, t("graphs.ownerUnavailable")) : t("graphs.lastEditorNone")
  const ownerChanged = draft.owner_id !== access.owner_id

  return <section className="agent-graph-panel agent-graph-access" aria-labelledby={titleId}>
    <h3 id={titleId}>{t("graphs.accessTitle")}</h3>
    <p>{t("graphs.accessHelp")}</p>
    <dl className="agent-graph-access-meta">
      <div><dt>{t("graphs.owner")}</dt><dd>{ownerName}</dd></div>
      <div><dt>{t("graphs.lastEditor")}</dt><dd>{lastEditor}</dd></div>
    </dl>
    {!canManage
      ? <p className="ns-muted">{t("graphs.accessReadOnly")}</p>
      : <>
        {graphVersion < 1 && <p className="ns-muted" role="status">{t("graphs.accessNeedsDraft")}</p>}
        <div className="ns-field">
          <Label htmlFor={`${titleId}-owner`}>{t("graphs.transferOwner")}</Label>
          <Select value={draft.owner_id ?? ""} disabled={disabled} onValueChange={value => update({ ...draft, owner_id: value })}>
            <SelectTrigger id={`${titleId}-owner`} aria-describedby={ownerHelpId}><SelectValue placeholder={t("graphs.selectOwner")} /></SelectTrigger>
            <SelectContent>
              {draft.owner_id && !owner && <SelectItem value={draft.owner_id}>{draft.owner_id}</SelectItem>}
              {users.map(user => <SelectItem key={user.id} value={user.id}>{user.display_name || user.username}{user.id === access.owner_id ? ` · ${t("graphs.ownerYou")}` : ""}</SelectItem>)}
            </SelectContent>
          </Select>
          <p id={ownerHelpId} className="ns-muted">{ownerChanged
            ? t("graphs.ownerTransferNote", { name: graphUserLabel(users, draft.owner_id, t("graphs.ownerUnavailable")) })
            : t("graphs.ownerHelp")}</p>
        </div>
        <div className="ns-field">
          <Label htmlFor={`${titleId}-visibility`}>{t("graphs.visibility")}</Label>
          <Select value={draft.visibility} disabled={disabled} onValueChange={value => update(setGraphVisibility(draft, value as GraphAccessDraft["visibility"]))}>
            <SelectTrigger id={`${titleId}-visibility`} aria-describedby={visibilityHelpId}><SelectValue /></SelectTrigger>
            <SelectContent>
              {(["private", "selected", "shared"] as const).map(value => <SelectItem key={value} value={value} disabled={isDefault && value !== "shared"}>{t(graphVisibilityKey(value))}</SelectItem>)}
            </SelectContent>
          </Select>
          <p id={visibilityHelpId} className="ns-muted">{t(graphVisibilityHelpKey(draft.visibility))}</p>
          {isDefault && <p className="ns-muted">{t("graphs.defaultMustStayShared")}</p>}
        </div>
        {draft.visibility !== "private" && <Card className="my-3 grid gap-2 p-3">
          <div className="agent-graph-access-people-head">
            <h4 ref={peopleHeading} tabIndex={-1}>{t("graphs.people")}</h4>
            {draft.visibility === "shared" && <p className="ns-muted">{t("graphs.everyoneCanRun")}</p>}
          </div>
          <GraphLoadNotice error={usersError ? `${t("graphs.accessUnavailable")} ${usersError}` : ""}
            loading={usersLoading} refresh={retryUsers} target={users.length ? search.input : peopleHeading} />
          {usersLoading || usersError ? null : users.length === 0 ? <p className="ns-muted">{t("graphs.noPeople")}</p>
              : <>
                <ProductListSearch search={search} label={t("graphs.findPerson")} placeholder={t("graphs.findPersonPlaceholder")} />
                {filtered.length === 0 ? <p className="ns-muted" role="status">{search.value.trim() ? t("graphs.noPeopleMatches") : t("graphs.noPeople")}</p>
                  : <div className="agent-graph-access-table" role="group" aria-label={t("graphs.people")} data-role={draft.visibility}>
                    <div className="agent-graph-access-table-head" aria-hidden="true">
                      <span>{t("graphs.person")}</span>
                      {draft.visibility === "selected" && <span>{t("graphs.canRun")}</span>}
                      <span>{t("graphs.canEdit")}</span>
                    </div>
                    <ul>
                      {filtered.map(user => {
                        const role = roleOf(user.id)
                        const name = user.display_name || user.username
                        return <li key={user.id} className="agent-graph-access-person">
                          <span className="agent-graph-access-person-name"><strong>{name}</strong><small>{user.username}</small></span>
                          {draft.visibility === "selected" && <label><Checkbox checked={role !== "none"} aria-label={t("graphs.canRunNamed", { name })}
                            disabled={disabled || role === "edit"}
                            onChange={event => setRole(user.id, event.target.checked ? "run" : "none")} /></label>}
                          <label><Checkbox checked={role === "edit"} aria-label={t("graphs.canEditNamed", { name })}
                            disabled={disabled}
                            onChange={event => setRole(user.id, event.target.checked ? "edit" : "none")} /></label>
                        </li>
                      })}
                    </ul>
                  </div>}
              </>}
        </Card>}
        {mutation.error && <p role="alert" className="error">
          {conflict ? t("graphs.accessConflict") : mutation.error}
        </p>}
        <div className="agent-graph-inline-actions">
          <Button type="button" size="sm" disabled={disabled || !changed || !draft.owner_id} onClick={save}>
            <Check size={14} aria-hidden="true" />{t("graphs.saveAccess")}
          </Button>
          {changed && <Button type="button" variant="ghost" size="sm" disabled={mutation.busy} onClick={() => setDraft(graphAccessDraft(access))}>{t("graphs.discardAccess")}</Button>}
          {conflict && <Button type="button" variant="outline" size="sm" disabled={mutation.busy} onClick={reload}>{t("graphs.reloadAccess")}</Button>}
        </div>
      </>}
  </section>
}
