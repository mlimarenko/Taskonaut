import { FilePicker, FilePickerButton, type FilePickerHandle } from "./file-picker"
import { downloadBlob } from "./file-links"
import { MAX_SKILL_FILE_BYTES, SKILL_FILE_ACCEPT, skillDescription, skillFileDraft, skillRebase, validSkillFilePath, type SkillAttachmentValue, type SkillFileEdits } from "./skill-draft"
import type { RebaseChoice } from "./draft-rebase"
import { DraftRebaseReview, type DraftChange } from "./draft-rebase-review"
import React, { Suspense, useEffect, useId, useLayoutEffect, useRef, useState } from "react"
import { deferredView } from "./deferred-view"
import { ActionGroup, Button, Checkbox, DataTable, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, ErrorState, Input, Textarea, useDialogFocusReturn, type DataTableColumn, type DataTableLabels, type TableSort } from "@/components/ui"
import { focusUnclaimed, useEditorEscape } from "./disclosure"
import { TextField, useFieldErrorFocus } from "@/components/ui/field"
import { Notice } from "@/components/ui/alert"
import { AlertTriangle, ArrowRight, Ban, CalendarClock, ChevronRight, Eye, FileText, KeyRound, MessageSquare, Pencil, Plus, RefreshCw, Shield, SlidersHorizontal, Trash2 } from "lucide-react"
import type { LucideIcon } from "lucide-react"
import { Card } from "@/components/ui/card"
import { Switch } from "@/components/ui/switch"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { ApiError, csrfToken, send } from "./api"
import { createConnection, listConnections, updateConnection, type ConnectionInputWritable, type ConnectionPolicy, type ConnectionView } from "./generated/api"
import { onceUtcInput, onceUtcInstant } from "./product-automation-data"
import { listSettingsInputChannels, listSettingsUsers, updateProductUserRole, type MeUser as SettingsUser, type ProductDirectoryUser, type SettingsAccount } from "./generated/api"
import {
  connectExistingGitHubApp, listGitHubRepositories,
  selectGitHubRepositories, startGitHubConnection,
} from "./generated/api"
import { useDocumentTitle } from "./brand"
import { ProductList, ProductListCount, ProductListEmpty, ProductListPages, ProductListRow, ProductListSearch, ProductRunHistory, ProductStatus, RefreshButton, automationRunTone, automationStatusValue, connectionAccountSegments, connectionStatus, credentialStatus, settingsAutomationCondition, useListSearch, useRemoteListSearch, type ListActionRef, type ListSearch, type ProductStatusValue } from "./product-list"
import { automationRunStatus } from "./automation-helpers.js"
import { LanguageSelector } from "./language-selector"
import { PreferenceRetry } from "./preference-retry"
import { formatDate, formatNumber, InterfaceError, localizedError, t, useI18n } from "./i18n"
import type { GeneralPreferences } from "./general-preferences"
import { NOTIFICATIONS_STORAGE_KEY, notificationSupportState, setNotificationsEnabled, type NotificationPreference } from "./browser-notifications"
import {
  checkOrganizationConnection, connectOrganizationConnection, createConnectionInstance, createCredential, createProductSkill,
  disconnectOrganizationConnection, getCreatedProductSkill, getProductSkill, listConnectionTypes, listCredentials, listOrganizationConnections,
  listProductSkills, renameConnectionInstance, revokeCredential, startOrganizationConnectionOAuth, updateCredential, updateOrganizationConnectionPolicy,
  setProductSkillArchive, updateOrganizationConnectionSettings, updateProductSkill,
  type CredentialInventory, type CredentialProvider, type CredentialSecretMetadata,
  type ConnectionSettings, type OrganizationConnection, type OrganizationConnectionPolicy, type ConnectionType, type ProductSaveSecretWritable,
  type ProductSkillCreate, type ProductSkillDetail, type ProductSkillFileChanges, type ProductSkillLibrary,
  type ProductSkillSummary, type ProductUpdateSecretWritable,
  changeMyPassword, createSettingsAutomation, createSettingsSecret, createSettingsSkill, createSettingsUser, deleteSettingsAutomation,
  deleteSettingsSecret, deleteSettingsSkill, deleteSettingsUser, getSettingsAuthentication, getSettingsGeneral, listSettingsAutomationLogs,
  listSettingsAutomations, listSettingsSecrets, listSettingsSkills, updateSettingsAuthentication, updateSettingsAutomation, updateSettingsGeneral,
  updateSettingsSecret, updateSettingsSkill, updateSettingsUser, getSettingsLensStatus,
  issuePersonalMcpToken, listPersonalMcpTokens, revokePersonalMcpToken,
  type PersonalMcpTokenInfo, type PersonalMcpTokenIssued,
  type AuthenticationPolicyApplied, type SecretEditWritable, type SettingsAuthentication, type SettingsAutomation, type SettingsSecret, type SettingsSkill, type UserEditWritable,
} from "./generated/api"
import { Choice, keepSessionSearchOpen, SessionChoice, useSessionChoices, type Option } from "./settings-choice"
import "./settings.css"
import { errorText, useMutation, useResource, type Resource } from "./settings-state"
import { CopyValueButton, IssuedSecret } from "./settings-copy"
import {
  accountSettingsBody, apiConnectionBody, credentialReplacementSettings, isScopedProvider, isReadOnlyAccountProvider,
  readOnlyAccountHints, validateReadOnlyAccountTarget, kubernetesConnectionBody, kubernetesKinds, MAX_PRIVATE_KEY_BYTES,
  planfixConnectionBody, planfixProjectNumbers, planfixSettingsBody, productConnectionInitialState, sshConnectionBody, sshSettingsBody,
  type KubernetesKind, type ScopedProvider,
} from "./connection-enrollment"
import { connectionProviderLabel, providerCaption } from "./connection-instances"
import { localizedCredentialNote } from "./credential-note"
import { ToolboxSettingsEditor } from "./toolbox-settings"
import { SourceHeading, SourcePicker, useToolboxProfiles } from "./toolbox-catalog"
import { readActionLabel } from "./tool-labels"
import { ConnectorPicker } from "./connector-picker"
import { AgentGraphSelectionControl, AgentGraphSelectionNotice, loadGraphChoices, useAgentGraphSelection } from "./agent-graph-selection"
import type { GraphChoice } from "./agent-graph-selection-state"
import { connectionViews, settingsNavigation, settingsPageTarget, settingsSectionVisible } from "./settings-navigation"
import { connectionsListSchema, dataSourcesListSchema, productSkillsListSchema, skillsListSchema, usersListSchema, useSettingsListInitial, useSettingsListUrl } from "./settings-list-url"
import { AppearancePage, BrandPreview } from "./brand-picker"

