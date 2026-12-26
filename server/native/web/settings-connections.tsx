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

const readOnlyAccountProviders = Object.keys(readOnlyAccountHints)
const productCredentialProviders: readonly string[] = ["github", "gitlab", "youtrack", "ironrag", "piping", "sonarqube", "glitchtip", "planfix", "linear", "notion", "slack", ...readOnlyAccountProviders]
/** Providers whose non-secret connection settings can be edited after enrollment. */
const editableConnectionSettings: readonly string[] = ["gitlab", "youtrack", "ironrag", "piping", "sonarqube", "glitchtip", "planfix", "ssh", "kubernetes", "api", ...readOnlyAccountProviders]
const glitchtipProjectsEmpty = (settings?: ConnectionSettings | null) => settings?.project_refs?.length === 0

export function connectionSettingsRows(provider: string, settings: ConnectionSettings): { label: string; value: string }[] {
  const rows: { label: string; value: string }[] = []
  const add = (label: string, value: string | null | undefined, join = false) => {
    const text = join ? (value ? String(value) : "") : value?.trim()
    if (text) rows.push({ label, value: text })
  }
  if (provider === "ironrag") {
    add(t("connections.installationUrl"), settings.base_url)
    add(t("connections.allowedLibraries"), settings.library_refs?.join(", "), true)
  } else if (provider === "youtrack") {
    add(t("connections.installationUrl"), settings.base_url)
    add(t("connections.allowedProjects"), settings.account_scope === "full" ? t("connections.youtrackAllProjects") : settings.project_ids?.join(", "), true)
    add(t("connections.allowedActions"), settings.write ? t("connections.readWrite") : t("settings.readOnly"))
  } else if (provider === "gitlab" || provider === "piping" || provider === "sonarqube" || isReadOnlyAccountProvider(provider)) {
    add(t("connections.installationUrl"), settings.base_url)
    if (provider === "piping") add(t("connections.pipingDevice"), settings.verification_device_id)
    if (provider === "sonarqube") add(t("connections.allowedActions"), settings.write ? t("connections.readWrite") : t("settings.readOnly"))
    if (isReadOnlyAccountProvider(provider)) add(t("connections.allowedActions"), t("settings.readOnly"))
  } else if (provider === "glitchtip") {
    add(t("connections.installationUrl"), settings.base_url)
    add(t("connections.glitchtipProjects"), glitchtipProjectsEmpty(settings) ? t("connections.glitchtipNoProjects") : settings.project_refs?.join(", "))
  } else if (provider === "planfix") {
    add(t("connections.planfixUrl"), settings.base_url)
    add(t("connections.planfixProjects"), settings.project_numbers?.join(", "), true)
    add(t("connections.allowedActions"), t("settings.readOnly"))
  } else if (provider === "ssh") {
    add(t("connections.sshHost"), settings.host)
    add(t("connections.sshPort"), settings.port === null ? "" : String(settings.port))
    add(t("connections.sshUsername"), settings.username)
    add(t("connections.sshReadUnits"), settings.read_units?.join(", "), true)
  } else if (provider === "kubernetes") {
    add(t("connections.kubernetesServer"), settings.api_server)
    add(t("connections.kubernetesNamespace"), settings.namespaces?.join(", "), true)
    add(t("connections.kubernetesKinds"), settings.kinds?.join(", "), true)
  } else if (provider === "api") {
    add(t("connections.apiBaseUrl"), settings.base_url)
    add(t("connections.apiPathPrefix"), settings.path_prefix)
  }
  return rows
}

