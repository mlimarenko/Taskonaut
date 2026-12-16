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
import { ProductList, ProductListCount, ProductListEmpty, ProductListPages, ProductListRow, ProductListSearch, ProductRunHistory, ProductStatus, RefreshButton, automationRunTone, automationStatusValue, connectionStatus, credentialStatus, settingsAutomationCondition, useListSearch, useRemoteListSearch, type ListActionRef, type ListSearch, type ProductStatusValue } from "./product-list"
import { automationRunStatus } from "./automation-helpers.js"
import { LanguageSelector } from "./language-selector"
import { PreferenceRetry } from "./preference-retry"
import { formatDate, formatNumber, InterfaceError, localizedError, t, useI18n } from "./i18n"
import type { GeneralPreferences } from "./general-preferences"
import { refreshRum, rumPreference, setRumConsent, subscribeRum } from "./rum"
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
import { connectionProviderLabel } from "./connection-instances"
import { ToolboxSettingsEditor } from "./toolbox-settings"
import { SourceHeading, SourcePicker, useToolboxProfiles } from "./toolbox-catalog"
import { readActionLabel } from "./tool-labels"
import { ConnectorPicker } from "./connector-picker"
import { AgentGraphSelectionControl, AgentGraphSelectionNotice, loadGraphChoices, useAgentGraphSelection } from "./agent-graph-selection"
import type { GraphChoice } from "./agent-graph-selection-state"
import { connectionViews, settingsNavigation, settingsPageTarget, settingsSectionVisible } from "./settings-navigation"
import { AppearancePage, BrandPreview } from "./brand-picker"

const AnalyticsPage = deferredView(() => import("./analytics"), module => module.AnalyticsPage)
const ProductAutomationsPage = deferredView(() => import("./product-automations"), module => module.ProductAutomationsPage)
const AgentGraphsPage = deferredView(() => import("./agent-graphs"), module => module.AgentGraphsPage)
const DeliveryCheckStatusPage = deferredView(() => import("./delivery-check-status"), module => module.DeliveryCheckStatusPage)

type SettingsPageProps = { user: SettingsUser; page: string; accessRevision: number; productMode?: "standalone" | "existing"; onNavigate: (page: string) => void; onStartChat: (privateChat: boolean) => void; onPreferences: (preferences: Partial<GeneralPreferences>) => void }
type Capabilities = { read?: boolean; create?: boolean; update?: boolean; delete?: boolean; roles?: boolean; preferences?: boolean; review?: boolean; reason?: string; runtime_available?: boolean; shared?: boolean; run?: boolean; agent_access?: boolean }
type Collection = { capabilities?: Capabilities; reason?: string }
type CredentialDraft = {
  provider: CredentialProvider["id"]; label: string; name: string; format: "env" | "file"; env_var: string
  scope: string; lifetime: string; root_id: string; expires_at: string; value: string
}
/** A row of either directory: local accounts, or product members (who also carry email and role revision). */
type Account = Pick<SettingsAccount, "id" | "username" | "display_name" | "role" | "enabled"> & Partial<Pick<ProductDirectoryUser, "email" | "revision">> & { kind: "local" | "organization" }
type UserDirectory = { users: Account[]; product: boolean; note?: string } & Collection
async function loadUsers(signal: AbortSignal): Promise<UserDirectory> {
  const { data } = await listSettingsUsers({ signal })
  return "source" in data
    ? {
        users: [
          ...data.users.map(row => ({ ...row, kind: "organization" as const })),
          ...data.local_users.map(row => ({ ...row, kind: "local" as const })),
        ],
        product: true, note: data.note, capabilities: data.capabilities,
      }
    : { users: data.users.map(row => ({ ...row, kind: "local" as const })), product: false, capabilities: data.capabilities }
}
type Connection = ConnectionView
const loadConnections = async (signal: AbortSignal) => (await listConnections({ signal })).data
const connectionKinds = ["github", "linear", "notion", "slack"] as const
function connectionInput(values: FormValues, policy: ConnectionPolicy): ConnectionInputWritable {
  const kind = connectionKinds.find(item => item === values.kind)
  if (!kind) throw new InterfaceError("connections.chooseSupportedService")
  return {
    name: String(values.name ?? ""), kind, credential: String(values.credential ?? ""),
    shared: values.shared === true, read_only: values.read_only === true, enabled: values.enabled === true, policy,
  }
}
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

function LoadState<T>({ resource, children, errorTitle, showErrorDetails = true }: {
  resource: Resource<T>; children: (data: T) => React.ReactNode; errorTitle?: string; showErrorDetails?: boolean
}) {
  const { t } = useI18n()
  const content = useRef<HTMLDivElement>(null)
  const retryButton = useRef<HTMLButtonElement>(null)
  const retryPending = useRef(false)
  const rememberFocus = React.useCallback((panel: HTMLDivElement | null) => {
    if (!panel) return
    return () => { retryPending.current = panel.contains(document.activeElement) }
  }, [])
  const { data, error, loading, refresh } = resource
  useEffect(() => {
    if (loading || !retryPending.current) return
    retryPending.current = false
    if (error && (document.activeElement === content.current || focusUnclaimed())) retryButton.current?.focus()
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
      : <div ref={rememberFocus} aria-busy={loading}>{children(data)}</div>}
  </div>
}

function Toolbar({ search, count: total, resource, filter, action, searchLabel, searchPlaceholder, refreshDisabled }: {
  refreshDisabled?: boolean
  search?: ListSearch; count?: number; resource: { loading: boolean; refresh: () => void; error?: string }
  filter?: React.ReactNode; action?: React.ReactNode; searchLabel: string; searchPlaceholder: string
}) {
  const { t } = useI18n()
  return <div className="ns-toolbar">
    {search && <ProductListSearch label={searchLabel} placeholder={searchPlaceholder} search={search} />}
    {filter}{total !== undefined && <ProductListCount shown={total} />}
    <RefreshButton disabled={refreshDisabled || search?.query?.kind === "blocked"} loading={resource.loading} retry={Boolean(resource.error)} onClick={resource.refresh} aria-label={t("settings.refreshSettings")}>{t("automation.refresh")}</RefreshButton>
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
function RowAction({ name, label, icon: Icon, onClick, ref }: {
  name: string; label?: string; icon: LucideIcon; onClick: () => void; ref?: React.Ref<HTMLButtonElement>
}) {
  return <Tooltip>
    <TooltipTrigger asChild>
      <Button ref={ref} size={label ? "sm" : "icon-sm"} variant="ghost" className="ns-row-action" aria-label={name} onClick={onClick}>
        <Icon aria-hidden="true" />{label && <span className="ns-row-action-label">{label}</span>}
      </Button>
    </TooltipTrigger>
    <TooltipContent sideOffset={6} collisionPadding={8}>{name}</TooltipContent>
  </Tooltip>
}

function RowActions({ children }: { children: React.ReactNode }) {
  return <div className="ns-row-actions">{children}</div>
}

function DialogError({ message, busy }: { message: string; busy?: boolean }) {
  const alert = useRef<HTMLParagraphElement>(null)
  const submitting = useRef<Element | null>(null)
  useLayoutEffect(() => {
    if (busy) submitting.current = document.activeElement
    const node = alert.current
    if (node && (focusUnclaimed() || document.activeElement === submitting.current || document.activeElement === node.closest('[role="dialog"]'))) {
      node.focus()
    }
  }, [busy, message])
  return message ? <p className="ns-error" role="alert" ref={alert} tabIndex={-1}>{message}</p> : null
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
    return <div className="ns-field" key={field.name}>
      {field.type === "checkbox" ? <label className="check-label"><Checkbox id={fieldId} checked={values[field.name] === true} disabled={disabled} onChange={event => change(event.target.checked)} />{field.label}</label>
        : <><label htmlFor={fieldId}>{field.label}</label>
          {field.type === "textarea" ? <Textarea id={fieldId} rows={8} value={String(values[field.name] ?? "")} required={field.required} maxLength={field.maxLength} disabled={disabled} aria-describedby={field.hint ? hintId : undefined} onChange={event => change(event.target.value)} />
            : field.type === "select" ? <Choice id={fieldId} label={field.label} value={String(values[field.name] ?? "")} options={field.options ?? []} disabled={disabled} onChange={change} />
              : <Input id={fieldId} type={field.type ?? "text"} value={String(values[field.name] ?? "")} required={field.required} min={field.min} max={field.max} minLength={field.minLength} maxLength={field.maxLength} pattern={field.pattern} disabled={disabled} autoComplete={field.type === "password" ? "new-password" : "off"} aria-describedby={field.hint ? hintId : undefined} onChange={event => change(field.type === "number" && event.target.value !== "" ? Number(event.target.value) : event.target.value)} />}</>}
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
  const opener = useRef<HTMLElement | null>(document.activeElement instanceof HTMLElement ? document.activeElement : null)
  const focus = useDialogFocusReturn(opener, focusUnclaimed)
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) onClose() }}>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" {...focus} onEscapeKeyDown={keepSessionSearchOpen}>
      <DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>{description}</DialogDescription></DialogHeader>
      <form onSubmit={event => { event.preventDefault(); if (canSave) { if (confirmSave?.when(values)) setConfirming(true); else void mutation.run(() => onSave(values), onClose) } }}>
        <EditorFields fields={typeof fields === "function" ? fields(values) : fields} values={values} setValues={setValues} busy={mutation.busy} />
        {children?.(mutation.busy)}
        <DialogError message={mutation.error} />
        <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={mutation.busy} onClick={onClose}>{t("settings.cancel")}</Button><Button type="submit" disabled={mutation.busy || !canSave}>{mutation.busy ? t("settings.saving") : submitLabel ?? t("settings.save")}</Button></div>
      </form>
      {confirming && confirmSave && <Confirm title={confirmSave.title} description={confirmSave.description} label={confirmSave.label} onConfirm={() => onSave(values)} onClose={() => setConfirming(false)} onSuccess={onClose} />}
    </DialogContent>
  </Dialog>
}

function MutationWait() {
  const { t } = useI18n()
  const [delayed, setDelayed] = useState(false)
  useEffect(() => {
    const timer = window.setTimeout(() => setDelayed(true), 15_000)
    return () => window.clearTimeout(timer)
  }, [])
  useLayoutEffect(() => {
    if (delayed && document.activeElement?.matches('button[aria-busy="true"]')) {
      document.activeElement.scrollIntoView({ block: "nearest" })
    }
  }, [delayed])
  return delayed ? <Notice role="status">
    {t("settings.confirmDelayed")}
    <Button type="button" variant="outline" onClick={() => location.reload()}>{t("nav.reloadPage")}</Button>
  </Notice> : null
}

function Confirm({ title, description, label, onConfirm, onClose, onSuccess, returnTo }: {
  title: string; description: string; label: string; onConfirm: () => Promise<unknown>; onClose: () => void; onSuccess?: () => void
  /** Stable focus target when the action removes the control that opened this dialog. */
  returnTo?: React.RefObject<HTMLElement | null>
}) {
  const { t } = useI18n()
  const mutation = useMutation()
  const returnFocus = useRef<HTMLElement | null>(null)
  const focus = useDialogFocusReturn(returnFocus, focusUnclaimed)
  useEditorEscape(true, () => { if (!mutation.busy) onClose() })
  function confirmed() {
    if (returnTo?.current) returnFocus.current = returnTo.current
    if (onSuccess) onSuccess()
    else onClose()
  }
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={mutation.busy ? undefined : t("common.close")} className="native-settings-dialog" {...focus}>
    <DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>{description}</DialogDescription></DialogHeader>
    <DialogError message={mutation.error} busy={mutation.busy} />
    {mutation.busy && <MutationWait />}
    <div className="ns-dialog-actions">
      <Button variant="outline" disabled={mutation.busy} onClick={onClose}>{t("settings.cancel")}</Button>
      <Button variant="destructive" aria-busy={mutation.busy} aria-disabled={mutation.busy} onClick={mutation.busy ? undefined : () => void mutation.run(onConfirm, confirmed)}>{mutation.busy ? t("settings.saving") : label}</Button>
    </div>
  </DialogContent></Dialog>
}

function SkillsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  const resource = useResource("/settings/skills", signal => listSettingsSkills({ signal }).then(({ data }) => data))
  const search = useListSearch(), [scope, setScope] = useState("all")
  const [editor, setEditor] = useState<SettingsSkill | "new" | null>(null), [remove, setRemove] = useState<SettingsSkill | null>(null)
  return <LoadState resource={resource}>{data => {
    const rows = data.skills.filter(row => contains(search.value, row.name, row.description, row.content) && (scope === "all" || row.scope === scope))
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
      <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchSkills")} searchPlaceholder={t("settings.searchNameOrDescription")} filter={<Choice label={t("settings.skillScope")} value={scope} onChange={setScope} options={scopeOptions()} />}
        action={data.capabilities?.create && <Button onClick={() => setEditor("new")}><Plus />{t("settings.newSkill")}</Button>} />
      {rows.length ? <DataTable<SettingsSkill> className={`ns-registry-table ns-skills-table${hasActions ? "" : " ns-skills-table-readonly"}`} label={t("settings.navSkills")} labels={labels} rows={rows} rowKey={row => row.id}
        columns={columns} empty={null} /> : <Empty filtered={Boolean(search.value.trim()) || scope !== "all"} noun="skills" onClear={() => { search.clear(); setScope("all") }} />}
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
  const search = useListSearch(), [scope, setScope] = useState("all")
  const [editor, setEditor] = useState<SettingsSecret | "new" | null>(null), [remove, setRemove] = useState<SettingsSecret | null>(null)
  return <LoadState resource={resource}>{data => {
    const rows = data.secrets.filter(row => contains(search.value, row.name, row.description) && (scope === "all" || row.scope === scope))
    const editable = (row: SettingsSecret) => row.editable !== false && (row.scope === "personal" || user.role === "admin")
    return <><p className="ns-help">{t("settings.secretsConnectionsHelp")} <a className="ns-link" href="#settings/connections">{t("settings.connections")}</a>.</p>
      <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchSecrets")} searchPlaceholder={t("settings.searchNameOrDescription")} filter={<Choice label={t("settings.secretScope")} value={scope} onChange={setScope} options={scopeOptions().filter(item => item.value !== "bundled")} />}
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
        : <Empty filtered={Boolean(search.value.trim()) || scope !== "all"} noun="secrets" onClear={() => { search.clear(); setScope("all") }} description={t("settings.secretsEmptyHelp")} action={data.capabilities?.create ? <Button onClick={() => setEditor("new")}><Plus />{t("settings.addSecret")}</Button> : undefined} />}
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
  const search = useListSearch(), [scope, setScope] = useState("all")
  const [editor, setEditor] = useState<{ secret?: CredentialSecretMetadata; onePassword?: boolean } | null>(null), [revoke, setRevoke] = useState<CredentialSecretMetadata | null>(null)
  return <LoadState resource={resource}>{data => {
    const rows = data.secrets.filter(secret => contains(search.value, secret.label, secret.name, secret.provider) && (scope === "all" || (secret.scope === "organization" ? "organization" : "personal") === scope))
    return <>
      {!data.capabilities && <p className="ns-notice">{t("settings.credentialReadOnly")}</p>}
      {data.note && <p className="ns-notice">{data.note}</p>}
      <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchCredentials")} searchPlaceholder={t("settings.searchCredentialsPlaceholder")} filter={<Choice label={t("settings.credentialScope")} value={scope} onChange={setScope} options={[{ value: "all", label: t("settings.allScopes") }, { value: "personal", label: t("settings.personal") }, { value: "organization", label: t("settings.organization") }]} />}
        action={data.capabilities?.create && <><Button variant="outline" onClick={() => {
          const saved = data.secrets.filter(secret => secret.provider === "generic" && secret.name === "1password-shared" && secret.format === "env")
          if (saved.length === 1 && saved[0].can_manage) setEditor({ secret: saved[0], onePassword: true })
          else if (!saved.length) setEditor({ onePassword: true })
          else { search.setValue("1password-shared"); setScope("all") }
        }}>{t("settings.save1PasswordAccess")}</Button><Button onClick={() => setEditor({})}><Plus />{t("settings.addCredential")}</Button></>} />
      {rows.length ? <ProductSecretRows secrets={rows} providers={data.providers} capabilities={data.capabilities} onEdit={secret => setEditor({ secret, onePassword: secret.name === "1password-shared" && secret.format === "env" })} onRevoke={setRevoke} /> : <Empty filtered={Boolean(search.value.trim()) || scope !== "all"} noun="saved credentials" onClear={() => { search.clear(); setScope("all") }} description={t("settings.credentialsEmptyHelp")} action={data.capabilities?.create ? <Button onClick={() => setEditor({})}><Plus />{t("settings.addCredential")}</Button> : undefined} />}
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
  const focus = useDialogFocusReturn(opener, focusUnclaimed)
  const existingScope = existing?.scope === "session" ? "personal" : existing?.scope ?? ""
  const [draft, setDraft] = useState<CredentialDraft>({
    provider: existing ? inventory.providers.find(item => item.id === existing.provider)?.id ?? "generic" : onePassword ? "generic" : inventory.providers[0]?.id ?? "generic",
    label: existing?.label || (onePassword ? "1Password Shared" : ""), name: existing?.name || (onePassword ? "1password-shared" : ""),
    format: existing?.format === "file" ? "file" : "env", env_var: existing?.env_var || "", scope: existingScope,
    lifetime: existing?.lifetime || (existing ? existing.scope === "session" ? "session" : "persistent" : ""), root_id: existing?.root_id || "", expires_at: existing?.expires_at || "", value: "",
  })
  const [expiry, setExpiry] = useState(onceUtcInput(existing?.expires_at || null))
  const [variables, setVariables] = useState<{ key: string; value: string; id: string }[]>([{ key: onePassword ? "OP_SERVICE_ACCOUNT_TOKEN" : "", value: "", id: crypto.randomUUID() }])
  const file = useRef<FilePickerHandle>(null)
  const sessionOnly = draft.lifetime === "session"
  const roots = useSessionChoices(!sessionOnly ? null : draft.scope === "organization" ? "root_titles" : "personal_root_titles", draft.root_id)
  // The catalog can confirm an existing binding to an archived root. It is not a new choice.
  const savedBinding = existing?.root_id && existing.root_id === draft.root_id && existingScope === draft.scope && !roots.denied
  const selectedLabel = roots.selected?.label ?? (savedBinding ? t("settings.previouslySavedSession") : undefined)
  const rootMissing = sessionOnly && Boolean(draft.root_id) && !selectedLabel
  const change = (patch: Partial<CredentialDraft>) => setDraft(previous => ({ ...previous, ...patch }))
  const generic = draft.provider === "generic", supportedScopes = inventory.capabilities?.scopes ?? []
  const provider = inventory.providers.find(item => item.id === draft.provider)
  let setup: string | undefined
  try { if (provider?.setup_url?.startsWith("https://")) setup = productRedirect(provider.setup_url, location.origin) } catch {}
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) onClose() }}><DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog" {...focus}
    onEscapeKeyDown={event => {
      if (mutation.busy) event.preventDefault()
      else keepSessionSearchOpen(event)
    }}>
    <DialogHeader><DialogTitle>{existing ? t("settings.editSavedAccess") : onePassword ? t("settings.save1Password") : t("settings.saveCredential")}</DialogTitle><DialogDescription>{t("settings.credentialAccessHelp")}</DialogDescription></DialogHeader>
    {inventory.capabilities?.native_execution === false && <p className="ns-notice">{t("settings.credentialExecutionUnavailable")}</p>}
    <form className="ns-fields" onSubmit={event => { event.preventDefault(); void mutation.run(async () => {
      if (rootMissing) throw new InterfaceError("settings.credentialChooseSession")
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
      <div className="ns-field"><label htmlFor={`${id}-label`}>{t("settings.displayName")}</label><Input id={`${id}-label`} required maxLength={80} disabled={mutation.busy} value={draft.label} onChange={event => change({ label: event.target.value })} /></div>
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
      {sessionOnly && <SessionChoice sessions={roots} label={t("settings.session")} name={t("settings.credentialSession")}
        value={rootMissing ? "" : draft.root_id} selectedLabel={selectedLabel} disabled={mutation.busy}
        emptyMessage={t("settings.noAvailableSessions")} help={t(rootMissing ? "settings.credentialChooseSession" : "settings.credentialChooseChat")}
        onChange={value => change({ root_id: value })} />}
      <div className="ns-field"><label htmlFor={`${id}-expiry`}>{t("settings.providerExpiry")}</label><Input id={`${id}-expiry`} type="datetime-local" step={1} disabled={mutation.busy} value={expiry} onChange={event => setExpiry(event.target.value)} /><p className="ns-field-hint">{t("settings.providerExpiryHelp")}</p></div>
      <DialogError message={mutation.error} />
      <div className="ns-dialog-actions"><Button type="button" variant="outline" disabled={mutation.busy} onClick={onClose}>{t("settings.cancel")}</Button><Button type="submit" disabled={mutation.busy || rootMissing}>{mutation.busy ? t("settings.saving") : t("settings.saveCredential")}</Button></div>
    </form>
  </DialogContent></Dialog>
}

export function productSkillFileUrl(id: string, path: string, revision: number): string | undefined {
  if (!/^[0-9a-f]{32}$/.test(id) || !validSkillFilePath(path) || !Number.isSafeInteger(revision) || revision < 1) return
  return `/api/product/skills/${id}/files/${path}?revision=${revision}`
}
export function ProductSkillRows({ skills, onView, actionRef }: { skills: ProductSkillSummary[]; onView: (skill: ProductSkillSummary) => void; actionRef: ListActionRef }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  return <DataTable<ProductSkillSummary> className="ns-registry-table ns-skills-table" label={t("settings.navSkills")} labels={labels} rows={skills} rowKey={skill => skill.id} empty={null} columns={[
    { id: "name", header: t("settings.name"), cell: skill => <><strong>{skill.name}</strong>{skill.archived && <ProductStatus value={{ tone: "disabled", label: t("settings.archived") }} />}<small>{skill.scope === "organization" ? t("settings.organization") : t("settings.personal")} · {skill.description}</small><small>{t("settings.skillReference", { reference: skill.reference, date: dateTime(skill.updated_at) })}</small></> },
    { id: "scope", header: t("settings.scope"), cell: skill => skill.scope === "organization" ? t("settings.organization") : t("settings.personal") },
    { id: "updated", header: t("settings.updated"), cell: skill => dateTime(skill.updated_at) },
    { id: "actions", header: t("settings.actions"), align: "end", cell: skill => <RowActions><RowAction ref={actionRef(skill.id)} name={t("settings.viewSkillNamed", { name: skill.name })} label={t("settings.viewInstructions")} icon={FileText} onClick={() => onView(skill)} /></RowActions> },
  ]} />
}
function ProductSkillFiles({ detail }: { detail: ProductSkillDetail }) {
  const { t } = useI18n()
  if (!detail.files.length) return null
  return <section className="ns-skill-files">
    <h3>{t("settings.supportingFiles")}</h3>
    <ul className="ns-supporting-files">{detail.files.map(file =>
      <li key={`${detail.id}:${detail.revision}:${file.path}`}><SkillFileDownload detail={detail} file={file} /></li>
    )}</ul>
  </section>
}

function skillAccessLost(reason: unknown) {
  return reason instanceof ApiError && !reason.sessionRefreshed && [401, 403, 404].includes(reason.status)
}

function SkillFileDownload({ detail, file, onStale }: {
  detail: ProductSkillDetail; file: ProductSkillDetail["files"][number]; onStale?: () => void
}) {
  const { t } = useI18n()
  const [current, setCurrent] = useState<Pick<ProductSkillDetail, "revision" | "updated_at" | "archived"> & { available: boolean }>()
  const [error, setError] = useState<unknown>(null)
  const [pending, setPending] = useState<number>()
  const request = useRef<AbortController | null>(null)
  const row = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => () => request.current?.abort(), [])
  useEffect(() => {
    if ((current || error) && row.current?.contains(document.activeElement)) {
      row.current.scrollIntoView({ block: "nearest" })
    }
  }, [current, error])

  async function download(revision: number) {
    const href = productSkillFileUrl(detail.id, file.path, revision)
    if (!href || request.current) return
    const controller = new AbortController()
    request.current = controller
    const { signal } = controller, scope = csrfToken()
    const active = () => !signal.aborted && scope === csrfToken()
    setPending(revision)
    setError(null)
    try {
      let response: Response
      try {
        response = await send(href, { signal })
      } catch (reason) {
        if (!active()) return
        if (onStale && (skillAccessLost(reason) || (reason instanceof ApiError && reason.status === 409))) {
          onStale()
          return
        }
        if (!(reason instanceof ApiError && reason.status === 409)) throw reason
        // Read file metadata without refreshing the editor's draft or its expected revision.
        const { data } = await getProductSkill({ path: { skill_id: detail.id }, signal })
        if (data.id !== detail.id || data.revision <= revision) throw reason
        if (active()) setCurrent({
          revision: data.revision, updated_at: data.updated_at, archived: data.archived,
          available: data.files.some(item => item.path === file.path),
        })
        return
      }
      if (response.status !== 200 || response.headers.get("content-type")?.split(";")[0] !== "text/plain") {
        throw new ApiError("", response.status, "response")
      }
      const content = await response.blob()
      if (active()) downloadBlob(content, file.path.slice(file.path.lastIndexOf("/") + 1))
    } catch (reason) {
      if (active()) {
        if (reason instanceof ApiError && [401, 403, 404].includes(reason.status)) setCurrent(undefined)
        setError(reason)
      }
    } finally {
      request.current = null
      if (active()) setPending(undefined)
    }
  }

  return <div className="ns-file-download" ref={row}>
    {productSkillFileUrl(detail.id, file.path, detail.revision)
      ? <Button type="button" variant="link" className="ns-file-link" aria-label={onStale ? `${file.path}, ${t("draft.saved")}` : undefined}
          aria-disabled={pending !== undefined} aria-busy={pending === detail.revision} onClick={() => void download(detail.revision)}>{file.path}</Button>
      : <span>{file.path} · {t("settings.downloadUnavailable")}</span>}
    <small>{pending === detail.revision ? t("workspace.downloading") : t("settings.bytes", { count: file.size, formattedCount: formatNumber(file.size) })}</small>
    {current && <div className="ns-file-update" role="alert">
      <p>{t("settings.skillFileCurrentVersion", { revision: formatNumber(current.revision), date: dateTime(current.updated_at) })}{current.archived ? ` · ${t("settings.archived")}` : ""}</p>
      {current.available
        ? <Button type="button" variant="outline" aria-disabled={pending !== undefined} aria-busy={pending === current.revision} onClick={() => void download(current.revision)}>{pending === current.revision ? t("workspace.downloading") : t("settings.downloadCurrentFile")}</Button>
        : <p>{t("settings.skillFileMissingInCurrent")}</p>}
    </div>}
    {Boolean(error) && <p className="ns-error" role="alert">{error instanceof ApiError && [403, 404, 409].includes(error.status) ? t("settings.skillFileUnavailable") : errorText(error)}</p>}
  </div>
}

type ProductSkillScope = ProductSkillCreate["scope"]
type ProductSkillCreated = Pick<ProductSkillCreate, "name" | "scope">

async function readSkillText(file: File): Promise<SkillAttachmentValue> {
  if (file.size > MAX_SKILL_FILE_BYTES) throw new InterfaceError("settings.skillFileTooLarge")
  const raw = new Uint8Array(await file.arrayBuffer())
  let content: string
  try {
    // Keep an initial BOM as part of the text so a download returns the original bytes.
    content = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(raw)
  } catch {
    throw new InterfaceError("settings.skillFileEncoding")
  }
  if (content.includes("\0")) throw new InterfaceError("settings.skillFileEncoding")
  const digest = await crypto.subtle.digest("SHA-256", raw)
  const sha256 = Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, "0")).join("")
  return { content, size: raw.length, sha256 }
}

function SkillAttachmentEditor({ draft, busy, onPendingChange, onChange, onDiscard }: {
  draft: ReturnType<typeof skillFileDraft>; busy: boolean; onPendingChange: (pending: boolean) => void
  onChange: (path: string, value: SkillAttachmentValue | null | undefined) => void
  onDiscard: () => void
}) {
  const { t } = useI18n()
  const id = useId()
  const picker = useRef<FilePickerHandle>(null)
  const rows = useRef<HTMLUListElement>(null)
  const focusPath = useRef<string | null>(null)
  const [path, setPath] = useState("")
  const [pending, setPending] = useState<SkillAttachmentValue>()
  const [reading, setReading] = useState(false)
  const [error, setError] = useState("")
  const { source, saved, edits, paths } = draft
  const target = path.trim()
  const invalidPath = pending && !validSkillFilePath(target)
  const invalidSize = pending && !draft.fits(target, pending.size)
  const problem = invalidPath ? t("settings.skillFilePathInvalid")
    : invalidSize || draft.overLimit ? t("settings.skillFilesLimit") : error
  const disabled = busy || reading
  useLayoutEffect(() => { onPendingChange(Boolean(pending) || reading) }, [onPendingChange, pending, reading])
  useLayoutEffect(() => {
    if (!focusPath.current) return
    const row = rows.current?.children[paths.indexOf(focusPath.current)]
    focusPath.current = null
    if (row instanceof HTMLElement) row.focus()
    else picker.current?.input?.focus()
  }, [edits])

  function change(item: string, value: SkillAttachmentValue | null | undefined) {
    setError("")
    focusPath.current = item
    onChange(item, value)
  }

  function clearSelection() {
    picker.current?.clear()
    setPending(undefined)
    setPath("")
    setError("")
    if (!focusPath.current) picker.current?.input?.focus()
  }

  async function choose(event: React.ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0]
    if (!file) { clearSelection(); return }
    setError("")
    setReading(true)
    try {
      const value = await readSkillText(file)
      setPending(value)
      setPath(previous => previous.trim() && !pending ? previous : file.name)
    } catch (reason) {
      clearSelection()
      setError(localizedError(reason))
    } finally {
      setReading(false)
    }
  }

  function add() {
    if (!pending || disabled || invalidPath || invalidSize) return
    change(target, pending)
    clearSelection()
  }

  async function replace(item: string, file: File) {
    setError("")
    setReading(true)
    try {
      const value = await readSkillText(file)
      if (!draft.fits(item, value.size)) throw new InterfaceError("settings.skillFilesLimit")
      change(item, value)
    } catch (reason) {
      setError(localizedError(reason))
    } finally {
      setReading(false)
    }
  }

  return <section className="ns-skill-attachments" aria-label={t("settings.skillAttachments")}>
    <h3>{t("settings.supportingFiles")}</h3>
    <p className="ns-help">{t("settings.skillAttachmentsHelp")}</p>
    {paths.length
      ? <ul ref={rows} className="ns-attachment-list ns-supporting-files">{paths.map(item => {
        const file = saved.get(item)
        const value = edits.get(item)
        const status = value === null ? "removed" : !file ? "added"
          : value && value.sha256 !== file.sha256 ? "replaced" : "saved"
        const statusLabel = {
          saved: "settings.skillFileSaved", added: "settings.skillFileAdded",
          replaced: "settings.skillFileReplaced", removed: "settings.skillFileRemoved",
        } as const
        const size = value?.size ?? file?.size ?? 0
        return <li key={item} tabIndex={-1} className={`ns-attachment ns-attachment-${status}`}>
          {file && source
            ? <SkillFileDownload key={`${source.id}:${source.revision}`} detail={source} file={file} />
            : <span className="ns-attachment-path">{item}</span>}
          <small className="ns-attachment-status">{t(statusLabel[status])}
            {(!file || status === "replaced")
              ? ` · ${t("settings.bytes", { count: size, formattedCount: formatNumber(size) })}` : ""}</small>
          <ActionGroup align="start">
            {status === "removed"
              ? <Button type="button" variant="ghost" disabled={disabled}
                  onClick={() => change(item, undefined)}>{t("settings.skillFileRestore")}</Button>
              : <>
                  <FilePickerButton variant="ghost" caption={t("settings.skillFileReplace")} accept={SKILL_FILE_ACCEPT}
                    disabled={disabled} aria-label={t("settings.replaceSkillFileNamed", { path: item })}
                    onChange={event => {
                      const file = event.currentTarget.files?.[0]
                      event.currentTarget.value = ""
                      if (file) void replace(item, file)
                    }} />
                  {status === "replaced" &&
                    <Button type="button" variant="ghost" disabled={disabled}
                      onClick={() => change(item, undefined)}>{t("settings.skillFileUndo")}</Button>}
                  <Button type="button" variant="ghost" disabled={disabled}
                    aria-label={t("settings.removeSkillFileNamed", { path: item })}
                    onClick={() => change(item, null)}>{t("settings.skillFileRemove")}</Button>
                </>}
          </ActionGroup>
        </li>
      })}</ul>
      : <p className="ns-help">{t("settings.skillFilesEmpty")}</p>}
    {draft.changes && <ActionGroup align="start">
      <Button type="button" variant="outline" disabled={disabled} onClick={() => { onDiscard(); clearSelection() }}>{t("settings.skillFilesDiscard")}</Button>
    </ActionGroup>}
    <div className="ns-attachment-add">
      <div className="ns-field"><label htmlFor={`${id}-path`}>{t("settings.skillFilePath")}</label>
        <Input id={`${id}-path`} value={path} maxLength={200} disabled={disabled} placeholder="notes/checklist.txt"
          aria-invalid={Boolean(invalidPath)} aria-describedby={invalidPath ? `${id}-problem` : undefined}
          onChange={event => setPath(event.target.value)}
          onKeyDown={event => { if (event.key === "Enter") { event.preventDefault(); add() } }} />
      </div>
      <div className="ns-field"><FilePicker id={`${id}-file`} ref={picker} label={t("settings.skillFile")}
        accept={SKILL_FILE_ACCEPT} disabled={disabled} aria-describedby={problem ? `${id}-problem` : undefined}
        onChange={event => void choose(event)} />
      </div>
      <ActionGroup align="start">
        <Button type="button" variant="outline" disabled={disabled || !pending || invalidPath || invalidSize} onClick={add}>
          {t(pending && paths.includes(target) ? "settings.skillFileReplace" : "settings.skillFileAdd")}
        </Button>
        {pending && <Button type="button" variant="ghost" disabled={disabled} onClick={clearSelection}>{t("settings.skillFileClear")}</Button>}
      </ActionGroup>
      {reading && <p role="status">{t("settings.loading")}</p>}
      {pending && !problem && <p className="ns-help" role="status">{t("settings.skillFilePendingHelp")}</p>}
      {problem && <p id={`${id}-problem`} className="ns-error" role="alert">{problem}</p>}
    </div>
  </section>
}

type SkillComparison = {
  paused: boolean; onPause: (paused: boolean) => void; onDenied: () => void
  onRebase: (saved: ProductSkillDetail) => void
}

function SkillDraftReview({ base, local, comparison, busy, onApply }: {
  base: ProductSkillDetail; local: Parameters<typeof skillRebase>[1]; comparison: SkillComparison; busy: boolean
  onApply: (saved: ProductSkillDetail, result: ReturnType<typeof skillRebase>) => void
}) {
  const { t } = useI18n()
  const [choices, setChoices] = useState<Record<string, RebaseChoice>>({})
  const [previousRevision, setPreviousRevision] = useState<number>()
  const { paused, onPause, onDenied } = comparison
  const latest = useResource(paused ? null : base.id, async signal => {
    try {
      const { data } = await getProductSkill({ path: { skill_id: base.id }, signal })
      if (data.id !== base.id || data.scope !== base.scope || !data.capabilities.read || !data.can_manage || !data.capabilities.update) return null
      return data
    } catch (reason) {
      if (skillAccessLost(reason)) return null
      throw reason
    }
  })
  const saved = latest.data
  useLayoutEffect(() => { if (!paused && saved === null) onDenied() }, [paused, saved, onDenied])
  const unavailable = !saved || saved.revision <= base.revision
  const result = saved && !unavailable ? skillRebase(base, local, saved, choices) : null
  function refreshComparison() {
    setChoices({})
    setPreviousRevision(saved?.revision)
    latest.refresh()
  }
  const changes = result?.differences.map((item): DraftChange => {
    if (!("path" in item)) return { ...item, label: t(item.field === "description" ? "settings.description" : "settings.instructions") }
    const { path } = item
    const upload = local.edits.get(path), file = saved?.files.find(file => file.path === path)
    const size = item.local && t("settings.bytes", { count: item.local.size, formattedCount: formatNumber(item.local.size) })
    return {
      ...item, label: t("settings.skillReviewFile", { path }),
      local: upload ? <div className="ns-file-download">
        <Button type="button" className="ns-file-link" variant="link" aria-label={`${path}, ${t("draft.local")}`}
          onClick={() => downloadBlob(new Blob([upload.content], { type: "text/plain" }), path.slice(path.lastIndexOf("/") + 1))}>{path}</Button>
        <small>{size}</small>
      </div> : size ?? t("settings.skillNoFile"),
      saved: saved && file ? <SkillFileDownload detail={saved} file={file} onStale={refreshComparison} /> : t("settings.skillNoFile"),
    }
  })
  return <DraftRebaseReview changes={changes} choices={choices} busy={busy} loading={latest.loading} paused={paused}
    unavailable={unavailable} issue={result?.overLimit ? t("settings.skillFilesLimit") : undefined}
    notice={saved && <>
      {t("settings.skillCreatedVersion", { reference: saved.reference, revision: formatNumber(saved.revision) })}
      {saved.archived && ` · ${t("settings.archived")}`}
      {previousRevision !== undefined && saved.revision > previousRevision && ` ${t("settings.skillComparisonUpdated")}`}
    </>}
    onChoose={(field, choice) => setChoices(previous => ({ ...previous, [field]: choice }))}
    onPause={onPause} onRetry={latest.refresh}
    onApply={() => {
      if (!busy && !latest.loading && saved && result && !result.unresolved.length) onApply(saved, result)
    }} />
}

function ProductSkillForm({ detail, scopes, busy, blocked, onCancel, onSave, recovered, notice, comparison }: {
  detail?: ProductSkillDetail; scopes: { value: ProductSkillScope; label: string }[]
  busy: boolean; blocked: boolean; onCancel: () => void
  onSave: (values: FormValues, separate: boolean, changes?: ProductSkillFileChanges) => void
  recovered?: ProductSkillDetail; notice?: React.ReactNode; comparison?: SkillComparison
}) {
  const { t } = useI18n()
  const [values, setValues] = useState<FormValues>({
    name: "", scope: scopes[0]?.value ?? "", description: detail?.description ?? "", instructions: detail?.instructions ?? "",
  })
  const [edits, setEdits] = useState<SkillFileEdits>(() => new Map())
  const [pendingFile, setPendingFile] = useState(false)
  const [transferred, setTransferred] = useState(false)
  const confirmation = useRef<HTMLParagraphElement>(null)
  useLayoutEffect(() => { if (transferred) confirmation.current?.focus() }, [transferred, detail])
  const fields: Field[] = [
    ...(detail ? [] : [
      { name: "name", label: t("settings.name"), required: true, maxLength: 64, pattern: "[a-z0-9]+(?:-[a-z0-9]+)*", hint: t("settings.skillNameHint") },
      ...(scopes.length === 2 ? [{ name: "scope", label: t("settings.scope"), type: "select" as const, options: scopes }] : []),
    ]),
    { name: "description", label: t("settings.description"), required: true, maxLength: 1024 },
    { name: "instructions", label: t("settings.instructions"), type: "textarea", required: true, maxLength: 65_536 },
  ]
  const separate = Boolean(recovered && (recovered.name !== values.name || recovered.scope !== values.scope))
  // A separate POST includes only files selected here, never a later addition from the recovered skill.
  const draft = skillFileDraft(separate ? undefined : detail ?? recovered, edits)
  const { changes } = draft
  const baseline = transferred ? detail : recovered
  const unchanged = baseline && !separate && !changes && baseline.description === skillDescription(String(values.description), baseline.description)
    && baseline.instructions === values.instructions
  const cannotUpdate = recovered && !separate && (!recovered.can_manage || recovered.archived)
  const canSave = !blocked && !cannotUpdate && !unchanged && !pendingFile && !draft.overLimit && Boolean(detail || scopes.length)
    && String(values.description).trim() !== "" && String(values.instructions).trim() !== ""
  const submit = detail ? "settings.save" : recovered ? "settings.saveSkillChanges" : "settings.createSkill"
  const review = useRef<HTMLDivElement>(null)
  const actions = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (!recovered) return
    review.current?.focus()
    actions.current?.scrollIntoView({ block: "nearest" })
  }, [recovered])
  return <>
    {detail && comparison && <SkillDraftReview key={comparison.paused ? "held" : "review"} base={detail} busy={busy || pendingFile} comparison={comparison}
      local={{ description: String(values.description), instructions: String(values.instructions), edits }}
      onApply={(saved, result) => {
        setValues(previous => ({ ...previous, description: result.description, instructions: result.instructions }))
        setEdits(result.edits)
        setTransferred(true)
        comparison.onRebase(saved)
      }} />}
    <form hidden={comparison && !comparison.paused} onSubmit={event => { event.preventDefault(); if (canSave && !busy && !separate) onSave(values, false, changes) }}>
    {transferred && detail && !comparison && <p className="ns-help" ref={confirmation} role="status" tabIndex={-1}>
      {t(unchanged ? "settings.skillAlreadyCurrent" : "settings.skillRebased", { revision: formatNumber(detail.revision) })}
    </p>}
    {!detail && scopes.length === 1 && <p className="ns-help">{t("settings.scope")}: {scopes[0].label}</p>}
    <EditorFields fields={fields} values={values} setValues={setValues} busy={busy} />
    <SkillAttachmentEditor draft={draft} busy={busy} onPendingChange={setPendingFile}
      onChange={(path, value) => setEdits(previous => {
        const next = new Map(previous)
        if (value === undefined) next.delete(path)
        else next.set(path, value)
        return next
      })}
      onDiscard={() => setEdits(previous => draft.source
        ? new Map([...previous].filter(([path, value]) => value && draft.saved.get(path)?.sha256 === value.sha256))
        : new Map([...previous.keys()].map(path => [path, null])))} />
    {recovered && <div className="ns-skill-review" ref={review} tabIndex={-1} role="group" aria-label={t("settings.savedInstructions")}>
      <h3>{t("settings.skillCreatedVersion", { reference: recovered.reference, revision: formatNumber(recovered.revision) })}</h3>
      <p>{recovered.description}</p>
      <p className="ns-skill-text" tabIndex={0}>{recovered.instructions}</p>
      <p className="ns-help">{t(separate ? "settings.skillSeparateHelp" : cannotUpdate ? "settings.skillCannotUpdate"
        : unchanged ? "settings.skillAlreadySaved" : "settings.skillReviewHelp")}</p>
    </div>}
    {notice}
    <div className="ns-dialog-actions" ref={actions}>
      <Button type="button" variant="ghost" disabled={busy} onClick={onCancel}>
        {t(!unchanged ? "settings.cancel" : detail ? "settings.backToSkill" : "settings.close")}
      </Button>
      {separate
        ? <Button type="button" disabled={busy || !canSave} onClick={event => {
          if (event.currentTarget.form?.reportValidity()) onSave(values, true, changes)
        }}>{t("settings.createSkillSeparately")}</Button>
        : !unchanged && !cannotUpdate && <Button type="submit" disabled={busy || !canSave}>{t(busy ? "settings.saving" : submit)}</Button>}
    </div>
  </form></>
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
  const [requestKey, setRequestKey] = useState(() => crypto.randomUUID())
  const [checking, setChecking] = useState(false)
  const creation = useResource<ProductSkillDetail>(checking ? requestKey : null,
    signal => getCreatedProductSkill({ path: { request_key: requestKey }, signal }).then(({ data }) => data))
  const mutation = useMutation()
  const heading = useRef<HTMLHeadingElement>(null)
  const notice = useRef<HTMLDivElement>(null)
  const [rebased, setRebased] = useState<ProductSkillDetail>()
  const [paused, setPaused] = useState(false)
  const detail = rebased ?? resource.data
  const scopes: { value: ProductSkillScope; label: string }[] = []
  if (canPersonal) scopes.push({ value: "personal", label: t("settings.personal") })
  if (canPublish) scopes.push({ value: "organization", label: t("settings.organization") })
  const createHelp = canPersonal && canPublish ? "settings.createSkillHelp"
    : canPersonal ? "settings.createPersonalSkillHelp" : "settings.createOrganizationSkillHelp"
  const failure = mutation.reason instanceof ApiError ? mutation.reason : null
  const keyUsed = !skill && failure?.status === 409 && failure.details === "This request key was already used for different input."
  const nameTaken = !skill && failure?.status === 409 && failure.details === "A skill with this name already exists in that scope."
  const conflict = failure?.status === 409 && !keyUsed && Boolean(skill || creation.data)
  const comparing = Boolean(skill && mode === "edit" && conflict)
  const denied = skill && skillAccessLost(failure)
  useLayoutEffect(() => { if (denied) onSaved() }, [denied, onSaved])
  const goTo = (next: typeof mode) => { mutation.reset(); setMode(next); setPaused(false) }
  useLayoutEffect(() => { if (mode !== "edit") heading.current?.focus() }, [mode])
  useEffect(() => {
    if (keyUsed) setChecking(true)
  }, [keyUsed])
  useLayoutEffect(() => { notice.current?.focus() }, [mutation.reason, creation.error])

  function checkCreation() {
    mutation.reset()
    if (checking) creation.refresh()
    else setChecking(true)
  }
  const close = () => checking ? onSaved() : onClose()

  function save(values: FormValues, separate: boolean, changes?: ProductSkillFileChanges) {
    const body = { description: skillDescription(String(values.description), detail?.description), instructions: String(values.instructions) }
    const scope = scopes.find(option => option.value === values.scope)?.value
    const name = String(values.name)
    const target = skill ? detail : creation.data
    if (target && !separate) {
      if (!target.can_manage || conflict) return
      if (!skill && (target.archived || target.name !== name || target.scope !== scope)) return
      void mutation.run(() => updateProductSkill({
        path: { skill_id: target.id },
        body: { ...body, expected_revision: target.revision, ...(changes ? { file_changes: changes } : {}) },
      }), () => onSaved(!skill && scope ? { name, scope } : undefined))
    } else if (!skill && scope) {
      const key = separate ? crypto.randomUUID() : requestKey
      setChecking(false)
      setRequestKey(key)
      void mutation.run(() => createProductSkill({ body: { ...body, name, scope, request_key: key, files: changes?.added } }),
        () => onSaved({ name, scope }))
    }
  }
  const conflictLabel = !skill ? "settings.skillReviewConflict" : "settings.skillArchiveConflict"
  const failureLabel = nameTaken ? "settings.skillCreateConflict" : mode === "archive" ? "settings.skillArchiveFailed" : "settings.skillSaveFailed"
  const error = Boolean(mutation.reason) && !keyUsed && <div className="ns-error" role="alert" tabIndex={-1} ref={notice}>
    <p>{t(failure?.sessionRefreshed ? "common.errorSessionRefreshed" : conflict ? conflictLabel : failureLabel)}</p>
    {skill && conflict && <Button type="button" variant="ghost" onClick={() => { goTo("view"); setRebased(undefined); resource.refresh() }}>{t("settings.reloadSkill")}</Button>}
    {!skill && !nameTaken && <Button type="button" variant="outline" onClick={checkCreation}>{t(creation.data ? "settings.refreshSkillReview" : "settings.checkSkillCreation")}</Button>}
  </div>
  const creationNotice = checking && creation.loading ? <p role="status">{t("settings.loading")}</p>
    : checking && creation.error ? <div className="ns-error" role="alert" tabIndex={-1} ref={notice}>
      <p>{t("settings.skillCheckFailed")}</p>
      <Button type="button" variant="outline" onClick={checkCreation}>{t("settings.checkSkillCreation")}</Button>
    </div> : error
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) close() }}>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog"
      onEscapeKeyDown={event => {
        if (mutation.busy) event.preventDefault()
        else if (comparing && !paused) { event.preventDefault(); setPaused(true) }
      }}
      onCloseAutoFocus={event => { event.preventDefault(); if (focusUnclaimed()) returnFocus() }}>
      <DialogHeader>
        <DialogTitle ref={heading} tabIndex={-1}>{skill ? detail?.name ?? skill.name : t("settings.newSkill")}</DialogTitle>
        <DialogDescription>{comparing && detail
          ? t("settings.skillDraftBase", { reference: detail.reference, revision: formatNumber(detail.revision) })
          : t(!skill ? createHelp : mode === "edit" ? "settings.editProductSkillHelp" : "settings.skillChatHelp")}</DialogDescription>
      </DialogHeader>
      {skill && !comparing && error}
      {!skill ? <ProductSkillForm scopes={scopes} busy={mutation.busy} blocked={conflict || (checking && creation.loading)}
        onCancel={close} onSave={save} recovered={creation.data} notice={creationNotice} />
        : <LoadState resource={{ ...resource, data: resource.loading ? undefined : detail }} showErrorDetails={false}>{record => <>
          {!comparing && <p className="ns-help">{t("settings.skillReference", { reference: record.reference, date: dateTime(record.updated_at) })}
            {" · "}{t(record.scope === "organization" ? "settings.organization" : "settings.personal")}
            {record.archived && <> · {t("settings.archived")}</>}</p>}
          {mode === "edit" && record.can_manage
            ? <ProductSkillForm detail={record} scopes={scopes} busy={mutation.busy} blocked={conflict} onSave={save}
                onCancel={() => {
                  goTo("view")
                  if (conflict) { setRebased(undefined); resource.refresh() }
                }}
                comparison={comparing ? {
                  paused, onPause: setPaused, onDenied: () => onSaved(),
                  onRebase: saved => { setRebased(saved); mutation.reset(); setPaused(false) },
                } : undefined} />
            : mode === "archive" && record.can_manage ? <>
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
  const search = useRemoteListSearch()
  const query = search.query
  const debouncedSearch = query.kind === "ready" ? query.term : ""
  const [archived, setArchived] = useState(false)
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
  const queryKey = JSON.stringify([archived, scope, query])
  useEffect(() => {
    loadMoreController.current?.abort()
    loadMoreController.current = null
    const version = ++generation.current
    if (query.kind !== "ready") {
      setState({ queryKey, data: undefined, loading: query.kind === "pending", loadingMore: false, error: null, loadMoreError: null })
      return
    }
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
    <Toolbar search={search} count={activeData ? rows.length : undefined} resource={resource} searchLabel={t("settings.searchSkills")} searchPlaceholder={t("settings.searchNameOrDescription")}
      filter={<>
        <Choice label={t("settings.skillScope")} value={scope} onChange={value => { if (value === "all" || value === "personal" || value === "organization") { setScope(value); setSelected(null) } }} options={[{ value: "all", label: t("settings.allScopes") }, { value: "personal", label: t("settings.personal") }, { value: "organization", label: t("settings.organization") }]} />
        <label className="check-label ns-skill-archive"><Checkbox checked={archived} onChange={event => { setArchived(event.target.checked); setSelected(null) }} />{t("settings.includeArchivedSkills")}</label>
      </>} action={activeData?.capabilities.create && <Button onClick={() => open("new")}><Plus aria-hidden="true" />{t("settings.newSkill")}</Button>} />
    {loading && <p className="ns-muted" role="status">{debouncedSearch ? t("settings.searchingSkills") : t("settings.loading")}</p>}
    {loadError ? <ProductListEmpty kind="unavailable" title={t("settings.skillsUnavailable")} description={loadError} />
      : activeData && <>
        {rows.length || activeData.has_more ? <ProductListPages rows={rows} hasMore={activeData.has_more} loading={loading} loadingMore={state.loadingMore}
          label={t("settings.loadMoreSkills")} loadingLabel={t("settings.loadingMoreSkills")} onMore={loadMore}
          note={t("settings.moreSkills")} error={state.loadMoreError ? t("settings.loadMoreSkillsFailed") : undefined}>
          {actionRef => rows.length ? <ProductSkillRows skills={rows} onView={open} actionRef={actionRef} /> : null}
        </ProductListPages>
          : !loading && <ProductListEmpty kind={filtered ? "filter" : "records"}
            title={t(filtered ? "settings.skillsNoMatches" : "settings.skillsEmpty")}
            description={filtered ? t("automation.tryAnotherSearch") : activeData.capabilities.create
              ? t("settings.skillsCreateHelp") : !archived ? t("settings.skillsArchiveHelp") : undefined}
            action={filtered ? <Button variant="ghost" onClick={() => {
              search.clear(); setScope("all"); setArchived(false)
            }}>{t("automation.clearFilters")}</Button> : undefined} />}
      </>}
    {selected && <ProductSkillDialog key={selected === "new" ? "new" : selected.id} selected={selected}
      canPersonal={activeData?.can_create_personal === true} canPublish={activeData?.can_publish === true}
      onClose={() => setSelected(null)} returnFocus={() => {
        const element = opener.current?.isConnected ? opener.current : search.input.current
        element?.focus({ preventScroll: true })
      }} onSaved={(created, archiveChanged) => {
        if (created || archiveChanged) opener.current = search.input.current
        if (created) { setScope(created.scope); search.replace(created.name); setArchived(false) }
        setSelected(null)
        refresh()
      }} />}
  </>
}

/** Providers whose credential form this page owns; a provider outside it needs configured OAuth. */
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
export function ProductConnectionRows({ connections, admin, onManage }: { connections: OrganizationConnection[]; admin: boolean; onManage: (id: string, mode: ConnectionMode) => void }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  return <DataTable<OrganizationConnection> className="ns-registry-table ns-connections-table" label={t("settings.connections")} labels={labels} rows={connections} rowKey={connection => connection.id} empty={null} columns={[
    { id: "name", header: t("settings.name"), cell: connection => {
      const access = connection.provider === "piping" ? t("connections.pipingAccess")
      : connection.provider === "toolbox" ? t("toolbox.permissions")
      : isScopedProvider(connection.provider) && !connection.connected
      ? t("connections.enrollmentReadOnly")
      : connection.read_only ? t("connections.readOnlyPolicy") : t("connections.readWritePolicy")
      const account = connection.provider === "glitchtip" || connection.provider === "toolbox" || isReadOnlyAccountProvider(connection.provider) ? "" : ` · ${connection.label || t("connections.noAccount")} · ${connection.identity || t("connections.noIdentity")}`
      const noProjects = connection.provider === "glitchtip" && connection.connected && glitchtipProjectsEmpty(connection.settings)
      return <><strong>{connection.name}</strong><small>{connectionProviderLabel(connection.provider)}{account} · {access}{noProjects ? ` · ${t("connections.glitchtipNoProjects")}` : ""}{connection.checked_at ? ` · ${t("connections.lastChecked", { date: dateTime(connection.checked_at) })}` : ""}</small><small className="ns-connection-inline-status"><ProductStatus value={connectionStatus(connection, t)} /></small></>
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
function ProductConnectionsPage({ user, dataSources = false }: { user: SettingsUser; dataSources?: boolean }) {
  const { t } = useI18n()
  const admin = user.role === "admin"
  const { resource, open, openAdd, dialogs } = useConnectionDialogs(admin, dataSources)
  const search = useListSearch(), [filter, setFilter] = useState("all")
  return <LoadState resource={resource}>{data => {
      const available = dataSources ? data.filter(row => row.provider === "toolbox") : data
      const providers = [...new Set(available.map(row => row.provider))]
      const rows = available.filter(row => contains(search.value, row.name, row.provider, connectionProviderLabel(row.provider), row.label, row.identity) && (filter === "all" || row.provider === filter))
      return <><p className="ns-help">{t(dataSources ? "toolbox.setupHelp" : "connections.organizationShared")}</p>
        <Toolbar search={available.length ? search : undefined} count={available.length ? rows.length : undefined} resource={resource} searchLabel={t("settings.searchConnections")} searchPlaceholder={t("settings.searchConnectionsPlaceholder")}
          filter={!dataSources && available.length > 0 && <Choice label={t("connections.filterByType")} value={filter} onChange={setFilter} options={[{ value: "all", label: t("connections.allTypes") }, ...providers.map(provider => ({ value: provider, label: connectionProviderLabel(provider) }))]} />}
          action={admin && <Button onClick={openAdd}><Plus />{t(dataSources ? "toolbox.add" : "connections.addNamed")}</Button>} />
        {rows.length ? <ProductConnectionRows connections={rows} admin={admin} onManage={open} />
          : available.length ? <Empty filtered noun="organization connections" onClear={() => { search.clear(); setFilter("all") }} />
            : <ProductListEmpty kind="records" title={t("connections.noNamed")} description={t(admin ? "connections.noNamedHelp" : "connections.noNamedMemberHelp")} />}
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
      if (mode === "settings" && modeTitle.current) {
        event.preventDefault()
        modeTitle.current.focus()
      }
    }} onCloseAutoFocus={restoreFocus}>
    <DialogHeader><DialogTitle ref={modeTitle} tabIndex={-1}>{connection.name} · {mode === "repositories" ? t("connections.repositories") : mode === "connect" ? t(glitchtip ? credentialAction : "connections.connectAccount") : mode === "settings" ? t(toolbox ? "toolbox.editor" : "connections.editSettings") : t("connections.organizationAccess")}</DialogTitle>
      <DialogDescription>{toolbox && mode === "settings" ? t("toolbox.editorHelp")
        : mode === "manage" ? t(toolbox ? "toolbox.manageDescription" : "connections.manageNamedDescription")
        : mode === "repositories" ? t("connections.chooseRepositoriesHelp")
          : mode === "settings" ? t(glitchtip ? "connections.glitchtipScopeDescription" : "connections.editSettingsDescription")
            : glitchtip ? t(connection.oauth_configured ? "connections.glitchtipSetupHelp" : "connections.glitchtipOAuthUnavailable")
            : isScopedProvider(connection.provider) ? t(connection.connected ? "connections.scopedReconnectHelp" : "connections.scopedFirstEnrollmentHelp") : t("connections.connectDescription")}</DialogDescription></DialogHeader>
    {!enrollment && notice && notice !== "connections.credentialsRevoked" && notice !== "connections.revokeChanged" && <p className="ns-notice" role="status">{t(notice)}</p>}
    {mode === "manage" && <>
      {!toolbox && <><p className="ns-help">{t("connections.instanceDescription")}</p>
      <div className="ns-fields">
        <p className="ns-help"><strong>{t("connections.provider")}</strong> <span className="ns-badge">{connectionProviderLabel(connection.provider)}</span></p>
        {glitchtip || readonlyAccount ? (connection.reconnect_required && <ProductStatus value={connectionStatus(connection, t)} />)
          : <><p className="ns-help"><strong>{t("connections.providerAccount")}</strong> {connection.label || t("connections.noAccount")} · {connection.identity || t("connections.noIdentity")}</p>
            <p className="ns-field-hint">{t("connections.providerAccountHelp")}</p></>}
        <p className="ns-help"><strong>{t("connections.allowedActions")}</strong> {access}</p>
        {connection.provider === "gitlab" && <p className="ns-help">{connection.reconnect_required ? t("connections.gitlabConsentRequired") : t("connections.gitlabScopeHelp")}</p>}
        {piping && connection.reconnect_required && <p className="ns-help">{t("connections.pipingReconnect")}</p>}
      </div></>}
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
          {connection.connected && <Button variant="ghost" disabled={busy} aria-disabled={refreshing || busy}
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
          validateReadOnlyAccountTarget(base, editing ? initial?.base_url ?? "" : undefined, token)
        } else {
          const url = new URL(base)
          const path = url.pathname.replace(/\/+$/, "")
          if (url.protocol !== "https:" || url.username || url.password || /[?#]/.test(base)
            || path.endsWith(apiSuffix) !== (piping || planfix) || (planfix && path !== "/rest")) {
            throw new InterfaceError(planfix ? "connections.planfixUrlHelp" : piping ? "connections.pipingUrlHelp" : "connections.invalidInstallationUrl")
          }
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
        <div className="ns-field">
          <label htmlFor={`${id}-token`}>{libraryScoped ? t("connections.dedicatedKey") : t("connections.accessToken")}</label>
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

function PasswordSection() {
  const { t } = useI18n()
  const [current, setCurrent] = useState("")
  const [next, setNext] = useState("")
  const [confirm, setConfirm] = useState("")
  const [confirmError, setConfirmError] = useState(false)
  const confirmField = useRef<HTMLInputElement>(null)
  const mutation = useMutation()
  useFieldErrorFocus(confirmField, confirmError ? { message: t("settings.passwordMismatch") } : null)
  const edit = (setter: (value: string) => void, value: string) => {
    setter(value); setConfirmError(false)
    if (mutation.error) mutation.reset()
  }
  return <section className="ns-password" aria-labelledby="settings-password-heading">
    <div className="ns-record">
      <div className="ns-record-copy">
        <h2 id="settings-password-heading">{t("settings.changePasswordTitle")}</h2>
        <p>{t("settings.changePasswordDescription")}</p>
      </div>
    </div>
    <form className="ns-password-form" onSubmit={event => {
      event.preventDefault()
      if (mutation.busy) return
      if (next !== confirm) { setConfirmError(true); return }
      setConfirmError(false)
      void mutation.run(async () => {
        await changeMyPassword({ body: { current_password: current, new_password: next } })
        window.dispatchEvent(new CustomEvent("taskonaut:signed-out", { detail: "password-changed" }))
      }, () => {})
    }}>
      <TextField label={t("settings.currentPassword")} type="password" required autoComplete="current-password" maxLength={4096}
        disabled={mutation.busy} value={current} onChange={event => edit(setCurrent, event.target.value)} />
      <TextField label={t("settings.newPassword")} description={t("settings.passwordHelp")} type="password" required
        autoComplete="new-password" minLength={12} maxLength={4096}
        disabled={mutation.busy} value={next} onChange={event => edit(setNext, event.target.value)} />
      <TextField ref={confirmField} label={t("settings.confirmPassword")} type="password" required autoComplete="new-password"
        minLength={12} maxLength={4096} disabled={mutation.busy} value={confirm}
        error={confirmError ? t("settings.passwordMismatch") : undefined}
        onChange={event => edit(setConfirm, event.target.value)} />
      {mutation.error && <p className="ns-error" role="alert">{mutation.error}</p>}
      <div><Button type="submit" disabled={mutation.busy || !current || !next || !confirm}>{mutation.busy ? t("settings.changingPassword") : t("settings.changePassword")}</Button></div>
    </form>
  </section>
}

function GeneralPage({ user, productMode, onPreferences, onOpenAppearance }: { user: SettingsUser; productMode: "standalone" | "existing"; onPreferences: (preferences: Partial<GeneralPreferences>) => void; onOpenAppearance: () => void }) {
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
    {(productMode !== "existing" || user.id.startsWith("local:")) && <PasswordSection />}
    {user.individual === true && <McpTokensSection user={user} />}
  </>
}

type PreferenceToggle = {
  checked: boolean
  disabled?: boolean
  onCheckedChange: (checked: boolean) => void
}

type SaveFeedback = { id: string; message: React.ReactNode }

function PreferenceCheckbox({ label, busy, checked, disabled, onCheckedChange, children, feedback }: PreferenceToggle & {
  label: string; busy: boolean; children: React.ReactNode; feedback?: SaveFeedback
}) {
  return <>
    <label className="ns-record ns-toggle">
      <span className="ns-record-copy">{children}</span>
      <Checkbox aria-label={label} aria-describedby={feedback?.id} checked={checked} disabled={disabled} aria-disabled={busy || undefined}
        onChange={event => { if (!busy) onCheckedChange(event.currentTarget.checked) }} />
    </label>
    {feedback?.message}
  </>
}

/** One row per published graph; hiding it changes only this account's composer list. */
function GraphVisibilityList({ choices, hidden, busy, onShow, feedback }: {
  choices: readonly GraphChoice[]; hidden: readonly string[]; busy: boolean
  feedback: (key: string) => SaveFeedback | undefined
  onShow: (id: string, shown: boolean) => void
}) {
  const { t } = useI18n()
  if (!choices.length) return <p className="ns-muted">{t("graphs.nonePublished")}</p>
  return <>{choices.map(choice => {
    const shown = choice.workspaceDefault || !hidden.includes(choice.graph.id)
    return <PreferenceCheckbox key={choice.graph.id} label={t("settings.graphVisibilityOption", { name: choice.name })}
      feedback={feedback(`graph:${choice.graph.id}`)}
      checked={shown} busy={busy} disabled={choice.workspaceDefault || (shown && hidden.length >= 100)}
      onCheckedChange={value => onShow(choice.graph.id, value)}>
      <span className="ns-record-title">{choice.name}{choice.workspaceDefault && <span className="ns-badge">{t("graphs.optionDefault")}</span>}</span>
      <small>{t("graphs.revision", { number: formatNumber(choice.graph.revision) })}</small>
      {choice.workspaceDefault && <span className="ns-toggle-hint">{t("settings.graphVisibilityDefault")}</span>}
    </PreferenceCheckbox>
  })}</>
}

function PreferenceSwitch({ title, description, checked, disabled, busy = false, onCheckedChange, retry }: PreferenceToggle & {
  title: string; description: string; busy?: boolean; retry?: { message: string; action: () => void }
}) {
  const id = useId()
  const control = useRef<HTMLButtonElement>(null)
  return <div className="ns-record ns-toggle">
    <h2 id={id}>{title}</h2>
    <Switch ref={control} aria-labelledby={id} aria-describedby={retry ? `${id}-help ${id}-error` : `${id}-help`}
      checked={checked} aria-disabled={disabled || busy || undefined} aria-busy={busy || undefined}
      onCheckedChange={value => { if (!disabled && !busy) onCheckedChange(value) }} />
    <p id={`${id}-help`}>{description}</p>
    {retry && <PreferenceRetry trigger={control} messageId={`${id}-error`} message={retry.message} busy={busy} retry={retry.action} />}
  </div>
}

function DiagnosticsSetting() {
  const { t } = useI18n()
  const state = React.useSyncExternalStore(subscribeRum, rumPreference)
  const blocked = state === "blocked"
  const unreadable = state === "read-error"
  const retry = unreadable ? {
    message: t("settings.rumReadError"), action: refreshRum,
  } : state === "enable-error" || state === "disable-error" ? {
    message: t(state === "enable-error" ? "settings.rumEnableError" : "settings.rumDisableError"),
    action: () => setRumConsent(state === "enable-error" ? "granted" : "denied"),
  } : undefined
  return <PreferenceSwitch title={t("settings.rumTitle")} checked={state === "granted"}
    description={t(blocked ? "settings.rumDoNotTrack" : "settings.rumDescription")}
    disabled={blocked || unreadable} retry={retry} onCheckedChange={checked => setRumConsent(checked ? "granted" : "denied")} />
}

function NotificationSetting() {
  const { t } = useI18n()
  const [{ state, error }, setPreference] = useState<NotificationPreference>(() => ({ state: notificationSupportState() }))
  const [busy, setBusy] = useState(false)
  const pending = useRef<AbortController | null>(null)
  useEffect(() => {
    const refresh = () => {
      const state = notificationSupportState()
      setPreference(current => current.state === state ? current : { state })
    }
    const sync = (event: StorageEvent) => {
      if (event.key !== NOTIFICATIONS_STORAGE_KEY && event.key !== null) return
      pending.current?.abort()
      pending.current = null
      setBusy(false)
      setPreference({ state: notificationSupportState() })
    }
    window.addEventListener("storage", sync)
    window.addEventListener("focus", refresh)
    document.addEventListener("visibilitychange", refresh)
    return () => {
      pending.current?.abort()
      window.removeEventListener("storage", sync)
      window.removeEventListener("focus", refresh)
      document.removeEventListener("visibilitychange", refresh)
    }
  }, [])
  if (state === "unsupported") return null
  const save = async (enabled: boolean) => {
    if (pending.current) return
    const request = new AbortController()
    pending.current = request
    setBusy(true)
    const result = await setNotificationsEnabled(enabled, request.signal)
    if (request.signal.aborted) return
    setPreference(result)
    pending.current = null
    setBusy(false)
  }
  const blocked = state === "denied"
  const unreadable = state === "storage-error"
  const checked = state === "enabled"
  const retry = unreadable ? {
    message: t("settings.notificationsReadError"), action: () => setPreference({ state: notificationSupportState() }),
  } : error && !blocked ? {
    message: t(error === "permission" ? "settings.notificationsPermissionError" : "settings.notificationsSaveError"),
    action: () => void save(error !== "disable"),
  } : undefined
  return <PreferenceSwitch title={t("settings.notificationsTitle")} checked={checked}
    description={t(blocked ? "settings.notificationsDenied" : "settings.notificationsDescription")}
    disabled={blocked || unreadable} busy={busy} onCheckedChange={save} retry={retry} />
}

function GeneralForm({ initial, onPreferences }: { initial: GeneralPreferences; onPreferences: (preferences: Partial<GeneralPreferences>) => void }) {
  const { t } = useI18n()
  const [preferences, setPreferences] = useState(initial)
  const mutation = useMutation()
  const custom = preferences.connection_ids !== null
  const accounts = useResource(custom ? "/connections" : null, loadConnections)
  const graphs = useResource("/settings/graphs", loadGraphChoices)
  const hiddenGraphIds = preferences.hidden_graph_ids
  const [field, setField] = useState("")
  const [menu, setMenu] = useState("")
  const id = useId()
  const connectionsId = useId()
  const removeButton = useRef<HTMLButtonElement>(null)
  const alert = useRef<HTMLSpanElement>(null)
  useLayoutEffect(() => {
    if (mutation.error && document.activeElement?.getAttribute("aria-describedby") === id) {
      alert.current?.scrollIntoView({ block: "nearest" })
    }
  }, [mutation.error, id])
  const message = mutation.busy
    ? <span id={id} className="ns-save-feedback ns-muted" role="status">{t("settings.saving")}</span>
    : mutation.error ? <span ref={alert} id={id} className="ns-save-feedback ns-error" role="alert">{mutation.error}</span> : null
  const feedback = (key: string) => message && field === key ? { id, message } : undefined
  const menuProps = (key: string) => ({
    open: menu === key, onOpenChange: (open: boolean) => setMenu(open ? key : ""), busy: mutation.busy,
    describedBy: feedback(key)?.id,
  })
  const remove = feedback("remove")
  const save = (key: string, patch: Partial<GeneralPreferences>) => {
    if (mutation.busy) return
    setField(key)
    let updated: GeneralPreferences
    void mutation.run(async () => { updated = (await updateSettingsGeneral({ body: patch })).data }, () => {
      if (key === "remove" && document.activeElement === removeButton.current) document.getElementById(connectionsId)?.focus()
      setPreferences(updated); onPreferences(patch)
    })
  }
  const showGraph = (id: string, shown: boolean) => save(`graph:${id}`, {
    hidden_graph_ids: shown ? hiddenGraphIds.filter(value => value !== id) : [...hiddenGraphIds, id],
  })
  return <>
    <div className="ns-records">
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.language")}</h2><p>{t("settings.languageDescription")}</p></div>
        <div className="ns-row-actions"><LanguageSelector showLabel /></div>
      </div>
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.messageDelivery")}</h2><p>{t("settings.messageDeliveryDescription")}</p></div>
        <div className="ns-row-actions"><Choice label={t("settings.messageDelivery")} {...menuProps("delivery")} value={preferences.delivery_mode} onChange={value => save("delivery", { delivery_mode: value as GeneralPreferences["delivery_mode"] })}
          options={[{ value: "when_idle", label: t("settings.queueNext") }, { value: "asap", label: t("settings.sendNow") }]} /></div>
        {feedback("delivery")?.message}
      </div>
      <DiagnosticsSetting />
      <NotificationSetting />
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.connections")}</h2><p>{t("settings.connectionsDescription")}</p></div>
        <div className="ns-row-actions"><Choice id={connectionsId} label={t("settings.connectionPreference")} {...menuProps("connections")} value={custom ? "custom" : "default"} onChange={value => save("connections", { connection_ids: value === "custom" ? [] : null })}
          options={[{ value: "default", label: t("settings.useChatDefaults") }, { value: "custom", label: t("settings.chooseConnections") }]} /></div>
        {feedback("connections")?.message}
      </div>
      {custom && <LoadState resource={accounts}>{rows => {
        const available = rows.filter(row => row.enabled)
        const selected = preferences.connection_ids ?? []
        const visible = selected.filter(id => available.some(row => row.id === id))
        return <>
        {visible.length < selected.length && <div className="ns-record">
          <p>{t("settings.unavailableSelected")}</p>
          <Button ref={removeButton} type="button" size="sm" variant="outline" aria-disabled={mutation.busy} aria-describedby={remove?.id}
            onClick={() => save("remove", { connection_ids: visible })}>{t("settings.removeUnavailable")}</Button>
          {remove?.message}
        </div>}
        {available.length ? available.map(row => <PreferenceCheckbox key={row.id} label={row.name}
          checked={selected.includes(row.id)} busy={mutation.busy} disabled={!selected.includes(row.id) && selected.length >= 30}
          feedback={feedback(`connection:${row.id}`)}
          onCheckedChange={checked => save(`connection:${row.id}`, { connection_ids: checked ? [...selected, row.id] : selected.filter(id => id !== row.id) })}>
          <span className="ns-record-title">{row.name}<span className="ns-badge">{connectionProviderLabel(row.kind)}</span><span className="ns-badge">{row.shared ? t("settings.shared") : t("settings.personal")}</span></span>
          <span className="ns-toggle-hint">{row.read_only ? t("settings.readOnly") : t("settings.canMakeChanges")}</span>
        </PreferenceCheckbox>) : <p className="ns-muted">{t("settings.noConnections")}</p>}
        </>
      }}</LoadState>}
      <div className="ns-record"><div className="ns-record-copy"><h2>{t("settings.graphVisibility")}</h2><p>{t("settings.graphVisibilityDescription")}</p></div></div>
      <LoadState resource={graphs}>{choices => <GraphVisibilityList choices={choices} hidden={hiddenGraphIds} busy={mutation.busy} onShow={showGraph} feedback={feedback} />}</LoadState>
    </div>
    <p className="ns-help ns-footer-help">{t("settings.connectionsHelp")} <a className="ns-link" href="#settings/connections">{t("settings.manageConnections")}</a></p>
  </>
}

/** What a token may do, stated on the token itself rather than left implicit in its name. */
function mcpAccessValue(token: PersonalMcpTokenInfo, admin: boolean): ProductStatusValue {
  if (!token.portal_access) {
    return { tone: "neutral", label: t("settings.mcpAccessBadge", { mode: t("settings.mcpModeReadOnly") }) }
  }
  if (token.admin_access !== admin) return { tone: "warning", label: t("settings.mcpRoleChanged") }
  return {
    tone: "success",
    label: t("settings.mcpAccessBadge", {
      mode: t(token.admin_access ? "settings.mcpModeExtendedAdmin" : "settings.mcpModeExtended"),
    }),
  }
}

/** The two levels side by side: summaries are always on, management is a per-token choice. */
function McpAccessLevels({ admin, selected }: { admin: boolean; selected?: boolean }) {
  const { t } = useI18n()
  const id = useId()
  const summaries = [
    t("settings.mcpReadProcesses"), t("settings.mcpReadChats"),
    ...(admin ? [t("settings.mcpReadAnalytics")] : []),
  ]
  const management = [
    t("settings.mcpManageChats"), t("settings.mcpManageRuns"), t("settings.mcpManagePreferences"),
    t("settings.mcpManageAutomations"),
  ]
  const managementAdmin = [t("settings.mcpManageDrafts"), t("settings.mcpManageRevisions")]
  return <div className="ns-mcp-levels">
    <section className="ns-mcp-level" aria-labelledby={`${id}-read`}>
      <h3 id={`${id}-read`}><Shield aria-hidden="true" />{t("settings.mcpModeReadOnly")}
        <span className="ns-badge">{t("settings.mcpAccessDefaultBadge")}</span></h3>
      <ul>{summaries.map(item => <li key={item}>{item}</li>)}</ul>
    </section>
    <section className="ns-mcp-level" data-selected={selected === undefined ? undefined : selected ? "true" : "false"} aria-labelledby={`${id}-manage`}>
      <h3 id={`${id}-manage`}><SlidersHorizontal aria-hidden="true" />{t("settings.mcpAccessManageTitle")}
        <span className="ns-badge">{t(selected ? "settings.mcpAccessSelectedBadge" : "settings.mcpAccessOptionalBadge")}</span></h3>
      <ul>{management.map(item => <li key={item}>{item}</li>)}</ul>
      {admin && <><p className="ns-mcp-role">{t("settings.mcpAccessAdminGroup")}</p>
        <ul>{managementAdmin.map(item => <li key={item}>{item}</li>)}</ul></>}
    </section>
  </div>
}

function McpTokensSection({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const resource = useResource("/settings/mcp-tokens", signal => listPersonalMcpTokens({ signal }).then(({ data }) => data))
  const [creating, setCreating] = useState(false), [revoke, setRevoke] = useState<PersonalMcpTokenInfo | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const isAdmin = user.role === "admin"
  const endpoint = `${location.origin}/mcp`
  return <section className="ns-mcp-tokens" aria-labelledby="settings-mcp-heading">
    <div className="ns-record">
      <div className="ns-record-copy">
        <h2 id="settings-mcp-heading" ref={heading} tabIndex={-1}>{t("settings.mcpTokensTitle")}</h2>
        <p>{t("settings.mcpTokensCapabilities")}</p>
        <small>{t(isAdmin ? "settings.mcpLifetimeAdmin" : "settings.mcpLifetime")}</small>
      </div>
      <div className="ns-row-actions"><Button onClick={() => setCreating(true)}><Plus size={16} aria-hidden="true" />{t("settings.mcpIssue")}</Button></div>
    </div>
    <McpAccessLevels admin={isAdmin} />
    <div className="ns-record">
      <div className="ns-record-copy"><span className="ns-record-title">{t("settings.mcpServerAddress")}</span><code className="ns-mcp-address">{endpoint}</code></div>
      <div className="ns-copy-actions"><CopyValueButton value={endpoint} label={t("settings.mcpCopyAddress")} copiedLabel={t("settings.mcpAddressCopied")} /></div>
    </div>
    <LoadState resource={resource} errorTitle={t("settings.mcpLoadFailed")} showErrorDetails={false}>{tokens => tokens.length
      ? <ProductList label={t("settings.mcpTokensTitle")}>{tokens.map(token =>
        <ProductListRow key={token.id} level={3} icon={KeyRound} title={token.name}
          status={Date.parse(token.expires_at) <= Date.now() ? { tone: "disabled", label: t("settings.expired") } : undefined}
          tags={<ProductStatus value={mcpAccessValue(token, isAdmin)} />}
          meta={`${t("settings.mcpCreatedAt", { date: dateTime(token.created_at) })} · ${t("settings.mcpExpiresAt", { date: dateTime(token.expires_at) })}`}
          actions={<RowAction name={t("settings.mcpRevokeNamed", { name: token.name })} label={t("settings.mcpRevoke")} icon={Trash2} onClick={() => setRevoke(token)} />} />
      )}</ProductList>
      : <ProductListEmpty kind="records" level={3} title={t("settings.mcpEmptyTitle")} />}</LoadState>
    {creating && <McpTokenDialog key={user.role} user={user} onIssued={resource.refresh} onClose={() => setCreating(false)} />}
    {revoke && <Confirm title={t("settings.mcpRevokeQuestion", { name: revoke.name })} description={t("settings.mcpRevokeHelp")} label={t("settings.mcpRevoke")} returnTo={heading}
      onConfirm={async () => { await revokePersonalMcpToken({ path: { token_id: revoke.id } }); resource.refresh() }} onClose={() => setRevoke(null)} />}
  </section>
}

function McpTokenDialog({ user, onClose, onIssued }: { user: SettingsUser; onClose: () => void; onIssued: () => void }) {
  const { t } = useI18n()
  const mutation = useMutation()
  const id = useId()
  const [name, setName] = useState("")
  const [portalAccess, setPortalAccess] = useState(false)
  const [lifetimeDays, setLifetimeDays] = useState<30 | 365>(30)
  const [issued, setIssued] = useState<PersonalMcpTokenIssued | null>(null)
  const isAdmin = user.role === "admin"
  const focus = useDialogFocusReturn(undefined, focusUnclaimed)
  const heading = useRef<HTMLHeadingElement>(null)
  useLayoutEffect(() => { if (issued) heading.current?.focus() }, [issued])
  return <Dialog open onOpenChange={open => { if (!open && !mutation.busy) onClose() }}>
    <DialogContent data-slot="dialog-content" closeLabel={t("common.close")} className="native-settings-dialog"
      onEscapeKeyDown={event => { if (mutation.busy) event.preventDefault() }}
      {...focus}>
      <DialogHeader>
        <DialogTitle ref={heading} tabIndex={-1}>{t(issued ? "settings.mcpIssuedTitle" : "settings.mcpIssueTitle")}</DialogTitle>
        <DialogDescription>{t(issued ? "settings.mcpIssuedHelp" : isAdmin ? "settings.mcpIssueDescriptionAdmin" : "settings.mcpIssueDescription")}</DialogDescription>
      </DialogHeader>
      {issued ? <>
        <IssuedSecret value={issued.token} fieldLabel={t("settings.mcpTokenValue")}
          hint={t("settings.mcpExpiresAt", { date: dateTime(issued.credential.expires_at) })}
          label={t("settings.mcpCopyToken")} copiedLabel={t("settings.mcpTokenCopied")} />
        <div className="ns-issued-access"><ProductStatus value={mcpAccessValue(issued.credential, isAdmin)} /></div>
        <div className="ns-dialog-actions"><Button type="button" onClick={onClose}>{t("settings.close")}</Button></div>
      </> : <form className="ns-fields" onSubmit={event => {
        event.preventDefault()
        if (mutation.busy) return
        let result: PersonalMcpTokenIssued | undefined
        void mutation.run(async () => {
          const trimmed = name.trim()
          if (!trimmed) throw new InterfaceError("settings.mcpNameRequired")
          result = (await issuePersonalMcpToken({ body: {
            name: trimmed, portal_access: portalAccess, admin_access: portalAccess && isAdmin,
            ...(isAdmin && lifetimeDays === 365 ? { lifetime_days: 365 as const } : {}),
          } })).data
        }, () => { if (result) { setIssued(result); onIssued() } })
      }}>
        <div className="ns-field">
          <label htmlFor={`${id}-name`}>{t("settings.mcpName")}</label>
          <Input id={`${id}-name`} required maxLength={80} autoComplete="off" spellCheck={false} readOnly={mutation.busy} value={name}
            onChange={event => setName(event.target.value)} aria-describedby={`${id}-name-hint`} />
          <p className="ns-field-hint" id={`${id}-name-hint`}>{t("settings.mcpNameHint")}</p>
        </div>
        <McpAccessLevels admin={isAdmin} selected={portalAccess} />
        <div className="ns-field ns-check">
          <Checkbox id={`${id}-portal`} checked={portalAccess} disabled={mutation.busy} onChange={event => setPortalAccess(event.target.checked)} aria-describedby={`${id}-portal-hint`} />
          <label htmlFor={`${id}-portal`}>{isAdmin ? t("settings.mcpPortalAccessAdmin") : t("settings.mcpPortalAccess")}</label>
          <p className="ns-field-hint" id={`${id}-portal-hint`}>{t("settings.mcpPortalHint")}</p>
        </div>
        {isAdmin && <div className="ns-field">
          <label htmlFor={`${id}-lifetime`}>{t("settings.mcpLifetimeLabel")}</label>
          <Choice id={`${id}-lifetime`} label={t("settings.mcpLifetimeLabel")} describedBy={`${id}-lifetime-hint`}
            value={String(lifetimeDays)} disabled={mutation.busy}
            onChange={value => setLifetimeDays(value === "365" ? 365 : 30)}
            options={[{ value: "30", label: t("settings.mcpLifetime30") }, { value: "365", label: t("settings.mcpLifetime365") }]} />
          <p className="ns-field-hint" id={`${id}-lifetime-hint`}>{t("settings.mcpLifetimeHint")}</p>
        </div>}
        <DialogError message={mutation.error} busy={mutation.busy} />
        <div className="ns-dialog-actions">
          <Button type="button" variant="outline" disabled={mutation.busy} onClick={onClose}>{t("settings.cancel")}</Button>
          <Button type="submit" disabled={!name.trim()} aria-disabled={mutation.busy || undefined}>{mutation.busy ? t("settings.mcpIssuing") : t("settings.mcpIssue")}</Button>
        </div>
      </form>}
    </DialogContent>
  </Dialog>
}

function ConnectionsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  const resource = useResource("/connections", loadConnections)
  const sources = useConnectionDialogs(user.role === "admin", true, resource.refresh)
  const search = useListSearch(), [filter, setFilter] = useState("all")
  const [editor, setEditor] = useState<Connection | "new" | null>(null), [disable, setDisable] = useState<Connection | null>(null)
  const supportedServices = connectionKinds.map(kind => ({ value: kind, label: connectionProviderLabel(kind) }))
  const connectionBody = (row: Connection) => connectionInput({ name: row.name, kind: row.kind, credential: "", shared: row.shared, read_only: row.read_only, enabled: row.enabled }, row.policy)
  return <LoadState resource={resource}>{data => {
    const services = [...new Map([...supportedServices, ...data.map(row => ({ value: row.kind, label: connectionProviderLabel(row.kind) }))].map(service => [service.value, service])).values()]
    const rows = data.filter(row => contains(search.value, row.name, row.kind, connectionProviderLabel(row.kind)) && (filter === "all" || row.kind === filter))
    return <><p className="ns-muted">{t("connections.chooseDefaults")} <a className="ns-link" href="#settings/general">{t("connections.generalPreferences")}</a>.</p>
      <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchConnections")} searchPlaceholder={t("settings.searchConnectionsPlaceholder")} filter={<Choice label={t("connections.service")} value={filter} onChange={setFilter} options={[{ value: "all", label: t("connections.allServices") }, ...services]} />}
        action={<>{user.role === "admin" && <Button variant="outline" onClick={sources.openAdd}><Plus />{t("toolbox.add")}</Button>}
          <Button onClick={() => setEditor("new")}><Plus />{t("connections.add")}</Button></>} />
      {sources.dialogs}
      {rows.length ? <DataTable<Connection> className="ns-registry-table ns-connections-table" label={t("settings.connections")} labels={labels} rows={rows} rowKey={row => row.instance_id} columns={[
        { id: "name", header: t("settings.name"), cell: row => <><strong>{row.name}</strong><small>{connectionProviderLabel(row.kind)} · {row.shared ? t("settings.shared") : t("settings.personal")} · {row.read_only ? t("settings.readOnly") : row.policy?.require_approval === false ? t("settings.canMakeChanges") : t("connections.changesRequireApproval")} · {row.owner_id === user.id ? t("connections.yourConnection") : t("connections.managedByAnother")} · {row.enabled ? t("settings.enabled") : t("settings.disabled")}</small></> },
        { id: "provider", header: t("connections.service"), cell: row => connectionProviderLabel(row.kind) },
        { id: "status", header: t("settings.status"), cell: row => <ProductStatus value={!row.enabled ? { tone: "disabled", label: t("settings.disabled") } : { tone: "success", label: t("settings.enabled") }} /> },
        { id: "actions", header: t("settings.actions"), align: "end", cell: row => row.kind === "toolbox"
          ? user.role === "admin" ? <RowActions><SourceAction name={row.name} onClick={() => sources.open(row.instance_id, "settings")} /></RowActions> : <span className="ns-muted">{t("connections.askAdmin")}</span>
          : row.owner_id === user.id && (!row.shared || user.role === "admin") ? <RowActions><RowAction name={t("settings.editNamed", { name: row.name })} label={t("settings.edit")} icon={Pencil} onClick={() => setEditor(row)} /></RowActions> : <span className="ns-muted">{row.owner_id === user.id ? t("connections.adminNeededForShared") : t("connections.managedByAnother")}</span> },
      ]} empty={null} />
        : <Empty filtered={Boolean(search.value.trim()) || filter !== "all"} noun="connections" onClear={() => { search.clear(); setFilter("all") }} />}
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
  const search = useListSearch()
  const [roles, setRoles] = useState<string[]>([])
  const [access, setAccess] = useState<string[]>([])
  const [sort, setSort] = useState<TableSort>()
  const [editor, setEditor] = useState<Account | "new" | null>(null), [remove, setRemove] = useState<Account | null>(null)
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
    return <><CapabilityNote {...data} />{product && <p className="ns-help">{t("settings.membersJoinHelp")}</p>}
      <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchUsers")} searchPlaceholder={t(product ? "settings.searchUsersPlaceholder" : "settings.searchLocalUsersPlaceholder")}
        action={data.capabilities?.create && <Button onClick={() => setEditor("new")}><Plus />{t(product ? "settings.addLocalUser" : "settings.addUser")}</Button>} />
      {data.users.length || hasColumnFilters ? <DataTable<Account> className="ns-users-table" label={t("settings.workspaceUsers")} labels={labels} columns={columns}
        rows={rows} rowKey={row => row.id} sort={sort} onSortChange={setSort} onClearAll={resetTable} empty={empty} /> : empty}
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

function AutomationsPage({ user }: { user: SettingsUser }) {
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
    <header>
      <h2>{t("settings.lensExport")}</h2>
      <RefreshButton aria-label={t("settings.lensRefresh")} loading={resource.loading} onClick={resource.refresh}>{t("automation.refresh")}</RefreshButton>
    </header>
    <p role={resource.error ? "alert" : "status"}>{resource.error || (status ? `${status.state === "unavailable" ? `${t("billing.unavailable")}: ` : ""}${reason}. ${outcome}.` : t("settings.lensLoading"))}</p>
    <p className="ns-muted">{t("settings.lensHelp")}</p>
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
    <p><strong>{t("settings.authCredentialKind")}</strong> {t("settings.authAccounts")}</p>
    {data.sso_ready && <p><strong>{t("settings.authSsoProvider")}</strong> {data.sso_display_name}</p>}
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

function OverviewPage({ user, productMode, navigate }: { user: SettingsUser; productMode: "standalone" | "existing"; navigate: (page: string) => void }) {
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

function SettingsLink({ page, navigate, children, ...props }: { page: string; navigate: (page: string) => void; children: React.ReactNode } & Omit<React.ComponentProps<"a">, "href" | "onClick">) {
  return <a {...props} href={`#settings/${page}`} onClick={event => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return
    event.preventDefault(); navigate(page)
  }}>{children}</a>
}

export function SettingsPage({ user, page, accessRevision, productMode = "standalone", onNavigate, onStartChat, onPreferences }: SettingsPageProps) {
  const tableLabels = useTableLabels()
  const { t } = useI18n()
  const target = settingsPageTarget(page)
  const destination = target.section
  const current = target.id
  const credentialAccess = current === "secrets" && productMode === "existing" ? accessRevision : undefined
  const views = current === "connections" ? connectionViews(productMode) : []
  const view = views.find(item => item.path === target.path.join("/"))
  const heading = useRef<HTMLHeadingElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const overviewOrigin = useRef<{ userId: string; section: string } | null>(null)
  const graphId = current === "agent-graphs" ? target.path[0] : undefined
  const graphRevision = current === "agent-graphs" && target.path[1] === "revisions" ? target.path[2] : undefined
  const graphEditor = Boolean(graphId)
  const title = graphEditor ? t("settings.processEditor") : current === "overview" ? t("settings.title") : current === "connections" && target.path.length
    ? t(view?.labelKey ?? "settings.pageNotFound") : destination ? t(destination.labelKey) : t("settings.pageNotFound")
  const destinationVisible = !destination || settingsSectionVisible(destination, user.role, productMode, user.individual)
  const reportPage = destinationVisible && (current === "performance" || current === "usage")
  const usageNeedsIndividual = current === "usage" && productMode === "existing" && !destinationVisible
  useLayoutEffect(() => {
    const origin = overviewOrigin.current
    if (origin?.section !== current || origin.userId !== user.id) overviewOrigin.current = null
    const card = current === "overview" && origin?.userId === user.id
      ? document.getElementById(`settings-link-${origin.section}`)?.closest("a") : null
    if (card) {
      card.focus({ preventScroll: true })
      card.scrollIntoView({ block: "nearest" })
      return
    }
    heading.current?.focus(); content.current?.scrollTo({ top: 0 })
  }, [current, graphId, graphRevision, view?.path, credentialAccess, user.id])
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
          {!destinationVisible ? <div className="ns-empty" role="alert">
              <Shield size={24} />
              <h2>{t(usageNeedsIndividual ? "settings.individualRequired" : "settings.adminRequired")}</h2>
              <p>{t(usageNeedsIndividual ? "settings.individualExplanation" : "settings.adminExplanation")}</p>
              <Button variant="outline" onClick={() => navigate("overview")}>{t("settings.backOverview")}</Button>
            </div>
            : current === "overview" ? <OverviewPage user={user} productMode={productMode} navigate={section => {
              overviewOrigin.current = { userId: user.id, section }
              navigate(section)
            }} />
              : current === "general" ? <GeneralPage user={user} productMode={productMode} onPreferences={onPreferences} onOpenAppearance={() => navigate("appearance")} />
              : current === "appearance" ? <AppearancePage canEdit={user.role === "admin"} />
              : current === "authentication" ? <AuthenticationPage key={user.id} userId={user.id} />
              : current === "agent-graphs" ? <AgentGraphsPage graphId={graphId} revision={graphRevision} navigate={navigate} headingRef={graphEditor ? heading : undefined} productMode={productMode} userId={user.id} role={user.role} />
              : current === "skills" ? productMode === "existing" ? <ProductSkillsPage /> : <SkillsPage user={user} />
                : current === "automations" ? productMode === "existing" ? <ProductAutomationsPage userId={user.id} /> : <AutomationsPage user={user} />
                    : current === "data-sources" ? <ProductConnectionsPage user={user} dataSources />
                    : view?.path === "" ? productMode === "existing" ? <ProductConnectionsPage user={user} /> : <ConnectionsPage user={user} />
                   : view?.path === "channels" ? <InputChannels onStartChat={() => onStartChat(false)} />
                      : current === "secrets" ? productMode === "existing" ? <ProductSecretsPage key={credentialAccess} user={user} /> : <SecretsPage user={user} />
                        : current === "users" ? <UsersPage user={user} />
                          : current === "delivery-check-status" && user.role === "admin" ? <DeliveryCheckStatusPage labels={tableLabels} />
                          : current === "performance" || current === "usage" ? <AnalyticsPage key={user.role} kind={current} productMode={productMode} role={user.role} headingRef={heading} />
                             : <div className="ns-empty"><p>{t("settings.pageMissing")}</p><Button variant="outline" onClick={() => navigate("overview")}>{t("settings.backOverview")}<ArrowRight /></Button></div>}
          </Suspense>
        </div>
      </div>
  </div>
}