import { type SettingsPageProps, type Capabilities, type Collection, type CredentialDraft, type Account, type UserDirectory, loadUsers, type Connection, loadConnections, connectionKinds, connectionInput, type FormValues, type Field, scopeOptions, scopes, scopeLabel, contains, count, dateTime, scopeInput, LoadState, Toolbar, Empty, settingsWorkerUnavailableReason, CapabilityReason, CapabilityNote, settingsListAuthScope, useTableLabels, RowAction, RowActions, DialogError, EditorFields, Editor, MutationWait, Confirm } from "./settings-primitives"

const accountName = (row: Account) => row.display_name || row.username
const accountAccess = (row: Account) => row.enabled ? "enabled" : "disabled"

export function UsersPage({ user }: { user: SettingsUser }) {
  const { t, locale } = useI18n()
  const labels = useTableLabels()
  const authScope = settingsListAuthScope(user)
  const initial = useSettingsListInitial(usersListSchema, authScope)
  const resource = useResource("/settings/users", loadUsers)
  const search = useListSearch(initial.search)
  const [roles, setRoles] = useState<string[]>(initial.roles)
  const [access, setAccess] = useState<string[]>(initial.access)
  const [sort, setSort] = useState<TableSort | undefined>(initial.sort)
  const [editor, setEditor] = useState<Account | "new" | null>(null), [remove, setRemove] = useState<Account | null>(null)
  useSettingsListUrl(usersListSchema, { search: search.value, roles, access, sort }, authScope, next => {
    search.setValue(next.search)
    setRoles(next.roles)
    setAccess(next.access)
    setSort(next.sort)
  })
  const resetTable = () => {
    search.setValue("")
    setRoles([])
    setAccess([])
    setSort(undefined)
  }
  return <LoadState resource={resource}>{data => {
    const product = data.product
    const matchesRole = (row: Account) => !roles.length || roles.includes(row.role)
    const matchesAccess = (row: Account) => product || !access.length || access.includes(accountAccess(row))
    const searched = data.users.filter(row => contains(search.value, row.username, row.display_name, row.email))
    const rows = searched.filter(row => matchesRole(row) && matchesAccess(row))
    if (sort) {
      const collator = new Intl.Collator(locale, { numeric: true, sensitivity: "base" })
      const direction = sort.direction === "ascending" ? 1 : -1
      rows.sort((left, right) => direction * collator.compare(accountName(left), accountName(right)))
    }
    const columns: DataTableColumn<Account>[] = [
      {
        id: "name", header: t("settings.user"), sortable: true,
        cell: row => <><strong>{accountName(row)}{row.id === user.id ? ` ${t("settings.you")}` : ""}</strong><small>{row.kind === "local" && product ? `${t("settings.localAccount")} · ` : ""}{row.email || row.username}</small></>,
      },
      {
        id: "role", header: t("settings.role"),
        cell: row => row.role === "admin" ? t("settings.administrator") : t("settings.member"),
        filter: {
          selected: roles, onChange: setRoles,
          options: [
            { value: "admin", label: t("settings.administrators") },
            { value: "member", label: t("settings.members") },
          ].map(option => ({ ...option, count: searched.filter(row => matchesAccess(row) && row.role === option.value).length })),
        },
      },
      {
        id: "access", header: t("settings.access"),
        cell: row => row.kind === "organization"
          ? t("settings.organizationSignIn")
          : <ProductStatus value={{ tone: row.enabled ? "success" : "disabled", label: t(row.enabled ? "settings.enabled" : "settings.disabled") }} />,
        filter: product ? undefined : {
          selected: access, onChange: setAccess,
          options: [
            { value: "enabled", label: t("settings.enabled") },
            { value: "disabled", label: t("settings.disabled") },
          ].map(option => ({ ...option, count: searched.filter(row => matchesRole(row) && accountAccess(row) === option.value).length })),
        },
      },
      {
        id: "actions", header: t("settings.actions"), align: "end",
        cell: row => {
          const roleEmail = product && row.kind === "organization" && data.capabilities?.roles && Number.isSafeInteger(row.revision) ? row.email : undefined
          const mayEditLocalAccount = row.kind === "local" && data.capabilities?.update
          const mayDisable = row.kind === "local" && data.capabilities?.delete && row.enabled && row.id !== user.id
          return <RowActions>
            {roleEmail
              ? <RowAction name={t("settings.editRoleNamed", { name: roleEmail })} label={t("settings.editRole")} icon={Shield} onClick={() => setEditor(row)} />
              : mayEditLocalAccount
                ? <RowAction name={t("settings.editNamed", { name: row.username })} label={t("settings.edit")} icon={Pencil} onClick={() => setEditor(row)} />
                : mayDisable
                  ? <RowAction name={t("connections.disableNamed", { name: row.username })} icon={Ban} onClick={() => setRemove(row)} />
                  : <div className="ns-muted"><CapabilityReason reason={data.capabilities?.reason} fallback={row.kind === "organization" && product && data.capabilities?.roles ? t("settings.roleEditDetailsMissing") : t("settings.editingUnavailable")} /></div>}
          </RowActions>
        },
      },
    ]
    const hasColumnFilters = roles.length > 0 || (!product && access.length > 0)
    const empty = <Empty filtered={Boolean(search.value.trim()) || hasColumnFilters} noun="users"
      onClear={hasColumnFilters ? undefined : () => { resetTable(); search.input.current?.focus() }} />
    const toolbar = <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchUsers")} searchPlaceholder={t(product ? "settings.searchUsersPlaceholder" : "settings.searchLocalUsersPlaceholder")}
      action={data.capabilities?.create && <Button onClick={() => setEditor("new")}><Plus />{t(product ? "settings.addLocalUser" : "settings.addUser")}</Button>} />
    return <><CapabilityNote {...data} />{product && <p className="ns-help">{t("settings.membersJoinHelp")}</p>}
      {data.users.length || hasColumnFilters ? <DataTable<Account> className="ns-users-table" label={t("settings.workspaceUsers")} labels={labels} toolbar={toolbar} columns={columns}
        rows={rows} rowKey={row => row.id} sort={sort} onSortChange={setSort} onClearAll={resetTable} empty={empty} /> : <>{toolbar}{empty}</>}
      {product && data.capabilities?.roles && editor && editor !== "new" && editor.kind === "organization" && <Editor title={t("settings.editWorkspaceRole")} description={t("settings.editWorkspaceRoleHelp", { name: editor.email || editor.username })}
        initial={{ role: editor.role }} fields={[{ name: "role", label: t("settings.role"), type: "select", options: [{ value: "member", label: t("settings.member") }, { value: "admin", label: t("settings.administrator") }] }]}
        onSave={async values => {
          if (values.role === editor.role) return
          await updateProductUserRole({ body: { email: editor.email ?? "", role: values.role === "admin" ? "admin" : "member", revision: editor.revision ?? 0 } })
          resource.refresh(); window.dispatchEvent(new Event("taskonaut:access-changed"))
        }} onClose={() => setEditor(null)} />}
      {editor && (editor === "new" || !product || editor.kind === "local") && <Editor title={editor === "new" ? t(product ? "settings.addLocalUser" : "settings.addUser") : t("settings.editUser")} description={editor === "new" ? t("settings.newUserHelp") : t("settings.editUserHelp")} initial={editor === "new" ? { username: "", display_name: "", password: "", role: "member", enabled: true } : { username: editor.username, display_name: editor.display_name, password: "", role: editor.role, enabled: editor.enabled }} fields={[
        { name: "username", label: t("settings.username"), required: true, disabled: editor !== "new", maxLength: 200, pattern: "[A-Za-z0-9][A-Za-z0-9_.@+\\-]*" }, { name: "display_name", label: t("settings.displayName"), required: true, maxLength: 200 },
        { name: "password", label: editor === "new" ? t("settings.password") : t("settings.replacementPassword"), type: "password", required: editor === "new", minLength: 12, maxLength: 4096, hint: editor === "new" ? t("settings.passwordHelp") : t("settings.replacementPasswordHelp") },
        { name: "role", label: t("settings.role"), type: "select", options: [{ value: "member", label: t("settings.member") }, { value: "admin", label: t("settings.administrator") }], disabled: editor !== "new" && editor.id === user.id },
        { name: "enabled", label: t("settings.enableWorkspaceAccess"), type: "checkbox", disabled: editor !== "new" && editor.id === user.id },
      ]} confirmSave={editor !== "new" ? { when: values => editor.enabled && values.enabled !== true, title: t("connections.disableQuestion", { name: editor.display_name || editor.username }), description: t("settings.disableUserHelp"), label: t("settings.disableUser") } : undefined} onSave={async values => {
        const role = values.role === "admin" ? "admin" as const : "member" as const
        if (editor === "new") await createSettingsUser({ body: { username: String(values.username), display_name: String(values.display_name), password: String(values.password), role, enabled: values.enabled === true } })
        else {
          const body: UserEditWritable = {}
          if (values.display_name !== editor.display_name) body.display_name = String(values.display_name)
          if (values.role !== editor.role) body.role = role
          if (values.enabled !== editor.enabled) body.enabled = values.enabled === true
          if (values.password) body.password = String(values.password)
          if (!Object.keys(body).length) return
          await updateSettingsUser({ path: { identity: editor.id }, body })
        }
        resource.refresh()
      }} onClose={() => setEditor(null)}>{busy => editor !== "new" && data.capabilities?.delete && editor.enabled && editor.id !== user.id && <Button type="button" variant="ghost" disabled={busy} onClick={() => setRemove(editor)}>{t("connections.disable")}</Button>}</Editor>}
      {remove && <Confirm title={t("connections.disableQuestion", { name: remove.display_name || remove.username })} description={t("settings.disableUserHelp")} label={t("settings.disableUser")} onConfirm={async () => { await deleteSettingsUser({ path: { identity: remove.id } }); resource.refresh() }} onClose={() => setRemove(null)} onSuccess={() => { setRemove(null); setEditor(null) }} />}
    </>
  }}</LoadState>
}