const instanceNameMax = 100
/** Confirmation shown inside the manage dialog; a notice is one stored locale key, not free text. */
type InstanceNotice = "connections.addedNamed" | "connections.credentialSaved" | "connections.credentialsRevoked" | "connections.revokeChanged" | "connections.settingsSaved" | "toolbox.published"
export function productRedirect(value: string, origin: string): string {
  if (typeof value !== "string" || !value) throw new InterfaceError("connections.destinationMissing")
  const url = new URL(value, origin)
  if (url.username || url.password || /[\\\u0000-\u0020\u007f]/.test(value) || (url.protocol !== "https:" && url.origin !== origin)) throw new InterfaceError("connections.destinationInvalid")
  return url.href
}
function SourceAction({ name, onClick }: { name: string; onClick: () => void }) {
  const { t } = useI18n()
  return <RowAction name={t("toolbox.configureNamed", { name })} label={t("toolbox.configure")} icon={Pencil} onClick={onClick} />
}
export function ProductConnectionRows({ connections, admin, onManage, toolbar }: { connections: OrganizationConnection[]; admin: boolean; onManage: (id: string, mode: ConnectionMode) => void; toolbar?: React.ReactNode }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  return <DataTable<OrganizationConnection> className="ns-registry-table ns-connections-table" label={t("settings.connections")} labels={labels} toolbar={toolbar} rows={connections} rowKey={connection => connection.id} empty={null} columns={[
    { id: "name", header: t("settings.name"), cell: connection => {
      const providerLabel = connectionProviderLabel(connection.provider)
      const access = connection.provider === "piping" ? t("connections.pipingAccess")
      : connection.provider === "toolbox" ? t("toolbox.permissions")
      : isScopedProvider(connection.provider) && !connection.connected
      ? t("connections.enrollmentReadOnly")
      : connection.read_only ? t("connections.readOnlyPolicy") : t("connections.readWritePolicy")
      const accountSegments = connection.provider === "glitchtip" || connection.provider === "toolbox" || isReadOnlyAccountProvider(connection.provider)
        ? []
        : connectionAccountSegments(connection, {
          provider: providerLabel,
          noAccount: t("connections.noAccount"),
          noIdentity: t("connections.noIdentity"),
        })
      const details = [providerCaption(connection.name, connection.provider), ...accountSegments, access].filter(Boolean).join(" · ")
      const noProjects = connection.provider === "glitchtip" && connection.connected && glitchtipProjectsEmpty(connection.settings)
      return <><strong>{connection.name}</strong><small>{details}{noProjects ? ` · ${t("connections.glitchtipNoProjects")}` : ""}{connection.checked_at ? ` · ${t("connections.lastChecked", { date: dateTime(connection.checked_at) })}` : ""}</small><small className="ns-connection-inline-status"><ProductStatus value={connectionStatus(connection, t)} /></small></>
    } },
    { id: "provider", header: t("connections.service"), cell: connection => connectionProviderLabel(connection.provider) },
    { id: "status", header: t("settings.status"), cell: connection => <ProductStatus value={connectionStatus(connection, t)} /> },
    { id: "actions", header: t("settings.actions"), align: "end", cell: connection => <RowActions>
      {admin && connection.provider === "toolbox" && <SourceAction name={connection.name} onClick={() => onManage(connection.id, "settings")} />}
      <RowAction name={t(!admin ? "connections.viewNamed" : connection.provider === "toolbox" ? "toolbox.accessNamed" : "connections.manageNamed", { name: connection.name })}
        label={t(!admin ? "connections.viewAccess" : connection.provider === "toolbox" ? "toolbox.access" : "connections.manage")}
        icon={admin ? SlidersHorizontal : Eye} onClick={() => onManage(connection.id, "manage")} />
    </RowActions> },
  ]} />
}
type ConnectionMode = "manage" | "connect" | "repositories" | "settings"
function useConnectionDialogs(admin: boolean, dataSources: boolean, refreshStandalone?: () => void) {
  const { t } = useI18n()
  const [adding, setAdding] = useState(false)
  // The manage dialog is bound to one instance ID; `created` only covers the refresh gap after a create.
  const [selected, setSelected] = useState<{ id: string; mode: ConnectionMode; notice?: InstanceNotice; created?: OrganizationConnection; engine?: string } | null>(null)
  const opener = useRef<HTMLElement | null>(null)
  const resource = useResource(!refreshStandalone || admin && selected ? "/product/connections" : null,
    signal => listOrganizationConnections({ signal }).then(({ data }) => data))
  const rememberOpener = () => { opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null }
  const openAdd = () => { rememberOpener(); setAdding(true) }
  const open = (id: string, mode: ConnectionMode) => { rememberOpener(); setSelected({ id, mode }) }
  const updated = () => { resource.refresh(); refreshStandalone?.() }
  const instance = resource.data?.find(row => row.id === selected?.id) ?? (resource.loading ? selected?.created : undefined)
  const dialogs = <>
    {adding && admin && <AddNamedConnectionDialog dataSources={dataSources} opener={opener} onClose={() => setAdding(false)}
      onCreated={(connection, engine) => {
        updated()
        setAdding(false)
        const source = connection.provider === "toolbox"
        setSelected({ id: connection.id, mode: source ? "settings" : "connect", notice: source ? undefined : "connections.addedNamed", created: connection, engine })
      }} />}
    {selected && (!refreshStandalone || admin) && (!instance && resource.loading
      ? <p role="status">{t("settings.loading")}</p>
      : <ProductConnectionDialog connection={instance} refreshing={resource.loading} mode={selected.mode} admin={admin} notice={selected.notice} opener={opener} engine={selected.engine}
          onMode={mode => setSelected(current => current ? { ...current, mode } : null)} onClose={() => setSelected(null)}
          onUpdated={updated} />)}
  </>
  return { resource, open, openAdd, dialogs }
}
export function ProductConnectionsPage({ user, dataSources = false }: { user: SettingsUser; dataSources?: boolean }) {
  const { t } = useI18n()
  const admin = user.role === "admin"
  const authScope = settingsListAuthScope(user)
  const schema = dataSources ? dataSourcesListSchema : connectionsListSchema
  const initial = useSettingsListInitial(schema, authScope)
  const { resource, open, openAdd, dialogs } = useConnectionDialogs(admin, dataSources)
  const search = useListSearch(initial.search), [filter, setFilter] = useState(initial.filter)
  const availableFilters = dataSources || !resource.data ? undefined : [...new Set<string>(resource.data.map(row => row.provider))]
  const activeFilter = availableFilters && filter !== "all" && !availableFilters.includes(filter) ? "all" : filter
  useEffect(() => { if (activeFilter !== filter) setFilter(activeFilter) }, [activeFilter, filter])
  useSettingsListUrl(schema, { search: search.value, filter: activeFilter }, authScope, next => { search.setValue(next.search); setFilter(next.filter) })
  return <LoadState resource={resource}>{data => {
      const available = dataSources ? data.filter(row => row.provider === "toolbox") : data
      const providers = [...new Set(available.map(row => row.provider))]
      const rows = available.filter(row => contains(search.value, row.name, row.provider, connectionProviderLabel(row.provider), row.label, row.identity) && (activeFilter === "all" || row.provider === activeFilter))
      const toolbar = <Toolbar search={available.length ? search : undefined} count={available.length ? rows.length : undefined} resource={resource} searchLabel={t("settings.searchConnections")} searchPlaceholder={t("settings.searchConnectionsPlaceholder")}
        filter={!dataSources && available.length > 0 && <Choice label={t("connections.filterByType")} value={activeFilter} onChange={setFilter} options={[{ value: "all", label: t("connections.allTypes") }, ...providers.map(provider => ({ value: provider, label: connectionProviderLabel(provider) }))]} />}
        action={admin && <Button onClick={openAdd}><Plus />{t(dataSources ? "toolbox.add" : "connections.addNamed")}</Button>} />
      return <><p className="ns-help">{t(dataSources ? "toolbox.setupHelp" : "connections.organizationShared")}</p>
        {rows.length ? <ProductConnectionRows connections={rows} admin={admin} onManage={open} toolbar={toolbar} />
          : <>{toolbar}{available.length ? <Empty filtered={activeFilter !== "all" || Boolean(search.value.trim())} noun="organization connections" onClear={() => { search.clear(); setFilter("all") }} />
            : <ProductListEmpty kind="records" title={t("connections.noNamed")} description={t(admin ? "connections.noNamedHelp" : "connections.noNamedMemberHelp")} />}</>}
        {dialogs}
      </>
  }}</LoadState>
}
function AddNamedConnectionDialog({ opener, onClose, onCreated, dataSources = false }: {
  opener: React.MutableRefObject<HTMLElement | null>; onClose: () => void; onCreated: (connection: OrganizationConnection, engine?: string) => void; dataSources?: boolean
}) {
  const { t } = useI18n()
  const types = useResource("/product/connection-types", signal => listConnectionTypes({ signal }).then(({ data }) => data))
  const create = useMutation()
  const [provider, setProvider] = useState<ConnectionType["provider"]>()
  const [name, setName] = useState("")
  const choices = dataSources ? types.data?.filter(row => row.provider === "toolbox") : types.data
  const chosen = choices?.find(row => row.provider === provider) ?? choices?.[0]
  const toolbox = chosen?.provider === "toolbox"
  const profiles = useToolboxProfiles(toolbox)
  const [engine, setEngine] = useState<string>()
  const focus = useDialogFocusReturn(opener, focusUnclaimed)
  const dialog = useRef<HTMLDivElement>(null)
  const [retried, setRetried] = useState(false)
  useLayoutEffect(() => {
    if (!toolbox) return
    const node = dialog.current
    if (!node) return
    node.scrollTop = 0
    node.querySelector<HTMLInputElement>(engine ? 'input[required]' : 'input[type="search"]')?.focus()
  }, [toolbox, engine, profiles.data])
  useLayoutEffect(() => {
    if (!retried || !types.data?.length || !dialog.current) return
    if (focusUnclaimed() || document.activeElement === dialog.current) {
      dialog.current.querySelector<HTMLInputElement>(dataSources ? 'input[required]' : 'input[type="radio"]:checked')?.focus()
    }
  }, [retried, types.data, dataSources])
  return <Dialog open onOpenChange={open => { if (!open && !create.busy) onClose() }}>
    <DialogContent ref={dialog} data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" {...focus}>
      <DialogHeader><DialogTitle>{t(toolbox || dataSources ? "toolbox.add" : "connections.addNamedTitle")}</DialogTitle>
        <DialogDescription>{t(toolbox ? engine ? "toolbox.nameHelp" : "toolbox.chooseSource" : "connections.addNamedDescription")}</DialogDescription></DialogHeader>
      {toolbox && !engine ? <SourcePicker resource={profiles} onPick={setEngine} onBack={dataSources ? undefined : () => setProvider(choices?.find(row => row.provider !== "toolbox")?.provider)} />
        : chosen && types.data ? <ConnectionNameForm mutation={create} name={name} onChange={setName} onCancel={onClose}
        save={name => createConnectionInstance({ body: { provider: chosen.provider, name } })} onSaved={connection => onCreated(connection, engine)}>
        {toolbox && engine ? <SourceHeading engine={engine} profiles={profiles.data ?? []} disabled={create.busy} onChange={() => setEngine(undefined)} />
          : <ConnectorPicker label={t("connections.service")} providers={(choices ?? []).map(row => row.provider)} value={chosen.provider}
          onChange={value => { setProvider(value); create.reset() }} disabled={create.busy} />}
      </ConnectionNameForm>
        : types.loading && !retried ? <p className="ns-muted" role="status">{t("settings.loading")}</p>
        : <div className="ns-empty" data-empty={types.error ? "unavailable" : undefined} role={types.error ? "alert" : "status"}>
          {types.loading ? <p>{t("settings.loading")}</p> : <>
            <h2>{t(types.error ? "connections.typesLoadFailed" : "connections.typesUnavailable")}</h2>
            <p>{types.error || t("connections.typesUnavailableHelp")}</p>
          </>}
          <div className="ns-dialog-actions">
            <RefreshButton variant="outline" loading={types.loading} onClick={() => { setRetried(true); types.refresh() }}>
              {t(types.data ? "automation.refresh" : "settings.tryAgain")}
            </RefreshButton>
            <Button type="button" variant="ghost" onClick={onClose}>{t("connections.cancelAdd")}</Button>
          </div>
        </div>}
    </DialogContent>
  </Dialog>
}
function ConnectionNameForm({ mutation, name, onChange, save, onSaved, onCancel, disabled, unchanged, children }: {
  mutation: ReturnType<typeof useMutation>; name: string; onChange: (value: string) => void
  save: (name: string) => Promise<{ data: OrganizationConnection }>; onSaved: (connection: OrganizationConnection) => void
  onCancel?: () => void; disabled?: boolean; unchanged?: boolean; children?: React.ReactNode
}) {
  const { t } = useI18n()
  const field = useRef<HTMLInputElement>(null)
  const [renamed, setRenamed] = useState(false)
  const invalid = mutation.reason instanceof InterfaceError ? mutation.reason : null
  useFieldErrorFocus(field, invalid)
  return <form noValidate className={onCancel ? "ns-fields ns-connection-setup" : "ns-fields"} onSubmit={event => {
    event.preventDefault()
    if (disabled || unchanged || mutation.busy) return
    let saved: OrganizationConnection
    void mutation.run(async () => {
      const trimmed = name.trim()
      if (!trimmed) throw new InterfaceError("connections.instanceNameRequired")
      if (trimmed.length > instanceNameMax) throw new InterfaceError("connections.instanceNameTooLong", { count: instanceNameMax })
      saved = (await save(trimmed)).data
    }, () => { if (!onCancel) setRenamed(true); onSaved(saved) })
  }}>
    {children}
    <TextField ref={field} label={t("connections.instanceName")} required maxLength={instanceNameMax} autoComplete="off"
      disabled={disabled} readOnly={mutation.busy} value={name} onChange={event => { mutation.reset(); setRenamed(false); onChange(event.target.value) }}
      description={t(onCancel ? "connections.instanceNameHelp" : "connections.renameHelp")} error={invalid && mutation.error} />
    {mutation.error && !invalid && <Notice error>{mutation.error}</Notice>}
    {!onCancel && (renamed ? <p className="ns-notice" role="status">{t("connections.nameSaved")}</p>
      : <p className="ns-field-hint">{t("connections.renameOnlyHelp")}</p>)}
    <div className="ns-dialog-actions">
      {onCancel && <Button type="button" variant="outline" disabled={mutation.busy} onClick={onCancel}>{t("connections.cancelAdd")}</Button>}
      <Button type="submit" disabled={disabled} aria-disabled={mutation.busy || Boolean(unchanged)} aria-busy={mutation.busy}>
        {t(mutation.busy ? "settings.saving" : onCancel ? "connections.createNamed" : "connections.saveName")}
      </Button>
    </div>
  </form>
}
function ProductConnectionDialog({ connection, refreshing, mode, admin, notice: initialNotice, opener, onMode, onClose, onUpdated, engine }: {
  engine?: string
  connection: OrganizationConnection | undefined; refreshing: boolean; mode: ConnectionMode; admin: boolean; notice?: InstanceNotice
  opener: React.MutableRefObject<HTMLElement | null>; onMode: (mode: ConnectionMode) => void; onClose: () => void; onUpdated: () => void
}) {
  const { t } = useI18n()
  const { onCloseAutoFocus: restoreFocus } = useDialogFocusReturn(opener, focusUnclaimed)
  if (!connection) return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" onCloseAutoFocus={restoreFocus}>
      <DialogHeader><DialogTitle>{t("connections.instance")}</DialogTitle><DialogDescription>{t("connections.instanceUnavailable")}</DialogDescription></DialogHeader>
      <div className="ns-dialog-actions"><Button variant="outline" onClick={onClose}>{t("settings.close")}</Button></div>
    </DialogContent>
  </Dialog>
  return <ProductConnectionInstance key={connection.id} connection={connection} refreshing={refreshing} mode={mode} admin={admin} initialNotice={initialNotice} restoreFocus={restoreFocus} engine={engine}
    onMode={onMode} onClose={onClose} onUpdated={onUpdated} />
}
function accessKey(connection: OrganizationConnection, policy: OrganizationConnectionPolicy = connection) {
  if (connection.provider === "toolbox") return JSON.stringify([policy.enabled, policy.excluded_tools.length > 0])
  return JSON.stringify([policy.enabled, policy.read_only, policy.read_only_enforced, [...policy.excluded_tools].sort(),
    connection.tools.map(tool => [tool.name, tool.write, tool.requires_approval]).sort()])
}

