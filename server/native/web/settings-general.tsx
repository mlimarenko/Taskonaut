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

export function InputChannels({ onStartChat }: { onStartChat: () => void }) {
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

export function GeneralPage({ user, productMode, onPreferences, onOpenAppearance }: { user: SettingsUser; productMode: "standalone" | "existing"; onPreferences: (preferences: Partial<GeneralPreferences>) => void; onOpenAppearance: () => void }) {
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
          <span className="ns-record-title">{row.name}{providerCaption(row.name, row.kind) && <span className="ns-badge">{connectionProviderLabel(row.kind)}</span>}<span className="ns-badge">{row.shared ? t("settings.shared") : t("settings.personal")}</span></span>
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
        {(() => {
          const clientConfig = JSON.stringify({
            mcpServers: {
              taskonaut: {
                url: `${location.origin}/mcp`,
                headers: { Authorization: `Bearer ${issued.token}` },
              },
            },
          }, null, 2)
          return <details className="ns-mcp-config">
            <summary>{t("settings.mcpClientConfigTitle")}</summary>
            <p className="ns-field-hint">{t("settings.mcpClientConfigHint")}</p>
            <pre className="ns-mcp-config-code"><code>{clientConfig}</code></pre>
            <div className="ns-copy-actions">
              <CopyValueButton value={clientConfig} label={t("settings.mcpCopyConfig")} copiedLabel={t("settings.mcpConfigCopied")} />
            </div>
          </details>
        })()}
        <div className="ns-dialog-actions"><Button type="button" onClick={onClose}>{t("settings.close")}</Button></div>
      </> : <form className="ns-mcp-form" onSubmit={event => {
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
        <div className="ns-mcp-body ns-fields">
          <div className="ns-field">
            <label htmlFor={`${id}-name`}>{t("settings.mcpName")}</label>
            <Input id={`${id}-name`} required maxLength={80} autoComplete="off" spellCheck={false} readOnly={mutation.busy} value={name}
              onChange={event => setName(event.target.value)} aria-describedby={`${id}-name-hint`} />
            <p className="ns-field-hint" id={`${id}-name-hint`}>{t("settings.mcpNameHint")}</p>
          </div>
          <McpAccessLevels admin={isAdmin} selected={portalAccess} />
          <div className="ns-mcp-check">
            <Checkbox id={`${id}-portal`} checked={portalAccess} disabled={mutation.busy} onChange={event => setPortalAccess(event.target.checked)} aria-describedby={`${id}-portal-hint`} />
            <div className="ns-mcp-check-copy">
              <label htmlFor={`${id}-portal`}>{isAdmin ? t("settings.mcpPortalAccessAdmin") : t("settings.mcpPortalAccess")}</label>
              <p className="ns-field-hint" id={`${id}-portal-hint`}>{t("settings.mcpPortalHint")}</p>
            </div>
          </div>
          {isAdmin && <div className="ns-field">
            <label htmlFor={`${id}-lifetime`}>{t("settings.mcpLifetimeLabel")}</label>
            <Choice id={`${id}-lifetime`} label={t("settings.mcpLifetimeLabel")} describedBy={`${id}-lifetime-hint`}
              value={String(lifetimeDays)} disabled={mutation.busy}
              onChange={value => setLifetimeDays(value === "365" ? 365 : 30)}
              options={[{ value: "30", label: t("settings.mcpLifetime30") }, { value: "365", label: t("settings.mcpLifetime365") }]} />
            <p className="ns-field-hint" id={`${id}-lifetime-hint`}>{t("settings.mcpLifetimeHint")}</p>
          </div>}
        </div>
        <DialogError message={mutation.error} busy={mutation.busy} />
        <div className="ns-dialog-actions">
          <Button type="button" variant="outline" disabled={mutation.busy} onClick={onClose}>{t("settings.cancel")}</Button>
          <Button type="submit" disabled={!name.trim()} aria-disabled={mutation.busy || undefined}>{mutation.busy ? t("settings.mcpIssuing") : t("settings.mcpIssue")}</Button>
        </div>
      </form>}
    </DialogContent>
  </Dialog>
}