function AutomationEditor({ user, onClose, refresh }: { user: SettingsUser; onClose: () => void; refresh: () => void }) {
  const { t } = useI18n()
  const [sessionId, setSessionId] = useState("")
  const sessions = useSessionChoices("automation_chats", sessionId)
  const first = !sessions.search.value.trim() && sessions.options[0]?.value
  useEffect(() => {
    if (!sessionId && first) setSessionId(first)
  }, [sessionId, first])
  const graph = useAgentGraphSelection(`${user.id}:${user.role}:${csrfToken()}`)
  const connections = useResource("/connections", loadConnections)
  const availableConnections = connections.data?.filter(row => row.enabled) ?? []
  return <Editor title={t("automation.new")} description={t("automation.editorDescription")} submitLabel={t("automation.create")}
    canSave={graph.ready && Boolean(sessions.selected && connections.data) && !connections.loading && !connections.error}
    initial={{ name: "", prompt: "", interval_minutes: 1440 }} fields={[
      { name: "name", label: t("settings.name"), required: true, maxLength: 150 }, { name: "prompt", label: t("settings.instructions"), type: "textarea", required: true, maxLength: 100000 },
      { name: "interval_minutes", label: t("automation.repeatMinutes"), type: "number", required: true, min: 5, max: 525600 },
      ...availableConnections.map(row => ({ name: `connection:${row.id}`, label: row.read_only ? t("automation.useReadOnly", { name: row.name }) : t("automation.useConnection", { name: row.name }), type: "checkbox" as const })),
    ]} onSave={async values => {
      const selectedConnections = availableConnections.filter(row => values[`connection:${row.id}`] === true).map(row => row.id)
      try {
        await createSettingsAutomation({ body: { name: String(values.name), prompt: String(values.prompt), session_id: sessionId, graph_configuration: graph.admission(), interval_minutes: Number(values.interval_minutes), connections: selectedConnections } })
      } catch (reason) {
        if (!(reason instanceof ApiError && reason.status === 409 && reason.details === "Choose an active private web conversation for an automation.")) throw reason
        sessions.invalidate()
        throw new InterfaceError("automation.savedChatUnavailable")
      }
      refresh()
    }} onClose={onClose}>{busy => <LoadState resource={connections} errorTitle={t("connections.loadFailed")} showErrorDetails={false}>
      {() => <div className="ns-fields">
        <SessionChoice sessions={sessions} label={t("automation.runIn")} value={sessionId} onChange={setSessionId}
          disabled={busy} emptyMessage={t("automation.createSessionFirst")} help={t("automation.privateChatHelp")} />
        <div className="ns-field"><AgentGraphSelectionNotice state={graph} admin={user.role === "admin"} /><AgentGraphSelectionControl state={graph} disabled={busy} /></div>
      </div>}
    </LoadState>}</Editor>
}