function ProductConnectionInstance({ connection, refreshing, mode, admin, initialNotice, restoreFocus, onMode, onClose, onUpdated, engine }: {
  engine?: string
  connection: OrganizationConnection; refreshing: boolean; mode: ConnectionMode; admin: boolean; initialNotice?: InstanceNotice
  restoreFocus: (event: Event) => void; onMode: (mode: ConnectionMode) => void; onClose: () => void; onUpdated: () => void
}) {
  const { t } = useI18n()
  const check = useMutation(), rename = useMutation(), accessSave = useMutation()
  const ids = useId()
  const modeTitle = useRef<HTMLHeadingElement>(null)
  const credentialsButton = useRef<HTMLButtonElement>(null)
  const settingsButton = useRef<HTMLButtonElement>(null)
  const repositoriesButton = useRef<HTMLButtonElement>(null)
  const previousMode = useRef(mode)
  const [nestedBusy, setNestedBusy] = useState(false)
  const [draft, setDraft] = useState<OrganizationConnectionPolicy>(connection)
  const { enabled, read_only: readOnly, excluded_tools: excluded } = draft
  const [name, setName] = useState({ saved: connection.name, draft: connection.name })
  const [revokeGeneration, setRevokeGeneration] = useState<number | null>(null)
  const [notice, setNotice] = useState<InstanceNotice | "">(initialNotice ?? "")
  const [checkResult, setCheckResult] = useState<{ healthy: boolean; label: string; checkedAt: string } | null>(null)
  const previousPolicy = useRef(accessKey(connection))
  const firstPublication = useRef<{ generation: number; policy: string } | null>(null)
  const [accessNotice, setAccessNotice] = useState<"saved" | "changed" | null>(null)
  const editAccess = (changes: Partial<OrganizationConnectionPolicy>) => {
    accessSave.reset()
    setAccessNotice(null)
    setDraft(current => ({ ...current, ...changes }))
  }
  useLayoutEffect(() => {
    const policyKey = accessKey(connection)
    const expected = firstPublication.current
    const published = expected && connection.generation >= expected.generation
    if (!published && previousPolicy.current === policyKey) return
    if (published) firstPublication.current = null
    previousPolicy.current = policyKey
    setDraft(connection)
    accessSave.reset()
    setAccessNotice(published && connection.connected && policyKey === expected.policy ? null : "changed")
  }, [connection])
  useEffect(() => {
    setName(current => current.saved === connection.name ? current : {
      saved: connection.name, draft: current.draft === current.saved ? connection.name : current.draft,
    })
  }, [connection.name])
  useEffect(() => { setCheckResult(null); check.reset() }, [connection.id, connection.generation])
  useLayoutEffect(() => {
    const from = previousMode.current
    previousMode.current = mode
    if (from === mode) return
    const opener = mode !== "manage" ? null : from === "connect" ? credentialsButton.current
      : from === "settings" ? settingsButton.current : repositoriesButton.current
    const target = opener && !opener.disabled ? opener : modeTitle.current
    target?.focus()
  }, [mode])
  const toggleTool = (name: string, selected: boolean) => editAccess({ excluded_tools: selected
    ? excluded.filter(item => item !== name) : [...excluded, name].sort() })
  const busy = check.busy || rename.busy || (mode !== "manage" && nestedBusy) || accessSave.busy
  const enrollment = mode === "connect" && isScopedProvider(connection.provider)
  const piping = connection.provider === "piping"
  const toolbox = connection.provider === "toolbox"
  const readonlyAccount = toolbox || isReadOnlyAccountProvider(connection.provider)
  const glitchtip = connection.provider === "glitchtip"
  const credentialForm = isScopedProvider(connection.provider) || productCredentialProviders.includes(connection.provider)
  const editableCredentials = credentialForm || connection.oauth_configured
  const canOpenCredentials = editableCredentials && (!glitchtip || connection.oauth_configured)
  const credentialAction = glitchtip
    ? (connection.connected ? "connections.glitchtipReconnectOAuth" : "connections.glitchtipConnectOAuth")
    : (connection.connected ? "connections.replaceCredentials" : "connections.addCredentials")
  const access = piping ? t("connections.pipingAccess")
    : isScopedProvider(connection.provider) && !connection.connected
    ? t("connections.enrollmentReadOnly")
    : connection.read_only ? t("connections.readOnlyPolicy") : t("connections.readWritePolicy")
  const canEditSettings = admin && (toolbox || connection.connected && editableConnectionSettings.includes(connection.provider))
  const settingsRows = connection.settings ? connectionSettingsRows(connection.provider, connection.settings) : []
  const credentialDone = () => { setNotice("connections.credentialSaved"); onMode("manage"); onUpdated() }
  const settingsDone = () => {
    if (toolbox && !connection.connected) {
      firstPublication.current = { generation: connection.generation + 1, policy: accessKey(connection, { ...connection, enabled: true }) }
    }
    setNotice(toolbox ? "toolbox.published" : "connections.settingsSaved")
    onMode("manage")
    onUpdated()
  }
  return <Dialog open onOpenChange={open => { if (!open && !busy && revokeGeneration === null) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} closeButtonClassName={busy ? "invisible" : undefined} className="native-settings-dialog"
    onOpenAutoFocus={event => {
      if (modeTitle.current) {
        event.preventDefault()
        modeTitle.current.focus()
      }
    }} onCloseAutoFocus={restoreFocus}>
    <DialogHeader>
      <div className="ns-dialog-title-row">
        <DialogTitle ref={modeTitle} tabIndex={-1}>{connection.name} · {mode === "repositories" ? t("connections.repositories") : mode === "connect" ? t(glitchtip ? credentialAction : "connections.connectAccount") : mode === "settings" ? t(toolbox ? "toolbox.editor" : "connections.editSettings") : t("connections.organizationAccess")}</DialogTitle>
        {mode === "manage" && <ProductStatus value={connectionStatus(connection, t)} />}
      </div>
      <DialogDescription className="ns-dialog-subtitle">{toolbox && mode === "settings" ? t("toolbox.editorHelp")
        : mode === "manage" ? t(toolbox ? "toolbox.manageDescription" : "connections.manageNamedDescription")
        : mode === "repositories" ? t("connections.chooseRepositoriesHelp")
          : mode === "settings" ? t(glitchtip ? "connections.glitchtipScopeDescription" : "connections.editSettingsDescription")
            : glitchtip ? t(connection.oauth_configured ? "connections.glitchtipSetupHelp" : "connections.glitchtipOAuthUnavailable")
            : isScopedProvider(connection.provider) ? t(connection.connected ? "connections.scopedReconnectHelp" : "connections.scopedFirstEnrollmentHelp") : t("connections.connectDescription")}</DialogDescription></DialogHeader>
    {!enrollment && notice && notice !== "connections.credentialsRevoked" && notice !== "connections.revokeChanged" && <p className="ns-notice" role="status">{t(notice)}</p>}
    {mode === "manage" && <>
      {!toolbox && <>
      <dl className="ns-summary-grid">
        <div className="ns-summary-item">
          <dt>{t("connections.provider")}</dt>
          <dd>{connectionProviderLabel(connection.provider)}</dd>
        </div>
        {!(glitchtip || readonlyAccount) && <div className="ns-summary-item">
          <dt>{t("connections.providerAccount")}</dt>
          <dd><span>{connection.label || t("connections.noAccount")}</span><small>{connection.identity || t("connections.noIdentity")}</small></dd>
        </div>}
        <div className="ns-summary-item">
          <dt>{t("connections.allowedActions")}</dt>
          <dd>{access}</dd>
        </div>
      </dl>
      {connection.provider === "gitlab" && <p className="ns-help">{connection.reconnect_required ? t("connections.gitlabConsentRequired") : t("connections.gitlabScopeHelp")}</p>}
      {piping && connection.reconnect_required && <p className="ns-help">{t("connections.pipingReconnect")}</p>}
      </>}
      <section className="ns-fields" aria-label={t("connections.editSettings")}>
        <div className="ns-row-actions"><strong>{t("connections.editSettings")}</strong>
          {canEditSettings && <Button ref={settingsButton} variant="outline" disabled={busy} onClick={() => onMode("settings")}>{t(toolbox ? "toolbox.editor" : "connections.editSettingsAction")}</Button>}</div>
        {toolbox ? <p className="ns-field-hint">{t(admin ? "toolbox.setupHelp" : "connections.askAdmin")}</p>
          : settingsRows.length > 0 ? <dl className="ns-settings-summary">{settingsRows.map(row => <div key={row.label}>
          <dt>{row.label}</dt><dd>{row.value}</dd></div>)}</dl>
          : <p className="ns-field-hint">{t(canEditSettings ? "connections.noEditableSettings" : "connections.settingsUnavailable")}</p>}
      </section>
      {!piping && !toolbox && connection.tools.length > 0 && <Card asChild inset className="p-3"><details className="ns-tool-policy"><summary>{t("connections.availableActions")}</summary>
        <p className="ns-field-hint">{t("connections.toolPolicyHelp")}</p>
        <ul className="ns-tool-list">{connection.tools.map(tool => <li key={tool.name}>
          <label className="check-label"><Checkbox checked={!excluded.includes(tool.name)} disabled={!admin || busy}
            onChange={event => toggleTool(tool.name, event.target.checked)} /><code>{tool.name}</code></label>
          <small>{readActionLabel(tool.name) ?? tool.description}{tool.write ? ` · ${t("connections.toolWrites")}` : ""}{tool.requires_approval ? ` · ${t("connections.toolNeedsApproval")}` : ""}</small>
        </li>)}</ul>
      </details></Card>}
      {admin ? <form onSubmit={event => {
        event.preventDefault()
        if (busy || refreshing) return
        setAccessNotice(null)
        const body = {
          enabled,
          read_only: toolbox ? connection.read_only : !piping && (draft.read_only_enforced || readOnly),
          excluded_tools: piping ? [] : excluded,
        }
        let saved: OrganizationConnectionPolicy
        void accessSave.run(async () => {
          saved = (await updateOrganizationConnectionPolicy({ path: { instance_id: connection.id }, body })).data
        }, () => {
          previousPolicy.current = accessKey(connection, saved)
          setDraft(saved)
          setAccessNotice(previousPolicy.current === accessKey(connection, { ...draft, ...body }) ? "saved" : "changed")
          onUpdated()
        })
      }}>
        <div className="ns-fields"><label className="check-label"><Checkbox checked={enabled} disabled={busy} onChange={event => editAccess({ enabled: event.target.checked })} />{t("connections.availableOrganizationSessions")}</label>
          {!piping && !toolbox && (draft.read_only_enforced ? <p>{t("settings.readOnly")}</p>
            : <div className="ns-field"><label>{t("connections.allowedActions")}<Choice label={t("connections.allowedConnectionActions")} value={readOnly ? "read" : "write"} onChange={value => editAccess({ read_only: value === "read" })} disabled={busy} options={[{ value: "read", label: t("settings.readOnly") }, { value: "write", label: t("connections.readWrite") }]} /></label></div>)}
          <p className="ns-field-hint">{t(toolbox ? "toolbox.sourcePermissions" : readonlyAccount ? "connections.readOnlyPolicyHelp" : "connections.policyHelp")}</p></div>
        {accessSave.error && <Notice error>{accessSave.error}</Notice>}
        {accessNotice && <p className="ns-notice" role="status">{t(accessNotice === "saved" ? "connections.accessSaved" : "connections.accessChanged")}</p>}
        <div className="ns-dialog-actions"><Button type="submit" disabled={busy && !accessSave.busy}
          aria-disabled={accessSave.busy || refreshing} aria-busy={accessSave.busy || refreshing}>
          {t(accessSave.busy ? "settings.saving" : refreshing ? "settings.loading" : "connections.saveAccess")}
        </Button></div>
      </form> : <><p>{connection.enabled ? t("connections.availableSessions") : t("connections.pausedSessions")} {t("connections.askAdmin")}</p>
        {toolbox && <p className="ns-field-hint">{t("toolbox.sourcePermissions")}</p>}</>}
      {admin && (!toolbox || connection.connected || notice === "connections.credentialsRevoked") && <section className="ns-fields" aria-label={t("connections.credentials")}>
        {!toolbox && <p className="ns-help">{t("connections.credentialsHelp")}</p>}
        {!connection.connected && <p className="ns-field-hint">{t("connections.credentialMissing")}</p>}
        <div className="ns-row-actions">
          {!toolbox && <Button ref={credentialsButton} variant="outline" disabled={busy || !canOpenCredentials} aria-describedby={canOpenCredentials ? undefined : `${ids}-unsupported`} onClick={() => onMode("connect")}>
            {t(credentialAction)}</Button>}
          {connection.connected && <RefreshButton variant="outline" disabled={busy && !check.busy} loading={check.busy || refreshing} onClick={() => {
            setNotice("")
            setCheckResult(null)
            let verified: { healthy: boolean; label: string } | null = null
            void check.run(async () => {
              verified = (await checkOrganizationConnection({ path: { instance_id: connection.id } })).data
            }, () => {
              if (verified) setCheckResult({ healthy: verified.healthy, label: verified.label, checkedAt: new Date().toISOString() })
              onUpdated()
            })
          }}>{t("connections.checkConnection")}</RefreshButton>}
          {connection.provider === "github" && connection.connected && <Button ref={repositoriesButton} variant="outline" disabled={busy} onClick={() => onMode("repositories")}>{t("connections.chooseRepositories")}</Button>}
          {connection.connected && <Button variant="ghost" className="ns-danger-action" disabled={busy} aria-disabled={refreshing || busy}
            onClick={refreshing ? undefined : () => setRevokeGeneration(connection.generation)}>{t("connections.revokeCredentials")}</Button>}
        </div>
        {check.error && <Notice error>{check.error}</Notice>}
        {notice === "connections.revokeChanged" && <Notice error>{t(notice)}</Notice>}
        {notice === "connections.credentialsRevoked" && <p className="ns-notice" role="status">{t(notice)}</p>}
        {checkResult && (() => {
          const activeTools = connection.tools.filter(tool => !connection.excluded_tools.includes(tool.name))
          const readCount = activeTools.filter(tool => !tool.write).length
          const writeCount = activeTools.filter(tool => tool.write).length
          const effectiveReadOnly = !piping && (connection.read_only_enforced || connection.read_only)
          return <Card inset className="ns-check-summary" role="status" data-healthy={checkResult.healthy ? "true" : "false"}>
            <p className="ns-check-summary-title"><strong>{t(checkResult.healthy ? "connections.checkOk" : "connections.checkFailed")}</strong></p>
            <dl className="ns-settings-summary">
              {!readonlyAccount && checkResult.label && <div><dt>{t("connections.checkAccount")}</dt><dd>{checkResult.label}</dd></div>}
              {!toolbox && <div><dt>{t("connections.checkAccess")}</dt><dd>{access}</dd></div>}
              {!toolbox && !piping && connection.tools.length > 0 && <div>
                <dt>{t("connections.checkTools")}</dt>
                <dd>{readonlyAccount ? readCount : effectiveReadOnly
                  ? t("connections.checkToolsReadOnly", { total: readCount, blocked: writeCount })
                  : t("connections.checkToolsSummary", { total: readCount + writeCount, read: readCount, write: writeCount })}</dd>
              </div>}
              <div><dt>{t("connections.checkTime")}</dt><dd>{new Date(checkResult.checkedAt).toLocaleTimeString()}</dd></div>
            </dl>
          </Card>
        })()}
        {!toolbox && !canOpenCredentials && <p className="ns-field-hint" id={`${ids}-unsupported`}>{t(glitchtip ? "connections.glitchtipOAuthUnavailable" : "connections.providerUnsupported")}</p>}
      </section>}
      {admin && <ConnectionNameForm mutation={rename} name={name.draft} disabled={check.busy || nestedBusy || accessSave.busy}
        unchanged={name.draft.trim() === name.saved}
        onChange={draft => setName(current => ({ ...current, draft }))}
        save={name => renameConnectionInstance({ path: { instance_id: connection.id }, body: { name } })}
        onSaved={saved => { setName({ saved: saved.name, draft: saved.name }); onUpdated() }} />}
      {revokeGeneration !== null && admin && <Confirm title={t("connections.revokeCredentialsQuestion", { name: connection.name })}
        description={t("connections.revokeCredentialsHelp")} label={t("connections.revokeConfirm")} returnTo={canOpenCredentials ? credentialsButton : modeTitle}
        onClose={() => setRevokeGeneration(null)}
        onConfirm={async () => {
          try {
            await disconnectOrganizationConnection({ path: { instance_id: connection.id }, query: { expected_generation: revokeGeneration } })
          } catch (error) {
            if (error instanceof ApiError && error.status === 409) {
              setRevokeGeneration(null)
              check.reset()
              setCheckResult(null)
              setNotice("connections.revokeChanged")
              onUpdated()
            }
            throw error
          }
        }}
        onSuccess={() => {
          setRevokeGeneration(null)
          check.reset()
          setCheckResult(null)
          setNotice("connections.credentialsRevoked")
          onUpdated()
        }} />}
    </>}
    {mode === "connect" && admin && (isScopedProvider(connection.provider)
      ? <ScopedConnectionSetup provider={connection.provider} connectionId={connection.id} initial={credentialReplacementSettings(connection.connected, connection.settings)} onDone={credentialDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
      : editableCredentials ? <ProductConnectionSetup connection={connection} initial={credentialReplacementSettings(connection.connected, connection.settings)} onDone={credentialDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
        : <div className="ns-empty" role="status"><h2>{t("connections.providerUnsupported")}</h2><Button variant="outline" onClick={() => onMode("manage")}>{t("connections.backAccount")}</Button></div>)}
    {mode === "settings" && admin && (toolbox
      ? <ToolboxSettingsEditor connection={connection} initialEngine={engine} onDone={settingsDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
      : isScopedProvider(connection.provider)
      ? <ScopedConnectionSetup provider={connection.provider} connectionId={connection.id} initial={connection.settings} editing onDone={settingsDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
      : editableCredentials ? <ProductConnectionSetup connection={connection} initial={connection.settings} editing onDone={settingsDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
        : <div className="ns-empty" role="status"><h2>{t("connections.providerUnsupported")}</h2><Button variant="outline" onClick={() => onMode("manage")}>{t("connections.backAccount")}</Button></div>)}
    {mode === "repositories" && admin && connection.provider === "github" && <ProductRepositorySelection instanceId={connection.id} onDone={() => { onUpdated(); onMode("manage") }} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />}
    {!enrollment && mode !== "repositories" && !(toolbox && mode === "settings") && <Button variant="outline" disabled={busy} onClick={onClose}>{t("settings.close")}</Button>}
  </DialogContent></Dialog>
}
function ConnectionSubmit({ busy, disabled, children }: { busy: boolean; disabled?: boolean; children: React.ReactNode }) {
  const { t } = useI18n()
  return <Button type="submit" disabled={disabled} aria-busy={busy} aria-disabled={busy || disabled}
    onClick={event => {
      if (busy) event.preventDefault()
      else event.currentTarget.focus()
    }}>{busy ? t("settings.saving") : children}</Button>
}

function ProductConnectionSetup({ connection, initial, editing = false, onDone, onBack, onBusyChange }: { connection: OrganizationConnection; initial?: ConnectionSettings | null; editing?: boolean; onDone: () => void; onBack: () => void; onBusyChange: (busy: boolean) => void }) {
  const { t } = useI18n()
  const mutation = useMutation()
  const defaults = productConnectionInitialState(initial, editing)
  const [token, setToken] = useState(defaults.token), [organization, setOrganization] = useState(""), [appId, setAppId] = useState("")
  const [baseUrl, setBaseUrl] = useState(defaults.baseUrl), [projectIds, setProjectIds] = useState(defaults.projectIds)
  const [wazuhUser, setWazuhUser] = useState("")
  const [projectNumbers, setProjectNumbers] = useState(defaults.projectNumbers)
  const [libraryRefs, setLibraryRefs] = useState(defaults.libraryRefs)
  const [projectRefs, setProjectRefs] = useState(defaults.projectRefs)
  const [projectRefsInvalid, setProjectRefsInvalid] = useState(false)
  const projectRefsInput = useRef<HTMLTextAreaElement>(null)
  const [accountConsent, setAccountConsent] = useState(defaults.accountConsent)
  const [writeConsent, setWriteConsent] = useState(defaults.writeConsent)
  const [projectScope, setProjectScope] = useState<"projects" | "all">(defaults.projectScope)
  const id = useId(), provider = connection.provider, projectScoped = provider === "youtrack", planfix = provider === "planfix", piping = provider === "piping"
  const readonlyAccount = isReadOnlyAccountProvider(provider)
  const credential = provider === "wazuh" && token ? `${wazuhUser}:${token}` : token
  const changedAddress = readonlyAccount && editing && baseUrl.trim() !== (initial?.base_url ?? "").trim()
  const readAccount = provider === "sonarqube" || readonlyAccount, accountScoped = provider === "gitlab" || readAccount
  const writeAccount = provider === "sonarqube"
  const libraryScoped = provider === "ironrag", installationScoped = accountScoped || projectScoped || planfix || libraryScoped || piping
  const apiSuffix = planfix ? "/rest" : piping ? "/api/v1/mcp" : libraryScoped ? "/v1/mcp" : provider === "gitlab" ? "/api/v4" : "/api"
  const file = useRef<FilePickerHandle>(null)
  useEffect(() => { onBusyChange(mutation.busy); return () => onBusyChange(false) }, [mutation.busy, onBusyChange])
  const name = connection.name
  const redirect = (start: () => Promise<{ url?: string; connected?: boolean }>) => {
    let result: { url?: string; connected?: boolean }
    return mutation.run(async () => { result = await start() }, () => {
      if (result.connected) onDone()
      else if (result.url) window.location.assign(productRedirect(result.url, location.origin))
    })
  }
  // GlitchTip enrolls and reconnects only through its read-only OAuth MCP flow; a token is never accepted.
  if (provider === "glitchtip") {
    const startOAuth = () => redirect(() => startOrganizationConnectionOAuth({ path: { instance_id: connection.id } }).then(({ data }) => data))
    return <div className="ns-fields">
      {editing ? <form className="ns-fields" noValidate onSubmit={event => {
          event.preventDefault()
          const refs = projectRefs.trim().split(/[\s,]+/).filter(Boolean)
          if (!refs.length || refs.length > 20 || new Set(refs).size !== refs.length
            || !refs.every(ref => /^[a-z0-9][a-z0-9_-]{0,199}\/[a-z0-9][a-z0-9_-]{0,49}$/.test(ref))) {
            mutation.reset()
            setProjectRefsInvalid(true)
            projectRefsInput.current?.focus()
            return
          }
          void mutation.run(() => updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: { project_refs: refs } }), onDone)
        }}>
          <div className="ns-field"><label htmlFor={`${id}-refs`}>{t("connections.glitchtipProjects")}</label>
            {projectRefsInvalid && <p className="ns-error" role="alert" id={`${id}-refs-error`}>{t("connections.invalidGlitchtipRefs")}</p>}
            <Textarea ref={projectRefsInput} id={`${id}-refs`} className="ns-connection-scope" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={6000}
              disabled={mutation.busy} value={projectRefs} onChange={event => { setProjectRefs(event.target.value); setProjectRefsInvalid(false) }}
              aria-invalid={projectRefsInvalid || undefined} aria-describedby={projectRefsInvalid ? `${id}-refs-error ${id}-refs-help` : `${id}-refs-help`} />
            <p className="ns-field-hint" id={`${id}-refs-help`}>{t("connections.glitchtipProjectsHelp")}</p></div>
          {mutation.busy && <MutationWait />}
          <ConnectionSubmit busy={mutation.busy}>{t("connections.saveSettings")}</ConnectionSubmit>
        </form> : connection.oauth_configured &&
          <Button disabled={mutation.busy} onClick={() => void startOAuth()}>{t(connection.connected ? "connections.glitchtipReconnect" : "connections.glitchtipSignIn")}</Button>}
      <DialogError busy={mutation.busy} message={mutation.error} />
      <Button variant="secondary" disabled={mutation.busy} onClick={onBack}>{t("connections.backAccount")}</Button>
    </div>
  }
  // No provider gets a guessed form: an unlisted provider without OAuth offers nothing to edit.
  if (!productCredentialProviders.includes(provider) && !connection.oauth_configured) {
    return <div className="ns-empty" role="status"><h2>{t("connections.providerUnsupported")}</h2>
      <Button variant="outline" onClick={onBack}>{t("connections.backAccount")}</Button></div>
  }
  return <div className="ns-fields">
    {provider === "github" ? <>
      <p>{t("connections.githubAppHelp")}</p>
      {connection.app_registered ? <Button disabled={mutation.busy} onClick={() => void redirect(() => startGitHubConnection({ path: { instance_id: connection.id } }).then(({ data }) => data))}>{t("connections.continueGithub")}</Button> : <>
        <form className="ns-fields" onSubmit={event => { event.preventDefault(); let destination: string; void mutation.run(async () => {
          const selected = file.current?.input?.files?.[0]
          if (!selected || selected.size > 20_000) throw new InterfaceError("connections.pemRequired")
          const { data: result } = await connectExistingGitHubApp({ path: { instance_id: connection.id }, body: { app_id: Number(appId), private_key: await selected.text() } })
          file.current?.clear()
          destination = productRedirect(result.url, location.origin)
        }, () => window.location.assign(destination)) }}>
          <h3>{t("connections.existingGithubApp")}</h3>
          <div className="ns-field"><label>{t("connections.githubAppId")}<Input type="number" min={1} required disabled={mutation.busy} value={appId} onChange={event => setAppId(event.target.value)} /></label></div>
          <div className="ns-field"><FilePicker id={`${id}-pem`} label={t("connections.pemKey")} ref={file} accept=".pem" required disabled={mutation.busy} /><p className="ns-field-hint">{t("connections.pemHelp")}</p></div>
          <Button type="submit" disabled={mutation.busy}>{t("connections.verifyApp")}</Button>
        </form>
        <form className="ns-fields" onSubmit={event => { event.preventDefault(); void redirect(() => startGitHubConnection({ path: { instance_id: connection.id }, body: { organization: organization.trim() } }).then(({ data }) => data)) }}>
          <h3>{t("connections.registerOrganizationApp")}</h3><div className="ns-field"><label>{t("connections.githubOrganization")}<Input required maxLength={39} pattern="[A-Za-z0-9][A-Za-z0-9-]{0,38}" disabled={mutation.busy} value={organization} onChange={event => setOrganization(event.target.value)} /></label></div>
          <Button type="submit" variant="outline" disabled={mutation.busy}>{t("connections.githubRegistration")}</Button>
        </form>
      </>}
    </> : <>
      {!editing && (piping ? <p>{t("connections.pipingPermissions")}</p>
        : readonlyAccount ? <p>{t("connections.readOnlyAccountSetup")}</p>
        : readAccount ? <p>{t("connections.sonarqubeSetup")}</p>
        : libraryScoped ? <p>{t("connections.ironragSetupHelp")}</p>
        : accountScoped ? <p>{t("connections.gitlabSetupHelp")}</p>
        : projectScoped ? <p>{t("connections.projectSetupHelp")}</p>
        : planfix ? <p>{t("connections.planfixSetupHelp")}</p>
        : connection.oauth_configured ? <Button disabled={mutation.busy} onClick={() => void redirect(() => startOrganizationConnectionOAuth({ path: { instance_id: connection.id } }).then(({ data }) => data))}>{t("connections.continueProvider", { name })}</Button>
          : <p>{t("connections.oauthNotConfigured")}</p>)}
      <form className="ns-fields ns-connection-setup" onSubmit={event => { event.preventDefault(); void mutation.run(async () => {
        if (!installationScoped) {
          if (editing) throw new InterfaceError("connections.settingsUnavailable")
          return connectOrganizationConnection({ path: { instance_id: connection.id }, body: { token } })
        }
        const base = baseUrl.trim()
        if (readonlyAccount) {
          validateReadOnlyAccountTarget(base, editing ? initial?.base_url ?? "" : undefined, credential)
        } else {
          const url = new URL(base)
          const path = url.pathname.replace(/\/+$/, "")
          if (url.protocol !== "https:" || url.username || url.password || /[?#]/.test(base)
            || path.endsWith(apiSuffix) !== (piping || planfix) || (planfix && path !== "/rest")) {
            throw new InterfaceError(planfix ? "connections.planfixUrlHelp" : piping ? "connections.pipingUrlHelp" : "connections.invalidInstallationUrl")
          }
        }
        if (provider === "wazuh" && token && (!wazuhUser || wazuhUser.includes(":"))) throw new InterfaceError("connections.tokenRequired")
        const keepToken = editing && !credential ? {} : { token: credential }
        if (editing) {
          if (piping) return updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: { base_url: base, ...keepToken } })
          if (libraryScoped) {
            const refs = libraryRefs.trim().split(/[\s,]+/)
            if (refs.length > 20 || new Set(refs).size !== refs.length || !refs.every(ref => ref.length <= 256 && /^[a-z0-9][a-z0-9_-]*\/[a-z0-9][a-z0-9_-]*$/.test(ref))) {
              throw new InterfaceError("connections.invalidLibraryRefs")
            }
            return updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: { base_url: base, library_refs: refs, ...keepToken } })
          }
          if (accountScoped) {
            return updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: accountSettingsBody(base, credential, writeAccount ? writeConsent : undefined) })
          }
          if (planfix) {
            return updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: planfixSettingsBody(base, planfixProjectNumbers(projectNumbers), token || undefined) })
          }
          if (projectScope === "all") {
            return updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: {
              base_url: base, account_scope: "full", write: writeConsent, ...keepToken,
            } })
          }
          const projects = projectIds.trim().split(/[\s,]+/)
          if (!projects.length || !projects.every(project => /^[0-9]+-[0-9]+$/.test(project))) throw new InterfaceError("connections.invalidProjectIds")
          return updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: {
            base_url: base, project_ids: projects, write: writeConsent, ...keepToken,
          } })
        }
        if (piping) return connectOrganizationConnection({ path: { instance_id: connection.id }, body: { token, base_url: base } })
        if (libraryScoped) {
          const refs = libraryRefs.trim().split(/[\s,]+/)
          if (refs.length > 20 || new Set(refs).size !== refs.length || !refs.every(ref => ref.length <= 256 && /^[a-z0-9][a-z0-9_-]*\/[a-z0-9][a-z0-9_-]*$/.test(ref))) {
            throw new InterfaceError("connections.invalidLibraryRefs")
          }
          return connectOrganizationConnection({ path: { instance_id: connection.id }, body: { token, base_url: base, library_refs: refs } })
        }
        if (accountScoped) {
          if (!accountConsent) throw new InterfaceError(readAccount ? "connections.readAccountConsentNeeded" : "connections.gitlabConsentNeeded")
          if (writeAccount) {
            return connectOrganizationConnection({ path: { instance_id: connection.id }, body: { token, base_url: base, account_scope: "full", write: writeConsent } })
          }
          return connectOrganizationConnection({ path: { instance_id: connection.id }, body: { token: credential, base_url: base, account_scope: "full" } })
        }
        if (planfix) {
          return connectOrganizationConnection({ path: { instance_id: connection.id }, body: planfixConnectionBody(base, token, planfixProjectNumbers(projectNumbers), writeConsent) })
        }
        if (projectScoped && projectScope === "all") {
          return connectOrganizationConnection({ path: { instance_id: connection.id }, body: { token, base_url: base, account_scope: "full", write: writeConsent } })
        }
        const projects = projectIds.trim().split(/[\s,]+/)
        if (!projects.every(project => /^[0-9]+-[0-9]+$/.test(project))) throw new InterfaceError("connections.invalidProjectIds")
        const connected = await connectOrganizationConnection({ path: { instance_id: connection.id }, body: { token, base_url: base, project_ids: projects } })
        if (writeConsent) await updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: { project_ids: projects, write: true } })
        return connected
      }, () => { setToken(""); onDone() }) }}>
        {installationScoped && <>
          <div className="ns-field"><label htmlFor={`${id}-base`}>{t(planfix ? "connections.planfixUrl" : piping ? "connections.pipingUrl" : "connections.installationUrl")}</label>
            <Input id={`${id}-base`} type="url" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={2048} disabled={mutation.busy} value={baseUrl} onChange={event => {
              setBaseUrl(event.target.value)
              setWriteConsent(false)
              if (readonlyAccount) {
                setToken("")
                if (!editing) setAccountConsent(false)
              }
            }} aria-describedby={`${id}-base-help`} />
            <p className="ns-field-hint" id={`${id}-base-help`}>{t(readonlyAccount ? "connections.readOnlyAccountUrlHelp" : planfix ? "connections.planfixUrlHelp" : piping ? "connections.pipingUrlHelp" : "connections.installationUrlHelp", { suffix: apiSuffix })}</p></div>
        </>}
        {projectScoped && <>
          <div className="ns-field"><label>{t("connections.youtrackScope")}<Choice label={t("connections.youtrackScope")} value={projectScope} onChange={value => { setProjectScope(value === "all" ? "all" : "projects"); setWriteConsent(false) }} disabled={mutation.busy} options={[{ value: "projects", label: t("connections.youtrackSelectedProjects") }, { value: "all", label: t("connections.youtrackAllProjects") }]} /></label>
            {projectScope === "all" && <p className="ns-field-hint">{t("connections.youtrackAllProjectsHelp")}</p>}
            <label className="check-label"><Checkbox checked={writeConsent} disabled={mutation.busy} onChange={event => setWriteConsent(event.target.checked)} />{t("connections.youtrackWriteConsent")}</label>
          </div>
          {projectScope === "projects" && <div className="ns-field"><label htmlFor={`${id}-projects`}>{t("connections.allowedProjects")}</label>
            <Textarea id={`${id}-projects`} className="ns-connection-scope" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={10000} disabled={mutation.busy} value={projectIds} onChange={event => { setProjectIds(event.target.value); setWriteConsent(false) }} aria-describedby={`${id}-projects-help`} />
            <p className="ns-field-hint" id={`${id}-projects-help`}>{t("connections.allowedProjectsHelp")}</p></div>}
        </>}
        {planfix && <div className="ns-field"><label htmlFor={`${id}-planfix-projects`}>{t("connections.planfixProjects")}</label>
          <Textarea id={`${id}-planfix-projects`} className="ns-connection-scope" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={6000} disabled={mutation.busy} value={projectNumbers} onChange={event => { setProjectNumbers(event.target.value); setWriteConsent(false) }} aria-describedby={`${id}-planfix-projects-help`} />
          <p className="ns-field-hint" id={`${id}-planfix-projects-help`}>{t("connections.planfixProjectsHelp")}</p>
          <p className="ns-field-hint">{t("connections.planfixReadOnlyHelp")}</p>
          {editing ? <p className="ns-field-hint">{t(initial?.write === true ? "connections.planfixSavedWrite" : "connections.planfixSavedReadOnly")}</p> : null}
          {editing && <p className="ns-field-hint">{t("connections.planfixEditConsentHelp")}</p>}</div>}
        {libraryScoped && <div className="ns-field"><label htmlFor={`${id}-libraries`}>{t("connections.allowedLibraries")}</label>
          <Textarea id={`${id}-libraries`} className="ns-connection-scope" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={6000} disabled={mutation.busy} value={libraryRefs} onChange={event => setLibraryRefs(event.target.value)} aria-describedby={`${id}-libraries-help`} />
          <p className="ns-field-hint" id={`${id}-libraries-help`}>{t("connections.allowedLibrariesHelp")}</p></div>}
        {provider === "wazuh" && <div className="ns-field">
          <label htmlFor={`${id}-wazuh-user`}>{t("connections.wazuhUsername")}</label>
          <Input id={`${id}-wazuh-user`} autoComplete="off" required={!editing || !!token} disabled={mutation.busy} value={wazuhUser} onChange={event => setWazuhUser(event.target.value)} />
        </div>}
        <div className="ns-field">
          <label htmlFor={`${id}-token`}>{provider === "wazuh" ? t("connections.wazuhPassword") : libraryScoped ? t("connections.dedicatedKey") : t("connections.accessToken")}</label>
          <Input id={`${id}-token`} type="password" autoComplete="off" required={!editing || changedAddress}
            maxLength={readonlyAccount ? 8192 : libraryScoped || piping || planfix ? 4096 : 100000}
            disabled={mutation.busy} value={token} aria-describedby={`${id}-token-help`}
            onChange={event => { setToken(event.target.value); if (planfix) setWriteConsent(false) }} />
          <p className="ns-field-hint" id={`${id}-token-help`}>
            {readonlyAccount && t(readOnlyAccountHints[provider])}
            {editing ? ` ${t(changedAddress ? "connections.changedUrlTokenRequired" : "connections.keepCredentialHelp")}`
              : !readonlyAccount && t(libraryScoped ? "connections.dedicatedKeyHelp" : "connections.accessTokenHelp")}
          </p>
        </div>
        {planfix && !editing && <div className="ns-field">
          <label className="check-label"><Checkbox checked={writeConsent} disabled={mutation.busy} onChange={event => setWriteConsent(event.target.checked)} aria-describedby={`${id}-planfix-write-help`} />{t("connections.planfixWriteConsent")}</label>
          <p className="ns-field-hint" id={`${id}-planfix-write-help`}>{t("connections.planfixWriteHelp")}</p>
        </div>}
        {accountScoped && !editing && <label className="check-label"><Checkbox checked={accountConsent} disabled={mutation.busy} onChange={event => setAccountConsent(event.target.checked)} />{t(readAccount ? "connections.readAccountConsent" : "connections.gitlabConsent")}</label>}
        {writeAccount && <label className="check-label"><Checkbox checked={writeConsent} disabled={mutation.busy} onChange={event => setWriteConsent(event.target.checked)} />{t("connections.sonarqubeWriteConsent")}</label>}
        {mutation.busy && <MutationWait />}
        <ConnectionSubmit busy={mutation.busy} disabled={accountScoped && !accountConsent}>{editing ? t("connections.saveSettings") : libraryScoped ? t("connections.connectWithKey", { name }) : t("connections.connectWithToken", { name })}</ConnectionSubmit>
      </form>
    </>}
    <DialogError busy={mutation.busy} message={readonlyAccount ? enrollmentError(mutation.reason) : mutation.error} />
    <Button variant="outline" disabled={mutation.busy} onClick={onBack}>{t("connections.backAccount")}</Button>
  </div>
}
type EnrollmentActions = { onDone: () => void; onBack: () => void; onBusyChange: (busy: boolean) => void }
/** The instance ID is the only credential target; the provider only chooses the form. */
type EnrollmentFormProps = EnrollmentActions & { name: string; connectionId: string; initial?: ConnectionSettings | null; editing?: boolean }

