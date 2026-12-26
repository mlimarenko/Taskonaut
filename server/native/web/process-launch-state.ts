import type { GraphConfigurationOutput, GraphParameterOutput, GraphPinnedRevision, NewMessage, NewSession } from "./generated/api"
import { InterfaceError, type catalogs } from "./i18n"

export type LaunchParameterIssue = {
  key: string
  label: string
  kind: "missing" | "invalid"
}

export type LaunchConnectionsSnapshot = {
  loading: boolean
  error: boolean
  hasData: boolean
  missingRequired: number
  issueRequired: boolean
  hasGrant: boolean
  issueValid: boolean
  hasIssue: boolean
}

export type LaunchBlocker =
  | { kind: "parameters"; issues: LaunchParameterIssue[]; firstKey: string; focusField: string }
  | { kind: "connections-loading" }
  | { kind: "connections-error" }
  | { kind: "connections-missing" }
  | { kind: "issue-unavailable" }
  | { kind: "issue-required"; focusField: string }
  | { kind: "issue-invalid"; focusField: string }

type ConversationProcessState = "ready" | "selecting" | "unavailable-pin"

export function conversationProcessState(
  catalog: { instance: boolean; pinned: GraphPinnedRevision | null } | undefined,
  selectionReady: boolean,
): ConversationProcessState {
  if (catalog?.instance) return catalog.pinned ? "ready" : "unavailable-pin"
  return catalog && selectionReady ? "ready" : "selecting"
}

export function canSubmitConversationInput(
  state: ConversationProcessState, mode: "send" | "reply" | "save",
): boolean {
  return mode !== "send" || state === "ready"
}

export function parameterValue<T>(values: Record<string, T>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(values, key) ? values[key] : undefined
}

export function parseLaunchParameters(declarations: readonly GraphParameterOutput[], raw: Record<string, string>) {
  const values: NonNullable<NewMessage["parameters"]> = {}
  const issues: LaunchParameterIssue[] = []
  for (const parameter of declarations) {
    const text = parameterValue(raw, parameter.key)
    if (text === undefined || (text === "" && parameter.type !== "string")) {
      if (parameter.required && parameter.default === null) {
        issues.push({ key: parameter.key, label: parameter.label, kind: "missing" })
      }
      continue
    }
    if (parameter.type === "string" && parameter.required && parameter.default === null && !text.trim()
      && !parameter.choices.some(choice => choice === text)) {
      issues.push({ key: parameter.key, label: parameter.label, kind: "missing" })
      continue
    }
    if (parameter.type === "boolean" && text !== "true" && text !== "false") {
      issues.push({ key: parameter.key, label: parameter.label, kind: "invalid" })
      continue
    }
    const value = parameter.type === "boolean" ? text === "true" : parameter.type === "integer" ? Number(text) : text
    if (parameter.type === "integer" && (!/^-?\d+$/.test(text) || !Number.isSafeInteger(value))) {
      issues.push({ key: parameter.key, label: parameter.label, kind: "invalid" })
      continue
    }
    if (parameter.choices.length && !parameter.choices.some(choice => choice === value)) {
      issues.push({ key: parameter.key, label: parameter.label, kind: "invalid" })
      continue
    }
    values[parameter.key] = value
  }
  return { values, valid: issues.length === 0, issues }
}

export function launchBlocker(
  parameterIssues: readonly LaunchParameterIssue[],
  connections: LaunchConnectionsSnapshot,
): LaunchBlocker | null {
  if (parameterIssues.length > 0) {
    const first = parameterIssues[0]
    return { kind: "parameters", issues: [...parameterIssues], firstKey: first.key, focusField: `param:${first.key}` }
  }
  if (connections.loading) return { kind: "connections-loading" }
  if (connections.error || !connections.hasData) return { kind: "connections-error" }
  if (connections.missingRequired > 0) return { kind: "connections-missing" }
  if (connections.issueRequired && !connections.hasGrant) return { kind: "issue-unavailable" }
  if (connections.issueRequired && !connections.hasIssue) return { kind: "issue-required", focusField: "youtrack-issue" }
  if (!connections.issueValid) return { kind: "issue-invalid", focusField: "youtrack-issue" }
  return null
}

const LAUNCH_BLOCKER_KEYS = new Set<keyof typeof catalogs.en>([
  "graphs.parameterMissingSingle",
  "graphs.parameterMissingMany",
  "graphs.parameterInvalidSingle",
  "graphs.parameterInvalidMany",
  "connections.loading",
  "connections.loadFailed",
  "graphs.missingRequiredConnections",
  "connections.issueUnavailable",
  "connections.issueRequired",
  "connections.issueIdNeeded",
])

