import type {
  ConnectionView, EventTriggerInput, GraphConfigurationInput, GraphParameterOutput, ProductAutomationDefinition, ProductAutomationHistoryEntry, ProductAutomationPreview,
  WebhookMappingOutput, TriggerInput,
  ProductAutomationSummary, TimingOutput, ProductAutomationTrigger,
} from "./generated/api"
import { equal, mergeFields, type RebaseChoice, type RebaseConflict } from "./draft-rebase.ts"
import { InterfaceError, t } from "./i18n"
import { ApiError } from "./api"
import { parseLaunchParameters } from "./process-launch-state"
import { automationStatusValue, type ProductStatusValue } from "./product-list-status"

export type {
  ProductAutomationHistoryPage as AutomationHistoryPage, ProductAutomationInventory as AutomationInventory,
  ProductAutomationRunResult as AutomationRunResult, ProductAutomationWebhookInfo as AutomationWebhookInfo,
  ProductAutomationWebhookResult as AutomationWebhookResult, ProductAutomationTestResult as AutomationTestResult,
} from "./generated/api"

export type AutomationTiming = TimingOutput
/** Editor state: a saved event, or a partially filled one; the service validates every field. */
export type AutomationEvent = EventTriggerInput & { event: string; [key: string]: unknown }
export type AutomationTrigger = Pick<ProductAutomationTrigger, "id"> & { schedule?: AutomationTiming | null; event?: AutomationEvent | null }
export type AutomationDefinition = Omit<ProductAutomationDefinition, "triggers"> & { triggers: AutomationTrigger[] }
export type ProductAutomation = ProductAutomationSummary
export type AutomationPreview = ProductAutomationPreview
export type AutomationSchedule = NonNullable<ProductAutomationPreview["schedule"]>
export type AutomationHistory = ProductAutomationHistoryEntry
export type { ProductEnvironment as AutomationEnvironment } from "./generated/api"
export type AutomationConnection = Pick<ConnectionView, "id" | "name" | "kind" | "enabled" | "shared" | "read_only">

export function automationGraphSeed(
  definition: Pick<AutomationDefinition, "graph" | "selection"> | undefined, useGraphModel: boolean,
): GraphConfigurationInput | null {
  if (!definition?.graph) return null
  return { graph: definition.graph, selection: useGraphModel ? null : definition.selection }
}

/** The launch-fields preview accepts only complete trigger structure, not draft prompt or parameters. */
export function automationLaunchTriggers(triggers: readonly AutomationTrigger[]): TriggerInput[] | null {
  if (!triggers.length) return null
  const inputs: TriggerInput[] = []
  for (const trigger of triggers) {
    if (!/^[A-Za-z0-9_-]{1,40}$/.test(trigger.id) || Boolean(trigger.schedule) === Boolean(trigger.event)) return null
    inputs.push({ id: trigger.id, schedule: trigger.schedule ?? null, event: trigger.event ?? null })
  }
  return inputs
}

/** Saved scalars keep false, zero and whitespace; never turn them into blanks. */
export function automationLaunchSeed(parameters: AutomationDefinition["parameters"]): Record<string, string> {
  return Object.fromEntries(Object.entries(parameters ?? {}).map(([key, value]) => [key, String(value)]))
}

export type AutomationLaunchDraft = { graphKey: string; values: Record<string, string> }

export function initialAutomationLaunchDraft(graphKey = ""): AutomationLaunchDraft {
  return { graphKey, values: {} }
}

/** A different revision starts from its saved values, never from another revision's draft. */
export function beginAutomationLaunchGraph(
  draft: AutomationLaunchDraft, graphKey: string, saved?: AutomationDefinition["parameters"],
): AutomationLaunchDraft {
  return draft.graphKey === graphKey ? draft : { graphKey, values: automationLaunchSeed(saved) }
}

export function setAutomationLaunchValue(draft: AutomationLaunchDraft, graphKey: string, key: string, value: string | undefined): AutomationLaunchDraft {
  const base = draft.graphKey === graphKey ? draft : initialAutomationLaunchDraft(graphKey)
  const values = { ...base.values }
  if (value === undefined) delete values[key]
  else values[key] = value
  return { graphKey, values }
}

/**
 * Send only fields the current preview returned. Zero supplied keys keep a
 * missing map omitted even when optional/defaulted fields are visible; an
 * explicitly saved empty map stays `{}` and stale keys are never resent.
 */