function ScopedConnectionSetup({ provider, connectionId, initial, editing, ...actions }: EnrollmentActions & { provider: ScopedProvider; connectionId: string; initial?: ConnectionSettings | null; editing?: boolean }) {
  const props = { ...actions, connectionId, name: connectionProviderLabel(provider), initial, editing }
  if (provider === "ssh") return <SshConnectionForm {...props} />
  if (provider === "kubernetes") return <KubernetesConnectionForm {...props} />
  return <ApiConnectionForm {...props} />
}

function enrollmentError(reason: unknown) {
  if (reason instanceof ApiError) {
    if (reason.status === 422) return t("connections.scopedInvalid")
    if (reason.status === 502) return t("connections.scopedUnverified")
    return reason.localizedMessage()
  }
  if (reason instanceof InterfaceError) return reason.message
  return reason ? t("connections.scopedUnexpected") : ""
}

function EnrollmentForm({ name, editing = false, onDone, onBack, onBusyChange, save, children }:
  EnrollmentActions & { name: string; editing?: boolean; save: () => Promise<unknown>; children: React.ReactNode }) {
  const { t } = useI18n()
  const mutation = useMutation()
  useEffect(() => { onBusyChange(mutation.busy); return () => onBusyChange(false) }, [mutation.busy, onBusyChange])
  return <form className="ns-connection-setup" onSubmit={event => {
    event.preventDefault()
    void mutation.run(save, onDone)
  }}>
    <fieldset className="ns-fields ns-enrollment-fields" disabled={mutation.busy}>{children}</fieldset>
    <DialogError message={enrollmentError(mutation.reason)} busy={mutation.busy} />
    {mutation.busy && <MutationWait />}
    <div className="ns-dialog-actions">
      <Button type="button" variant="outline" disabled={mutation.busy} onClick={onBack}>{t("connections.scopedBack")}</Button>
      <ConnectionSubmit busy={mutation.busy}>{editing ? t("connections.saveSettings") : t("connections.connectNamed", { name })}</ConnectionSubmit>
    </div>
  </form>
}

