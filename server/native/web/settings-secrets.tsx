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

import { productRedirect } from "./settings-connections"
import { type SettingsPageProps, type Capabilities, type Collection, type CredentialDraft, type Account, type UserDirectory, loadUsers, type Connection, loadConnections, connectionKinds, connectionInput, type FormValues, type Field, scopeOptions, scopes, scopeLabel, contains, count, dateTime, scopeInput, LoadState, Toolbar, Empty, settingsWorkerUnavailableReason, CapabilityReason, CapabilityNote, settingsListAuthScope, useTableLabels, RowAction, RowActions, DialogError, EditorFields, Editor, MutationWait, Confirm } from "./settings-primitives"

export function SecretsPage({ user }: { user: SettingsUser }) {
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
    const toolbar = <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchSecrets")} searchPlaceholder={t("settings.searchNameOrDescription")} filter={<Choice label={t("settings.secretScope")} value={scope} onChange={setScope} options={scopeOptions().filter(item => item.value !== "bundled")} />}
      action={data.capabilities?.create && <Button onClick={() => setEditor("new")}><Plus />{t("settings.addSecret")}</Button>} />
    return <><p className="ns-help">{t("settings.secretsConnectionsHelp")} <a className="ns-link" href="#settings/connections">{t("settings.connections")}</a>.</p>
      {rows.length ? <DataTable<SettingsSecret> className="ns-registry-table ns-secrets-table" label={t("settings.savedSecrets")} labels={labels} toolbar={toolbar} rows={rows} rowKey={row => row.id}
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
        : <>{toolbar}<Empty filtered={Boolean(search.value.trim()) || scope !== "all"} noun="secrets" onClear={() => { search.clear(); setScope("all") }} description={t("settings.secretsEmptyHelp")} action={data.capabilities?.create ? <Button onClick={() => setEditor("new")}><Plus />{t("settings.addSecret")}</Button> : undefined} /></>}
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
export function ProductSecretsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const resource = useResource("/credentials", signal => listCredentials({ signal }).then(({ data }) => data))
  const search = useListSearch(), [scope, setScope] = useState("all")
  const [editor, setEditor] = useState<{ secret?: CredentialSecretMetadata; onePassword?: boolean } | null>(null), [revoke, setRevoke] = useState<CredentialSecretMetadata | null>(null)
  return <LoadState resource={resource}>{data => {
    const rows = data.secrets.filter(secret => contains(search.value, secret.label, secret.name, secret.provider) && (scope === "all" || (secret.scope === "organization" ? "organization" : "personal") === scope))
    return <>
      {!data.capabilities && <p className="ns-notice">{t("settings.credentialReadOnly")}</p>}
      {data.note && <p className="ns-notice">{localizedCredentialNote(data.note)}</p>}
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

