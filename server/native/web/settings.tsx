import { FilePicker, type FilePickerHandle } from "./file-picker"
import React, { Suspense, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react"
import { deferredView } from "./deferred-view"
import { Button, Checkbox, DataTable, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, ErrorState, Input, TextField, Textarea, type DataTableColumn, type DataTableLabels, type TableSort } from "@piping-space/ui"
import { AlertTriangle, ArrowRight, Ban, CalendarClock, ChevronRight, Eye, FileText, KeyRound, MessageSquare, Pencil, Plus, RefreshCw, Search, Shield, SlidersHorizontal, Trash2, X } from "lucide-react"
import type { LucideIcon } from "lucide-react"
import { Switch } from "@/components/ui/switch"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { ApiError, csrfToken } from "./api"
import { createConnection, listConnections, listSessions, updateConnection, type ConnectionInputWritable, type ConnectionPolicy, type ConnectionView } from "./generated/api"
import { onceUtcInput, onceUtcInstant } from "./product-automation-data"
import { listSettingsInputChannels, listSettingsUsers, updateProductUserRole, type ProductDirectoryUser, type SettingsAccount } from "./generated/api"
import {
  connectExistingGitHubApp, listGitHubRepositories,
  selectGitHubRepositories, startGitHubConnection,
} from "./generated/api"
import { useDocumentTitle } from "./brand"
import { ProductList, ProductListCount, ProductListEmpty, ProductListRow, ProductRunHistory, ProductStatus, automationRunTone, automationStatusValue, connectionStatus, credentialStatus, settingsAutomationCondition } from "./product-list"
import { automationRunStatus } from "./automation-helpers.js"
import { LanguageSelector } from "./language-selector"
import { formatDate, formatNumber, InterfaceError, t, useI18n } from "./i18n"
import type { GeneralPreferences } from "./general-preferences"
import { rumConsent, setRumConsent } from "./rum"
import { notificationSupportState, setNotificationsEnabled, type NotificationSupportState } from "./browser-notifications"
import {
  checkOrganizationConnection, connectOrganizationConnection, createConnectionInstance, createCredential, createProductSkill,
  disconnectOrganizationConnection, getProductSkill, listConnectionTypes, listCredentials, listOrganizationConnections,
  listProductSkills, renameConnectionInstance, revokeCredential, startOrganizationConnectionOAuth, updateCredential, updateOrganizationConnectionPolicy,
  setProductSkillArchive, updateOrganizationConnectionSettings, updateProductSkill,
  type CredentialInventory, type CredentialProvider, type CredentialSecretMetadata,
  type ConnectionSettings, type OrganizationConnection, type ConnectionType, type ProductSaveSecretWritable,
  type ProductSkillDetail, type ProductSkillLibrary, type ProductSkillSummary, type ProductUpdateSecretWritable,
  createSettingsAutomation, createSettingsSecret, createSettingsSkill, createSettingsUser, deleteSettingsAutomation,
  deleteSettingsSecret, deleteSettingsSkill, deleteSettingsUser, getSettingsAuthentication, getSettingsGeneral, listSettingsAutomationLogs,
  listSettingsAutomations, listSettingsSecrets, listSettingsSkills, updateSettingsAuthentication, updateSettingsAutomation, updateSettingsGeneral,
  updateSettingsSecret, updateSettingsSkill, updateSettingsUser, getSettingsLensStatus,
  type AuthenticationPolicyApplied, type SecretEditWritable, type SettingsAuthentication, type SettingsAutomation, type SettingsSecret, type SettingsSkill, type UserEditWritable,
} from "./generated/api"
import { listHistorySessions, type HistorySessionList, type SourcedHistorySession } from "./generated/api"
import "./settings.css"
import { errorText, useMutation, useResource, type Resource } from "./settings-state"
import {
  accountSettingsBody, apiConnectionBody, credentialReplacementSettings, isScopedProvider, kubernetesConnectionBody, kubernetesKinds, MAX_PRIVATE_KEY_BYTES,
  planfixConnectionBody, planfixProjectNumbers, planfixSettingsBody, productConnectionInitialState, sshConnectionBody, sshSettingsBody,
  type KubernetesKind, type ScopedProvider,
} from "./connection-enrollment"
import { connectionProviderLabel } from "./connection-instances"
import { ConnectorPicker } from "./connector-picker"
import { AgentGraphSelectionControl, AgentGraphSelectionNotice, loadGraphChoices, useAgentGraphSelection } from "./agent-graph-selection"
import type { GraphChoice } from "./agent-graph-selection-state"
import { connectionViews, settingsNavigation, settingsPageTarget } from "./settings-navigation"
import { AppearancePage, BrandPreview } from "./brand-picker"

const AnalyticsPage = deferredView(() => import("./analytics"), module => module.AnalyticsPage)
const ProductAutomationsPage = deferredView(() => import("./product-automations"), module => module.ProductAutomationsPage)
const AgentGraphsPage = deferredView(() => import("./agent-graphs"), module => module.AgentGraphsPage)

type SettingsUser = { id: string; name: string; role: string; individual?: boolean }
type SettingsPageProps = { user: SettingsUser; page: string; productMode?: "standalone" | "existing"; onNavigate: (page: string) => void; onStartChat: (privateChat: boolean) => void; onPreferences: (preferences: Partial<GeneralPreferences>) => void }
type Capabilities = { read?: boolean; create?: boolean; update?: boolean; delete?: boolean; roles?: boolean; preferences?: boolean; review?: boolean; reason?: string; runtime_available?: boolean; shared?: boolean; run?: boolean; agent_access?: boolean }
type Collection = { capabilities?: Capabilities; reason?: string }
type CredentialDraft = {
  provider: CredentialProvider["id"]; label: string; name: string; format: "env" | "file"; env_var: string
  scope: string; lifetime: string; root_id: string; expires_at: string; value: string
}
/** A row of either directory: native accounts, or product members (who also carry email and role revision). */
type Account = Pick<SettingsAccount, "id" | "username" | "display_name" | "role" | "enabled"> & Partial<Pick<ProductDirectoryUser, "email" | "revision">>
type UserDirectory = { users: Account[]; product: boolean; note?: string } & Collection
async function loadUsers(signal: AbortSignal): Promise<UserDirectory> {
  const { data } = await listSettingsUsers({ signal })
  return "source" in data
    ? { users: data.users, product: true, note: data.note, capabilities: data.capabilities }
    : { users: data.users, product: false, capabilities: data.capabilities }
}
type Connection = ConnectionView
const loadConnections = async (signal: AbortSignal) => (await listConnections({ signal })).data
const loadSessions = async (signal: AbortSignal) => (await listSessions({ signal })).data
const connectionKinds = ["github", "linear", "notion", "slack"] as const
function connectionInput(values: FormValues, policy: ConnectionPolicy): ConnectionInputWritable {
  const kind = connectionKinds.find(item => item === values.kind)
  if (!kind) throw new InterfaceError("connections.chooseSupportedService")
  return {
    name: String(values.name ?? ""), kind, credential: String(values.credential ?? ""),
    shared: values.shared === true, read_only: values.read_only === true, enabled: values.enabled === true, policy,
  }
}
type Option = { value: string; label: string }
type FormValues = Record<string, string | number | boolean>
type Field = { name: string; label: string; required?: boolean; hint?: string; options?: Option[]; disabled?: boolean; min?: number; max?: number; minLength?: number; maxLength?: number; pattern?: string } & (
  { type: "connector"; providers: readonly ConnectionType["provider"][] }
  | { type?: "text" | "password" | "textarea" | "select" | "checkbox" | "number" | "url" }
)

const scopeOptions = () => [{ value: "all", label: t("settings.allScopes") }, { value: "personal", label: t("settings.personal") }, { value: "shared", label: t("settings.shared") }, { value: "bundled", label: t("settings.bundled") }]
const scopes = (user: SettingsUser, capabilities?: Capabilities) => scopeOptions().filter(option => option.value === "personal" || (user.role === "admin" && capabilities?.shared === true && option.value === "shared"))
const scopeLabel = (scope: string) => scopeOptions().find(option => option.value === scope)?.label ?? scope
const contains = (query: string, ...values: (string | undefined)[]) => values.join(" ").toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())
const count = (value: number | null | undefined) => typeof value === "number" && Number.isFinite(value) ? formatNumber(value) : t("billing.unavailable")
const dateTime = (value?: string | null) => value && Number.isFinite(Date.parse(value)) ? formatDate(value, { dateStyle: "short", timeStyle: "medium" }) : t("automation.notRecorded")

const scopeInput = (value: FormValues[string]) => value === "shared" ? "shared" as const : "personal" as const

function Choice({ label, value, onChange, options, disabled, id }: { label: string; value: string; onChange: (value: string) => void; options: Option[]; disabled?: boolean; id?: string }) {
  return <Select value={value} onValueChange={onChange} disabled={disabled}>
    <SelectTrigger id={id} aria-label={label} title={options.find(option => option.value === value)?.label}><SelectValue placeholder={label} /></SelectTrigger>
    <SelectContent className="native-settings-select">{options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent>
  </Select>
}

function LoadState<T>({ resource, children, errorTitle, showErrorDetails = true }: {
  resource: Resource<T>; children: (data: T) => React.ReactNode; errorTitle?: string; showErrorDetails?: boolean
}) {
  const { t } = useI18n()
  const content = useRef<HTMLDivElement>(null)
  const retryButton = useRef<HTMLButtonElement>(null)
  const retryPending = useRef(false)
  const { data, error, loading, refresh } = resource
  useEffect(() => {
    if (loading || !retryPending.current) return
    retryPending.current = false
    if (error && document.activeElement === content.current) retryButton.current?.focus({ preventScroll: true })
  }, [error, loading])
  const retry = () => {
    if (loading || retryPending.current) return
    retryPending.current = true
    content.current?.focus({ preventScroll: true })
    refresh()
  }
  return <div className="ns-load-content" ref={content} role="group" aria-label={t("settings.loadContent")} tabIndex={-1}>
    {error ? <ErrorState title={errorTitle ?? t("settings.unableToLoad")}
      icon={<AlertTriangle size={18} aria-hidden="true" />} message={null}
      detail={showErrorDetails && <details><summary>{t("settings.loadDetails")}</summary><p>{error}</p></details>}
      actions={<Button ref={retryButton} type="button" variant="outline" disabled={loading} onClick={retry}>
        <RefreshCw size={16} aria-hidden="true" />{t("settings.tryAgain")}
      </Button>} />
      : data === undefined ? <p className="ns-muted" role="status">{t("settings.loading")}</p>
      : <div aria-busy={loading}>{children(data)}</div>}
  </div>
}

function Toolbar({ search, setSearch, count: total, resource, filter, action, searchLabel, searchPlaceholder, searchRef }: {
  search: string; setSearch: (value: string) => void; count?: number; resource: { loading: boolean; refresh: () => void }
  filter?: React.ReactNode; action?: React.ReactNode; searchLabel?: string; searchPlaceholder?: string
  searchRef?: React.RefObject<HTMLInputElement | null>
}) {
  const { t } = useI18n()
  const localInput = useRef<HTMLInputElement>(null)
  const input = searchRef ?? localInput
  const label = searchLabel ?? t("settings.searchList"), placeholder = searchPlaceholder ?? t("settings.searchPlaceholder")
  return <div className="ns-toolbar">
    <div className="ns-search ns-search-clearable"><Search size={16} aria-hidden="true" /><TextField ref={input} label={label} type="search" aria-label={label} placeholder={placeholder} value={search} onChange={event => setSearch(event.target.value)} />
      {search && <Button type="button" variant="ghost" size="icon-sm" aria-label={t("settings.clearSearch")} onClick={() => { setSearch(""); input.current?.focus() }}><X /></Button>}</div>
    {filter}{total !== undefined && <ProductListCount shown={total} />}
    <Button type="button" variant="ghost" disabled={resource.loading} onClick={resource.refresh} aria-label={t("settings.refreshSettings")}><RefreshCw size={16} /><span>{t("automation.refresh")}</span></Button>
    {action}
  </div>
}

function Empty({ filtered, noun, onClear, description, action }: {
  filtered: boolean; noun: string; onClear?: () => void; description?: string; action?: React.ReactNode
}) {
  const { t } = useI18n()
  const entity = noun === "skills" ? t("settings.nounSkills") : noun === "secrets" ? t("settings.nounSecrets") : noun === "saved credentials" ? t("settings.nounCredentials") : noun === "organization connections" ? t("settings.nounOrganizationConnections") : noun === "connections" ? t("settings.nounConnections") : noun === "users" ? t("settings.nounUsers") : noun === "automations" ? t("settings.nounAutomations") : noun
  return <ProductListEmpty kind={filtered ? "filter" : "records"}
    title={filtered ? t("settings.noMatches", { entity }) : t("settings.noItems", { entity })}
    description={filtered ? t("automation.tryAnotherSearch") : description}
    action={filtered ? (onClear ? <Button variant="outline" onClick={onClear}>{t("automation.clearFilters")}</Button> : undefined) : action} />
}

const settingsWorkerUnavailableReason = "No active Settings worker is registered. Existing schedules can still be paused or deleted."

/** One capability explanation: known server sentences are localized, unknown text stays behind disclosure. */
function CapabilityReason({ reason, fallback }: { reason?: string; fallback: string }) {
  const { t } = useI18n()
  if (!reason) return <>{fallback}</>
  if (reason === settingsWorkerUnavailableReason) return <>{t("settings.automationWorkerUnavailable")}</>
  return <>{fallback} <details className="ns-capability-details"><summary>{t("settings.capabilityReasonDetails")}</summary><p>{reason}</p></details></>
}

function CapabilityNote({ capabilities, reason }: Collection) {
  const { t } = useI18n()
  const message = reason || capabilities?.reason
  return message ? <div className="ns-notice"><CapabilityReason reason={message} fallback={t("settings.capabilityLimited")} /></div>
    : !capabilities ? <p className="ns-notice">{t("settings.editingUnavailable")}</p> : null
}

function useTableLabels(): DataTableLabels {
  const { t } = useI18n()
  return {
    sort: (column, next) => t(next === "ascending" ? "table.sortAscending" : next === "descending" ? "table.sortDescending" : "table.resetSort", { column }),
    filter: (column, count) => count ? t("table.filterActive", { column, count }) : t("table.filter", { column }),
    search: t("table.searchValues"), noOptions: t("table.noValues"),
    clear: column => t("table.clearColumnFilter", { column }), clearAll: t("table.reset"),
    columns: t("table.columns"), previous: t("table.previous"), next: t("table.next"),
    pagination: t("table.pagination"), selectPage: t("table.selectPage"),
    selectRow: row => t("table.selectRow", { row }),
  }
}

/** One action markup for every settings table: the label stays whole on wide
 *  tables, collapses to a 44px named icon on a constrained table area, and the
 *  accessible name remains the trigger for the tooltip and screen readers. */
function RowAction({ name, label, icon: Icon, onClick }: {
  name: string; label?: string; icon: LucideIcon; onClick: () => void
}) {
  return <Tooltip>
    <TooltipTrigger asChild>
      <Button size={label ? "sm" : "icon-sm"} variant="ghost" className="ns-row-action" aria-label={name} onClick={onClick}>
        <Icon aria-hidden="true" />{label && <span className="ns-row-action-label">{label}</span>}
      </Button>
    </TooltipTrigger>
    <TooltipContent sideOffset={6} collisionPadding={8}>{name}</TooltipContent>
  </Tooltip>
}

function RowActions({ children }: { children: React.ReactNode }) {
  return <div className="ns-row-actions">{children}</div>
}

function EditorFields({ fields, values, setValues, busy }: {
  fields: Field[]; values: FormValues; setValues: React.Dispatch<React.SetStateAction<FormValues>>; busy: boolean
}) {
  const id = useId()
  return <div className="ns-fields">{fields.map((field, index) => {
    const fieldId = `${id}-${field.name}`, hintId = `${fieldId}-hint`
    const change = (value: string | number | boolean) => setValues(previous => ({ ...previous, [field.name]: value }))
    const disabled = busy || field.disabled
    if (field.type === "connector") return <ConnectorPicker key={field.name} label={field.label} providers={field.providers}
      value={String(values[field.name] ?? "")} disabled={disabled} onChange={change} />
    return <div className={`ns-field ${field.type === "checkbox" ? "ns-check" : ""}`} key={field.name}>
      {field.type === "checkbox" ? <><Checkbox id={fieldId} checked={values[field.name] === true} disabled={disabled} onChange={event => change(event.target.checked)} /><label htmlFor={fieldId}>{field.label}</label></>
        : <><label htmlFor={fieldId}>{field.label}</label>
          {field.type === "textarea" ? <Textarea id={fieldId} rows={8} value={String(values[field.name] ?? "")} required={field.required} maxLength={field.maxLength} disabled={disabled} aria-describedby={field.hint ? hintId : undefined} onChange={event => change(event.target.value)} />
            : field.type === "select" ? <Choice id={fieldId} label={field.label} value={String(values[field.name] ?? "")} options={field.options ?? []} disabled={disabled} onChange={change} />
              : <Input id={fieldId} autoFocus={index === 0} type={field.type ?? "text"} value={String(values[field.name] ?? "")} required={field.required} min={field.min} max={field.max} minLength={field.minLength} maxLength={field.maxLength} pattern={field.pattern} disabled={disabled} autoComplete={field.type === "password" ? "new-password" : "off"} aria-describedby={field.hint ? hintId : undefined} onChange={event => change(field.type === "number" && event.target.value !== "" ? Number(event.target.value) : event.target.value)} />}</>}
      {field.hint && <p id={hintId} className="ns-field-hint">{field.hint}</p>}
    </div>
  })}</div>
}

function Editor({ title, description, fields, initial, onSave, onClose, submitLabel, canSave = true, children, confirmSave }: {
  title: string; description: string; fields: Field[] | ((values: FormValues) => Field[]); initial: FormValues
  onSave: (values: FormValues) => Promise<unknown>; onClose: () => void; submitLabel?: string; canSave?: boolean; children?: (busy: boolean) => React.ReactNode
  confirmSave?: { when: (values: FormValues) => boolean; title: string; description: string; label: string }
}) {
  const { t } = useI18n()
  const [values, setValues] = useState(initial)
  const mutation = useMutation()
  const [confirming, setConfirming] = useState(false)
  const returnFocus = useRef<HTMLElement | null>(document.activeElement instanceof HTMLElement ? document.activeElement : null)
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) onClose() }}>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" onCloseAutoFocus={event => { event.preventDefault(); returnFocus.current?.focus() }}>
      <DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>{description}</DialogDescription></DialogHeader>
      <form onSubmit={event => { event.preventDefault(); if (canSave) { if (confirmSave?.when(values)) setConfirming(true); else void mutation.run(() => onSave(values), onClose) } }}>
        <EditorFields fields={typeof fields === "function" ? fields(values) : fields} values={values} setValues={setValues} busy={mutation.busy} />
        {children?.(mutation.busy)}
        {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
        <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={mutation.busy} onClick={onClose}>{t("settings.cancel")}</Button><Button type="submit" disabled={mutation.busy || !canSave}>{mutation.busy ? t("settings.saving") : submitLabel ?? t("settings.save")}</Button></div>
      </form>
      {confirming && confirmSave && <Confirm title={confirmSave.title} description={confirmSave.description} label={confirmSave.label} onConfirm={() => onSave(values)} onClose={() => setConfirming(false)} onSuccess={onClose} />}
    </DialogContent>
  </Dialog>
}