function SshConnectionForm({ connectionId, initial, editing = false, ...props }: EnrollmentFormProps) {
  const { t } = useI18n()
  const id = useId(), keyFile = useRef<FilePickerHandle>(null)
  const [host, setHost] = useState(initial?.host ?? ""), [port, setPort] = useState(initial?.port ? String(initial.port) : "22"), [username, setUsername] = useState(initial?.username ?? "")
  const [knownHosts, setKnownHosts] = useState(initial?.known_hosts ?? ""), [readUnits, setReadUnits] = useState(initial?.read_units?.join("\n") ?? "")
  return <EnrollmentForm {...props} editing={editing} save={async () => {
    const selected = keyFile.current?.input?.files?.[0]
    if (selected && selected.size > MAX_PRIVATE_KEY_BYTES) throw new InterfaceError("connections.sshKeyTooLarge")
    const privateKey = selected ? await selected.text() : ""
    if (!editing) {
      if (!selected) throw new InterfaceError("connections.sshKeyRequired")
      const body = sshConnectionBody({ host, port, username, privateKey, knownHosts, readUnits })
      await connectOrganizationConnection({ path: { instance_id: connectionId }, body })
      return
    }
    const settings = sshSettingsBody({ host, port, username, privateKey: "", knownHosts, readUnits })
    await updateOrganizationConnectionSettings({ path: { instance_id: connectionId }, body: selected ? { ...settings, token: privateKey } : settings })
  }}>
    <div className="ns-ssh-address">
      <div className="ns-field"><label htmlFor={`${id}-host`}>{t("connections.sshHost")}</label>
        <Input id={`${id}-host`} autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={253} value={host} onChange={event => setHost(event.target.value)} aria-describedby={`${id}-host-help`} />
        <p className="ns-field-hint" id={`${id}-host-help`}>{t("connections.sshHostHelp")}</p></div>
      <div className="ns-field"><label htmlFor={`${id}-port`}>{t("connections.sshPort")}</label>
        <Input id={`${id}-port`} type="number" inputMode="numeric" min={1} max={65535} value={port} onChange={event => setPort(event.target.value)} /></div>
    </div>
    <div className="ns-field"><label htmlFor={`${id}-user`}>{t("connections.sshUsername")}</label>
      <Input id={`${id}-user`} autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={32} value={username} onChange={event => setUsername(event.target.value)} /></div>
    <div className="ns-field"><label htmlFor={`${id}-known`}>{t("connections.sshKnownHosts")}</label>
      <Textarea id={`${id}-known`} className="ns-connection-scope" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={32768} value={knownHosts} onChange={event => setKnownHosts(event.target.value)} aria-describedby={`${id}-known-help`} />
      <p className="ns-field-hint" id={`${id}-known-help`}>{t("connections.sshKnownHostsHelp")}</p></div>
    <div className="ns-field"><label htmlFor={`${id}-units`}>{t("connections.sshReadUnits")}</label>
      <Input id={`${id}-units`} autoComplete="off" autoCapitalize="none" spellCheck={false} value={readUnits} onChange={event => setReadUnits(event.target.value)} aria-describedby={`${id}-units-help`} />
      <p className="ns-field-hint" id={`${id}-units-help`}>{t("connections.sshReadUnitsHelp", { count: 50 })}</p></div>
    <div className="ns-field">
      <FilePicker id={`${id}-key`} label={t("connections.sshPrivateKey")} ref={keyFile} required={!editing} aria-describedby={`${id}-key-help`} />
      <p className="ns-field-hint" id={`${id}-key-help`}>{editing ? t("connections.keepCredentialHelp") : t("connections.sshPrivateKeyHelp")}</p></div>
  </EnrollmentForm>
}
function KubernetesConnectionForm({ connectionId, initial, editing = false, ...props }: EnrollmentFormProps) {
  const { t } = useI18n()
  const id = useId()
  const [apiServer, setApiServer] = useState(initial?.api_server ?? ""), [token, setToken] = useState(""), [caPem, setCaPem] = useState(initial?.ca_pem ?? "")
  const [namespaces, setNamespaces] = useState(initial?.namespaces?.join("\n") ?? ""), [kinds, setKinds] = useState<KubernetesKind[]>(() => (initial?.kinds ?? []).filter((kind): kind is KubernetesKind => kubernetesKinds.includes(kind as KubernetesKind)))
  const [namespaceInvalid, setNamespaceInvalid] = useState(false)
  const selectKind = (kind: KubernetesKind, selected: boolean) => setKinds(previous => kubernetesKinds.filter(item => item === kind ? selected : previous.includes(item)))
  return <EnrollmentForm {...props} editing={editing} save={() => {
    let body
    try {
      body = kubernetesConnectionBody({ apiServer, token: token || (editing ? "keep" : ""), caPem, namespaces, kinds })
    } catch (reason) {
      setNamespaceInvalid(reason instanceof InterfaceError && reason.key === "connections.kubernetesNamespaceInvalid")
      throw reason
    }
    setNamespaceInvalid(false)
    if (!editing) return connectOrganizationConnection({ path: { instance_id: connectionId }, body })
    return updateOrganizationConnectionSettings({
      path: { instance_id: connectionId },
      body: { api_server: body.api_server, ca_pem: body.ca_pem, kinds: body.kinds, namespaces: body.namespaces, ...(token ? { token } : {}) },
    })
  }}>
    <div className="ns-field"><label htmlFor={`${id}-server`}>{t("connections.kubernetesServer")}</label>
      <Input id={`${id}-server`} type="url" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={2048} value={apiServer} onChange={event => setApiServer(event.target.value)} aria-describedby={`${id}-server-help`} />
      <p className="ns-field-hint" id={`${id}-server-help`}>{t("connections.kubernetesServerHelp")}</p></div>
    <div className="ns-field"><label htmlFor={`${id}-namespace`}>{t("connections.kubernetesNamespace")}</label>
      <Textarea id={`${id}-namespace`} className="ns-connection-scope" autoComplete="off" autoCapitalize="none" spellCheck={false} required value={namespaces} onChange={event => { setNamespaces(event.target.value); setNamespaceInvalid(false) }} aria-invalid={namespaceInvalid || undefined} aria-describedby={namespaceInvalid ? `${id}-namespace-error ${id}-namespace-help` : `${id}-namespace-help`} />
      <p className="ns-field-hint" id={`${id}-namespace-help`}>{t("connections.kubernetesNamespaceHelp")}</p>
      {namespaceInvalid && <p id={`${id}-namespace-error`}>{t("connections.kubernetesNamespaceInvalid")}</p>}</div>
    <fieldset className="ns-kind-options" aria-describedby={`${id}-kinds-help`}>
      <legend>{t("connections.kubernetesKinds")}</legend>
      <div className="ns-kind-grid">{kubernetesKinds.map(kind => <label className="check-label" key={kind}>
        <Checkbox checked={kinds.includes(kind)} onChange={event => selectKind(kind, event.target.checked)} /><code>{kind}</code></label>)}</div>
      <p className="ns-field-hint" id={`${id}-kinds-help`}>{t("connections.kubernetesKindsHelp")}</p>
    </fieldset>
    <div className="ns-field"><label htmlFor={`${id}-token`}>{t("connections.kubernetesToken")}</label>
      <Input id={`${id}-token`} type="password" autoComplete="new-password" required={!editing} maxLength={8192} value={token} onChange={event => setToken(event.target.value)} aria-describedby={`${id}-token-help`} />
      <p className="ns-field-hint" id={`${id}-token-help`}>{editing ? t("connections.keepCredentialHelp") : t("connections.kubernetesTokenHelp")}</p></div>
    <div className="ns-field"><label htmlFor={`${id}-ca`}>{t("connections.kubernetesCa")}</label>
      <Textarea id={`${id}-ca`} className="ns-connection-scope" autoComplete="off" autoCapitalize="none" spellCheck={false} maxLength={65536} value={caPem} onChange={event => setCaPem(event.target.value)} aria-describedby={`${id}-ca-help`} />
      <p className="ns-field-hint" id={`${id}-ca-help`}>{t("connections.kubernetesCaHelp")}</p></div>
  </EnrollmentForm>
}
function ApiConnectionForm({ connectionId, initial, editing = false, ...props }: EnrollmentFormProps) {
  const { t } = useI18n()
  const id = useId()
  const [baseUrl, setBaseUrl] = useState(initial?.base_url ?? ""), [token, setToken] = useState(""), [pathPrefix, setPathPrefix] = useState(initial?.path_prefix ?? "")
  return <EnrollmentForm {...props} editing={editing} save={() => {
    const body = apiConnectionBody({ baseUrl, token: token || (editing ? "keep" : ""), pathPrefix })
    if (!editing) return connectOrganizationConnection({ path: { instance_id: connectionId }, body })
    return updateOrganizationConnectionSettings({
      path: { instance_id: connectionId },
      body: { base_url: body.base_url, path_prefix: body.paths[0], ...(token ? { token } : {}) },
    })
  }}>
    <div className="ns-field"><label htmlFor={`${id}-base`}>{t("connections.apiBaseUrl")}</label>
      <Input id={`${id}-base`} type="url" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={2048} value={baseUrl} onChange={event => setBaseUrl(event.target.value)} aria-describedby={`${id}-base-help`} />
      <p className="ns-field-hint" id={`${id}-base-help`}>{t("connections.apiBaseUrlHelp")}</p></div>
    <div className="ns-field"><label htmlFor={`${id}-path`}>{t("connections.apiPathPrefix")}</label>
      <Input id={`${id}-path`} autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={1024} value={pathPrefix} onChange={event => setPathPrefix(event.target.value)} aria-describedby={`${id}-path-help`} />
      <p className="ns-field-hint" id={`${id}-path-help`}>{t("connections.apiPathPrefixHelp")}</p></div>
    <div className="ns-field"><label htmlFor={`${id}-token`}>{t("connections.apiToken")}</label>
      <Input id={`${id}-token`} type="password" autoComplete="new-password" required={!editing} maxLength={8192} value={token} onChange={event => setToken(event.target.value)} aria-describedby={`${id}-token-help`} />
      <p className="ns-field-hint" id={`${id}-token-help`}>{editing ? t("connections.keepCredentialHelp") : t("connections.apiTokenHelp")}</p></div>
  </EnrollmentForm>
}
function ProductRepositorySelection({ instanceId, onDone, onBack, onBusyChange }: { instanceId: string; onDone: () => void; onBack: () => void; onBusyChange: (busy: boolean) => void }) {
  const { t } = useI18n()
  const resource = useResource(`/connections/github/repositories/${instanceId}`, signal => listGitHubRepositories({ path: { instance_id: instanceId }, signal }).then(({ data }) => data))
  const mutation = useMutation(), initialized = useRef(false)
  const [selected, setSelected] = useState<number[]>([]), search = useListSearch()
  useEffect(() => { onBusyChange(mutation.busy); return () => onBusyChange(false) }, [mutation.busy, onBusyChange])
  useEffect(() => { if (resource.data && !initialized.current) { initialized.current = true; setSelected(resource.data.selected_ids) } }, [resource.data])
  return <LoadState resource={resource}>{data => {
    const rows = data.repositories.filter(row => contains(search.value, row.full_name))
    let installation: string | undefined
    try { installation = productRedirect(data.installation_url, location.origin) } catch {}
    return <form onSubmit={event => {
      event.preventDefault()
      if (resource.loading || !selected.length) return
      void mutation.run(() => selectGitHubRepositories({ path: { instance_id: instanceId }, body: { repository_ids: selected } }), onDone)
    }}>
      <Toolbar search={search} count={rows.length} resource={resource} refreshDisabled={mutation.busy} searchLabel={t("settings.searchRepositories")} searchPlaceholder={t("settings.searchRepositoriesPlaceholder")} />
      {rows.length ? <div className="ns-field">{rows.map(repo => <label className="check-label" key={repo.id}>
        <Checkbox checked={selected.includes(repo.id)} disabled={mutation.busy} onChange={event => setSelected(previous =>
          event.target.checked ? [...new Set([...previous, repo.id])] : previous.filter(id => id !== repo.id))} />
        {repo.full_name}
      </label>)}</div>
        : <p className="ns-muted" role="status">{t(search.value.trim() ? "settings.noRepositoriesFound" : "settings.noRepositories")}</p>}
      {installation && <p className="ns-muted"><a className="ns-link" href={installation} target="_blank" rel="noreferrer">{t("connections.manageGithubRepositories")}</a>{t("connections.thenRefresh")}</p>}
      <DialogError message={mutation.error} busy={mutation.busy} />
      {mutation.busy && <MutationWait />}
      <div className="ns-dialog-actions">
        <Button type="button" variant="outline" disabled={mutation.busy} onClick={onBack}>{t("connections.back")}</Button>
        <ConnectionSubmit busy={mutation.busy} disabled={resource.loading || !selected.length}>
          {t("connections.saveRepositories", { count: selected.length })}
        </ConnectionSubmit>
      </div>
    </form>
  }}</LoadState>
}

