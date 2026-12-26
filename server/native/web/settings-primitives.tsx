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


export type SettingsPageProps = { user: SettingsUser; page: string; accessRevision: number; productMode?: "standalone" | "existing"; onNavigate: (page: string) => void; onStartChat: (privateChat: boolean) => void; onPreferences: (preferences: Partial<GeneralPreferences>) => void }
export type Capabilities = { read?: boolean; create?: boolean; update?: boolean; delete?: boolean; roles?: boolean; preferences?: boolean; review?: boolean; reason?: string; runtime_available?: boolean; shared?: boolean; run?: boolean; agent_access?: boolean }
export type Collection = { capabilities?: Capabilities; reason?: string }
export type CredentialDraft = {
  provider: CredentialProvider["id"]; label: string; name: string; format: "env" | "file"; env_var: string
  scope: string; lifetime: string; root_id: string; expires_at: string; value: string
}
/** A row of either directory: local accounts, or product members (who also carry email and role revision). */
export type Account = Pick<SettingsAccount, "id" | "username" | "display_name" | "role" | "enabled"> & Partial<Pick<ProductDirectoryUser, "email" | "revision">> & { kind: "local" | "organization" }
export type UserDirectory = { users: Account[]; product: boolean; note?: string } & Collection
export async function loadUsers(signal: AbortSignal): Promise<UserDirectory> {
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
export type Connection = ConnectionView
export const loadConnections = async (signal: AbortSignal) => (await listConnections({ signal })).data
export const connectionKinds = ["github", "linear", "notion", "slack"] as const
export function connectionInput(values: FormValues, policy: ConnectionPolicy): ConnectionInputWritable {
  const kind = connectionKinds.find(item => item === values.kind)
  if (!kind) throw new InterfaceError("connections.chooseSupportedService")
  return {
    name: String(values.name ?? ""), kind, credential: String(values.credential ?? ""),
    shared: values.shared === true, read_only: values.read_only === true, enabled: values.enabled === true, policy,
  }
}
export type FormValues = Record<string, string | number | boolean>
export type Field = { name: string; label: string; required?: boolean; hint?: string; options?: Option[]; disabled?: boolean; min?: number; max?: number; minLength?: number; maxLength?: number; pattern?: string } & (
  { type: "connector"; providers: readonly ConnectionType["provider"][] }
  | { type?: "text" | "password" | "textarea" | "select" | "checkbox" | "number" | "url" }
)

export const scopeOptions = () => [{ value: "all", label: t("settings.allScopes") }, { value: "personal", label: t("settings.personal") }, { value: "shared", label: t("settings.shared") }, { value: "bundled", label: t("settings.bundled") }]
export const scopes = (user: SettingsUser, capabilities?: Capabilities) => scopeOptions().filter(option => option.value === "personal" || (user.role === "admin" && capabilities?.shared === true && option.value === "shared"))
export const scopeLabel = (scope: string) => scopeOptions().find(option => option.value === scope)?.label ?? scope
export const contains = (query: string, ...values: (string | undefined)[]) => values.join(" ").toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())
export const count = (value: number | null | undefined) => typeof value === "number" && Number.isFinite(value) ? formatNumber(value) : t("billing.unavailable")
export const dateTime = (value?: string | null) => value && Number.isFinite(Date.parse(value)) ? formatDate(value, { dateStyle: "short", timeStyle: "medium" }) : t("automation.notRecorded")

export const scopeInput = (value: FormValues[string]) => value === "shared" ? "shared" as const : "personal" as const