function Confirm({ title, description, label, onConfirm, onClose, onSuccess }: { title: string; description: string; label: string; onConfirm: () => Promise<unknown>; onClose: () => void; onSuccess?: () => void }) {
  const { t } = useI18n()
  const mutation = useMutation()
  const returnFocus = useRef<HTMLElement | null>(document.activeElement instanceof HTMLElement ? document.activeElement : null)
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" onCloseAutoFocus={event => { event.preventDefault(); returnFocus.current?.focus() }}>
    <DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>{description}</DialogDescription></DialogHeader>
    {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
    <div className="ns-dialog-actions"><Button autoFocus variant="outline" disabled={mutation.busy} onClick={onClose}>{t("settings.cancel")}</Button><Button variant="destructive" disabled={mutation.busy} onClick={() => void mutation.run(onConfirm, onSuccess ?? onClose)}>{mutation.busy ? t("settings.saving") : label}</Button></div>
  </DialogContent></Dialog>
}

function SkillsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  const resource = useResource("/settings/skills", signal => listSettingsSkills({ signal }).then(({ data }) => data))
  const [search, setSearch] = useState(""), [scope, setScope] = useState("all")
  const [editor, setEditor] = useState<SettingsSkill | "new" | null>(null), [remove, setRemove] = useState<SettingsSkill | null>(null)
  const clear = () => { setSearch(""); setScope("all") }
  return <LoadState resource={resource}>{data => {
    const rows = data.skills.filter(row => contains(search, row.name, row.description, row.content) && (scope === "all" || row.scope === scope))
    const hasActions = rows.some(row => row.editable && (data.capabilities?.update || data.capabilities?.delete))
    const columns: DataTableColumn<SettingsSkill>[] = [
      { id: "name", header: t("settings.name"), cell: row => <><strong>{row.name}</strong>{!row.enabled && <ProductStatus value={{ tone: "disabled", label: t("settings.disabled") }} />}<small>{scopeLabel(row.scope)} · {row.description}</small><details><summary>{t("settings.viewInstructions")}</summary><pre>{row.content}</pre></details></> },
      { id: "scope", header: t("settings.scope"), cell: row => scopeLabel(row.scope) },
      { id: "updated", header: t("settings.updated"), cell: row => dateTime(row.updated_at) },
    ]
    if (hasActions) columns.push({ id: "actions", header: t("settings.actions"), align: "end", cell: row => <RowActions>
      {row.editable && data.capabilities?.update && <RowAction name={t("settings.editNamed", { name: row.name })} label={t("settings.edit")} icon={Pencil} onClick={() => setEditor(row)} />}
      {row.editable && data.capabilities?.delete && <RowAction name={t("settings.deleteNamed", { name: row.name })} icon={Trash2} onClick={() => setRemove(row)} />}
    </RowActions> })
    return <><CapabilityNote {...data} />
      <Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("settings.searchSkills")} searchPlaceholder={t("settings.searchSkillsPlaceholder")} filter={<Choice label={t("settings.skillScope")} value={scope} onChange={setScope} options={scopeOptions()} />}
        action={data.capabilities?.create && <Button onClick={() => setEditor("new")}><Plus />{t("settings.newSkill")}</Button>} />
      {rows.length ? <DataTable<SettingsSkill> className={`ns-registry-table ns-skills-table${hasActions ? "" : " ns-skills-table-readonly"}`} label={t("settings.navSkills")} labels={labels} rows={rows} rowKey={row => row.id}
        columns={columns} empty={null} /> : <Empty filtered={Boolean(search) || scope !== "all"} noun="skills" onClear={clear} />}
      {editor && <Editor title={editor === "new" ? t("settings.newSkill") : t("settings.editSkill")} description={t("settings.skillInstructionsHelp")} fields={[
        { name: "name", label: t("settings.name"), required: true, maxLength: 64, pattern: "[a-z0-9]+(?:-[a-z0-9]+)*", hint: t("settings.skillNameHint") }, { name: "description", label: t("settings.description"), required: true, maxLength: 1024 },
        { name: "scope", label: t("settings.scope"), type: "select", options: scopes(user, data.capabilities) }, { name: "content", label: t("settings.instructions"), type: "textarea", required: true, maxLength: 65536 },
        { name: "enabled", label: t("settings.enableSkill"), type: "checkbox" },
      ]} initial={editor === "new" ? { name: "", description: "", scope: "personal", content: "", enabled: true } : { name: editor.name, description: editor.description, scope: editor.scope, content: editor.content, enabled: editor.enabled }}
        onSave={async values => {
          const body = { name: String(values.name), description: String(values.description), content: String(values.content), scope: scopeInput(values.scope), enabled: values.enabled === true }
          if (editor === "new") await createSettingsSkill({ body })
          else await updateSettingsSkill({ path: { identity: editor.id }, body })
          resource.refresh()
        }} onClose={() => setEditor(null)} />}
      {remove && <Confirm title={t("settings.deleteNamedQuestion", { name: remove.name })} description={t("settings.deleteSkillDescription")} label={t("settings.deleteSkill")} onConfirm={async () => { await deleteSettingsSkill({ path: { identity: remove.id } }); resource.refresh() }} onClose={() => setRemove(null)} />}
    </>
  }}</LoadState>
}

function SecretsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  const resource = useResource("/settings/secrets", async signal => {
    const { data } = await listSettingsSecrets({ signal })
    // Product mode answers with the credential inventory; that mode renders ProductSecretsPage.
    if ("providers" in data) throw new InterfaceError("settings.secretsManagedCredentials")
    return data
  })
  const [search, setSearch] = useState(""), [scope, setScope] = useState("all")
  const [editor, setEditor] = useState<SettingsSecret | "new" | null>(null), [remove, setRemove] = useState<SettingsSecret | null>(null)
  return <LoadState resource={resource}>{data => {
    const rows = data.secrets.filter(row => contains(search, row.name, row.description) && (scope === "all" || row.scope === scope))
    const editable = (row: SettingsSecret) => row.editable !== false && (row.scope === "personal" || user.role === "admin")
    return <><p className="ns-help">{t("settings.secretsConnectionsHelp")} <a className="ns-link" href="#settings/connections">{t("settings.connections")}</a>.</p>
      <Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("settings.searchSecrets")} searchPlaceholder={t("settings.searchSecretsPlaceholder")} filter={<Choice label={t("settings.secretScope")} value={scope} onChange={setScope} options={scopeOptions().filter(item => item.value !== "bundled")} />}
        action={data.capabilities?.create && <Button onClick={() => setEditor("new")}><Plus />{t("settings.addSecret")}</Button>} />
      {rows.length ? <DataTable<SettingsSecret> className="ns-registry-table ns-secrets-table" label={t("settings.savedSecrets")} labels={labels} rows={rows} rowKey={row => row.id}
        columns={[
          { id: "name", header: t("settings.name"), cell: row => <><strong>{row.name}</strong><small>{scopeLabel(row.scope)} · {row.description}</small></> },
          { id: "scope", header: t("settings.scope"), cell: row => scopeLabel(row.scope) },
          { id: "value", header: t("settings.value"), cell: () => <span aria-label={t("settings.valueHidden")}>••••••••</span> },
          { id: "updated", header: t("settings.updated"), cell: row => dateTime(row.updated_at) },
          { id: "actions", header: t("settings.actions"), align: "end", cell: row => <RowActions>
            {editable(row) && data.capabilities?.update && <RowAction name={t("settings.editNamed", { name: row.name })} label={t("settings.edit")} icon={Pencil} onClick={() => setEditor(row)} />}
            {editable(row) && data.capabilities?.delete && <RowAction name={t("settings.deleteNamed", { name: row.name })} icon={Trash2} onClick={() => setRemove(row)} />}
          </RowActions> },
        ]} empty={null} />
        : <Empty filtered={Boolean(search) || scope !== "all"} noun="secrets" onClear={() => { setSearch(""); setScope("all") }} description={t("settings.secretsEmptyHelp")} action={data.capabilities?.create ? <Button onClick={() => setEditor("new")}><Plus />{t("settings.addSecret")}</Button> : undefined} />}
      {editor && <Editor title={editor === "new" ? t("settings.addSecret") : t("settings.editSecret")} description={t("settings.secretStorageHelp")} initial={editor === "new" ? { name: "", description: "", scope: "personal", value: "" } : { name: editor.name, description: editor.description, scope: editor.scope, value: "" }} fields={[
        { name: "name", label: t("settings.name"), required: true, maxLength: 100, pattern: "[A-Za-z][A-Za-z0-9_.\\-]*", hint: t("settings.secretNameHint") }, { name: "description", label: t("settings.description"), maxLength: 1000 },
        { name: "scope", label: t("settings.scope"), type: "select", options: scopes(user, data.capabilities) },
        { name: "value", label: editor === "new" ? t("settings.secretValue") : t("settings.replacementValue"), type: "password", required: editor === "new", maxLength: 65536, hint: editor === "new" ? t("settings.secretHiddenHelp") : t("settings.keepValueHelp") },
      ]} onSave={async values => {
        const fields = { name: String(values.name), description: String(values.description), scope: scopeInput(values.scope) }
        if (editor === "new") await createSettingsSecret({ body: { ...fields, value: String(values.value) } })
        else {
          const body: SecretEditWritable = values.value ? { ...fields, value: String(values.value) } : fields
          await updateSettingsSecret({ path: { identity: editor.id }, body })
        }
        resource.refresh()
      }} onClose={() => setEditor(null)} />}
      {remove && <Confirm title={t("settings.deleteNamedQuestion", { name: remove.name })} description={t("settings.deleteSecretHelp")} label={t("settings.deleteSecret")} onConfirm={async () => { await deleteSettingsSecret({ path: { identity: remove.id } }); resource.refresh() }} onClose={() => setRemove(null)} />}
    </>
  }}</LoadState>
}

export function ProductSecretRows({ secrets, providers, capabilities, onEdit, onRevoke }: {
  secrets: CredentialSecretMetadata[]; providers: { id: string; name: string }[]; capabilities?: CredentialInventory["capabilities"]
  onEdit?: (secret: CredentialSecretMetadata) => void; onRevoke?: (secret: CredentialSecretMetadata) => void
}) {
  const { t } = useI18n()
  const labels = useTableLabels()
  const canEdit = (secret: CredentialSecretMetadata) => Boolean(capabilities?.update && secret.can_manage && secret.format !== "aws-sso" && onEdit)
  const canRevoke = (secret: CredentialSecretMetadata) => Boolean(capabilities?.delete && secret.can_manage && onRevoke)
  const columns: DataTableColumn<CredentialSecretMetadata>[] = [
    { id: "credential", header: t("settings.credential"), cell: secret => <><strong>{secret.label}</strong><small>{secret.provider === "generic" ? secret.name : providers.find(provider => provider.id === secret.provider)?.name || secret.provider}</small>
      <small>{secret.scope === "organization" ? t("settings.organization") : t("settings.personal")} · {secret.lifetime === "session" || secret.scope === "session" ? t("settings.thisSession") : t("settings.futureSessions")} · {secret.format === "aws-sso" ? t("settings.awsSsoLogin") : secret.format === "file" ? t("settings.credentialFile") : secret.provider === "generic" ? t("settings.environmentVariables") : t("settings.providerAccess")} · {t("settings.addedAt", { date: dateTime(secret.created_at) })}{secret.expires_at && <> · {t("settings.expiresAt", { date: dateTime(secret.expires_at) })}</>}</small>
      {secret.format === "aws-sso" && <small>{t("settings.ssoRenewalHelp")}</small>}
    </> },
    { id: "scope", header: t("settings.scope"), cell: secret => secret.scope === "organization" ? t("settings.organization") : t("settings.personal") },
    { id: "lifetime", header: t("settings.lifetime"), cell: secret => <>{secret.lifetime === "session" || secret.scope === "session" ? t("settings.thisSession") : t("settings.futureSessions")}{secret.expires_at && <small>{t("settings.expiresAt", { date: dateTime(secret.expires_at) })}</small>}</> },
    { id: "status", header: t("settings.status"), cell: secret => <ProductStatus value={credentialStatus(secret.status, ({ active: t("settings.active"), expired: t("settings.expired"), invalid: t("settings.needsUpdating"), revoked: t("settings.revoked") } as Record<string, string>))} /> },
    { id: "value", header: t("settings.value"), cell: () => <span aria-label={t("settings.valueHidden")}>••••••••</span> },
  ]
  if (secrets.some(secret => canEdit(secret) || canRevoke(secret))) columns.push(
    { id: "actions", header: t("settings.actions"), align: "end", cell: secret => <RowActions>
      {canEdit(secret) && <RowAction name={t("settings.editNamed", { name: secret.label })} label={t("settings.edit")} icon={Pencil} onClick={() => onEdit?.(secret)} />}
      {canRevoke(secret) && <RowAction name={t("settings.revokeNamed", { name: secret.label })} label={t("settings.revokeAccess")} icon={Trash2} onClick={() => onRevoke?.(secret)} />}
    </RowActions> },
  )
  return <DataTable<CredentialSecretMetadata> className="ns-registry-table ns-credentials-table" label={t("settings.savedCredentials")} labels={labels} rows={secrets} rowKey={secret => secret.id} empty={null} columns={columns} />
}
type CredentialRootSession = Pick<SourcedHistorySession, "id" | "source" | "title" | "parent_session_id" | "deleted" | "deleting">
/** One page of session-lifetime credential roots from the history listing. */
function useHistoryRoots(enabled: boolean, cursor: string | null) {
  useI18n()
  const [revision, setRevision] = useState(0)
  const key = enabled ? `${revision}:${cursor ?? ""}` : null
  const [state, setState] = useState<{ key: string | null; data?: HistorySessionList; error: unknown }>({ key: null, error: null })
  useEffect(() => {
    if (key === null) return
    const controller = new AbortController()
    void listHistorySessions({ query: { source: "all", limit: 100, cursor: cursor ?? undefined }, signal: controller.signal }).then(
      ({ data }) => { if (!controller.signal.aborted) setState({ key, data, error: "" }) },
      error => { if (!controller.signal.aborted) setState({ key, error }) },
    )
    return () => controller.abort()
  }, [key])
  const refresh = useCallback(() => setRevision(value => value + 1), [])
  const current = state.key === key
  return { data: current ? state.data : undefined, loading: key !== null && !current, error: current && state.error ? errorText(state.error) : "", refresh }
}