export function ConnectionsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  const authScope = settingsListAuthScope(user)
  const initial = useSettingsListInitial(connectionsListSchema, authScope)
  const resource = useResource("/connections", loadConnections)
  const sources = useConnectionDialogs(user.role === "admin", true, resource.refresh)
  const search = useListSearch(initial.search), [filter, setFilter] = useState(initial.filter)
  const [editor, setEditor] = useState<Connection | "new" | null>(null), [disable, setDisable] = useState<Connection | null>(null)
  const availableFilters = resource.data
    ? [...new Set([...connectionKinds, ...resource.data.map(row => row.kind)])]
    : undefined
  const activeFilter = availableFilters && filter !== "all" && !availableFilters.includes(filter) ? "all" : filter
  useEffect(() => { if (activeFilter !== filter) setFilter(activeFilter) }, [activeFilter, filter])
  useSettingsListUrl(connectionsListSchema, { search: search.value, filter: activeFilter }, authScope, next => { search.setValue(next.search); setFilter(next.filter) })
  const supportedServices = connectionKinds.map(kind => ({ value: kind, label: connectionProviderLabel(kind) }))
  const connectionBody = (row: Connection) => connectionInput({ name: row.name, kind: row.kind, credential: "", shared: row.shared, read_only: row.read_only, enabled: row.enabled }, row.policy)
  return <LoadState resource={resource}>{data => {
    const services = [...new Map([...supportedServices, ...data.map(row => ({ value: row.kind, label: connectionProviderLabel(row.kind) }))].map(service => [service.value, service])).values()]
    const rows = data.filter(row => contains(search.value, row.name, row.kind, connectionProviderLabel(row.kind)) && (activeFilter === "all" || row.kind === activeFilter))
    const toolbar = <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchConnections")} searchPlaceholder={t("settings.searchConnectionsPlaceholder")} filter={<Choice label={t("connections.service")} value={activeFilter} onChange={setFilter} options={[{ value: "all", label: t("connections.allServices") }, ...services]} />}
      action={<>{user.role === "admin" && <Button variant="outline" onClick={sources.openAdd}><Plus />{t("toolbox.add")}</Button>}
        <Button onClick={() => setEditor("new")}><Plus />{t("connections.add")}</Button></>} />
    return <><p className="ns-muted">{t("connections.chooseDefaults")} <a className="ns-link" href="#settings/general">{t("connections.generalPreferences")}</a>.</p>
      {sources.dialogs}
      {rows.length ? <DataTable<Connection> className="ns-registry-table ns-connections-table" label={t("settings.connections")} labels={labels} toolbar={toolbar} rows={rows} rowKey={row => row.instance_id} columns={[
        { id: "name", header: t("settings.name"), cell: row => <><strong>{row.name}</strong><small>{[providerCaption(row.name, row.kind), row.shared ? t("settings.shared") : t("settings.personal"), row.read_only ? t("settings.readOnly") : row.policy?.require_approval === false ? t("settings.canMakeChanges") : t("connections.changesRequireApproval"), row.owner_id === user.id ? t("connections.yourConnection") : t("connections.managedByAnother"), row.enabled ? t("settings.enabled") : t("settings.disabled")].filter(Boolean).join(" · ")}</small></> },
        { id: "provider", header: t("connections.service"), cell: row => connectionProviderLabel(row.kind) },
        { id: "status", header: t("settings.status"), cell: row => <ProductStatus value={!row.enabled ? { tone: "disabled", label: t("settings.disabled") } : { tone: "success", label: t("settings.enabled") }} /> },
        { id: "actions", header: t("settings.actions"), align: "end", cell: row => row.kind === "toolbox"
          ? user.role === "admin" ? <RowActions><SourceAction name={row.name} onClick={() => sources.open(row.instance_id, "settings")} /></RowActions> : <span className="ns-muted">{t("connections.askAdmin")}</span>
          : row.owner_id === user.id && (!row.shared || user.role === "admin") ? <RowActions><RowAction name={t("settings.editNamed", { name: row.name })} label={t("settings.edit")} icon={Pencil} onClick={() => setEditor(row)} /></RowActions> : <span className="ns-muted">{row.owner_id === user.id ? t("connections.adminNeededForShared") : t("connections.managedByAnother")}</span> },
      ]} empty={null} />
        : <>{toolbar}<Empty filtered={Boolean(search.value.trim()) || activeFilter !== "all"} noun="connections" onClear={() => { search.clear(); setFilter("all") }} /></>}
      {editor && <Editor title={editor === "new" ? t("connections.add") : t("connections.edit")} description={t("connections.editorHelp")} initial={editor === "new" ? { name: "", kind: "github", credential: "", shared: false, read_only: true, enabled: true } : { name: editor.name, kind: editor.kind, credential: "", shared: editor.shared, read_only: editor.read_only, enabled: editor.enabled }} fields={values => [
        { name: "name", label: t("connections.accountName"), required: true, maxLength: 150 },
        editor === "new" ? { name: "kind", label: t("connections.service"), type: "connector", providers: connectionKinds }
          : { name: "kind", label: t("connections.service"), type: "select", options: supportedServices, disabled: true },
        { name: "credential", label: editor === "new" ? t("connections.accessToken") : t("connections.replacementToken"), type: "password", required: editor === "new", hint: values.kind === "slack" ? t("connections.slackTokenHelp") : values.kind === "notion" ? t("connections.notionTokenHelp") : editor === "new" ? t("connections.tokenPermissionsHelp") : t("connections.keepTokenHelp") },
        { name: "read_only", label: t("settings.readOnly"), type: "checkbox" }, { name: "enabled", label: t("connections.enable"), type: "checkbox" },
        ...(user.role === "admin" ? [{ name: "shared", label: t("connections.shareWorkspace"), type: "checkbox" as const }] : []),
      ]} confirmSave={editor !== "new" ? { when: values => editor.enabled && values.enabled !== true, title: t("connections.disableQuestion", { name: editor.name }), description: t("connections.disableHelp"), label: t("connections.disableConnection") } : undefined}
        onSave={async values => { await (editor === "new" ? createConnection({ body: connectionInput(values, { require_approval: true }) }) : updateConnection({ path: { connection_id: editor.instance_id }, body: connectionInput(values, editor.policy) })); resource.refresh() }} onClose={() => setEditor(null)}>
        {busy => editor !== "new" && editor.enabled && <Button type="button" variant="ghost" disabled={busy} onClick={() => setDisable(editor)}>{t("connections.disable")}</Button>}
      </Editor>}
      {disable && <Confirm title={t("connections.disableQuestion", { name: disable.name })} description={t("connections.disableHelp")} label={t("connections.disableConnection")} onConfirm={async () => { await updateConnection({ path: { connection_id: disable.instance_id }, body: { ...connectionBody(disable), enabled: false } }); resource.refresh() }} onClose={() => setDisable(null)} onSuccess={() => { setDisable(null); setEditor(null) }} />}
    </>
  }}</LoadState>
}

