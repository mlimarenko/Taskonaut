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

export function SkillsPage({ user }: { user: SettingsUser }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  const authScope = settingsListAuthScope(user)
  const initial = useSettingsListInitial(skillsListSchema, authScope)
  const resource = useResource("/settings/skills", signal => listSettingsSkills({ signal }).then(({ data }) => data))
  const search = useListSearch(initial.search), [scope, setScope] = useState(initial.scope)
  const [editor, setEditor] = useState<SettingsSkill | "new" | null>(null), [remove, setRemove] = useState<SettingsSkill | null>(null)
  useSettingsListUrl(skillsListSchema, { search: search.value, scope }, authScope, next => { search.setValue(next.search); setScope(next.scope) })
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
    const toolbar = <Toolbar search={search} count={rows.length} resource={resource} searchLabel={t("settings.searchSkills")} searchPlaceholder={t("settings.searchNameOrDescription")} filter={<Choice label={t("settings.skillScope")} value={scope} onChange={setScope} options={scopeOptions()} />}
      action={data.capabilities?.create && <Button onClick={() => setEditor("new")}><Plus />{t("settings.newSkill")}</Button>} />
    return <><CapabilityNote {...data} />
      {rows.length ? <DataTable<SettingsSkill> className={`ns-registry-table ns-skills-table${hasActions ? "" : " ns-skills-table-readonly"}`} label={t("settings.navSkills")} labels={labels} toolbar={toolbar} rows={rows} rowKey={row => row.id}
        columns={columns} empty={null} /> : <>{toolbar}<Empty filtered={Boolean(search.value.trim()) || scope !== "all"} noun="skills" onClear={() => { search.clear(); setScope("all") }} /></>}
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


export function productSkillFileUrl(id: string, path: string, revision: number): string | undefined {
  if (!/^[0-9a-f]{32}$/.test(id) || !validSkillFilePath(path) || !Number.isSafeInteger(revision) || revision < 1) return
  return `/api/product/skills/${id}/files/${path}?revision=${revision}`
}
export function ProductSkillRows({ skills, onView, actionRef, toolbar }: { skills: ProductSkillSummary[]; onView: (skill: ProductSkillSummary) => void; actionRef: ListActionRef; toolbar?: React.ReactNode }) {
  const { t } = useI18n()
  const labels = useTableLabels()
  return <DataTable<ProductSkillSummary> className="ns-registry-table ns-skills-table" label={t("settings.navSkills")} labels={labels} toolbar={toolbar} rows={skills} rowKey={skill => skill.id} empty={null} columns={[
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
      onOpenAutoFocus={event => {
        if (mode === "view" && heading.current) {
          event.preventDefault()
          heading.current.focus()
        }
      }}
      onEscapeKeyDown={event => {
        if (mutation.busy) event.preventDefault()
        else if (comparing && !paused) { event.preventDefault(); setPaused(true) }
      }}
      onCloseAutoFocus={event => { event.preventDefault(); if (focusUnclaimed()) returnFocus() }}>
      <DialogHeader>
        <div className="ns-dialog-title-row">
          <DialogTitle ref={heading} tabIndex={-1}>{skill ? detail?.name ?? skill.name : t("settings.newSkill")}</DialogTitle>
          {skill && detail && <span className="ns-badge">{t(detail.scope === "organization" ? "settings.organization" : "settings.personal")}</span>}
          {skill && detail?.archived && <span className="ns-badge">{t("settings.archived")}</span>}
        </div>
        <DialogDescription className="ns-dialog-subtitle">{comparing && detail
          ? t("settings.skillDraftBase", { reference: detail.reference, revision: formatNumber(detail.revision) })
          : !skill
            ? t(createHelp)
            : mode === "edit"
              ? t("settings.editProductSkillHelp")
              : detail
                ? `/${detail.reference} · ${t("settings.updatedAt", { date: dateTime(detail.updated_at) })}`
                : t("settings.skillChatHelp")}</DialogDescription>
      </DialogHeader>
      {skill && !comparing && error}
      {!skill ? <ProductSkillForm scopes={scopes} busy={mutation.busy} blocked={conflict || (checking && creation.loading)}
        onCancel={close} onSave={save} recovered={creation.data} notice={creationNotice} />
        : <LoadState resource={{ ...resource, data: resource.loading ? undefined : detail }} showErrorDetails={false}>{record => <>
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
            <div className="ns-inline-confirm" data-tone={record.archived ? undefined : "danger"}>
              <p>{t(record.archived ? "settings.restoreSkillHelp" : "settings.archiveSkillHelp")}</p>
              <div className="ns-dialog-actions">
                <Button variant="outline" disabled={mutation.busy} onClick={() => goTo("view")}>{t("settings.cancel")}</Button>
                <Button variant={record.archived ? "default" : "destructive"} disabled={mutation.busy || conflict} onClick={() => void mutation.run(() => setProductSkillArchive({
                  path: { skill_id: skill.id }, body: { archived: !record.archived, expected_revision: record.revision },
                }), () => onSaved(undefined, true))}>{t(mutation.busy ? "settings.saving" : record.archived ? "settings.restoreSkill" : "settings.archiveSkill")}</Button>
              </div>
            </div>
          </> : <>
            <p>{record.description}</p>
            <div className="ns-field"><label>{t("settings.savedInstructions")}<Textarea readOnly aria-label={t("settings.savedSkillInstructions")} value={record.instructions} rows={12} /></label></div>
            <ProductSkillFiles detail={record} />
            <div className="ns-dialog-actions">
              <Button variant="ghost" onClick={onClose}>{t("settings.close")}</Button>
              {record.capabilities.delete && <Button variant="ghost" className={record.archived ? undefined : "ns-danger-action"} disabled={resource.loading} onClick={() => goTo("archive")}>
                {t(record.archived ? "settings.restoreSkill" : "settings.archiveSkill")}</Button>}
              {record.capabilities.update && <Button disabled={resource.loading} onClick={() => goTo("edit")}>{t("settings.edit")}</Button>}
            </div>
          </>}
        </>}</LoadState>}
  </DialogContent></Dialog>
}
export function ProductSkillsPage({ authScope }: { authScope: string }) {
  const { t } = useI18n()
  const initial = useSettingsListInitial(productSkillsListSchema, authScope)
  const search = useRemoteListSearch(initial.search)
  const query = search.query
  const debouncedSearch = query.kind === "ready" ? query.term : ""
  const [archived, setArchived] = useState(initial.archived)
  const [scope, setScope] = useState<"all" | "personal" | "organization">(initial.scope)
  const [revision, setRevision] = useState(0)
  const [state, setState] = useState<{
    queryKey: string; data?: ProductSkillLibrary; loading: boolean; loadingMore: boolean; error: unknown; loadMoreError: unknown
  }>({ queryKey: "", loading: true, loadingMore: false, error: null, loadMoreError: null })
  const [selected, setSelected] = useState<ProductSkillSummary | "new" | null>(null)
  const opener = useRef<HTMLElement | null>(null)
  const generation = useRef(0)
  const loadMoreController = useRef<AbortController | null>(null)
  useSettingsListUrl(productSkillsListSchema, { search: search.value, scope, archived }, authScope, next => {
    search.replace(next.search)
    setScope(next.scope)
    setArchived(next.archived)
  })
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
  const resource: Resource<ProductSkillLibrary> = { data: activeData, loading, error: loadError, reason: state.queryKey === queryKey && state.error !== null ? state.error : null, refresh }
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
  const toolbar = <Toolbar search={search} count={activeData ? rows.length : undefined} resource={resource} searchLabel={t("settings.searchSkills")} searchPlaceholder={t("settings.searchNameOrDescription")}
    filter={<>
      <Choice label={t("settings.skillScope")} value={scope} onChange={value => { if (value === "all" || value === "personal" || value === "organization") { setScope(value); setSelected(null) } }} options={[{ value: "all", label: t("settings.allScopes") }, { value: "personal", label: t("settings.personal") }, { value: "organization", label: t("settings.organization") }]} />
      <label className="check-label ns-skill-archive"><Checkbox checked={archived} onChange={event => { setArchived(event.target.checked); setSelected(null) }} />{t("settings.includeArchivedSkills")}</label>
    </>} action={activeData?.capabilities.create && <Button onClick={() => open("new")}><Plus aria-hidden="true" />{t("settings.newSkill")}</Button>} />
  const inlineToolbar = Boolean(!loadError && activeData && rows.length)
  return <>
    {!inlineToolbar && toolbar}
    {loading && <p className="ns-muted" role="status">{debouncedSearch ? t("settings.searchingSkills") : t("settings.loading")}</p>}
    {loadError ? <ProductListEmpty kind="unavailable" title={t("settings.skillsUnavailable")} description={loadError} />
      : activeData && <>
        {rows.length || activeData.has_more ? <ProductListPages rows={rows} hasMore={activeData.has_more} loading={loading} loadingMore={state.loadingMore}
          label={t("settings.loadMoreSkills")} loadingLabel={t("settings.loadingMoreSkills")} onMore={loadMore}
          note={t("settings.moreSkills")} error={state.loadMoreError ? t("settings.loadMoreSkillsFailed") : undefined}>
          {actionRef => rows.length ? <ProductSkillRows skills={rows} onView={open} actionRef={actionRef} toolbar={toolbar} /> : null}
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