export function automationLaunchParameters(
  definition: AutomationDefinition, fields: readonly GraphParameterOutput[], raw: Record<string, string>,
): { parameters: AutomationDefinition["parameters"] | undefined; valid: boolean } {
  const parsed = parseLaunchParameters(fields, raw)
  if (!parsed.valid) return { parameters: undefined, valid: false }
  if (Object.keys(parsed.values).length > 0) return { parameters: parsed.values, valid: true }
  const saved = definition.parameters
  const explicitEmpty = Object.hasOwn(definition, "parameters") && saved != null && Object.keys(saved).length === 0
  return { parameters: explicitEmpty ? {} : undefined, valid: true }
}

/** A refreshed preview never silently changes the revision underlying an edit. */
export function automationEditRevision(basis: number | null, conflict: boolean): number | null {
  return conflict ? null : basis
}

export function automationRevisionConflict(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409
    && error.details === "The automation changed. Read its current revision."
}

type AutomationRebaseChange = { field: string; conflict: boolean }
export type AutomationRebase = {
  definition: AutomationDefinition
  local: AutomationDefinition
  saved: AutomationDefinition
  conflicts: AutomationRebaseChange[]
  changes: AutomationRebaseChange[]
}

/** Compare JSON objects by content, not by the order their keys were parsed in. */
function canonicalJson(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalJson)
  if (value && typeof value === "object") return Object.fromEntries(Object.keys(value).sort().map(key =>
    [key, canonicalJson((value as Record<string, unknown>)[key])]))
  return value
}
/** A chat change hides the new-chat controls. Never combine it with another tab's setup. */
function automationUnits(definition: AutomationDefinition, changingChat: boolean) {
  const { graph, selection, parameters, repo_url, github_repository_id, session_id, environment_id, connection_ids, ...rest } = definition
  const units: Record<string, Partial<AutomationDefinition>> = {
    process: parameters === undefined ? { graph, selection } : { graph, selection, parameters },
  }
  const repository = { repo_url, github_repository_id }
  const connections = [...connection_ids].sort()
  if (changingChat) {
    units.destination = { session_id, ...repository, environment_id, connection_ids: connections }
  } else {
    units.session_id = { session_id }
    units.repository = repository
    units.environment_id = { environment_id }
    units.connection_ids = { connection_ids: connections }
  }
  for (const [field, value] of Object.entries(rest)) units[field] = { [field]: value }
  for (const field of Object.keys(units)) units[field] = canonicalJson(units[field]) as Partial<AutomationDefinition>
  return units
}

export function automationRebase(
  base: AutomationDefinition, local: AutomationDefinition, remote: AutomationDefinition,
  choices: Readonly<Record<string, RebaseChoice>> = {},
): AutomationRebase {
  const changingChat = local.session_id !== remote.session_id && (
    local.repo_url !== remote.repo_url || local.github_repository_id !== remote.github_repository_id
    || local.environment_id !== remote.environment_id || !equal([...local.connection_ids].sort(), [...remote.connection_ids].sort())
  )
  const original = automationUnits(base, changingChat)
  const draft = automationUnits(local, changingChat)
  const saved = automationUnits(remote, changingChat)
  const overlaps: RebaseConflict[] = []
  const merged = mergeFields(original, draft, saved, "", overlaps)
  for (const { path } of overlaps) {
    if (choices[path] === "saved") merged[path] = saved[path]
  }
  const changes = Object.keys(merged)
    .filter(field => !equal(draft[field], saved[field]))
    .map(field => ({ field, conflict: overlaps.some(item => item.path === field) }))
  const definition = Object.assign({}, ...Object.values(merged)) as AutomationDefinition
  return { definition, local, saved: remote, changes, conflicts: changes.filter(change => change.conflict) }
}

const rebaseFieldKeys = {
  name: "automation.name", prompt: "settings.instructions", session_id: "automation.runIn",
  process: "automation.rebaseProcess", destination: "automation.rebaseDestination",
  triggers: "automation.anyTriggerMatches", repository: "automation.repository", environment_id: "automation.executionEnvironment",
  connection_ids: "settings.connections", metadata: "automation.metadata", queue_events: "automation.queueOverlapping",
  overlap: "automation.eventHandling", max_runs_per_hour: "automation.maxRunsHourly",
  self_management: "automation.selfManagement", mode: "automation.executionMode",
  model: "automation.savedExecutionSettings", harness: "automation.savedExecutionSettings",
} as const