export function productCredentialRoot(session: { id: string; source: string }): string {
  if (session.source === "legacy" && /^[0-9a-f]{32}$/.test(session.id)) return session.id
  if (session.source === "native" && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(session.id)) return `native:${session.id}`
  throw new InterfaceError("settings.credentialChooseSession")
}
const credentialScope = (value: string): value is "personal" | "organization" => value === "personal" || value === "organization"
const credentialLifetime = (value: string): value is "persistent" | "session" => value === "persistent" || value === "session"
export function productCredentialBody(draft: CredentialDraft, existing: CredentialSecretMetadata, clientId: string): ProductUpdateSecretWritable
export function productCredentialBody(draft: CredentialDraft, existing: undefined, clientId: string): ProductSaveSecretWritable
export function productCredentialBody(draft: CredentialDraft, existing: CredentialSecretMetadata | undefined, clientId: string): ProductUpdateSecretWritable | ProductSaveSecretWritable {
  const { scope, lifetime } = draft
  if (!credentialScope(scope)) throw new InterfaceError("settings.credentialChooseScope")
  if (!credentialLifetime(lifetime)) throw new InterfaceError("settings.credentialChooseLifetime")
  if (draft.lifetime === "session" && !/^(?:[0-9a-f]{32}|native:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/.test(draft.root_id)) throw new InterfaceError("settings.credentialSessionRequired")
  if (!draft.label.trim() || draft.label.trim().length > 80) throw new InterfaceError("settings.credentialNameLength")
  const fields = { label: draft.label.trim(), scope, lifetime, root_id: lifetime === "session" ? draft.root_id : "", expires_at: draft.expires_at }
  if (existing) {
    if (existing.format === "aws-sso") throw new InterfaceError("settings.credentialRenewSso")
    return { revision: existing.revision, ...fields, ...(draft.value ? { value: draft.value } : {}) }
  }
  if (!draft.value) throw new InterfaceError("settings.credentialValueRequired")
  return { provider: draft.provider, ...fields, value: draft.value, client_id: clientId, ...(draft.provider === "generic" ? { name: draft.name.trim(), format: draft.format, env_var: draft.format === "file" ? draft.env_var.trim() : "" } : {}) }
}
function ProductSecretsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const resource = useResource("/credentials", signal => listCredentials({ signal }).then(({ data }) => data))
  const [search, setSearch] = useState(""), [scope, setScope] = useState("all")
  const [editor, setEditor] = useState<{ secret?: CredentialSecretMetadata; onePassword?: boolean } | null>(null), [revoke, setRevoke] = useState<CredentialSecretMetadata | null>(null)
  return <LoadState resource={resource}>{data => {
    const rows = data.secrets.filter(secret => contains(search, secret.label, secret.name, secret.provider) && (scope === "all" || (secret.scope === "organization" ? "organization" : "personal") === scope))
    return <>
      {!data.capabilities && <p className="ns-notice">{t("settings.credentialReadOnly")}</p>}
      {data.note && <p className="ns-notice">{data.note}</p>}
      <Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("settings.searchCredentials")} searchPlaceholder={t("settings.searchCredentialsPlaceholder")} filter={<Choice label={t("settings.credentialScope")} value={scope} onChange={setScope} options={[{ value: "all", label: t("settings.allScopes") }, { value: "personal", label: t("settings.personal") }, { value: "organization", label: t("settings.organization") }]} />}
        action={data.capabilities?.create && <><Button variant="outline" onClick={() => {
          const saved = data.secrets.filter(secret => secret.provider === "generic" && secret.name === "1password-shared" && secret.format === "env")
          if (saved.length === 1 && saved[0].can_manage) setEditor({ secret: saved[0], onePassword: true })
          else if (!saved.length) setEditor({ onePassword: true })
          else { setSearch("1password-shared"); setScope("all") }
        }}>{t("settings.save1PasswordAccess")}</Button><Button onClick={() => setEditor({})}><Plus />{t("settings.addCredential")}</Button></>} />
      {rows.length ? <ProductSecretRows secrets={rows} providers={data.providers} capabilities={data.capabilities} onEdit={secret => setEditor({ secret, onePassword: secret.name === "1password-shared" && secret.format === "env" })} onRevoke={setRevoke} /> : <Empty filtered={Boolean(search) || scope !== "all"} noun="saved credentials" onClear={() => { setSearch(""); setScope("all") }} description={t("settings.credentialsEmptyHelp")} action={data.capabilities?.create ? <Button onClick={() => setEditor({})}><Plus />{t("settings.addCredential")}</Button> : undefined} />}
      {editor && (editor.secret ? data.capabilities?.update && editor.secret.can_manage : data.capabilities?.create) && <ProductCredentialEditor key={editor.secret?.id || (editor.onePassword ? "1password" : "new")} user={user} inventory={data} existing={editor.secret} onePassword={editor.onePassword} onClose={() => setEditor(null)} onSaved={resource.refresh} />}
      {revoke && data.capabilities?.delete && revoke.can_manage && <Confirm title={t("settings.revokeQuestion", { name: revoke.label })} description={t("settings.revokeHelp")} label={t("settings.revokeAccess")}
        onConfirm={async () => { await revokeCredential({ path: { identity: revoke.id } }); resource.refresh() }} onClose={() => setRevoke(null)} />}
    </>
  }}</LoadState>
}