export function launchBlockerMessage(blocker: LaunchBlocker): { key: keyof typeof catalogs.en; values?: Record<string, string> } {
  if (blocker.kind === "parameters") {
    const missing = blocker.issues.filter(item => item.kind === "missing")
    if (missing.length > 0) {
      const names = missing.map(item => item.label || item.key).join(", ")
      return { key: missing.length === 1 ? "graphs.parameterMissingSingle" : "graphs.parameterMissingMany", values: { names } }
    }
    const names = blocker.issues.map(item => item.label || item.key).join(", ")
    return { key: blocker.issues.length === 1 ? "graphs.parameterInvalidSingle" : "graphs.parameterInvalidMany", values: { names } }
  }
  if (blocker.kind === "connections-loading") return { key: "connections.loading" }
  if (blocker.kind === "connections-error") return { key: "connections.loadFailed" }
  if (blocker.kind === "connections-missing") return { key: "graphs.missingRequiredConnections" }
  if (blocker.kind === "issue-unavailable") return { key: "connections.issueUnavailable" }
  if (blocker.kind === "issue-required") return { key: "connections.issueRequired" }
  return { key: "connections.issueIdNeeded" }
}

export function launchBlockerError(blocker: LaunchBlocker): InterfaceError {
  const { key, values } = launchBlockerMessage(blocker)
  return new InterfaceError(key, values)
}

export function isLaunchBlockerError(error: unknown): boolean {
  return error instanceof InterfaceError && LAUNCH_BLOCKER_KEYS.has(error.key)
}

export function messageLaunchFields(configuration: GraphConfigurationOutput | null, parameters: NonNullable<NewMessage["parameters"]>,
  issue: NewMessage["youtrack_issue"], pinned: boolean, reply: boolean): Pick<NewMessage, "graph" | "selection" | "parameters" | "youtrack_issue"> {
  if (pinned || reply || !configuration) return {}
  return { ...configuration, parameters, ...(issue ? { youtrack_issue: issue } : {}) }
}

export function homeSubmission(prompt: string, graph: Pick<NewMessage, "graph" | "selection" | "parameters" | "youtrack_issue">,
  privateSession: boolean, attachments: string[], terms?: NewMessage["engineering_contract"]) {
  const body = { prompt, ...graph, attachments, ...(terms ? { engineering_contract: terms } : {}) }
  const visibility: NonNullable<NewSession["visibility"]> = privateSession ? "private" : "shared"
  return { body, visibility, signature: JSON.stringify([visibility, body]) }
}

export function activeProcessConnections<T extends { id: string; kind: string }>(rows: readonly T[], issue: NewMessage["youtrack_issue"], issueScoped: boolean): T[] {
  return issue ? rows.filter(row => row.id === issue.grant_id) : issueScoped ? rows.filter(row => row.kind !== "youtrack") : [...rows]
}

export function processConnectionsReady(available: boolean, missingRequired: number, issueRequired: boolean, issueValid: boolean, issue: NewMessage["youtrack_issue"]): boolean {
  return available && missingRequired === 0 && issueValid && (!issueRequired || Boolean(issue))
}

export type ProcessStarter = {
  label: string
  prompt: string
}

export function applyStarter(draft: string, prompt: string): string {
  const action = prompt.trim()
  if (!action || draft.trim() === action || draft.trimEnd().endsWith(`\n\n${action}`)) return draft
  if (!draft.trim()) return action
  return `${draft}${draft.endsWith("\n\n") ? "" : draft.endsWith("\n") ? "\n" : "\n\n"}${action}`
}

/**
 * Returns starter prompts only when the selected process publication explicitly
 * defines them. Never infers or guesses starters from process name, model, or locale.
 */
export function processStarters(publication: { definition?: unknown } | null | undefined): ProcessStarter[] {
  const definition = publication?.definition
  if (!definition || typeof definition !== "object") return []
  const raw = (definition as { starters?: unknown }).starters
  if (!Array.isArray(raw)) return []
  const result: ProcessStarter[] = []
  for (const item of raw) {
    if (!item || typeof item !== "object") continue
    const label = typeof (item as { label?: unknown }).label === "string" ? (item as { label: string }).label.trim() : ""
    const prompt = typeof (item as { prompt?: unknown }).prompt === "string" ? (item as { prompt: string }).prompt : ""
    if (label && prompt.trim()) result.push({ label, prompt })
  }
  return result
}