export function automationRebaseFieldLabel(field: string): string {
  return Object.hasOwn(rebaseFieldKeys, field)
    ? t(rebaseFieldKeys[field as keyof typeof rebaseFieldKeys])
    : t("automation.rebaseOtherField")
}

const nativeErrorKeys = {
  "Definition or original authority changed.": "automation.nativeErrorDefinitionChanged",
  "Original owner authority is no longer current.": "automation.nativeErrorAuthorityChanged",
} as const

/** Map the service's fixed sync diagnostics; an unknown diagnostic stays a safe localized message. */
export function automationNativeError(value: string): string {
  if (!value) return ""
  return Object.hasOwn(nativeErrorKeys, value)
    ? t(nativeErrorKeys[value as keyof typeof nativeErrorKeys])
    : t("automation.nativeErrorUnknown")
}

/** The service sends one application-owned notice; render its localized wording, never the English literal. */
export function automationSharingNotice(): string {
  return t("automation.sharedResources")
}

export function automationReadFailureData<T>(path: string, previous: { path: string | null; data?: T }, error: unknown, retain: boolean): T | undefined {
  if (!retain || previous.path !== path || (error instanceof ApiError && [401, 403, 404].includes(error.status))) return undefined
  return previous.data
}

export const calendarFrequencies: { value: AutomationTiming["frequency"]; label: string }[] = [
  { value: "hourly", label: "Hourly" }, { value: "daily", label: "Daily" }, { value: "weekdays", label: "Weekdays" },
  { value: "weekly", label: "Weekly" }, { value: "cron", label: "Custom cron" }, { value: "once", label: "One time" },
]
export function automationStatus(row: Pick<ProductAutomation, "revision" | "legacy_paused" | "native">): ProductStatusValue {
  if (!row.native) return automationStatusValue("unknown", row.legacy_paused ? t("automation.notMigratedPaused") : t("automation.notMigrated"))
  if (row.native.sync_state === "blocked") return automationStatusValue("error", t("automation.blocked"))
  if (row.native.sync_state !== "ready" || row.native.synced_generation !== row.native.generation) return automationStatusValue("pending", t("automation.syncPending"))
  if (row.native.source_revision !== row.revision) return automationStatusValue("warning", t("automation.needsReview"))
  if (row.native.state === "deleted") return automationStatusValue("disabled", t("automation.retired"))
  return row.native.state === "active" ? automationStatusValue("ready", t("automation.enabled")) : automationStatusValue("disabled", t("automation.paused"))
}
export function automationActions(preview: AutomationPreview) {
  const supported = preview.supported && preview.blockers.length === 0, binding = preview.native, caps = preview.capabilities
  const synchronized = binding?.sync_state === "ready" && binding.synced_generation === binding.generation && binding.source_revision === preview.revision
  return {
    edit: caps?.update === true,
    migrate: caps?.migrate === true && supported,
    enable: caps?.enable === true && supported && binding?.state === "paused" && synchronized,
    pause: caps?.pause === true && (binding?.state === "active" || !preview.legacy_paused),
    run: caps?.run === true && supported && synchronized && Boolean(binding) && binding?.state !== "deleted",
    retire: caps?.retire === true,
  }
}
export function eventFieldVisible(event: AutomationEvent, name: string): boolean {
  if (event.provider === "slack") return event.event === "reaction.added"
    ? !["text_contains", "text_starts_with", "sender_type", "include_thread_replies"].includes(name) : name !== "reaction"
  if (event.provider === "gitlab") {
    if (name === "mention") return event.event === "note.merge_request"
    if (name === "action" || name === "status") return event.event !== "note.merge_request"
    if (name === "sender_type") return !event.mention
  }
  if (event.provider === "github") {
    const kind = event.event.split(".")[0]
    if (name === "conclusion") return kind === "check_run"
    if (name === "label") return !["check_run", "push"].includes(kind)
    if (name === "branch") return kind.startsWith("pull_request") || ["check_run", "push"].includes(kind)
  }
  return true
}
/** Event sources come from the server's event_choices; only those providers are offered. */
export function isAutomationProvider(value: string, choices: Record<string, unknown>): value is AutomationEvent["provider"] {
  return Object.hasOwn(choices, value)
}
/** Changing event type clears only fields that the existing editor disables. */
export function changeAutomationEvent(event: AutomationEvent, name: string): AutomationEvent {
  const result: AutomationEvent = { ...event, event: name }
  for (const field of ["text_contains", "text_starts_with", "reaction", "conclusion", "label", "branch", "mention", "action", "status"]) {
    if (!eventFieldVisible(result, field)) result[field] = ""
  }
  if (result.provider === "slack" && name === "reaction.added") {
    result.sender_type = "any"; result.include_thread_replies = false
  }
  return result
}
/** A renamed repository must be resolved again instead of retaining an unrelated numeric ID. */
export function changeAutomationEventField(event: AutomationEvent, field: string, value: unknown): AutomationEvent {
  return {
    ...event,
    [field]: value,
    ...(field === "repository" && value !== event.repository ? { repository_id: null } : {}),
    ...(field === "mention" && value ? { sender_type: "human", action: "" } : {}),
  }
}
export function initialWebhookMapping(): WebhookMappingOutput {
  return {
    event_path: ["event"], resource_path: ["id"], version_path: ["version"],
    inputs: [{ name: "item", path: ["id"], type: "string" }], success_status: 202,
  }
}
export function changeAutomationRepository(definition: AutomationDefinition, repoUrl: string): AutomationDefinition {
  return { ...definition, repo_url: repoUrl, github_repository_id: repoUrl === definition.repo_url ? definition.github_repository_id : null }
}
export function automationMetadata(entries: { key: string; value: string }[]): Record<string, string> {
  const keys = entries.map(entry => entry.key.trim())
  if (keys.some(key => !key)) throw new InterfaceError("automation.metadataKeyRequired")
  if (new Set(keys).size !== keys.length) throw new InterfaceError("automation.metadataKeyDuplicate")
  return Object.fromEntries(entries.map((entry, index) => [keys[index], entry.value]))
}
export function automationSamplePayload(value: string): Record<string, unknown> {
  const parsed: unknown = JSON.parse(value)
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new InterfaceError("automation.sampleObject")
  if (new TextEncoder().encode(value).length > 256 * 1024) throw new InterfaceError("automation.sampleSize")
  return parsed as Record<string, unknown>
}
const blockerMessages = (): Record<string, string> => ({
  scheduled_chat_unavailable: t("automation.blockerChat"), execution_mode_not_supported: t("automation.blockerExecutionMode"),
  too_many_triggers: t("automation.blockerTriggerCount"), event_trigger_adapter_required: t("automation.blockerEventAdapter"),
  connection_mapping_required: t("automation.blockerConnectionMapping"), repository_bootstrap_adapter_required: t("automation.blockerRepositoryPreparation"),
  repository_identity_requires_verified_metadata: t("automation.blockerRepositoryIdentity"), environment_adapter_required_choose_none_explicitly: t("automation.blockerEnvironment"),
  automated_self_management_grants_not_supported: t("automation.blockerSelfManagement"), delivery_adapter_required: t("automation.blockerDelivery"),
  prompt_exceeds_native_limit: t("automation.blockerPromptLength"), model_not_enabled_in_native_core: t("automation.blockerNativeModel"),
  published_graph_requires_explicit_owner_configuration: t("automation.blockerPublishedGraph"),
  model_not_enabled: t("automation.blockerModel"), legacy_occurrences_must_finish: t("automation.blockerEarlierRuns"),
  owner_action_required: t("automation.blockerOwner"), slack_event_source_requires_installation_scopes_and_shared_authority: t("automation.blockerSlack"),
  specific_legacy_session_requires_continuation_mapping: t("automation.blockerSessionMapping"), selected_connections_require_onboarding_or_authorization: t("automation.blockerConnectionAuthorization"),
  selected_environment_requires_its_current_repository_connection: t("automation.blockerEnvironmentConnection"),
})
export function automationBlocker(code: string): string {
  if (code.startsWith("webhook_receiver_not_configured:")) return t("automation.blockerWebhook", { name: code.slice("webhook_receiver_not_configured:".length) })
  if (code === "webhook_connection_required:gitlab") return t("automation.blockerGitlabWebhookConnection")
  if (code.startsWith("once_already_consumed:")) return t("automation.blockerOnceConsumed", { name: code.slice("once_already_consumed:".length) })
  if (code.startsWith("once_requires_future_time:")) return t("automation.blockerOnceFuture", { name: code.slice("once_requires_future_time:".length) })
  const messages = blockerMessages()
  return Object.hasOwn(messages, code) ? messages[code] : code
}
export function historySessionHash(row: AutomationHistory): string | undefined {
  if (!row.session_id) return undefined
  if (row.engine === "legacy") return `#run=${encodeURIComponent(row.session_id)}`
  if (row.engine === "pydantic-v1") return `#${encodeURIComponent(row.session_id)}`
  return undefined
}
/** One-time editor uses explicit UTC wall time, so browser timezone and DST cannot shift it. */
export function onceUtcInput(value: string | null): string {
  if (!value) return ""
  const instant = new Date(value)
  return Number.isNaN(instant.valueOf()) ? "" : instant.toISOString().slice(0, 19)
}
export function onceUtcInstant(value: string): string {
  if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?$/.test(value)) throw new InterfaceError("automation.invalidOnceUtc")
  const normalized = value.length === 16 ? `${value}:00` : value
  const instant = new Date(`${normalized}Z`)
  if (Number.isNaN(instant.valueOf()) || instant.toISOString().slice(0, 19) !== normalized) throw new InterfaceError("automation.invalidOnceUtc")
  return instant.toISOString()
}
export function validateAutomation(definition: AutomationDefinition, now = Date.now(), requireFuture = true): void {
  if (definition.name.trim().length < 2 || definition.name.trim().length > 100) throw new InterfaceError("automation.invalidName")
  if (definition.prompt.trim().length < 3 || definition.prompt.trim().length > 500_000) throw new InterfaceError("automation.invalidPrompt")
  if (definition.triggers.length < 1 || definition.triggers.length > 16) throw new InterfaceError("automation.invalidTriggerCount")
  if (new Set(definition.triggers.map(trigger => trigger.id)).size !== definition.triggers.length) throw new InterfaceError("automation.duplicateTrigger")
  if (definition.max_runs_per_hour !== null && (!Number.isSafeInteger(definition.max_runs_per_hour) || definition.max_runs_per_hour < 1)) throw new InterfaceError("automation.invalidHourlyCap")
  if (definition.repo_url && !/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/?$/.test(definition.repo_url.trim())) throw new InterfaceError("automation.invalidRepository")
  for (const trigger of definition.triggers) {
    if (!/^[A-Za-z0-9_-]{1,40}$/.test(trigger.id)) throw new InterfaceError("automation.invalidTriggerId")
    if (Boolean(trigger.schedule) === Boolean(trigger.event)) throw new InterfaceError("automation.invalidTriggerSource")
    const timing = trigger.schedule
    if (!timing) continue // Canonical provider validation remains on the service.
    if (!calendarFrequencies.some(item => item.value === timing.frequency)) throw new InterfaceError("automation.invalidFrequency")
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(timing.time)) throw new InterfaceError("automation.invalidTime")
    if (!Number.isInteger(timing.weekday) || timing.weekday < 0 || timing.weekday > 6) throw new InterfaceError("automation.invalidWeekday")
    try { new Intl.DateTimeFormat("en", { timeZone: timing.timezone }).format() } catch { throw new InterfaceError("automation.invalidTimezone") }
    if (timing.frequency === "cron") {
      const fields = timing.cron.trim().split(/\s+/), ranges = [[0, 59], [0, 23], [1, 31], [1, 12], [0, 7]]
      if (fields.length !== 5) throw new InterfaceError("automation.invalidCronFields")
      fields.forEach((field, index) => field.split(",").forEach(part => {
        if (!/^(\*|\d+(?:-\d+)?)(?:\/\d+)?$/.test(part)) throw new InterfaceError("automation.invalidCronSyntax")
        const [value, step] = part.split("/"), numbers = value === "*" ? [] : value.split("-").map(Number), [low, high] = ranges[index]
        if (numbers.some(number => number < low || number > high) || (numbers.length === 2 && numbers[0] > numbers[1]) || (step !== undefined && (+step < 1 || +step > high - low + 1))) throw new InterfaceError("automation.invalidCronRange")
      }))
    }
    if (timing.frequency === "once" && (!timing.run_at || !Number.isFinite(Date.parse(timing.run_at)) || (requireFuture && Date.parse(timing.run_at) <= now))) throw new InterfaceError("automation.onceFutureRequired")
  }
}
/** Transport retries keep one identity; changed intent gets a new receipt key. */
export class AutomationRequestKeys {
  private previous: { signature: string; key: string } | null = null
  forIntent(path: string, body: unknown): string {
    const signature = JSON.stringify([path, body])
    if (this.previous?.signature !== signature) this.previous = { signature, key: crypto.randomUUID() }
    return this.previous.key
  }
  complete(): void { this.previous = null }
}