function ProductCredentialEditor({ user, inventory, existing, onePassword, onClose, onSaved }: {
  user: SettingsUser; inventory: CredentialInventory; existing?: CredentialSecretMetadata; onePassword?: boolean; onClose: () => void; onSaved: () => void
}) {
  const { t } = useI18n()
  const mutation = useMutation(), id = useId(), clientId = useRef(crypto.randomUUID())
  const opener = useRef<HTMLElement | null>(document.activeElement instanceof HTMLElement ? document.activeElement : null)
  const [draft, setDraft] = useState<CredentialDraft>({
    provider: existing ? inventory.providers.find(item => item.id === existing.provider)?.id ?? "generic" : onePassword ? "generic" : inventory.providers[0]?.id ?? "generic",
    label: existing?.label || (onePassword ? "1Password Shared" : ""), name: existing?.name || (onePassword ? "1password-shared" : ""),
    format: existing?.format === "file" ? "file" : "env", env_var: existing?.env_var || "", scope: existing ? existing.scope === "session" ? "personal" : existing.scope : "",
    lifetime: existing?.lifetime || (existing ? existing.scope === "session" ? "session" : "persistent" : ""), root_id: existing?.root_id || "", expires_at: existing?.expires_at || "", value: "",
  })
  const [expiry, setExpiry] = useState(onceUtcInput(existing?.expires_at || null))
  const [variables, setVariables] = useState<{ key: string; value: string; id: string }[]>([{ key: onePassword ? "OP_SERVICE_ACCOUNT_TOKEN" : "", value: "", id: crypto.randomUUID() }])
  const file = useRef<FilePickerHandle>(null)
  const [cursor, setCursor] = useState<string | null>(null), [savedRoots, setSavedRoots] = useState<CredentialRootSession[]>([])
  const roots = useHistoryRoots(draft.lifetime === "session", cursor)
  useEffect(() => { if (roots.error) setSavedRoots([]) }, [roots.error])
  const rootRows = roots.error ? [] : [...new Map([...savedRoots, ...roots.data?.sessions ?? []].map(row => [`${row.source}:${row.id}`, row])).values()]
  const rootOptions = rootRows.filter(row => !row.parent_session_id && !row.deleted && !row.deleting).flatMap(row => {
    try { return [{ value: productCredentialRoot(row), label: `${row.title} · ${row.source === "legacy" ? t("settings.savedHistory") : t("settings.currentSession")}` }] } catch { return [] }
  })
  if (existing?.root_id && !rootOptions.some(option => option.value === existing.root_id)) rootOptions.unshift({ value: existing.root_id, label: t("settings.previouslySavedSession") })
  const change = (patch: Partial<CredentialDraft>) => setDraft(previous => ({ ...previous, ...patch }))
  const generic = draft.provider === "generic", supportedScopes = inventory.capabilities?.scopes ?? []
  const provider = inventory.providers.find(item => item.id === draft.provider)
  let setup: string | undefined
  try { if (provider?.setup_url?.startsWith("https://")) setup = productRedirect(provider.setup_url, location.origin) } catch {}
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" onCloseAutoFocus={event => { event.preventDefault(); if (opener.current?.isConnected) opener.current.focus() }}>
    <DialogHeader><DialogTitle>{existing ? t("settings.editSavedAccess") : onePassword ? t("settings.save1Password") : t("settings.saveCredential")}</DialogTitle><DialogDescription>{t("settings.credentialAccessHelp")}</DialogDescription></DialogHeader>
    {inventory.capabilities?.native_execution === false && <p className="ns-notice">{t("settings.credentialExecutionUnavailable")}</p>}
    <form className="ns-fields" onSubmit={event => { event.preventDefault(); void mutation.run(async () => {
      let value = draft.value
      if (generic && draft.format === "env") {
        const used = variables.filter(variable => variable.key || variable.value)
        if (used.some(variable => variable.value)) {
          if (used.some(variable => !/^[A-Z_][A-Z0-9_]{0,127}$/.test(variable.key) || !variable.value)) throw new InterfaceError("settings.environmentNameValueRequired")
          if (new Set(used.map(variable => variable.key)).size !== used.length) throw new InterfaceError("settings.environmentNameUnique")
          value = JSON.stringify(Object.fromEntries(used.map(variable => [variable.key, variable.value])))
        } else value = ""
      }
      if (generic && draft.format === "file") {
        const selected = file.current?.input?.files?.[0]
        if (selected && selected.size > 131072) throw new InterfaceError("settings.credentialFileSize")
        value = selected ? await selected.text() : ""
        if (value.includes("\0")) throw new InterfaceError("settings.credentialFileEncoding")
      }
      let expiresAt = ""
      if (expiry) {
        try { expiresAt = onceUtcInstant(expiry) }
        catch (error) { const failure = new InterfaceError("settings.invalidProviderExpiry"); failure.cause = error; throw failure }
      }
      const saved = { ...draft, value, expires_at: expiresAt }
      const save = existing
        ? (body => () => updateCredential({ path: { identity: existing.id }, body }))(productCredentialBody(saved, existing, clientId.current))
        : (body => () => createCredential({ body }))(productCredentialBody(saved, undefined, clientId.current))
      if (!supportedScopes.includes(draft.scope) || (draft.scope === "organization" && user.role !== "admin")) throw new InterfaceError("settings.credentialScopeDenied")
      if (!inventory.capabilities?.lifetimes.includes(draft.lifetime)) throw new InterfaceError("settings.credentialLifetimeUnsupported")
      await save()
    }, () => { setDraft(previous => ({ ...previous, value: "" })); setVariables([]); file.current?.clear(); onSaved(); onClose() }) }}>
      {onePassword && <p className="ns-help">{t("settings.onePasswordHelp")}</p>}
      <div className="ns-field"><label htmlFor={`${id}-provider`}>{t("connections.service")}</label><Choice id={`${id}-provider`} label={t("settings.credentialService")} value={draft.provider} disabled={mutation.busy || Boolean(existing) || Boolean(onePassword)} options={inventory.providers.map(item => ({ value: item.id, label: item.name }))} onChange={value => { const selected = inventory.providers.find(item => item.id === value); if (!selected) return; change({ provider: selected.id, value: "", name: "", format: "env", env_var: "" }); setVariables([{ key: "", value: "", id: crypto.randomUUID() }]) }} /></div>
      {setup && <a className="ns-link" href={setup} target="_blank" rel="noreferrer">{t("settings.providerSetupGuide")}</a>}
      <div className="ns-field"><label htmlFor={`${id}-label`}>{t("settings.displayName")}</label><Input id={`${id}-label`} autoFocus required maxLength={80} disabled={mutation.busy} value={draft.label} onChange={event => change({ label: event.target.value })} /></div>
      {generic && <>
        <div className="ns-field"><label htmlFor={`${id}-name`}>{t("settings.serviceCapabilityName")}</label><Input id={`${id}-name`} required maxLength={80} disabled={mutation.busy || Boolean(existing) || Boolean(onePassword)} value={draft.name} onChange={event => change({ name: event.target.value })} /></div>
        <div className="ns-field"><label htmlFor={`${id}-format`}>{t("settings.credentialFormat")}</label><Choice id={`${id}-format`} label={t("settings.credentialFormat")} value={draft.format} disabled={mutation.busy || Boolean(existing) || Boolean(onePassword)} onChange={value => { change({ format: value as "env" | "file", value: "" }); setVariables([{ key: "", value: "", id: crypto.randomUUID() }]) }} options={[{ value: "env", label: t("settings.environmentVariables") }, { value: "file", label: t("settings.credentialFile") }]} /></div>
        {draft.format === "file" ? <>
          <div className="ns-field"><label htmlFor={`${id}-envvar`}>{t("settings.filePathVariable")}</label><Input id={`${id}-envvar`} required maxLength={128} pattern="[A-Z_][A-Z0-9_]*" disabled={mutation.busy || Boolean(existing)} value={draft.env_var} onChange={event => change({ env_var: event.target.value })} /></div>
          <div className="ns-field"><FilePicker id={`${id}-file`} label={existing ? t("settings.replacementCredentialFile") : t("settings.credentialFile")} ref={file} required={!existing} disabled={mutation.busy} /><p className="ns-field-hint">{t("settings.credentialFileHelp")}</p></div>
        </> : <fieldset className="ns-fields"><legend>{existing ? t("settings.replacementVariables") : t("settings.environmentVariables")}</legend>
          {variables.map((variable, index) => <div className="ns-credential-variable" key={variable.id}>
            <div className="ns-field"><label htmlFor={`${id}-key-${index}`}>{t("settings.variableName")}</label><Input id={`${id}-key-${index}`} value={variable.key} maxLength={128} autoComplete="off" disabled={mutation.busy || Boolean(onePassword)} onChange={event => setVariables(previous => previous.map(item => item.id === variable.id ? { ...item, key: event.target.value } : item))} /></div>
            <div className="ns-field"><label htmlFor={`${id}-value-${index}`}>{onePassword ? t("settings.serviceAccountToken") : t("settings.variableValue")}</label><Input id={`${id}-value-${index}`} type="password" autoComplete="off" value={variable.value} disabled={mutation.busy} onChange={event => setVariables(previous => previous.map(item => item.id === variable.id ? { ...item, value: event.target.value } : item))} /></div>
            {!onePassword && <Button type="button" variant="ghost" size="icon-sm" disabled={mutation.busy || variables.length === 1} aria-label={t("settings.removeVariable", { number: formatNumber(index + 1) })} onClick={() => setVariables(previous => previous.filter(item => item.id !== variable.id))}><Trash2 size={16} /></Button>}
          </div>)}
          {!onePassword && <Button type="button" variant="outline" disabled={mutation.busy} onClick={() => setVariables(previous => [...previous, { key: "", value: "", id: crypto.randomUUID() }])}>{t("settings.addEnvironmentVariable")}</Button>}
        </fieldset>}
      </>}
      {!generic && <div className="ns-field"><label htmlFor={`${id}-token`}>{existing ? t("settings.replacementApiKey") : t("settings.apiKey")}</label><Input id={`${id}-token`} type="password" autoComplete="off" required={!existing} disabled={mutation.busy} value={draft.value} onChange={event => change({ value: event.target.value })} /></div>}
      {existing && <p className="ns-field-hint">{t("settings.replacementValuesHelp")}</p>}
      <div className="ns-field"><label htmlFor={`${id}-scope`}>{t("settings.credentialWho")}</label><Choice id={`${id}-scope`} label={t("settings.credentialSharing")} value={draft.scope} disabled={mutation.busy} options={supportedScopes.filter(scope => scope !== "organization" || user.role === "admin").map(scope => ({ value: scope, label: scope === "organization" ? t("settings.organizationEveryone") : t("settings.personalRequests") }))} onChange={value => change({ scope: value })} /><p className="ns-field-hint">{t("settings.credentialScopeHelp")}</p></div>
      {!supportedScopes.includes("personal") && <p className="ns-field-hint">{t("settings.credentialIndividualSignIn")}</p>}
      <div className="ns-field"><label htmlFor={`${id}-lifetime`}>{t("settings.credentialWhen")}</label><Choice id={`${id}-lifetime`} label={t("settings.credentialLifetime")} value={draft.lifetime} disabled={mutation.busy} options={(inventory.capabilities?.lifetimes || []).map(value => ({ value, label: value === "session" ? t("settings.thisSession") : t("settings.acrossFutureSessions") }))} onChange={value => change({ lifetime: value })} /></div>
      {draft.lifetime === "session" && <div className="ns-field"><label htmlFor={`${id}-root`}>{t("settings.session")}</label><Choice id={`${id}-root`} label={t("settings.credentialSession")} value={draft.root_id} disabled={mutation.busy || roots.loading} options={rootOptions} onChange={value => change({ root_id: value })} /><p className="ns-field-hint">{t("settings.credentialChooseChat")}</p>
        {roots.loading && <p role="status">{t("settings.loadingSessions")}</p>}{roots.error && <p className="ns-error" role="alert">{roots.error}<Button type="button" variant="outline" onClick={roots.refresh}>{t("settings.retrySessions")}</Button></p>}
        {roots.data?.next_cursor && <Button type="button" variant="outline" disabled={roots.loading || mutation.busy} onClick={() => { setSavedRoots(rootRows); setCursor(roots.data!.next_cursor!) }}>{t("settings.loadMoreSessions")}</Button>}
      </div>}
      <div className="ns-field"><label htmlFor={`${id}-expiry`}>{t("settings.providerExpiry")}</label><Input id={`${id}-expiry`} type="datetime-local" step={1} disabled={mutation.busy} value={expiry} onChange={event => setExpiry(event.target.value)} /><p className="ns-field-hint">{t("settings.providerExpiryHelp")}</p></div>
      {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
      <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={mutation.busy} onClick={onClose}>{t("settings.cancel")}</Button><Button type="submit" disabled={mutation.busy}>{mutation.busy ? t("settings.saving") : t("settings.saveCredential")}</Button></div>
    </form>
  </DialogContent></Dialog>
}

export function productSkillFileUrl(id: string, path: string, revision: number): string | undefined {
  if (!/^[0-9a-f]{32}$/.test(id) || !path || /[\\\u0000-\u001f\u007f]/.test(path) || !Number.isSafeInteger(revision) || revision < 1) return
  const parts = path.split("/")
  if (parts.some(part => !part || part === "." || part === "..")) return
  return `/api/product/skills/${encodeURIComponent(id)}/files/${parts.map(encodeURIComponent).join("/")}?revision=${revision}`
}
export function ProductSkillRows({ skills, onView }: { skills: ProductSkillSummary[]; onView: (skill: ProductSkillSummary) => void }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  return <DataTable<ProductSkillSummary> className="ns-registry-table ns-skills-table" label={t("settings.navSkills")} labels={labels} rows={skills} rowKey={skill => skill.id} empty={null} columns={[
    { id: "name", header: t("settings.name"), cell: skill => <><strong>{skill.name}</strong>{skill.archived && <ProductStatus value={{ tone: "disabled", label: t("settings.archived") }} />}<small>{skill.scope === "organization" ? t("settings.organization") : t("settings.personal")} · {skill.description}</small><small>{t("settings.skillReference", { reference: skill.reference, date: dateTime(skill.updated_at) })}</small></> },
    { id: "scope", header: t("settings.scope"), cell: skill => skill.scope === "organization" ? t("settings.organization") : t("settings.personal") },
    { id: "updated", header: t("settings.updated"), cell: skill => dateTime(skill.updated_at) },
    { id: "actions", header: t("settings.actions"), align: "end", cell: skill => <RowActions><RowAction name={t("settings.viewSkillNamed", { name: skill.name })} label={t("settings.viewInstructions")} icon={FileText} onClick={() => onView(skill)} /></RowActions> },
  ]} />
}
function ProductSkillFiles({ detail }: { detail: ProductSkillDetail }) {
  const { t } = useI18n()
  if (!detail.files.length) return null
  return <section><h3>{t("settings.supportingFiles")}</h3><ul className="ns-supporting-files">{detail.files.map(file => {
      const href = productSkillFileUrl(detail.id, file.path, detail.revision)
      return <li key={file.path}>{href ? <a className="ns-link" href={href} download>{file.path}</a> : <span>{file.path} · {t("settings.downloadUnavailable")}</span>}<small> · {t("settings.bytes", { count: file.size, formattedCount: formatNumber(file.size) })}</small></li>
    })}</ul></section>
}

type ProductSkillScope = "personal" | "organization"
type ProductSkillCreated = { name: string; scope: ProductSkillScope }

function ProductSkillForm({ detail, scopes, busy, blocked, onCancel, onSave }: {
  detail?: ProductSkillDetail; scopes: { value: ProductSkillScope; label: string }[]
  busy: boolean; blocked: boolean; onCancel: () => void; onSave: (values: FormValues) => void
}) {
  const { t } = useI18n()
  const [values, setValues] = useState<FormValues>({
    name: "", scope: scopes[0]?.value ?? "", description: detail?.description ?? "", instructions: detail?.instructions ?? "",
  })
  const fields: Field[] = [
    ...(detail ? [] : [
      { name: "name", label: t("settings.name"), required: true, maxLength: 64, pattern: "[a-z0-9]+(?:-[a-z0-9]+)*", hint: t("settings.skillNameHint") },
      ...(scopes.length === 2 ? [{ name: "scope", label: t("settings.scope"), type: "select" as const, options: scopes }] : []),
    ]),
    { name: "description", label: t("settings.description"), required: true, maxLength: 1024 },
    { name: "instructions", label: t("settings.instructions"), type: "textarea", required: true, maxLength: 65_536 },
  ]
  const canSave = !blocked && Boolean(detail || scopes.length) && String(values.description).trim() !== "" && String(values.instructions).trim() !== ""
  return <form onSubmit={event => { event.preventDefault(); if (canSave && !busy) onSave(values) }}>
    {!detail && scopes.length === 1 && <p className="ns-help">{t("settings.scope")}: {scopes[0].label}</p>}
    <EditorFields fields={fields} values={values} setValues={setValues} busy={busy} />
    <div className="ns-dialog-actions">
      <Button type="button" variant="ghost" disabled={busy} onClick={onCancel}>{t("settings.cancel")}</Button>
      <Button type="submit" disabled={busy || !canSave}>{t(busy ? "settings.saving" : detail ? "settings.save" : "settings.createSkill")}</Button>
    </div>
  </form>
}

function ProductSkillDialog({ selected, canPersonal, canPublish, onClose, onSaved, returnFocus }: {
  selected: ProductSkillSummary | "new"; canPersonal: boolean; canPublish: boolean
  onClose: () => void; onSaved: (created?: ProductSkillCreated, archiveChanged?: boolean) => void; returnFocus: () => void
}) {
  const { t } = useI18n()
  const skill = selected === "new" ? null : selected
  const path = skill ? `/product/skills/${encodeURIComponent(skill.id)}` : null
  const resource = useResource<ProductSkillDetail>(path, signal => getProductSkill({ path: { skill_id: skill!.id }, signal }).then(({ data }) => data))
  const [mode, setMode] = useState<"view" | "edit" | "archive">(skill ? "view" : "edit")
  const [requestKey] = useState(() => crypto.randomUUID())
  const mutation = useMutation()
  const heading = useRef<HTMLHeadingElement>(null)
  const detail = resource.data
  const scopes: { value: ProductSkillScope; label: string }[] = []
  if (canPersonal) scopes.push({ value: "personal", label: t("settings.personal") })
  if (canPublish) scopes.push({ value: "organization", label: t("settings.organization") })
  const createHelp = canPersonal && canPublish ? "settings.createSkillHelp"
    : canPersonal ? "settings.createPersonalSkillHelp" : "settings.createOrganizationSkillHelp"
  const conflict = Boolean(skill && mutation.reason instanceof ApiError && mutation.reason.status === 409)
  const createConflict = !skill && mutation.reason instanceof ApiError && mutation.reason.status === 409
  const goTo = (next: typeof mode) => { mutation.reset(); setMode(next) }
  useLayoutEffect(() => { if (mode !== "edit") heading.current?.focus() }, [mode])

  function save(values: FormValues) {
    const body = { description: String(values.description).trim(), instructions: String(values.instructions) }
    if (skill) {
      if (!detail?.can_manage || conflict) return
      void mutation.run(() => updateProductSkill({
        path: { skill_id: skill.id }, body: { ...body, expected_revision: detail.revision },
      }), () => onSaved())
    } else {
      const scope = scopes.find(option => option.value === values.scope)?.value
      if (!scope) return
      const name = String(values.name)
      void mutation.run(() => createProductSkill({ body: { ...body, name, scope, request_key: requestKey } }),
        () => onSaved({ name, scope }))
    }
  }
  const error = Boolean(mutation.reason) && <div className="ns-error" role="alert">
    <p>{t(conflict ? mode === "edit" ? "settings.skillEditConflict" : "settings.skillArchiveConflict"
      : createConflict ? "settings.skillCreateConflict" : mode === "archive" ? "settings.skillArchiveFailed" : "settings.skillSaveFailed")}</p>
    {conflict && <Button variant="ghost" onClick={() => { goTo("view"); resource.refresh() }}>{t("settings.reloadSkill")}</Button>}
  </div>
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) onClose() }}>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog"
      onEscapeKeyDown={event => { if (mutation.busy) event.preventDefault() }}
      onCloseAutoFocus={event => { event.preventDefault(); returnFocus() }}>
      <DialogHeader>
        <DialogTitle ref={heading} tabIndex={-1}>{skill ? detail?.name ?? skill.name : t("settings.newSkill")}</DialogTitle>
        <DialogDescription>{t(!skill ? createHelp : mode === "edit" ? "settings.editProductSkillHelp" : "settings.skillChatHelp")}</DialogDescription>
      </DialogHeader>
      {error}
      {!skill ? <ProductSkillForm scopes={scopes} busy={mutation.busy} blocked={false} onCancel={onClose} onSave={save} />
        : <LoadState resource={resource.loading ? { ...resource, data: undefined } : resource} showErrorDetails={false}>{record => <>
          <p className="ns-help">{t("settings.skillReference", { reference: record.reference, date: dateTime(record.updated_at) })}
            {" · "}{t(record.scope === "organization" ? "settings.organization" : "settings.personal")}
            {record.archived && <> · {t("settings.archived")}</>}</p>
          {mode === "edit" && record.can_manage ? <>
            <ProductSkillForm detail={record} scopes={scopes} busy={mutation.busy} blocked={conflict} onCancel={() => goTo("view")} onSave={save} />
            <ProductSkillFiles detail={record} />
          </> : mode === "archive" && record.can_manage ? <>
            <p>{t(record.archived ? "settings.restoreSkillHelp" : "settings.archiveSkillHelp")}</p>
            <div className="ns-dialog-actions">
              <Button variant="ghost" disabled={mutation.busy} onClick={() => goTo("view")}>{t("settings.cancel")}</Button>
              <Button disabled={mutation.busy || conflict} onClick={() => void mutation.run(() => setProductSkillArchive({
                path: { skill_id: skill.id }, body: { archived: !record.archived, expected_revision: record.revision },
              }), () => onSaved(undefined, true))}>{t(mutation.busy ? "settings.saving" : record.archived ? "settings.restoreSkill" : "settings.archiveSkill")}</Button>
            </div>
          </> : <>
            <p>{record.description}</p>
            <div className="ns-field"><label>{t("settings.savedInstructions")}<Textarea readOnly aria-label={t("settings.savedSkillInstructions")} value={record.instructions} rows={12} /></label></div>
            <ProductSkillFiles detail={record} />
            <div className="ns-dialog-actions">
              <Button variant="ghost" onClick={onClose}>{t("settings.close")}</Button>
              {record.capabilities.delete && <Button variant="ghost" disabled={resource.loading} onClick={() => goTo("archive")}>
                {t(record.archived ? "settings.restoreSkill" : "settings.archiveSkill")}</Button>}
              {record.capabilities.update && <Button disabled={resource.loading} onClick={() => goTo("edit")}>{t("settings.edit")}</Button>}
            </div>
          </>}
        </>}</LoadState>}
  </DialogContent></Dialog>
}
function ProductSkillsPage() {
  const { t } = useI18n()
  const searchInput = useRef<HTMLInputElement>(null)
  const [archived, setArchived] = useState(false), [search, setSearch] = useState(""), [debouncedSearch, setDebouncedSearch] = useState("")
  const [scope, setScope] = useState<"all" | "personal" | "organization">("all")
  const [revision, setRevision] = useState(0)
  const [state, setState] = useState<{
    queryKey: string; data?: ProductSkillLibrary; loading: boolean; loadingMore: boolean; error: unknown; loadMoreError: unknown
  }>({ queryKey: "", loading: true, loadingMore: false, error: null, loadMoreError: null })
  const [selected, setSelected] = useState<ProductSkillSummary | "new" | null>(null)
  const opener = useRef<HTMLElement | null>(null)
  const generation = useRef(0)
  const loadMoreController = useRef<AbortController | null>(null)
  useEffect(() => {
    const onAccessChange = () => {
      loadMoreController.current?.abort()
      ++generation.current
      setSelected(null)
      setState({ queryKey: "", loading: true, loadingMore: false, error: null, loadMoreError: null })
      setRevision(value => value + 1)
    }
    window.addEventListener("taskonaut:access-changed", onAccessChange)
    window.addEventListener("taskonaut:signed-out", onAccessChange)
    return () => {
      window.removeEventListener("taskonaut:access-changed", onAccessChange)
      window.removeEventListener("taskonaut:signed-out", onAccessChange)
    }
  }, [])
  useEffect(() => {
    const trimmed = search.trim()
    if (!trimmed) { setDebouncedSearch(""); return }
    const timer = setTimeout(() => setDebouncedSearch(trimmed), 200)
    return () => clearTimeout(timer)
  }, [search])
  const queryKey = JSON.stringify([archived, debouncedSearch, scope])
  useEffect(() => {
    loadMoreController.current?.abort()
    loadMoreController.current = null
    const version = ++generation.current
    const controller = new AbortController()
    const requestAuth = csrfToken()
    setState(previous => ({
      queryKey,
      data: previous.queryKey === queryKey ? previous.data : undefined,
      loading: true,
      loadingMore: false,
      error: null,
      loadMoreError: null,
    }))
    void (async () => {
      try {
        const { data: next } = await listProductSkills({
          query: { archived, limit: 100, offset: 0, q: debouncedSearch || undefined, scope },
          signal: controller.signal,
        })
        if (controller.signal.aborted || version !== generation.current || csrfToken() !== requestAuth) return
        if (next.source !== "canonical") throw new Error("invalid-skill-source")
        setState({ queryKey, data: next, loading: false, loadingMore: false, error: null, loadMoreError: null })
      } catch (reason) {
        if (!controller.signal.aborted && version === generation.current && csrfToken() === requestAuth) {
          setState({ queryKey, loading: false, loadingMore: false, error: reason, loadMoreError: null })
          setSelected(null)
        }
      }
    })()
    return () => { controller.abort(); loadMoreController.current?.abort(); ++generation.current }
  }, [archived, debouncedSearch, scope, queryKey, revision])
  async function loadMore() {
    const currentData = state.queryKey === queryKey ? state.data : undefined
    if (!currentData?.has_more || currentData.next_offset === null || state.loading || state.loadingMore) return
    const nextOffset = currentData.next_offset
    const version = generation.current
    const requestAuth = csrfToken()
    loadMoreController.current?.abort()
    const controller = new AbortController()
    loadMoreController.current = controller
    setState(previous => previous.queryKey === queryKey ? { ...previous, loadingMore: true, loadMoreError: null } : previous)
    try {
      const { data: next } = await listProductSkills({
        query: { archived, limit: 100, offset: nextOffset, q: debouncedSearch || undefined, scope },
        signal: controller.signal,
      })
      if (controller.signal.aborted || version !== generation.current || csrfToken() !== requestAuth) return
      if (next.source !== "canonical") throw new Error("invalid-skill-source")
      setState(previous => {
        if (previous.queryKey !== queryKey || !previous.data) return previous
        const rows = new Map<string, ProductSkillSummary>(previous.data.skills.map(skill => [skill.id, skill]))
        for (const skill of next.skills) rows.set(skill.id, skill)
        const hasMore = Boolean(next.has_more && next.next_offset !== null && next.next_offset > nextOffset)
        return {
          ...previous,
          data: { ...next, skills: [...rows.values()], has_more: hasMore, next_offset: hasMore ? next.next_offset : null },
          loadingMore: false,
          loadMoreError: null,
        }
      })
    } catch (reason) {
      if (!controller.signal.aborted && version === generation.current && csrfToken() === requestAuth) {
        // Keep already-loaded partial results visible on continuation failure; clear only on 401/403.
        const denied = reason instanceof ApiError && [401, 403].includes(reason.status)
        if (denied) {
          setState({ queryKey, loading: false, loadingMore: false, error: reason, loadMoreError: null })
          setSelected(null)
        } else {
          setState(previous => previous.queryKey === queryKey ? { ...previous, loadingMore: false, loadMoreError: reason } : previous)
        }
      }
    }
  }
  const activeData = state.queryKey === queryKey ? state.data : undefined
  const loading = state.queryKey !== queryKey || state.loading
  const loadError = state.queryKey === queryKey && state.error
    ? state.error instanceof Error && state.error.message === "invalid-skill-source" ? t("settings.skillsLoadFailed") : errorText(state.error)
    : ""
  const refresh = () => setRevision(value => value + 1)
  const resource: Resource<ProductSkillLibrary> = { data: activeData, loading, error: loadError, refresh }
  const rows = activeData?.skills ?? []
  const filtered = Boolean(debouncedSearch) || scope !== "all"
  const open = (value: ProductSkillSummary | "new") => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    setSelected(value)
  }
  if (activeData && activeData.capabilities?.read !== true) {
    return <ProductListEmpty kind="unavailable" title={t("settings.skillsUnavailable")} description={activeData.note || t("settings.skillsLoadFailed")}
      action={<Button variant="outline" onClick={refresh}>{t("settings.tryAgain")}</Button>} />
  }
  return <>
    <Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("settings.searchSkills")} searchPlaceholder={t("settings.searchSkillsPlaceholder")} searchRef={searchInput}
      filter={<>
        <Choice label={t("settings.skillScope")} value={scope} onChange={value => { if (value === "all" || value === "personal" || value === "organization") { setScope(value); setSelected(null) } }} options={[{ value: "all", label: t("settings.allScopes") }, { value: "personal", label: t("settings.personal") }, { value: "organization", label: t("settings.organization") }]} />
        <label className="check-label ns-skill-archive"><Checkbox checked={archived} onChange={event => { setArchived(event.target.checked); setSelected(null) }} />{t("settings.includeArchivedSkills")}</label>
      </>} action={activeData?.capabilities.create && <Button onClick={() => open("new")}><Plus aria-hidden="true" />{t("settings.newSkill")}</Button>} />
    {loading && <p className="ns-muted" role="status">{debouncedSearch ? t("settings.searchingSkills") : t("settings.loading")}</p>}
    {loadError ? <ProductListEmpty kind="unavailable" title={t("settings.skillsUnavailable")} description={loadError} action={<Button variant="outline" onClick={refresh}>{t("settings.tryAgain")}</Button>} />
      : activeData && <>
        {rows.length ? <ProductSkillRows skills={rows} onView={open} />
          : !loading && <ProductListEmpty kind={filtered ? "filter" : "records"}
            title={t(filtered ? "settings.skillsNoMatches" : "settings.skillsEmpty")}
            description={filtered ? t("automation.tryAnotherSearch") : activeData.capabilities.create
              ? t("settings.skillsCreateHelp") : !archived ? t("settings.skillsArchiveHelp") : undefined}
            action={filtered ? <Button variant="ghost" onClick={() => {
              setSearch(""); setDebouncedSearch(""); setScope("all"); setArchived(false); searchInput.current?.focus()
            }}>{t("automation.clearFilters")}</Button> : undefined} />}
        {activeData.has_more && <>
          <p className="ns-muted" role="status">{t("settings.moreSkills")}</p>
          {Boolean(state.loadMoreError) && <p className="ns-error" role="alert">{t("settings.loadMoreSkillsFailed")}</p>}
          <Button variant="outline" disabled={loading || state.loadingMore} onClick={() => void loadMore()}>
            {state.loadingMore ? t("settings.loadingMoreSkills") : t("settings.loadMoreSkills")}
          </Button>
        </>}
      </>}
    {selected && <ProductSkillDialog key={selected === "new" ? "new" : selected.id} selected={selected}
      canPersonal={activeData?.can_create_personal === true} canPublish={activeData?.can_publish === true}
      onClose={() => setSelected(null)} returnFocus={() => {
        const element = opener.current?.isConnected ? opener.current : searchInput.current
        element?.focus({ preventScroll: true })
      }} onSaved={(created, archiveChanged) => {
        if (created || archiveChanged) opener.current = searchInput.current
        if (created) { setScope(created.scope); setSearch(created.name); setDebouncedSearch(created.name); setArchived(false) }
        setSelected(null)
        refresh()
      }} />}
  </>
}