function AutomationGraphEditor({ automation, user, onClose, refresh }: { automation: SettingsAutomation; user: SettingsUser; onClose: () => void; refresh: () => void }) {
  const { t } = useI18n()
  const graph = useAgentGraphSelection(`${user.id}:${user.role}:${csrfToken()}:${automation.id}:${automation.revision}`, undefined, true, automation.graph_configuration, undefined, undefined, true)
  return <Editor title={t("automation.configureNamed", { name: automation.name })} description={t("automation.configureHelp")} fields={[]} initial={{}} canSave={graph.ready}
    onClose={onClose} onSave={async () => { await updateSettingsAutomation({ path: { identity: automation.id }, body: { expected_revision: automation.revision, paused: true, graph_configuration: graph.admission() } }); refresh() }}>
    {busy => <><AgentGraphSelectionNotice state={graph} admin={user.role === "admin"} /><AgentGraphSelectionControl state={graph} disabled={busy} /></>}
  </Editor>
}

const automationStateLabel = (state: string) => ({ provisioning: t("automation.provisioning"), pending: t("automation.pending"), ready: t("automation.ready"), admitting: t("automation.admitting"), admitted: t("automation.admitted"), denied: t("automation.denied") } as Record<string, string>)[state] ?? state

function AutomationLogs({ automation, onClose }: { automation: SettingsAutomation; onClose: () => void }) {
  const { t } = useI18n()
  const resource = useResource(`/settings/automations/${encodeURIComponent(automation.id)}/logs`, signal => listSettingsAutomationLogs({ path: { identity: automation.id }, signal }).then(({ data }) => data))
  const focus = useDialogFocusReturn(undefined, focusUnclaimed)
  return <Dialog open onOpenChange={open => { if (!open) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" {...focus}>
    <DialogHeader><DialogTitle>{t("automation.historyNamed", { name: automation.name })}</DialogTitle><DialogDescription>{t("automation.historyHelp")}</DialogDescription></DialogHeader>
    <LoadState resource={resource}>{data => data.logs.length
      ? <ProductRunHistory label={t("automation.runHistory")} rows={data.logs.map(row => ({
        id: row.id,
        at: dateTime(row.created_at),
        status: { tone: automationRunTone(row.status), label: automationRunStatus({ status: row.status, outcome: row.status }) },
        href: row.turn_id ? `#${encodeURIComponent(automation.session_id)}` : undefined,
      }))} />
      : <ProductListEmpty kind="records" title={t("automation.noExecutions")} />}</LoadState>
    <RefreshButton variant="outline" loading={resource.loading} onClick={resource.refresh}>{t("automation.refreshHistory")}</RefreshButton>
  </DialogContent></Dialog>
}

export function AutomationsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const resource = useResource("/settings/automations", signal => listSettingsAutomations({ signal }).then(({ data }) => data))
  const search = useListSearch(), [filter, setFilter] = useState("all")
  const [create, setCreate] = useState(false), [remove, setRemove] = useState<SettingsAutomation | null>(null), [logs, setLogs] = useState<SettingsAutomation | null>(null)
  const [configure, setConfigure] = useState<SettingsAutomation | null>(null)
  const mutation = useMutation()
  return <LoadState resource={resource}>{data => {
    const rows = data.automations.filter(row => contains(search.value, row.name, row.prompt) && (filter === "all" || (filter === "paused" ? row.paused : !row.paused)))
    return <><CapabilityNote {...data} /><Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("automation.search")} searchPlaceholder={t("automation.searchPlaceholder")}
      filter={<Choice label={t("automation.state")} value={filter} onChange={setFilter} options={[{ value: "all", label: t("automation.allAutomations") }, { value: "active", label: t("automation.notPaused") }, { value: "paused", label: t("automation.paused") }]} />}
      action={data.capabilities?.create && <Button onClick={() => setCreate(true)}><Plus />{t("automation.new")}</Button>} />
      {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
      {rows.length ? <ProductList label={t("settings.navAutomations")}>{rows.map(row => <ProductListRow key={row.id} icon={CalendarClock} title={row.name}
        status={row.paused ? automationStatusValue("disabled", t("automation.paused")) : automationStatusValue(settingsAutomationCondition(row.state), automationStateLabel(row.state))}
        meta={<>{t("automation.everyMinutes", { count: row.interval_minutes, formattedCount: count(row.interval_minutes) })} · {row.graph_configuration ? `${row.graph_configuration.graph.id} · r${row.graph_configuration.graph.revision}` : t("automation.graphRequired")} · <a className="ns-link" href={`#${row.session_id}`}>{t("automation.openSession")}</a></>}
         actions={<><Button variant="ghost" size="sm" aria-label={t("automation.historyNamed", { name: row.name })} onClick={() => setLogs(row)}>{t("automation.runHistory")}</Button>
           {data.capabilities?.update && <><Button variant="ghost" size="sm" aria-label={t("automation.configureNamed", { name: row.name })} disabled={mutation.busy} onClick={() => setConfigure(row)}>{t("automation.configureGraph")}</Button>
             <Button variant="ghost" size="sm" aria-label={row.paused ? t("automation.resumeNamed", { name: row.name }) : t("automation.pauseNamed", { name: row.name })} disabled={mutation.busy || row.paused && !row.graph_configuration} onClick={() => void mutation.run(() => updateSettingsAutomation({ path: { identity: row.id }, body: { expected_revision: row.revision, paused: !row.paused } }), resource.refresh)}>{row.paused ? t("automation.resume") : t("automation.pause")}</Button></>}
          {data.capabilities?.delete && <Button variant="ghost" size="icon-sm" aria-label={t("settings.deleteNamed", { name: row.name })} disabled={mutation.busy} onClick={() => setRemove(row)}><Trash2 /></Button>}</>}>
        <details><summary>{t("settings.viewInstructions")}</summary><pre>{row.prompt}</pre></details>
       </ProductListRow>)}</ProductList> : <Empty filtered={Boolean(search.value.trim()) || filter !== "all"} noun="automations" onClear={() => { search.clear(); setFilter("all") }} description={t(data.capabilities?.create ? "automation.createHelp" : "automation.createUnavailableHelp")} />}
      {create && <AutomationEditor user={user} refresh={resource.refresh} onClose={() => setCreate(false)} />}
      {configure && <AutomationGraphEditor automation={configure} user={user} refresh={resource.refresh} onClose={() => setConfigure(null)} />}
      {logs && <AutomationLogs automation={logs} onClose={() => setLogs(null)} />}
      {remove && <Confirm title={t("settings.deleteNamedQuestion", { name: remove.name })} description={t("automation.deleteHelp")} label={t("automation.delete")} onConfirm={async () => { await deleteSettingsAutomation({ path: { identity: remove.id } }); resource.refresh() }} onClose={() => setRemove(null)} />}
    </>
  }}</LoadState>
}

export function LensStatus() {
  const { t } = useI18n()
  const [allowed, setAllowed] = useState(true)
  useEffect(() => {
    const clear = () => setAllowed(false)
    window.addEventListener("taskonaut:access-changed", clear)
    window.addEventListener("taskonaut:signed-out", clear)
    return () => {
      window.removeEventListener("taskonaut:access-changed", clear)
      window.removeEventListener("taskonaut:signed-out", clear)
    }
  }, [])
  const resource = useResource(allowed ? "/settings/lens" : null, async signal => {
    try { return (await getSettingsLensStatus({ signal })).data }
    catch (error) {
      if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
        setAllowed(false)
      }
      // Status errors must never render backend or transport diagnostics.
      throw new InterfaceError("settings.lensLoadFailed")
    }
  })
  if (!allowed) return null
  const status = resource.data
  const reason = status && {
    not_configured: t("settings.lensNotConfigured"), ready: t("settings.lensConfigured"), provider_conflict: t("settings.lensProviderConflict"),
    startup_failed: t("settings.lensStartupFailed"), closed: t("settings.lensClosed"),
  }[status.reason]
  const outcome = status && {
    not_attempted: t("settings.lensNoAttempt"), http_accepted: t("settings.lensHttpAccepted"), denied: t("settings.lensDenied"),
    unavailable: t("settings.lensUnavailable"), failed: t("settings.lensFailed"),
  }[status.last_export]
  return <section className="ns-lens-status" aria-label={t("settings.lensExport")} aria-busy={resource.loading}>
    <header>
      <h2>{t("settings.lensExport")}</h2>
      <RefreshButton aria-label={t("settings.lensRefresh")} loading={resource.loading} onClick={resource.refresh}>{t("automation.refresh")}</RefreshButton>
    </header>
    <p role={resource.error ? "alert" : "status"}>{resource.error || (status ? `${status.state === "unavailable" ? `${t("billing.unavailable")}: ` : ""}${reason}. ${outcome}.` : t("settings.lensLoading"))}</p>
    <p className="ns-muted">{t("settings.lensHelp")}</p>
  </section>
}