export function LoadState<T>({ resource, children, errorTitle, showErrorDetails = true }: {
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

export function Toolbar({ search, count: total, resource, filter, action, searchLabel, searchPlaceholder, refreshDisabled }: {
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

export function Empty({ filtered, noun, onClear, description, action }: {
  filtered: boolean; noun: string; onClear?: () => void; description?: string; action?: React.ReactNode
}) {
  const { t } = useI18n()
  const entity = noun === "skills" ? t("settings.nounSkills") : noun === "secrets" ? t("settings.nounSecrets") : noun === "saved credentials" ? t("settings.nounCredentials") : noun === "organization connections" ? t("settings.nounOrganizationConnections") : noun === "connections" ? t("settings.nounConnections") : noun === "users" ? t("settings.nounUsers") : noun === "automations" ? t("settings.nounAutomations") : noun
  return <ProductListEmpty kind={filtered ? "filter" : "records"}
    title={filtered ? t("settings.noMatches", { entity }) : t("settings.noItems", { entity })}
    description={filtered ? t("automation.tryAnotherSearch") : description}
    action={filtered ? (onClear ? <Button variant="outline" onClick={onClear}>{t("automation.clearFilters")}</Button> : undefined) : action} />
}

export const settingsWorkerUnavailableReason = "No active Settings worker is registered. Existing schedules can still be paused or deleted."

/** One capability explanation: known server sentences are localized, unknown text stays behind disclosure. */
export function CapabilityReason({ reason, fallback }: { reason?: string; fallback: string }) {
  const { t } = useI18n()
  if (!reason) return <>{fallback}</>
  if (reason === settingsWorkerUnavailableReason) return <>{t("settings.automationWorkerUnavailable")}</>
  return <>{fallback} <details className="ns-capability-details"><summary>{t("settings.capabilityReasonDetails")}</summary><p>{reason}</p></details></>
}

export function CapabilityNote({ capabilities, reason }: Collection) {
  const { t } = useI18n()
  const message = reason || capabilities?.reason
  return message ? <div className="ns-notice"><CapabilityReason reason={message} fallback={t("settings.capabilityLimited")} /></div>
    : !capabilities ? <p className="ns-notice">{t("settings.editingUnavailable")}</p> : null
}

export const settingsListAuthScope = (user: SettingsUser) => `${user.id}:${user.role}:${user.individual}:${csrfToken()}`

export function useTableLabels(): DataTableLabels {
  const { t } = useI18n()
  return {
    sort: (column, next) => t(next === "ascending" ? "table.sortAscending" : next === "descending" ? "table.sortDescending" : "table.resetSort", { column }),
    filter: (column, count) => count ? t("table.filterActive", { column, count }) : t("table.filter", { column }),
    search: t("table.searchValues"), noOptions: t("table.noValues"),
    clear: column => t("table.clearColumnFilter", { column }), clearAll: t("table.reset"),
    columns: t("table.columns"), previous: t("table.previous"), next: t("table.next"),
    pagination: t("table.pagination"), selectPage: t("table.selectPage"),
    selectRow: row => t("table.selectRow", { row }),
    order: t("table.order"), widths: t("table.widths"),
    moveColumn: (column, direction) => t(direction === "earlier" ? "table.moveColumnEarlier" : "table.moveColumnLater", { column }),
    columnWidth: column => t("table.columnWidth", { column }),
    autoWidth: t("table.columnAutoWidth"),
    resetColumnWidth: column => t("table.resetColumnWidth", { column }),
  }
}

/** One action markup for every settings table: the label stays whole on wide
 *  tables, collapses to a 44px named icon on a constrained table area, and the
 *  accessible name remains the trigger for the tooltip and screen readers. */
export function RowAction({ name, label, icon: Icon, onClick, ref }: {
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

export function RowActions({ children }: { children: React.ReactNode }) {
  return <div className="ns-row-actions">{children}</div>
}

export function DialogError({ message, busy }: { message: string; busy?: boolean }) {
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

export function EditorFields({ fields, values, setValues, busy }: {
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

export function Editor({ title, description, fields, initial, onSave, onClose, submitLabel, canSave = true, children, confirmSave }: {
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

export function MutationWait() {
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

export function Confirm({ title, description, label, onConfirm, onClose, onSuccess, returnTo }: {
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