/** Providers whose credential form this page owns; a provider outside it needs configured OAuth. */
const productCredentialProviders: readonly string[] = ["github", "gitlab", "youtrack", "ironrag", "piping", "sonarqube", "glitchtip", "planfix", "linear", "notion", "slack"]
/** Providers whose non-secret connection settings can be edited after enrollment. */
const editableConnectionSettings: readonly string[] = ["gitlab", "youtrack", "ironrag", "piping", "sonarqube", "glitchtip", "planfix", "ssh", "kubernetes", "api"]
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
  } else if (provider === "gitlab" || provider === "piping" || provider === "sonarqube") {
    add(t("connections.installationUrl"), settings.base_url)
    if (provider === "piping") add(t("connections.pipingDevice"), settings.verification_device_id)
    if (provider === "sonarqube") add(t("connections.allowedActions"), settings.write ? t("connections.readWrite") : t("settings.readOnly"))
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
    add(t("connections.kubernetesNamespace"), settings.namespace)
    add(t("connections.kubernetesKinds"), settings.kinds?.join(", "), true)
  } else if (provider === "api") {
    add(t("connections.apiBaseUrl"), settings.base_url)
    add(t("connections.apiPathPrefix"), settings.path_prefix)
  }
  return rows
}

const instanceNameMax = 100
/** Confirmation shown inside the manage dialog; a notice is one stored locale key, not free text. */
type InstanceNotice = "connections.addedNamed" | "connections.checked" | "connections.credentialSaved" | "connections.credentialsRevoked" | "connections.nameSaved" | "connections.settingsSaved"
export function productRedirect(value: string, origin: string): string {
  if (typeof value !== "string" || !value) throw new InterfaceError("connections.destinationMissing")
  const url = new URL(value, origin)
  if (url.username || url.password || /[\\\u0000-\u0020\u007f]/.test(value) || (url.protocol !== "https:" && url.origin !== origin)) throw new InterfaceError("connections.destinationInvalid")
  return url.href
}
export function ProductConnectionRows({ connections, admin, onManage }: { connections: OrganizationConnection[]; admin: boolean; onManage: (connection: OrganizationConnection) => void }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  return <DataTable<OrganizationConnection> className="ns-registry-table ns-connections-table" label={t("settings.connections")} labels={labels} rows={connections} rowKey={connection => connection.id} empty={null} columns={[
    { id: "name", header: t("settings.name"), cell: connection => {
      const access = connection.provider === "piping" ? t("connections.pipingAccess")
      : isScopedProvider(connection.provider) && !connection.connected
      ? t("connections.enrollmentReadOnly")
      : connection.read_only ? t("connections.readOnlyPolicy") : t("connections.readWritePolicy")
      const account = connection.provider === "glitchtip" ? "" : ` · ${connection.label || t("connections.noAccount")} · ${connection.identity || t("connections.noIdentity")}`
      const noProjects = connection.provider === "glitchtip" && connection.connected && glitchtipProjectsEmpty(connection.settings)
      return <><strong>{connection.name}</strong><small>{connectionProviderLabel(connection.provider)}{account} · {access}{noProjects ? ` · ${t("connections.glitchtipNoProjects")}` : ""}{connection.checked_at ? ` · ${t("connections.lastChecked", { date: dateTime(connection.checked_at) })}` : ""}</small><small className="ns-connection-inline-status"><ProductStatus value={connectionStatus(connection, t)} /></small></>
    } },
    { id: "provider", header: t("connections.service"), cell: connection => connectionProviderLabel(connection.provider) },
    { id: "status", header: t("settings.status"), cell: connection => <ProductStatus value={connectionStatus(connection, t)} /> },
    { id: "actions", header: t("settings.actions"), align: "end", cell: connection => <RowActions><RowAction name={admin ? t("connections.manageNamed", { name: connection.name }) : t("connections.viewNamed", { name: connection.name })} label={admin ? t("connections.manage") : t("connections.viewAccess")} icon={admin ? SlidersHorizontal : Eye} onClick={() => onManage(connection)} /></RowActions> },
  ]} />
}
type ConnectionMode = "manage" | "connect" | "repositories" | "settings"
function ProductConnectionsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const resource = useResource("/product/connections", signal => listOrganizationConnections({ signal }).then(({ data }) => data))
  const [search, setSearch] = useState(""), [filter, setFilter] = useState("all")
  const [adding, setAdding] = useState(false)
  // The manage dialog is bound to one instance ID; `created` only covers the refresh gap after a create.
  const [selected, setSelected] = useState<{ id: string; mode: ConnectionMode; notice?: InstanceNotice; created?: OrganizationConnection } | null>(null)
  const opener = useRef<HTMLElement | null>(null)
  const admin = user.role === "admin"
  const rememberOpener = () => { opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null }
  const openAdd = () => { rememberOpener(); setAdding(true) }
  const open = (connection: OrganizationConnection) => { rememberOpener(); setSelected({ id: connection.id, mode: "manage" }) }
  return <LoadState resource={resource}>{data => {
      const providers = [...new Set(data.map(row => row.provider))]
      const rows = data.filter(row => contains(search, row.name, row.provider, connectionProviderLabel(row.provider), row.label, row.identity) && (filter === "all" || row.provider === filter))
      const filtered = Boolean(search.trim()) || filter !== "all"
      const instance = selected ? data.find(row => row.id === selected.id) ?? (selected.created?.id === selected.id ? selected.created : undefined) : undefined
      return <><p className="ns-help">{t("connections.organizationShared")}</p>
        <Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("settings.searchConnections")} searchPlaceholder={t("settings.searchConnectionsPlaceholder")}
          filter={<Choice label={t("connections.filterByType")} value={filter} onChange={setFilter} options={[{ value: "all", label: t("connections.allTypes") }, ...providers.map(provider => ({ value: provider, label: connectionProviderLabel(provider) }))]} />}
          action={admin && <Button onClick={openAdd}><Plus />{t("connections.addNamed")}</Button>} />
        {rows.length ? <ProductConnectionRows connections={rows} admin={admin} onManage={open} />
          : filtered ? <Empty filtered noun="organization connections" onClear={() => { setSearch(""); setFilter("all") }} />
            : <ProductListEmpty kind="records" title={t("connections.noNamed")} description={t("connections.noNamedHelp")}
              action={admin && <Button onClick={openAdd}><Plus />{t("connections.addFirstNamed")}</Button>} />}
        {adding && admin && <AddNamedConnectionDialog opener={opener} onClose={() => setAdding(false)}
          onCreated={connection => { resource.refresh(); setAdding(false); setSelected({ id: connection.id, mode: "connect", notice: "connections.addedNamed", created: connection }) }} />}
        {selected && <ProductConnectionDialog connection={instance} mode={selected.mode} admin={admin} notice={selected.notice} opener={opener}
          onMode={mode => setSelected(current => current ? { ...current, mode } : null)} onClose={() => setSelected(null)}
          onUpdated={resource.refresh} />}
      </>
  }}</LoadState>
}
function AddNamedConnectionDialog({ opener, onClose, onCreated }: {
  opener: React.MutableRefObject<HTMLElement | null>; onClose: () => void; onCreated: (connection: OrganizationConnection) => void
}) {
  const { t } = useI18n()
  const types = useResource("/product/connection-types", signal => listConnectionTypes({ signal }).then(({ data }) => data))
  return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" onCloseAutoFocus={event => { event.preventDefault(); if (opener.current?.isConnected) opener.current.focus({ preventScroll: true }) }}>
      <DialogHeader><DialogTitle>{t("connections.addNamedTitle")}</DialogTitle><DialogDescription>{t("connections.addNamedDescription")}</DialogDescription></DialogHeader>
      {types.error ? <div className="ns-empty" role="alert"><h2>{t("connections.typesLoadFailed")}</h2><p>{types.error}</p>
        <div className="ns-dialog-actions"><Button variant="outline" onClick={types.refresh}><RefreshCw />{t("settings.tryAgain")}</Button><Button variant="ghost" onClick={onClose}>{t("connections.cancelAdd")}</Button></div></div>
        : !types.data ? <p className="ns-muted" role="status">{t("settings.loading")}</p>
          : types.data.length === 0 ? <div className="ns-empty" role="status"><h2>{t("connections.typesUnavailable")}</h2><p>{t("connections.typesUnavailableHelp")}</p>
            <div className="ns-dialog-actions"><Button variant="outline" onClick={types.refresh}><RefreshCw />{t("settings.tryAgain")}</Button><Button variant="ghost" onClick={onClose}>{t("connections.cancelAdd")}</Button></div></div>
            : <CreateNamedConnectionForm types={types.data} onClose={onClose} onCreated={onCreated} />}
    </DialogContent>
  </Dialog>
}
/** The selected type supplies the provider; the name is only this instance's display name. */
function CreateNamedConnectionForm({ types, onClose, onCreated }: {
  types: ConnectionType[]
  onClose: () => void; onCreated: (connection: OrganizationConnection) => void
}) {
  const { t } = useI18n()
  const mutation = useMutation(), id = useId()
  const [provider, setProvider] = useState(() => types[0].provider)
  const [name, setName] = useState("")
  const chosen = types.find(row => row.provider === provider) ?? types[0]
  return <form className="ns-fields ns-connection-setup" onSubmit={event => {
    event.preventDefault()
    let created: OrganizationConnection
    void mutation.run(async () => {
      const trimmed = name.trim()
      if (!trimmed) throw new InterfaceError("connections.instanceNameRequired")
      if (trimmed.length > instanceNameMax) throw new InterfaceError("connections.instanceNameTooLong", { count: instanceNameMax })
      created = (await createConnectionInstance({ body: { provider: chosen.provider, name: trimmed } })).data
    }, () => onCreated(created))
  }}>
    <ConnectorPicker label={t("connections.service")} providers={types.map(row => row.provider)} value={chosen.provider} onChange={setProvider} disabled={mutation.busy} />
    <div className="ns-field"><label htmlFor={`${id}-name`}>{t("connections.instanceName")}</label>
      <Input id={`${id}-name`} required maxLength={instanceNameMax} autoComplete="off" disabled={mutation.busy} value={name} onChange={event => setName(event.target.value)} aria-describedby={`${id}-name-help`} />
      <p className="ns-field-hint" id={`${id}-name-help`}>{t("connections.instanceNameHelp")}</p></div>
    {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
    <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={mutation.busy} onClick={onClose}>{t("connections.cancelAdd")}</Button>
      <Button type="submit" disabled={mutation.busy}>{mutation.busy ? t("settings.saving") : t("connections.createNamed")}</Button></div>
  </form>
}
function ProductConnectionDialog({ connection, mode, admin, notice: initialNotice, opener, onMode, onClose, onUpdated }: {
  connection: OrganizationConnection | undefined; mode: ConnectionMode; admin: boolean; notice?: InstanceNotice
  opener: React.MutableRefObject<HTMLElement | null>; onMode: (mode: ConnectionMode) => void; onClose: () => void; onUpdated: () => void
}) {
  const { t } = useI18n()
  const restoreFocus = (event: Event) => { event.preventDefault(); if (opener.current?.isConnected) opener.current.focus({ preventScroll: true }) }
  if (!connection) return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" onCloseAutoFocus={restoreFocus}>
      <DialogHeader><DialogTitle>{t("connections.instance")}</DialogTitle><DialogDescription>{t("connections.instanceUnavailable")}</DialogDescription></DialogHeader>
      <div className="ns-dialog-actions"><Button variant="outline" onClick={onClose}>{t("settings.close")}</Button></div>
    </DialogContent>
  </Dialog>
  return <ProductConnectionInstance key={connection.id} connection={connection} mode={mode} admin={admin} initialNotice={initialNotice} restoreFocus={restoreFocus}
    onMode={onMode} onClose={onClose} onUpdated={onUpdated} />
}
function ProductConnectionInstance({ connection, mode, admin, initialNotice, restoreFocus, onMode, onClose, onUpdated }: {
  connection: OrganizationConnection; mode: ConnectionMode; admin: boolean; initialNotice?: InstanceNotice
  restoreFocus: (event: Event) => void; onMode: (mode: ConnectionMode) => void; onClose: () => void; onUpdated: () => void
}) {
  const { t } = useI18n()
  const policy = useMutation(), rename = useMutation()
  const ids = useId()
  const modeTitle = useRef<HTMLHeadingElement>(null)
  const credentialsButton = useRef<HTMLButtonElement>(null)
  const settingsButton = useRef<HTMLButtonElement>(null)
  const repositoriesButton = useRef<HTMLButtonElement>(null)
  const previousMode = useRef(mode)
  const [nestedBusy, setNestedBusy] = useState(false)
  const [enabled, setEnabled] = useState(connection.enabled), [readOnly, setReadOnly] = useState(connection.read_only)
  const [excluded, setExcluded] = useState<string[]>(() => connection.tools.filter(tool => tool.excluded).map(tool => tool.name))
  const [draftName, setDraftName] = useState(connection.name)
  const [disconnect, setDisconnect] = useState(false), [notice, setNotice] = useState<InstanceNotice | "">(initialNotice ?? "")
  const [checkResult, setCheckResult] = useState<{ healthy: boolean; label: string; checkedAt: string } | null>(null)
  // A reload re-reads this row only; another instance's policy never touches these fields.
  useEffect(() => {
    setEnabled(connection.enabled); setReadOnly(connection.read_only); setDraftName(connection.name)
    setExcluded(connection.tools.filter(tool => tool.excluded).map(tool => tool.name))
  }, [connection.id, connection.name, connection.enabled, connection.read_only, connection.updated_at, connection.tools])
  useEffect(() => { setCheckResult(null) }, [connection.id])
  useLayoutEffect(() => {
    const from = previousMode.current
    previousMode.current = mode
    if (from === mode) return
    const opener = mode !== "manage" ? null : from === "connect" ? credentialsButton.current
      : from === "settings" ? settingsButton.current : repositoriesButton.current
    const target = opener && !opener.disabled ? opener : modeTitle.current
    target?.focus()
  }, [mode])
  const toggleTool = (name: string, selected: boolean) => setExcluded(previous => selected
    ? previous.filter(item => item !== name) : [...new Set([...previous, name])].sort())
  const busy = policy.busy || rename.busy || nestedBusy
  const enrollment = mode === "connect" && isScopedProvider(connection.provider)
  const piping = connection.provider === "piping"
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
  const canEditSettings = admin && connection.connected && editableConnectionSettings.includes(connection.provider)
  const settingsRows = connection.settings ? connectionSettingsRows(connection.provider, connection.settings) : []
  const credentialDone = () => { setNotice("connections.credentialSaved"); onMode("manage"); onUpdated() }
  const settingsDone = () => { setNotice("connections.settingsSaved"); onMode("manage"); onUpdated() }
  return <Dialog open onOpenChange={open => { if (!open && !busy) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className={enrollment ? "native-settings-dialog ns-enrollment-dialog" : "native-settings-dialog"}
    onCloseAutoFocus={restoreFocus}>
    <DialogHeader><DialogTitle ref={modeTitle} tabIndex={-1}>{connection.name} · {mode === "repositories" ? t("connections.repositories") : mode === "connect" ? t(glitchtip ? credentialAction : "connections.connectAccount") : mode === "settings" ? t("connections.editSettings") : t("connections.organizationAccess")}</DialogTitle>
      <DialogDescription>{mode === "manage" ? t("connections.manageNamedDescription")
        : mode === "repositories" ? t("connections.connectDescription")
          : mode === "settings" ? t(glitchtip ? "connections.glitchtipScopeDescription" : "connections.editSettingsDescription")
            : glitchtip ? t(connection.oauth_configured ? "connections.glitchtipSetupHelp" : "connections.glitchtipOAuthUnavailable")
            : isScopedProvider(connection.provider) ? t(connection.connected ? "connections.scopedReconnectHelp" : "connections.scopedFirstEnrollmentHelp") : t("connections.connectDescription")}</DialogDescription></DialogHeader>
    {!enrollment && (policy.error || rename.error) && <p className="ns-error" role="alert">{policy.error || rename.error}</p>}
    {!enrollment && notice && <p className="ns-notice" role="status">{t(notice)}</p>}
    {mode === "manage" && <>
      <p className="ns-help">{t("connections.instanceDescription")}</p>
      <div className="ns-fields">
        <p className="ns-help"><strong>{t("connections.provider")}</strong> <span className="ns-badge">{connectionProviderLabel(connection.provider)}</span></p>
        {glitchtip ? (connection.reconnect_required && <ProductStatus value={connectionStatus(connection, t)} />)
          : <><p className="ns-help"><strong>{t("connections.providerAccount")}</strong> {connection.label || t("connections.noAccount")} · {connection.identity || t("connections.noIdentity")}</p>
            <p className="ns-field-hint">{t("connections.providerAccountHelp")}</p></>}
        <p className="ns-help"><strong>{t("connections.allowedActions")}</strong> {access}</p>
        {connection.provider === "gitlab" && <p className="ns-help">{connection.reconnect_required ? t("connections.gitlabConsentRequired") : t("connections.gitlabScopeHelp")}</p>}
        {piping && connection.reconnect_required && <p className="ns-help">{t("connections.pipingReconnect")}</p>}
      </div>
      <section className="ns-fields" aria-label={t("connections.editSettings")}>
        <div className="ns-row-actions"><strong>{t("connections.editSettings")}</strong>
          {canEditSettings && <Button ref={settingsButton} variant="outline" disabled={busy} onClick={() => onMode("settings")}>{t("connections.editSettingsAction")}</Button>}</div>
        {settingsRows.length > 0 ? <dl className="ns-settings-summary">{settingsRows.map(row => <div key={row.label}>
          <dt>{row.label}</dt><dd>{row.value}</dd></div>)}</dl>
          : <p className="ns-field-hint">{t(canEditSettings ? "connections.noEditableSettings" : "connections.settingsUnavailable")}</p>}
      </section>
      {!piping && connection.tools.length > 0 && <details className="ns-tool-policy"><summary>{t("connections.availableActions")}</summary>
        <p className="ns-field-hint">{t("connections.toolPolicyHelp")}</p>
        <ul className="ns-tool-list">{connection.tools.map(tool => <li key={tool.name}>
          <label className="check-label"><Checkbox checked={!excluded.includes(tool.name)} disabled={!admin || busy}
            onChange={event => toggleTool(tool.name, event.target.checked)} /><code>{tool.name}</code></label>
          <small>{tool.description}{tool.write ? ` · ${t("connections.toolWrites")}` : ""}{tool.requires_approval ? ` · ${t("connections.toolNeedsApproval")}` : ""}</small>
        </li>)}</ul>
      </details>}
      {admin ? <form onSubmit={event => { event.preventDefault(); void policy.run(() => updateOrganizationConnectionPolicy({ path: { instance_id: connection.id }, body: { enabled, read_only: !piping && (connection.read_only_enforced || readOnly), excluded_tools: piping ? [] : excluded } }), onUpdated) }}>
        <div className="ns-fields"><label className="check-label"><Checkbox checked={enabled} disabled={busy} onChange={event => setEnabled(event.target.checked)} />{t("connections.availableOrganizationSessions")}</label>
          {!piping && (connection.read_only_enforced ? <p>{t("settings.readOnly")}</p>
            : <div className="ns-field"><label>{t("connections.allowedActions")}<Choice label={t("connections.allowedConnectionActions")} value={readOnly ? "read" : "write"} onChange={value => setReadOnly(value === "read")} disabled={busy} options={[{ value: "read", label: t("settings.readOnly") }, { value: "write", label: t("connections.readWrite") }]} /></label></div>)}
          <p className="ns-field-hint">{t("connections.policyHelp")}</p></div>
        <div className="ns-dialog-actions"><Button type="submit" disabled={busy}>{policy.busy ? t("settings.saving") : t("connections.saveAccess")}</Button></div>
      </form> : <p>{connection.enabled ? t("connections.availableSessions") : t("connections.pausedSessions")} {t("connections.askAdmin")}</p>}
      {admin && <section className="ns-fields" aria-label={t("connections.credentials")}>
        <p className="ns-help">{t("connections.credentialsHelp")}</p>
        {!connection.connected && <p className="ns-field-hint">{t("connections.credentialMissing")}</p>}
        <div className="ns-row-actions">
          <Button ref={credentialsButton} variant="outline" disabled={busy || !canOpenCredentials} aria-describedby={canOpenCredentials ? undefined : `${ids}-unsupported`} onClick={() => onMode("connect")}>
            {t(credentialAction)}</Button>
          {connection.connected && <Button variant="outline" disabled={busy} onClick={() => {
            setNotice("")
            setCheckResult(null)
            let verified: { healthy: boolean; label: string } | null = null
            void policy.run(async () => {
              verified = (await checkOrganizationConnection({ path: { instance_id: connection.id } })).data
            }, () => {
              if (verified) setCheckResult({ healthy: verified.healthy, label: verified.label, checkedAt: new Date().toISOString() })
              setNotice("connections.checked")
              onUpdated()
            })
          }}>{t("connections.checkConnection")}</Button>}
          {connection.provider === "github" && connection.connected && <Button ref={repositoriesButton} variant="outline" disabled={busy} onClick={() => onMode("repositories")}>{t("connections.chooseRepositories")}</Button>}
          {connection.connected && <Button variant="ghost" disabled={busy} onClick={() => setDisconnect(true)}>{t("connections.revokeCredentials")}</Button>}
        </div>
        {checkResult && (() => {
          const activeTools = connection.tools.filter(tool => !excluded.includes(tool.name))
          const readCount = activeTools.filter(tool => !tool.write).length
          const writeCount = activeTools.filter(tool => tool.write).length
          const effectiveReadOnly = !piping && (connection.read_only_enforced || readOnly)
          return <div className="ns-check-summary" role="status" data-healthy={checkResult.healthy ? "true" : "false"}>
            <p className="ns-check-summary-title"><strong>{t(checkResult.healthy ? "connections.checkOk" : "connections.checkFailed")}</strong></p>
            <dl className="ns-settings-summary">
              {checkResult.label && <div><dt>{t("connections.checkAccount")}</dt><dd>{checkResult.label}</dd></div>}
              <div><dt>{t("connections.checkAccess")}</dt><dd>{access}</dd></div>
              {!piping && connection.tools.length > 0 && <div>
                <dt>{t("connections.checkTools")}</dt>
                <dd>{effectiveReadOnly
                  ? t("connections.checkToolsReadOnly", { total: readCount, blocked: writeCount })
                  : t("connections.checkToolsSummary", { total: readCount + writeCount, read: readCount, write: writeCount })}</dd>
              </div>}
              <div><dt>{t("connections.checkTime")}</dt><dd>{new Date(checkResult.checkedAt).toLocaleTimeString()}</dd></div>
            </dl>
          </div>
        })()}
        {!canOpenCredentials && <p className="ns-field-hint" id={`${ids}-unsupported`}>{t(glitchtip ? "connections.glitchtipOAuthUnavailable" : "connections.providerUnsupported")}</p>}
      </section>}
      {admin && <form className="ns-fields" onSubmit={event => {
        event.preventDefault()
        void rename.run(() => {
          const trimmed = draftName.trim()
          if (!trimmed) throw new InterfaceError("connections.instanceNameRequired")
          if (trimmed.length > instanceNameMax) throw new InterfaceError("connections.instanceNameTooLong", { count: instanceNameMax })
          return renameConnectionInstance({ path: { instance_id: connection.id }, body: { name: trimmed } })
        }, () => { setNotice("connections.nameSaved"); onUpdated() })
      }}>
        <div className="ns-field"><label htmlFor={`${ids}-name`}>{t("connections.instanceName")}</label>
          <Input id={`${ids}-name`} required maxLength={instanceNameMax} autoComplete="off" disabled={busy} value={draftName} onChange={event => setDraftName(event.target.value)} aria-describedby={`${ids}-name-help`} />
          <p className="ns-field-hint" id={`${ids}-name-help`}>{t("connections.renameHelp")}</p></div>
        <p className="ns-field-hint">{t("connections.renameOnlyHelp")}</p>
        <div className="ns-dialog-actions"><Button type="submit" disabled={busy || draftName.trim() === connection.name}>{rename.busy ? t("settings.saving") : t("connections.saveName")}</Button></div>
      </form>}
      {disconnect && admin && <div className="ns-empty"><h3>{t("connections.revokeCredentialsQuestion", { name: connection.name })}</h3><p>{t("connections.revokeCredentialsHelp")}</p><div className="ns-dialog-actions">
        <Button autoFocus variant="outline" disabled={busy} onClick={() => setDisconnect(false)}>{t("settings.cancel")}</Button>
        <Button variant="destructive" disabled={busy} onClick={() => void policy.run(() => disconnectOrganizationConnection({ path: { instance_id: connection.id } }), () => { setDisconnect(false); setNotice("connections.credentialsRevoked"); onUpdated() })}>{t("connections.revokeConfirm")}</Button>
      </div></div>}
    </>}
    {mode === "connect" && admin && (isScopedProvider(connection.provider)
      ? <ScopedConnectionSetup provider={connection.provider} connectionId={connection.id} initial={credentialReplacementSettings(connection.connected, connection.settings)} onDone={credentialDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
      : editableCredentials ? <ProductConnectionSetup connection={connection} initial={credentialReplacementSettings(connection.connected, connection.settings)} onDone={credentialDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
        : <div className="ns-empty" role="status"><h2>{t("connections.providerUnsupported")}</h2><Button variant="outline" onClick={() => onMode("manage")}>{t("connections.backAccount")}</Button></div>)}
    {mode === "settings" && admin && (isScopedProvider(connection.provider)
      ? <ScopedConnectionSetup provider={connection.provider} connectionId={connection.id} initial={connection.settings} editing onDone={settingsDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
      : editableCredentials ? <ProductConnectionSetup connection={connection} initial={connection.settings} editing onDone={settingsDone} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />
        : <div className="ns-empty" role="status"><h2>{t("connections.providerUnsupported")}</h2><Button variant="outline" onClick={() => onMode("manage")}>{t("connections.backAccount")}</Button></div>)}
    {mode === "repositories" && admin && connection.provider === "github" && <ProductRepositorySelection instanceId={connection.id} onDone={() => { onUpdated(); onMode("manage") }} onBack={() => onMode("manage")} onBusyChange={setNestedBusy} />}
    {!enrollment && <Button variant="outline" disabled={busy} onClick={onClose}>{t("settings.close")}</Button>}
  </DialogContent></Dialog>
}
function ProductConnectionSetup({ connection, initial, editing = false, onDone, onBack, onBusyChange }: { connection: OrganizationConnection; initial?: ConnectionSettings | null; editing?: boolean; onDone: () => void; onBack: () => void; onBusyChange: (busy: boolean) => void }) {
  const { t } = useI18n()
  const mutation = useMutation()
  const defaults = productConnectionInitialState(initial, editing)
  const [token, setToken] = useState(defaults.token), [organization, setOrganization] = useState(""), [appId, setAppId] = useState("")
  const [baseUrl, setBaseUrl] = useState(defaults.baseUrl), [projectIds, setProjectIds] = useState(defaults.projectIds)
  const [projectNumbers, setProjectNumbers] = useState(defaults.projectNumbers)
  const [libraryRefs, setLibraryRefs] = useState(defaults.libraryRefs)
  const [projectRefs, setProjectRefs] = useState(defaults.projectRefs)
  const [projectRefsInvalid, setProjectRefsInvalid] = useState(false)
  const projectRefsInput = useRef<HTMLTextAreaElement>(null)
  const [accountConsent, setAccountConsent] = useState(defaults.accountConsent)
  const [writeConsent, setWriteConsent] = useState(defaults.writeConsent)
  const [projectScope, setProjectScope] = useState<"projects" | "all">(defaults.projectScope)
  const id = useId(), provider = connection.provider, projectScoped = provider === "youtrack", planfix = provider === "planfix", piping = provider === "piping"
  const readAccount = provider === "sonarqube", accountScoped = provider === "gitlab" || readAccount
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
          <Button type="submit" disabled={mutation.busy}>{t("connections.saveSettings")}</Button>
        </form> : connection.oauth_configured &&
          <Button disabled={mutation.busy} onClick={() => void startOAuth()}>{t(connection.connected ? "connections.glitchtipReconnect" : "connections.glitchtipSignIn")}</Button>}
      {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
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
        const base = baseUrl.trim(), url = new URL(base)
        const endsInApi = url.pathname.replace(/\/+$/, "").endsWith(apiSuffix)
        if (url.protocol !== "https:" || url.username || url.password || /[?#]/.test(base) || endsInApi !== (piping || planfix)) {
          throw new InterfaceError(planfix ? "connections.planfixUrlHelp" : piping ? "connections.pipingUrlHelp" : "connections.invalidInstallationUrl")
        }
        if (planfix && url.pathname.replace(/\/+$/, "") !== "/rest") {
          throw new InterfaceError("connections.planfixUrlHelp")
        }
        const keepToken = editing && !token ? {} : { token }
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
            return updateOrganizationConnectionSettings({ path: { instance_id: connection.id }, body: accountSettingsBody(base, token, writeAccount ? writeConsent : undefined) })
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
          return connectOrganizationConnection({ path: { instance_id: connection.id }, body: { token, base_url: base, account_scope: "full" } })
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
            <Input id={`${id}-base`} type="url" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={2048} disabled={mutation.busy} value={baseUrl} onChange={event => { setBaseUrl(event.target.value); setWriteConsent(false) }} aria-describedby={`${id}-base-help`} />
            <p className="ns-field-hint" id={`${id}-base-help`}>{t(planfix ? "connections.planfixUrlHelp" : piping ? "connections.pipingUrlHelp" : "connections.installationUrlHelp", { suffix: apiSuffix })}</p></div>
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
        <div className="ns-field"><label>{libraryScoped ? t("connections.dedicatedKey") : t("connections.accessToken")}<Input type="password" autoComplete="off" required={!editing} minLength={editing ? 0 : 1} maxLength={libraryScoped || piping || planfix ? 4096 : 100000} disabled={mutation.busy} value={token} onChange={event => { setToken(event.target.value); if (planfix) setWriteConsent(false) }} /></label><p className="ns-field-hint">{editing ? t("connections.keepCredentialHelp") : libraryScoped ? t("connections.dedicatedKeyHelp") : t("connections.accessTokenHelp")}</p></div>
        {planfix && !editing && <div className="ns-field">
          <label className="check-label"><Checkbox checked={writeConsent} disabled={mutation.busy} onChange={event => setWriteConsent(event.target.checked)} aria-describedby={`${id}-planfix-write-help`} />{t("connections.planfixWriteConsent")}</label>
          <p className="ns-field-hint" id={`${id}-planfix-write-help`}>{t("connections.planfixWriteHelp")}</p>
        </div>}
        {accountScoped && !editing && <label className="check-label"><Checkbox checked={accountConsent} disabled={mutation.busy} onChange={event => setAccountConsent(event.target.checked)} />{t(readAccount ? "connections.readAccountConsent" : "connections.gitlabConsent")}</label>}
        {writeAccount && <label className="check-label"><Checkbox checked={writeConsent} disabled={mutation.busy} onChange={event => setWriteConsent(event.target.checked)} />{t("connections.sonarqubeWriteConsent")}</label>}
        <Button type="submit" disabled={mutation.busy || (accountScoped && !accountConsent)}>{editing ? t("connections.saveSettings") : libraryScoped ? t("connections.connectWithKey", { name }) : t("connections.connectWithToken", { name })}</Button>
      </form>
    </>}
    {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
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

function EnrollmentForm({ name, editing = false, onDone, onBack, onBusyChange, save, children }:
  EnrollmentActions & { name: string; editing?: boolean; save: () => Promise<unknown>; children: React.ReactNode }) {
  const { t } = useI18n()
  const mutation = useMutation()
  useEffect(() => { onBusyChange(mutation.busy); return () => onBusyChange(false) }, [mutation.busy, onBusyChange])
  const reason = mutation.reason
  const error = reason instanceof ApiError
    ? reason.status === 422 ? t("connections.scopedInvalid")
      : reason.status === 502 ? t("connections.scopedUnverified")
        : new ApiError("", reason.status, reason.kind).localizedMessage()
    : reason instanceof InterfaceError ? reason.message
      : reason ? t("connections.scopedUnexpected") : ""
  return <form className="ns-connection-setup ns-enrollment-form" onSubmit={event => {
    event.preventDefault()
    void mutation.run(save, onDone)
  }}>
    <div className="ns-enrollment-scroll">
      <fieldset className="ns-fields ns-enrollment-fields" disabled={mutation.busy}>{children}</fieldset>
    </div>
    <div className="ns-enrollment-footer">
      {error && <p className="ns-error" role="alert">{error}</p>}
      <div className="ns-dialog-actions">
        <Button type="button" variant="outline" disabled={mutation.busy} onClick={onBack}>{t("connections.scopedBack")}</Button>
        <Button type="submit" disabled={mutation.busy}>{mutation.busy ? t("settings.saving") : editing ? t("connections.saveSettings") : t("connections.connectNamed", { name })}</Button>
      </div>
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
        <Input id={`${id}-host`} autoFocus autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={253} value={host} onChange={event => setHost(event.target.value)} aria-describedby={`${id}-host-help`} />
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
  const [namespace, setNamespace] = useState(initial?.namespace ?? ""), [kinds, setKinds] = useState<KubernetesKind[]>(() => (initial?.kinds ?? []).filter((kind): kind is KubernetesKind => kubernetesKinds.includes(kind as KubernetesKind)))
  const selectKind = (kind: KubernetesKind, selected: boolean) => setKinds(previous => kubernetesKinds.filter(item => item === kind ? selected : previous.includes(item)))
  return <EnrollmentForm {...props} editing={editing} save={() => {
    const body = kubernetesConnectionBody({ apiServer, token: token || (editing ? "keep" : ""), caPem, namespace, kinds })
    if (!editing) return connectOrganizationConnection({ path: { instance_id: connectionId }, body })
    return updateOrganizationConnectionSettings({
      path: { instance_id: connectionId },
      body: { api_server: body.api_server, ca_pem: body.ca_pem, kinds: body.kinds, namespace: body.namespaces[0], ...(token ? { token } : {}) },
    })
  }}>
    <div className="ns-field"><label htmlFor={`${id}-server`}>{t("connections.kubernetesServer")}</label>
      <Input id={`${id}-server`} autoFocus type="url" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={2048} value={apiServer} onChange={event => setApiServer(event.target.value)} aria-describedby={`${id}-server-help`} />
      <p className="ns-field-hint" id={`${id}-server-help`}>{t("connections.kubernetesServerHelp")}</p></div>
    <div className="ns-field"><label htmlFor={`${id}-namespace`}>{t("connections.kubernetesNamespace")}</label>
      <Input id={`${id}-namespace`} autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={63} value={namespace} onChange={event => setNamespace(event.target.value)} aria-describedby={`${id}-namespace-help`} />
      <p className="ns-field-hint" id={`${id}-namespace-help`}>{t("connections.kubernetesNamespaceHelp")}</p></div>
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
      <Input id={`${id}-base`} autoFocus type="url" autoComplete="off" autoCapitalize="none" spellCheck={false} required maxLength={2048} value={baseUrl} onChange={event => setBaseUrl(event.target.value)} aria-describedby={`${id}-base-help`} />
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
  const [selected, setSelected] = useState<number[]>([]), [search, setSearch] = useState("")
  useEffect(() => { onBusyChange(mutation.busy); return () => onBusyChange(false) }, [mutation.busy, onBusyChange])
  useEffect(() => { if (resource.data && !initialized.current) { initialized.current = true; setSelected(resource.data.selected_ids) } }, [resource.data])
  return <LoadState resource={resource}>{data => {
    const rows = data.repositories.filter(row => contains(search, row.full_name))
    let installation: string | undefined
    try { installation = productRedirect(data.installation_url, location.origin) } catch {}
    return <form onSubmit={event => { event.preventDefault(); void mutation.run(() => selectGitHubRepositories({ path: { instance_id: instanceId }, body: { repository_ids: selected } }), onDone) }}>
      <p>{t("connections.chooseRepositoriesHelp")}</p>
      <Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("settings.searchRepositories")} searchPlaceholder={t("settings.searchRepositoriesPlaceholder")} />
      <div className="ns-fields">{rows.map(repo => <label className="check-label" key={repo.id}><Checkbox checked={selected.includes(repo.id)} disabled={mutation.busy} onChange={event => setSelected(previous => event.target.checked ? [...new Set([...previous, repo.id])] : previous.filter(id => id !== repo.id))} />{repo.full_name}</label>)}</div>
      {installation && <p className="ns-muted"><a className="ns-link" href={installation} target="_blank" rel="noreferrer">{t("connections.manageGithubRepositories")}</a>{t("connections.thenRefresh")}</p>}
      {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
      <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={mutation.busy} onClick={onBack}>{t("connections.back")}</Button><Button type="submit" disabled={mutation.busy || !selected.length}>{t("connections.saveRepositories")}</Button></div>
    </form>
  }}</LoadState>
}
function InputChannels({ onStartChat }: { onStartChat: () => void }) {
  const { t } = useI18n()
  const resource = useResource("/settings/input-channels", signal => listSettingsInputChannels({ signal }).then(({ data }) => data))
  return <LoadState resource={resource} errorTitle={t("connections.channelsLoadFailed")} showErrorDetails={false}>{channels => <>
    <ProductList label={t("connections.inputChannels")}>{channels.map(provider =>
      <ProductListRow key={provider} icon={MessageSquare} title={provider === "web" ? t("connections.webChat") : connectionProviderLabel(provider)}
        meta={t(provider === "web" ? "connections.webChannelHelp" : "connections.externalChannelHelp")}
        actions={provider === "web" && <Button variant="outline" size="sm" onClick={onStartChat}>{t("connections.openChat")}</Button>} />)}</ProductList>
    {!channels.some(provider => provider !== "web") && <p className="ns-help ns-footer-help">{t("connections.noExternalChannels")}</p>}
  </>}</LoadState>
}

function GeneralPage({ onPreferences, onOpenAppearance }: { onPreferences: (preferences: Partial<GeneralPreferences>) => void; onOpenAppearance: () => void }) {
  const { t } = useI18n()
  const resource = useResource("/settings/general", signal => getSettingsGeneral({ signal }).then(({ data }) => data))
  // The brand preview is browser-local, so it stays available while the
  // account preferences load or fail.
  return <>
    <section className="ns-appearance" aria-labelledby="settings-appearance-heading">
      <div className="ns-record">
        <div className="ns-record-copy"><h2 id="settings-appearance-heading">{t("settings.appearance")}</h2><p>{t("settings.appearanceDescription")}</p></div>
        <div className="ns-row-actions"><BrandPreview onOpen={onOpenAppearance} /></div>
      </div>
    </section>
    <LoadState resource={resource}>{data => <GeneralForm initial={data} onPreferences={onPreferences} />}</LoadState>
  </>
}

/** One row per published graph; hiding it changes only this account's composer list. */
export function GraphVisibilityList({ choices, hidden, disabled, onShow }: {
  choices: readonly GraphChoice[]; hidden: readonly string[]; disabled: boolean
  onShow: (id: string, shown: boolean) => void
}) {
  const { t } = useI18n()
  if (!choices.length) return <p className="ns-muted">{t("graphs.nonePublished")}</p>
  return <>{choices.map(choice => {
    const shown = choice.workspaceDefault || !hidden.includes(choice.graph.id)
    // The workspace default stays available, so its row is fixed rather than hidden.
    return <label className="ns-record" key={choice.graph.id}>
      <div className="ns-record-copy"><span className="ns-record-title">{choice.name}{choice.workspaceDefault && <span className="ns-badge">{t("graphs.optionDefault")}</span>}</span>
        <small>{t("graphs.revision", { number: formatNumber(choice.graph.revision) })}</small>
        {choice.workspaceDefault && <p>{t("settings.graphVisibilityDefault")}</p>}</div>
      <Checkbox aria-label={t("settings.graphVisibilityOption", { name: choice.name })} checked={shown}
        disabled={disabled || choice.workspaceDefault || (shown && hidden.length >= 100)}
        onChange={event => onShow(choice.graph.id, event.target.checked)} />
    </label>
  })}</>
}

function GeneralForm({ initial, onPreferences }: { initial: GeneralPreferences; onPreferences: (preferences: Partial<GeneralPreferences>) => void }) {
  const { t } = useI18n()
  const [preferences, setPreferences] = useState(initial)
  const [rum, setRum] = useState(rumConsent())
  const [notifState, setNotifState] = useState<NotificationSupportState>(() => notificationSupportState())
  useEffect(() => {
    const update = () => setRum(rumConsent())
    window.addEventListener("storage", update)
    return () => window.removeEventListener("storage", update)
  }, [])
  const mutation = useMutation()
  const custom = preferences.connection_ids !== null
  const accounts = useResource(custom ? "/connections" : null, loadConnections)
  const graphs = useResource("/settings/graphs", loadGraphChoices)
  const hiddenGraphIds = preferences.hidden_graph_ids
  const save = (patch: Partial<GeneralPreferences>) => {
    let updated: GeneralPreferences
    void mutation.run(async () => { updated = (await updateSettingsGeneral({ body: patch })).data }, () => {
      setPreferences(updated); onPreferences(patch)
    })
  }
  const showGraph = (id: string, shown: boolean) => save({
    hidden_graph_ids: shown ? hiddenGraphIds.filter(value => value !== id) : [...hiddenGraphIds, id],
  })
  return <>
    <div className="ns-records">
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.language")}</h2><p>{t("settings.languageDescription")}</p></div>
        <div className="ns-row-actions"><LanguageSelector showLabel /></div>
      </div>
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.messageDelivery")}</h2><p>{t("settings.messageDeliveryDescription")}</p></div>
        <div className="ns-row-actions"><Choice label={t("settings.messageDelivery")} value={preferences.delivery_mode} disabled={mutation.busy} onChange={value => save({ delivery_mode: value as GeneralPreferences["delivery_mode"] })}
          options={[{ value: "when_idle", label: t("settings.queueNext") }, { value: "asap", label: t("settings.sendNow") }]} /></div>
      </div>
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.rumTitle")}</h2><p>{t("settings.rumDescription")}</p></div>
        <div className="ns-row-actions"><Switch checked={rum === "granted"} aria-label={t("settings.rumTitle")}
          onCheckedChange={checked => { setRumConsent(checked ? "granted" : "denied"); setRum(rumConsent()) }} /></div>
      </div>
      {notifState !== "unsupported" && <div className="ns-record">
        <div className="ns-record-copy">
          <h2>{t("settings.notificationsTitle")}</h2>
          <p>{notifState === "denied" ? t("settings.notificationsDenied") : t("settings.notificationsDescription")}</p>
        </div>
        <div className="ns-row-actions"><Switch checked={notifState === "enabled"} disabled={notifState === "denied"} aria-label={t("settings.notificationsTitle")}
          onCheckedChange={checked => { void setNotificationsEnabled(checked).then(setNotifState) }} /></div>
      </div>}
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.connections")}</h2><p>{t("settings.connectionsDescription")}</p></div>
        <div className="ns-row-actions"><Choice label={t("settings.connectionPreference")} value={custom ? "custom" : "default"} disabled={mutation.busy} onChange={value => save({ connection_ids: value === "custom" ? [] : null })}
          options={[{ value: "default", label: t("settings.useChatDefaults") }, { value: "custom", label: t("settings.chooseConnections") }]} /></div>
      </div>
      {custom && <LoadState resource={accounts}>{rows => {
        const available = rows.filter(row => row.enabled)
        return available.length ? available.map(row => <label className="ns-record" key={row.id}>
          <div className="ns-record-copy"><span className="ns-record-title">{row.name}<span className="ns-badge">{connectionProviderLabel(row.kind)}</span><span className="ns-badge">{row.shared ? t("settings.shared") : t("settings.personal")}</span></span><p>{row.read_only ? t("settings.readOnly") : t("settings.canMakeChanges")}</p></div>
          <Checkbox aria-label={row.name} checked={preferences.connection_ids?.includes(row.id) ?? false} disabled={mutation.busy || (!preferences.connection_ids?.includes(row.id) && (preferences.connection_ids?.length ?? 0) >= 30)}
            onChange={event => save({ connection_ids: event.target.checked ? [...(preferences.connection_ids ?? []), row.id] : preferences.connection_ids?.filter(id => id !== row.id) ?? [] })} />
        </label>) : <p className="ns-muted">{t("settings.noConnections")}</p>
      }}</LoadState>}
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.graphVisibility")}</h2><p>{t("settings.graphVisibilityDescription")}</p></div></div>
      <LoadState resource={graphs}>{choices => <GraphVisibilityList choices={choices} hidden={hiddenGraphIds} disabled={mutation.busy} onShow={showGraph} />}</LoadState>
    </div>
    <p className="ns-help ns-footer-help">{t("settings.connectionsHelp")} <a className="ns-link" href="#settings/connections">{t("settings.manageConnections")}</a></p>
    {mutation.busy && <p className="ns-muted" role="status">{t("settings.saving")}</p>}
    {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
  </>
}

function ConnectionsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  const resource = useResource("/connections", loadConnections)
  const [search, setSearch] = useState(""), [filter, setFilter] = useState("all")
  const [editor, setEditor] = useState<Connection | "new" | null>(null), [disable, setDisable] = useState<Connection | null>(null)
  const supportedServices = connectionKinds.map(kind => ({ value: kind, label: connectionProviderLabel(kind) }))
  const connectionBody = (row: Connection) => connectionInput({ name: row.name, kind: row.kind, credential: "", shared: row.shared, read_only: row.read_only, enabled: row.enabled }, row.policy)
  return <LoadState resource={resource}>{data => {
    const services = [...new Map([...supportedServices, ...data.map(row => ({ value: row.kind, label: connectionProviderLabel(row.kind) }))].map(service => [service.value, service])).values()]
    const rows = data.filter(row => contains(search, row.name, row.kind, connectionProviderLabel(row.kind)) && (filter === "all" || row.kind === filter))
    return <><p className="ns-muted">{t("connections.chooseDefaults")} <a className="ns-link" href="#settings/general">{t("connections.generalPreferences")}</a>.</p>
      <Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("settings.searchConnections")} searchPlaceholder={t("settings.searchConnectionsPlaceholder")} filter={<Choice label={t("connections.service")} value={filter} onChange={setFilter} options={[{ value: "all", label: t("connections.allServices") }, ...services]} />}
        action={<Button onClick={() => setEditor("new")}><Plus />{t("connections.add")}</Button>} />
      {rows.length ? <DataTable<Connection> className="ns-registry-table ns-connections-table" label={t("settings.connections")} labels={labels} rows={rows} rowKey={row => row.instance_id} columns={[
        { id: "name", header: t("settings.name"), cell: row => <><strong>{row.name}</strong><small>{connectionProviderLabel(row.kind)} · {row.shared ? t("settings.shared") : t("settings.personal")} · {row.read_only ? t("settings.readOnly") : row.policy?.require_approval === false ? t("settings.canMakeChanges") : t("connections.changesRequireApproval")} · {row.owner_id === user.id ? t("connections.yourConnection") : t("connections.managedByAnother")} · {row.enabled ? t("settings.enabled") : t("settings.disabled")}</small></> },
        { id: "provider", header: t("connections.service"), cell: row => connectionProviderLabel(row.kind) },
        { id: "status", header: t("settings.status"), cell: row => <ProductStatus value={!row.enabled ? { tone: "disabled", label: t("settings.disabled") } : { tone: "success", label: t("settings.enabled") }} /> },
        { id: "actions", header: t("settings.actions"), align: "end", cell: row => row.owner_id === user.id && (!row.shared || user.role === "admin") ? <RowActions><RowAction name={t("settings.editNamed", { name: row.name })} label={t("settings.edit")} icon={Pencil} onClick={() => setEditor(row)} /></RowActions> : <span className="ns-muted">{row.owner_id === user.id ? t("connections.adminNeededForShared") : t("connections.managedByAnother")}</span> },
      ]} empty={null} />
        : <Empty filtered={Boolean(search) || filter !== "all"} noun="connections" onClear={() => { setSearch(""); setFilter("all") }} />}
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

const accountName = (row: Account) => row.display_name || row.username
const accountAccess = (row: Account) => row.enabled ? "enabled" : "disabled"

function UsersPage({ user }: { user: SettingsUser }) {
  const { t, locale } = useI18n()
  const labels = useTableLabels()
  const resource = useResource("/settings/users", loadUsers)
  const [search, setSearch] = useState("")
  const [roles, setRoles] = useState<string[]>([])
  const [access, setAccess] = useState<string[]>([])
  const [sort, setSort] = useState<TableSort>()
  const [editor, setEditor] = useState<Account | "new" | null>(null), [remove, setRemove] = useState<Account | null>(null)
  const resetTable = () => {
    setSearch("")
    setRoles([])
    setAccess([])
    setSort(undefined)
  }
  return <LoadState resource={resource}>{data => {
    const product = data.product
    const matchesRole = (row: Account) => !roles.length || roles.includes(row.role)
    const matchesAccess = (row: Account) => product || !access.length || access.includes(accountAccess(row))
    const searched = data.users.filter(row => contains(search, row.username, row.display_name, row.email))
    const rows = searched.filter(row => matchesRole(row) && matchesAccess(row))
    if (sort) {
      const collator = new Intl.Collator(locale, { numeric: true, sensitivity: "base" })
      const direction = sort.direction === "ascending" ? 1 : -1
      rows.sort((left, right) => direction * collator.compare(accountName(left), accountName(right)))
    }
    const columns: DataTableColumn<Account>[] = [
      {
        id: "name", header: t("settings.user"), sortable: true,
        cell: row => <><strong>{accountName(row)}{row.id === user.id ? ` ${t("settings.you")}` : ""}</strong><small>{row.email || row.username}</small><small className="ns-user-inline-meta">{row.role === "admin" ? t("settings.administrator") : t("settings.member")} · {product ? t("settings.organizationSignIn") : t(row.enabled ? "settings.enabled" : "settings.disabled")}</small></>,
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
        cell: row => <ProductStatus value={product
          ? { tone: "neutral", label: t("settings.organizationSignIn") }
          : { tone: row.enabled ? "success" : "disabled", label: t(row.enabled ? "settings.enabled" : "settings.disabled") }} />,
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
          const roleEmail = product && data.capabilities?.roles && Number.isSafeInteger(row.revision) ? row.email : undefined
          const mayEditLocalAccount = !product && data.capabilities?.update
          const mayDisable = data.capabilities?.delete && row.enabled && row.id !== user.id
          return <RowActions>
            {roleEmail
              ? <RowAction name={t("settings.editRoleNamed", { name: roleEmail })} label={t("settings.editRole")} icon={Shield} onClick={() => setEditor(row)} />
              : mayEditLocalAccount
                ? <RowAction name={t("settings.editNamed", { name: row.username })} label={t("settings.edit")} icon={Pencil} onClick={() => setEditor(row)} />
                : mayDisable
                  ? <RowAction name={t("connections.disableNamed", { name: row.username })} icon={Ban} onClick={() => setRemove(row)} />
                  : <div className="ns-muted"><CapabilityReason reason={data.capabilities?.reason} fallback={product && data.capabilities?.roles ? t("settings.roleEditDetailsMissing") : t("settings.editingUnavailable")} /></div>}
          </RowActions>
        },
      },
    ]
    const hasColumnFilters = roles.length > 0 || (!product && access.length > 0)
    return <><CapabilityNote {...data} />{product && <p className="ns-help">{t("settings.membersJoinHelp")}</p>}
      <Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("settings.searchUsers")} searchPlaceholder={t("settings.searchUsersPlaceholder")}
        action={data.capabilities?.create && <Button onClick={() => setEditor("new")}><Plus />{t("settings.addUser")}</Button>} />
      {rows.length ? <DataTable<Account> className="ns-users-table" label={t("settings.workspaceUsers")} labels={labels} columns={columns}
        rows={rows} rowKey={row => row.id} sort={sort} onSortChange={setSort} onClearAll={resetTable} empty={null} />
        : <Empty filtered={Boolean(search.trim()) || hasColumnFilters} noun="users" onClear={resetTable} />}
      {product && data.capabilities?.roles && editor && editor !== "new" && <Editor title={t("settings.editWorkspaceRole")} description={t("settings.editWorkspaceRoleHelp", { name: editor.email || editor.username })}
        initial={{ role: editor.role }} fields={[{ name: "role", label: t("settings.role"), type: "select", options: [{ value: "member", label: t("settings.member") }, { value: "admin", label: t("settings.administrator") }] }]}
        onSave={async values => {
          if (values.role === editor.role) return
          await updateProductUserRole({ body: { email: editor.email ?? "", role: values.role === "admin" ? "admin" : "member", revision: editor.revision ?? 0 } })
          resource.refresh(); window.dispatchEvent(new Event("taskonaut:access-changed"))
        }} onClose={() => setEditor(null)}>{busy => data.capabilities?.delete && editor.enabled && editor.id !== user.id && <Button type="button" variant="ghost" disabled={busy} onClick={() => setRemove(editor)}>{t("connections.disable")}</Button>}</Editor>}
      {!product && editor && <Editor title={editor === "new" ? t("settings.addUser") : t("settings.editUser")} description={editor === "new" ? t("settings.newUserHelp") : t("settings.editUserHelp")} initial={editor === "new" ? { username: "", display_name: "", password: "", role: "member", enabled: true } : { username: editor.username, display_name: editor.display_name, password: "", role: editor.role, enabled: editor.enabled }} fields={[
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
  const sessions = useResource("/sessions", loadSessions)
  const graph = useAgentGraphSelection(`${user.id}:${user.role}:${csrfToken()}`)
  const connections = useResource("/connections", loadConnections)
  if (sessions.error || connections.error || !sessions.data || !connections.data) return <Dialog open onOpenChange={open => { if (!open) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog"><DialogHeader><DialogTitle>{t("automation.new")}</DialogTitle><DialogDescription>{t("automation.chooseSessionGraph")}</DialogDescription></DialogHeader>
    {sessions.error || connections.error ? <><p className="ns-error" role="alert">{t("settings.unableToLoad")}</p><Button variant="outline" onClick={() => { sessions.refresh(); connections.refresh() }}>{t("settings.tryAgain")}</Button></> : <p role="status">{t("automation.loadingSessionsGraphs")}</p>}
  </DialogContent></Dialog>
  const eligible = sessions.data.filter(row => row.owner_id === user.id && !row.archived && !row.deleted && row.surface === "web" && row.visibility === "private")
  if (!eligible.length) return <Dialog open onOpenChange={open => { if (!open) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog"><DialogHeader><DialogTitle>{t("automation.new")}</DialogTitle><DialogDescription>{t("automation.createSessionFirst")}</DialogDescription></DialogHeader><Button variant="outline" onClick={onClose}>{t("settings.close")}</Button></DialogContent></Dialog>
  const availableConnections = connections.data.filter(row => row.enabled)
  return <Editor title={t("automation.new")} description={t("automation.editorDescription")} submitLabel={t("automation.create")} canSave={graph.ready}
    initial={{ name: "", prompt: "", session_id: eligible[0].id, interval_minutes: 1440 }} fields={values => [
      { name: "name", label: t("settings.name"), required: true, maxLength: 150 }, { name: "prompt", label: t("settings.instructions"), type: "textarea", required: true, maxLength: 100000 },
      { name: "session_id", label: t("settings.session"), type: "select", options: eligible.map(row => ({ value: row.id, label: row.title })) },
      { name: "interval_minutes", label: t("automation.repeatMinutes"), type: "number", required: true, min: 5, max: 525600 },
      ...availableConnections.filter(row => eligible.find(session => session.id === values.session_id)?.visibility === "private" || row.shared).map(row => ({ name: `connection:${row.id}`, label: row.read_only ? t("automation.useReadOnly", { name: row.name }) : t("automation.useConnection", { name: row.name }), type: "checkbox" as const })),
    ]} onSave={async values => {
      const selected = eligible.find(row => row.id === values.session_id)
      const selectedConnections = availableConnections.filter(row => values[`connection:${row.id}`] === true && (selected?.visibility === "private" || row.shared)).map(row => row.id)
      await createSettingsAutomation({ body: { name: String(values.name), prompt: String(values.prompt), session_id: String(values.session_id), graph_configuration: graph.admission(), interval_minutes: Number(values.interval_minutes), connections: selectedConnections } }); refresh()
    }} onClose={onClose}>{busy => <><AgentGraphSelectionNotice state={graph} admin={user.role === "admin"} /><AgentGraphSelectionControl state={graph} disabled={busy} /></>}</Editor>
}

function AutomationGraphEditor({ automation, user, onClose, refresh }: { automation: SettingsAutomation; user: SettingsUser; onClose: () => void; refresh: () => void }) {
  const { t } = useI18n()
  const graph = useAgentGraphSelection(`${user.id}:${user.role}:${csrfToken()}:${automation.id}:${automation.revision}`, undefined, true, automation.graph_configuration)
  return <Editor title={t("automation.configureNamed", { name: automation.name })} description={t("automation.configureHelp")} fields={[]} initial={{}} canSave={graph.ready}
    onClose={onClose} onSave={async () => { await updateSettingsAutomation({ path: { identity: automation.id }, body: { expected_revision: automation.revision, paused: true, graph_configuration: graph.admission() } }); refresh() }}>
    {busy => <><AgentGraphSelectionNotice state={graph} admin={user.role === "admin"} /><AgentGraphSelectionControl state={graph} disabled={busy} /></>}
  </Editor>
}

const automationStateLabel = (state: string) => ({ provisioning: t("automation.provisioning"), pending: t("automation.pending"), ready: t("automation.ready"), admitting: t("automation.admitting"), admitted: t("automation.admitted"), denied: t("automation.denied") } as Record<string, string>)[state] ?? state

function AutomationLogs({ automation, onClose }: { automation: SettingsAutomation; onClose: () => void }) {
  const { t } = useI18n()
  const resource = useResource(`/settings/automations/${encodeURIComponent(automation.id)}/logs`, signal => listSettingsAutomationLogs({ path: { identity: automation.id }, signal }).then(({ data }) => data))
  const returnFocus = useRef<HTMLElement | null>(document.activeElement instanceof HTMLElement ? document.activeElement : null)
  return <Dialog open onOpenChange={open => { if (!open) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" onCloseAutoFocus={event => { event.preventDefault(); returnFocus.current?.focus() }}>
    <DialogHeader><DialogTitle>{t("automation.historyNamed", { name: automation.name })}</DialogTitle><DialogDescription>{t("automation.historyHelp")}</DialogDescription></DialogHeader>
    <LoadState resource={resource}>{data => data.logs.length
      ? <ProductRunHistory label={t("automation.runHistory")} rows={data.logs.map(row => ({
        key: row.id,
        at: dateTime(row.created_at),
        status: { tone: automationRunTone(row.status), label: automationRunStatus({ status: row.status, outcome: row.status }) },
        href: row.turn_id ? `#${encodeURIComponent(automation.session_id)}` : undefined,
      }))} />
      : <ProductListEmpty kind="records" title={t("automation.noExecutions")} />}</LoadState>
    <Button variant="outline" disabled={resource.loading} onClick={resource.refresh}><RefreshCw />{t("automation.refreshHistory")}</Button>
  </DialogContent></Dialog>
}

function AutomationsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const resource = useResource("/settings/automations", signal => listSettingsAutomations({ signal }).then(({ data }) => data))
  const [search, setSearch] = useState(""), [filter, setFilter] = useState("all")
  const [create, setCreate] = useState(false), [remove, setRemove] = useState<SettingsAutomation | null>(null), [logs, setLogs] = useState<SettingsAutomation | null>(null)
  const [configure, setConfigure] = useState<SettingsAutomation | null>(null)
  const mutation = useMutation()
  return <LoadState resource={resource}>{data => {
    const rows = data.automations.filter(row => contains(search, row.name, row.prompt) && (filter === "all" || (filter === "paused" ? row.paused : !row.paused)))
    return <><CapabilityNote {...data} /><Toolbar search={search} setSearch={setSearch} count={rows.length} resource={resource} searchLabel={t("automation.search")} searchPlaceholder={t("automation.searchPlaceholder")}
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
       </ProductListRow>)}</ProductList> : <Empty filtered={Boolean(search) || filter !== "all"} noun="automations" onClear={() => { setSearch(""); setFilter("all") }} description={t(data.capabilities?.create ? "automation.createHelp" : "automation.createUnavailableHelp")} />}
      {create && <AutomationEditor user={user} refresh={resource.refresh} onClose={() => setCreate(false)} />}
      {configure && <AutomationGraphEditor automation={configure} user={user} refresh={resource.refresh} onClose={() => setConfigure(null)} />}
      {logs && <AutomationLogs automation={logs} onClose={() => setLogs(null)} />}
      {remove && <Confirm title={t("settings.deleteNamedQuestion", { name: remove.name })} description={t("automation.deleteHelp")} label={t("automation.delete")} onConfirm={async () => { await deleteSettingsAutomation({ path: { identity: remove.id } }); resource.refresh() }} onClose={() => setRemove(null)} />}
    </>
  }}</LoadState>
}

function LensStatus() {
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
    <div className="ns-section-heading"><h2>{t("settings.lensExport")}</h2><Button type="button" variant="ghost" aria-label={t("settings.lensRefresh")} aria-disabled={resource.loading} onClick={() => { if (!resource.loading) resource.refresh() }}><RefreshCw size={16} aria-hidden="true" />{t("automation.refresh")}</Button></div>
    <p className="ns-muted">{t("settings.lensHelp")}</p>
    <p role={resource.error ? "alert" : "status"}>{resource.error || (status ? `${status.state === "unavailable" ? `${t("billing.unavailable")}: ` : ""}${reason}. ${outcome}.` : t("settings.lensLoading"))}</p>
  </section>
}

function AuthenticationPage({ userId }: { userId: string }) {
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
    <p><strong>{t("settings.authEffectivePolicy")}</strong> {labels[data.login_policy]}</p>
    <p><strong>{t("settings.authCredentialKind")}</strong> {t(data.local_credential_kind === "accounts" ? "settings.authAccounts" : "settings.authWorkspacePassword")}</p>
    {data.sso_ready && <p><strong>{t("settings.authSsoProvider")}</strong> {data.sso_display_name}</p>}
    {data.access_enabled ? <p className="ns-notice">{t("settings.authAccessManaged")}</p>
      : data.local_credential_kind === "accounts" ? <p className="ns-notice">{t("settings.authStandalone")}</p> : <>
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

function OverviewPage({ user, navigate }: { user: SettingsUser; navigate: (page: string) => void }) {
  const { t } = useI18n()
  return <>
    <nav className="ns-overview" aria-label={t("settings.sections")}>
      {settingsNavigation(user.role).map(({ group, sections }) => <section key={group.id}
        className="ns-overview-group" aria-labelledby={`settings-group-${group.id}`}>
        <h2 id={`settings-group-${group.id}`}>{t(group.labelKey)}</h2>
        <ul className="ns-overview-list" role="list">
          {sections.map(section => <li key={section.id}>
            <SettingsLink page={section.id} navigate={navigate} className="ns-overview-link"
              aria-labelledby={`settings-link-${section.id}`} aria-describedby={`settings-description-${section.id}`}>
              <span className="ns-overview-copy">
                <strong id={`settings-link-${section.id}`}>{t(section.labelKey)}</strong>
                <span id={`settings-description-${section.id}`}>{t(section.descriptionKey)}</span>
              </span>
              <ChevronRight size={16} aria-hidden="true" />
            </SettingsLink>
          </li>)}
        </ul>
      </section>)}
    </nav>
    {user.role === "admin" && <LensStatus key={user.id} />}
  </>
}

function SettingsLink({ page, navigate, children, ...props }: { page: string; navigate: (page: string) => void; children: React.ReactNode } & Omit<React.ComponentProps<"a">, "href" | "onClick">) {
  return <a {...props} href={`#settings/${page}`} onClick={event => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return
    event.preventDefault(); navigate(page)
  }}>{children}</a>
}

export function SettingsPage({ user, page, productMode = "standalone", onNavigate, onStartChat, onPreferences }: SettingsPageProps) {
  const { t } = useI18n()
  const target = settingsPageTarget(page)
  const destination = target.section
  const current = target.id
  const views = current === "connections" ? connectionViews(productMode) : []
  const view = views.find(item => item.path === target.path.join("/"))
  const heading = useRef<HTMLHeadingElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const graphId = current === "agent-graphs" ? target.path[0] : undefined
  const graphRevision = current === "agent-graphs" && target.path[1] === "revisions" ? target.path[2] : undefined
  const graphEditor = Boolean(graphId) && user.role === "admin"
  const title = graphEditor ? t("settings.processEditor") : current === "overview" ? t("settings.title") : current === "connections" && target.path.length
    ? t(view?.labelKey ?? "settings.pageNotFound") : destination ? t(destination.labelKey) : t("settings.pageNotFound")
  const reportPage = user.role === "admin" && (current === "performance" || current === "usage")
  useEffect(() => {
    heading.current?.focus(); content.current?.scrollTo({ top: 0 })
  }, [current, graphId, graphRevision, view?.path])
  useDocumentTitle(title)
  const navigate = onNavigate
  const parent = graphEditor
    ? { page: "agent-graphs", label: t("shell.processes") }
    : { page: "overview", label: t("settings.title") }
  return <div className="native-settings">
    <a className="ns-skip" href="#native-settings-content" onClick={event => { event.preventDefault(); heading.current?.focus() }}>{t("settings.skipToContent")}</a>
    <div className="ns-breadcrumb">
      <nav className="ns-breadcrumb-path" aria-label={t("settings.breadcrumb")}>
        {current === "overview" || (current === "agent-graphs" && !graphEditor)
          ? <span aria-current="page">{title}</span>
          : <><SettingsLink page={parent.page} navigate={navigate}>{parent.label}</SettingsLink><ChevronRight size={14} aria-hidden="true" /><span title={title} aria-current="page">{title}</span></>}
      </nav>
    </div>
      <div className="ns-content" id="native-settings-content" ref={content} data-layout={graphEditor ? "workbench" : destination?.layout ?? "list"}>{!reportPage && !graphEditor
        && <header className="ns-page-heading"><h1 ref={heading} tabIndex={-1}>{title}</h1>{destination && current !== "general" && (current !== "connections" || !target.path.length) && <p>{t(destination.descriptionKey)}</p>}</header>}
        {current === "connections" && <nav className="ns-connection-views" aria-label={t("settings.connections")}>{views.map(item =>
          <Button key={item.path} asChild variant={view === item ? "secondary" : "ghost"} size="sm">
            <SettingsLink page={item.path ? `connections/${item.path}` : "connections"} navigate={navigate} aria-current={view === item ? "page" : undefined}>{t(item.labelKey)}</SettingsLink>
          </Button>)}</nav>}
        <div key={`${user.id}:${productMode}:${page}`}>
          <Suspense fallback={<p className="ns-muted" role="status">{t("nav.loading")}</p>}>
          {destination?.adminOnly && user.role !== "admin" ? <div className="ns-empty" role="alert"><Shield size={24} /><h2>{t("settings.adminRequired")}</h2><p>{t("settings.adminExplanation")}</p><Button variant="outline" onClick={() => navigate("overview")}>{t("settings.backOverview")}</Button></div>
            : current === "overview" ? <OverviewPage user={user} navigate={navigate} />
              : current === "general" ? <GeneralPage onPreferences={onPreferences} onOpenAppearance={() => navigate("appearance")} />
              : current === "appearance" ? <AppearancePage canEdit={user.role === "admin"} />
              : current === "authentication" ? <AuthenticationPage key={user.id} userId={user.id} />
              : current === "agent-graphs" ? <AgentGraphsPage graphId={graphId} revision={graphRevision} navigate={navigate} headingRef={graphEditor ? heading : undefined} productMode={productMode} />
              : current === "skills" ? productMode === "existing" ? <ProductSkillsPage /> : <SkillsPage user={user} />
                : current === "automations" ? productMode === "existing" ? <ProductAutomationsPage userId={user.id} /> : <AutomationsPage user={user} />
                   : view?.path === "" ? productMode === "existing" ? <ProductConnectionsPage user={user} /> : <ConnectionsPage user={user} />
                   : view?.path === "channels" ? <InputChannels onStartChat={() => onStartChat(false)} />
                      : current === "secrets" ? productMode === "existing" ? <ProductSecretsPage user={user} /> : <SecretsPage user={user} />
                        : current === "users" ? <UsersPage user={user} />
                          : current === "performance" || current === "usage" ? <AnalyticsPage kind={current} productMode={productMode} headingRef={heading} />
                             : <div className="ns-empty"><p>{t("settings.pageMissing")}</p><Button variant="outline" onClick={() => navigate("overview")}>{t("settings.backOverview")}<ArrowRight /></Button></div>}
          </Suspense>
        </div>
      </div>
  </div>
}