export function AuthenticationPage({ userId }: { userId: string }) {
  const { t } = useI18n()
  const resource = useResource(`/settings/authentication:${userId}`, async signal => {
    return (await getSettingsAuthentication({ signal })).data
  })
  return <LoadState resource={resource.loading ? { ...resource, data: undefined } : resource}
    errorTitle={t("settings.authLoadFailed")} showErrorDetails={false}>
    {data => <AuthenticationEditor initial={data} onReload={resource.refresh} />}
  </LoadState>
}

function AuthenticationEditor({ initial, onReload }: { initial: SettingsAuthentication; onReload: () => void }) {
  const { t } = useI18n()
  const [data, setData] = useState(initial)
  const [proposed, setProposed] = useState<SettingsAuthentication["login_policy"] | null>(null)
  const [applied, setApplied] = useState(false)
  const mutation = useMutation()
  const labels = { local: t("settings.authLocal"), sso: t("settings.authSso"), both: t("settings.authBoth") }
  const allowed = (value: SettingsAuthentication["login_policy"]) => data.mutable && data.supported_modes.includes(value)
  const selected = proposed ?? data.login_policy
  const changed = selected !== data.login_policy
  const failure = mutation.reason instanceof ApiError ? mutation.reason : null
  const failureKey = failure?.status === 409 ? "settings.authConflict"
    : failure?.status === 422 ? "settings.authUnavailable"
    : failure?.status === 401 || failure?.status === 403 ? "settings.authForbidden" : "settings.authUnconfirmed"
  const apply = () => {
    const revision = data.revision
    if (!allowed(selected) || revision === null || !changed || mutation.busy || mutation.reason) return
    let result: AuthenticationPolicyApplied | undefined
    void mutation.run(async () => {
      result = (await updateSettingsAuthentication({ body: { login_policy: selected, revision } })).data
    }, () => {
      if (!result) return
      setData(result); setProposed(null); setApplied(true)
      if (result.reauthentication_required) {
        window.dispatchEvent(new CustomEvent("taskonaut:signed-out", { detail: "authentication-policy-applied" }))
      }
    })
  }
  return <section className="ns-authentication" aria-busy={mutation.busy}>
    <dl className="ns-settings-summary">
      <div><dt>{t("settings.authEffectivePolicy")}</dt><dd>{labels[data.login_policy]}</dd></div>
      <div><dt>{t("settings.authCredentialKind")}</dt><dd>{t("settings.authAccounts")}</dd></div>
      {data.sso_ready && <div><dt>{t("settings.authSsoProvider")}</dt><dd>{data.sso_display_name}</dd></div>}
    </dl>
    {data.access_enabled ? <p className="ns-notice">{t("settings.authAccessManaged")}</p>
      : data.policy_source === "fixed" ? <p className="ns-notice">{t("settings.authStandalone")}</p> : <>
        {!data.local_admin_ready && <p className="ns-notice">{t("settings.authLocalNotReady")}</p>}
        {!data.sso_ready && <p className="ns-notice">{t("settings.authSsoNotReady")}</p>}
      </>}
    {data.mutable && <form className="ns-authentication-form" onSubmit={event => { event.preventDefault(); apply() }}>
      <div className="ns-field"><label htmlFor="auth-policy">{t("settings.authProposedPolicy")}</label><Select value={selected} disabled={mutation.busy} onValueChange={value => {
        if (value !== "local" && value !== "sso" && value !== "both") return
        if (!allowed(value)) return
        setProposed(value); setApplied(false)
      }}><SelectTrigger id="auth-policy" aria-describedby="auth-policy-help"><SelectValue /></SelectTrigger><SelectContent>
        <SelectItem value="local" disabled={!allowed("local")}>{labels.local}</SelectItem>
        <SelectItem value="sso" disabled={!allowed("sso")}>{labels.sso}</SelectItem>
        <SelectItem value="both" disabled={!allowed("both")}>{labels.both}</SelectItem>
      </SelectContent></Select></div>
      <p id="auth-policy-help" className="ns-help">{t("settings.authApplyHelp")}</p>
      <div><Button type="submit" disabled={!changed || !allowed(selected) || data.revision === null || mutation.busy || Boolean(mutation.reason)}>{t(mutation.busy ? "settings.authApplying" : "settings.authApply")}</Button></div>
      {Boolean(mutation.reason) && <div className="ns-error" role="alert"><p>{t(failureKey)}</p><Button type="button" variant="outline" onClick={onReload}>{t("settings.authReload")}</Button></div>}
      {applied && <p role="status">{t("settings.authApplied")}</p>}
    </form>}
  </section>
}

export function OverviewPage({ user, productMode, navigate }: { user: SettingsUser; productMode: "standalone" | "existing"; navigate: (page: string) => void }) {
  const { t } = useI18n()
  return <>
    <nav className="ns-overview" aria-label={t("settings.sections")}>
      {settingsNavigation(user.role, productMode, user.individual).map(({ group, sections }) => <section key={group.id}
        className="ns-overview-group" aria-labelledby={`settings-group-${group.id}`}>
        <h2 id={`settings-group-${group.id}`}>{t(group.labelKey)}</h2>
        <ul className="ns-overview-list" role="list">
          {sections.map(section => <li key={section.id}>
            <Card asChild>
              <SettingsLink page={section.id} navigate={navigate} className="ns-overview-link"
                aria-labelledby={`settings-link-${section.id}`} aria-describedby={`settings-description-${section.id}`}>
                <span className="ns-overview-copy">
                  <strong id={`settings-link-${section.id}`}>{t(section.labelKey)}</strong>
                  <span id={`settings-description-${section.id}`}>{t(section.descriptionKey)}</span>
                </span>
                <ChevronRight size={16} aria-hidden="true" />
              </SettingsLink>
            </Card>
          </li>)}
        </ul>
      </section>)}
    </nav>
    {user.role === "admin" && <LensStatus key={user.id} />}
  </>
}

export function SettingsLink({ page, navigate, children, ...props }: { page: string; navigate: (page: string) => void; children: React.ReactNode } & Omit<React.ComponentProps<"a">, "href" | "onClick">) {
  return <a {...props} href={`#settings/${page}`} onClick={event => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return
    event.preventDefault(); navigate(page)
  }}>{children}</a>
}

