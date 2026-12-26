import type { ApiConnectionBody, ConnectionSettings, ConnectionSettingsChangeWritable, ConnectionType, KubernetesConnectionBody, PlanfixTokenConnectionWritable, SshConnectionBody } from "./generated/api"
import { InterfaceError } from "./i18n"

export type ScopedProvider = "ssh" | "kubernetes" | "api"
const scopedProviders: readonly ScopedProvider[] = ["ssh", "kubernetes", "api"]
export function isScopedProvider(value: string): value is ScopedProvider {
  return (scopedProviders as readonly string[]).includes(value)
}

export const readOnlyAccountHints = {
  sentry: "connections.sentryTokenHelp",
  grafana: "connections.grafanaTokenHelp",
  victoriametrics: "connections.metricsTokenHelp",
  prometheus: "connections.metricsTokenHelp",
  zabbix: "connections.zabbixTokenHelp",
  wazuh: "connections.wazuhTokenHelp",
  bookstack: "connections.bookstackTokenHelp",
  confluence: "connections.confluenceTokenHelp",
} as const satisfies Partial<Record<ConnectionType["provider"], string>>

export function isReadOnlyAccountProvider(provider: string): provider is keyof typeof readOnlyAccountHints {
  return Object.hasOwn(readOnlyAccountHints, provider)
}

export function validateReadOnlyAccountTarget(base: string, previous: string | undefined, credential: string): void {
  let url: URL
  try { url = new URL(base) } catch { throw new InterfaceError("connections.invalidInstallationUrl") }
  if (url.protocol !== "https:" || url.username || url.password || /[?#\\%\s]/.test(base)
    || /\/(?:api(?:\/.*)?|api_jsonrpc\.php)\/?$/i.test(url.pathname) || /\/\.{1,2}(?:\/|$)/.test(base)) {
    throw new InterfaceError("connections.invalidInstallationUrl")
  }
  if (previous !== undefined && base.trim() !== previous.trim() && !credential.trim()) {
    throw new InterfaceError("connections.changedUrlTokenRequired")
  }
}

const MAX_PLANFIX_PROJECTS = 100
/** A positive project number that a JavaScript number can carry without rounding. */
const PLANFIX_PROJECT = /^[1-9][0-9]{0,15}$/
function checkedPlanfixProjects(projects: number[]): number[] {
  if (projects.length < 1 || projects.length > MAX_PLANFIX_PROJECTS
    || !projects.every(project => Number.isSafeInteger(project) && project > 0)) {
    throw new InterfaceError("connections.invalidPlanfixProjects")
  }
  return projects
}
export function planfixProjectNumbers(value: string): number[] {
  const values = [...new Set(value.trim().split(/[\s,]+/).filter(Boolean))]
  if (values.length < 1 || values.length > MAX_PLANFIX_PROJECTS) {
    throw new InterfaceError("connections.invalidPlanfixProjects")
  }
  const projects = values.map(item => Number(item))
  if (!values.every((item, index) => PLANFIX_PROJECT.test(item)
    && Number.isSafeInteger(projects[index]) && projects[index] > 0)) {
    throw new InterfaceError("connections.invalidPlanfixProjects")
  }
  return checkedPlanfixProjects(projects)
}

/** A Planfix enrollment grants comment access only by explicit single-project consent. */
export function planfixConnectionBody(baseUrl: string, credential: string, projects: number[], write = false): PlanfixTokenConnectionWritable {
  const value = credential.trim()
  if (!value) throw new InterfaceError("connections.tokenRequired")
  const projectNumbers = checkedPlanfixProjects(projects)
  if (write && projectNumbers.length !== 1) throw new InterfaceError("connections.planfixWriteOneProject")
  const body: PlanfixTokenConnectionWritable = { base_url: baseUrl, token: value, project_numbers: projectNumbers }
  if (write) body.write = true
  return body
}

/** Planfix settings keep the saved token unless the operator supplies a replacement. */
export function planfixSettingsBody(baseUrl: string, projects: number[], credential?: string): ConnectionSettingsChangeWritable {
  const body: ConnectionSettingsChangeWritable = {
    base_url: baseUrl, project_numbers: checkedPlanfixProjects(projects),
  }
  if (credential !== undefined) {
    const value = credential.trim()
    if (!value) throw new InterfaceError("connections.tokenRequired")
    body.token = value
  }
  return body
}

export const kubernetesKinds = ["pod", "deployment", "statefulset", "daemonset", "job", "cronjob", "service", "ingress"] as const
export type KubernetesKind = (typeof kubernetesKinds)[number]

export type SshEnrollment = {
  host: string
  /** The form keeps a string so an empty field stays empty instead of becoming 0. */
  port: string
  username: string
  privateKey: string
  knownHosts: string
  readUnits: string
}

export type KubernetesEnrollment = { apiServer: string; token: string; caPem: string; namespaces: string; kinds: KubernetesKind[] }
export type ApiEnrollment = { baseUrl: string; token: string; pathPrefix: string }

export function accountSettingsBody(baseUrl: string, credential: string, write: boolean | undefined): ConnectionSettingsChangeWritable {
  return { base_url: baseUrl, ...(credential ? { token: credential } : {}), ...(write === undefined ? {} : { write }) }
}

export const MAX_PRIVATE_KEY_BYTES = 32_768
const MAX_CA_BYTES = 65_536
const MAX_TOKEN_BYTES = 8_192
const MAX_READ_UNITS = 50
const MAX_READ_UNIT_LENGTH = 128
const UNIT = /^[A-Za-z0-9][A-Za-z0-9@._:-]*$/
const NAMESPACE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/
const PEM_BEGIN = /^-----BEGIN [A-Z0-9 ]+-----/
const PEM_END = /-----END [A-Z0-9 ]+-----\s*$/

const bytes = (value: string) => new TextEncoder().encode(value).length

/** One HTTPS origin; a path, credentials, query or fragment would silently widen or change the target. */
function httpsOrigin(value: string): string {
  const trimmed = value.trim()
  if (!trimmed || /\s/.test(trimmed)) throw new InterfaceError("connections.httpsOriginInvalid")
  let url: URL
  try { url = new URL(trimmed) } catch { throw new InterfaceError("connections.httpsOriginInvalid") }
  if (url.protocol !== "https:" || url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new InterfaceError("connections.httpsOriginInvalid")
  }
  return url.origin
}

function token(value: string): string {
  const trimmed = value.trim()
  if (!trimmed) throw new InterfaceError("connections.tokenRequired")
  if (bytes(trimmed) > MAX_TOKEN_BYTES) throw new InterfaceError("connections.tokenInvalid")
  return trimmed
}

function certificate(value: string): string {
  const trimmed = value.trim()
  if (!trimmed) return ""
  if (bytes(trimmed) > MAX_CA_BYTES || !PEM_BEGIN.test(trimmed) || !PEM_END.test(trimmed)) {
    throw new InterfaceError("connections.caInvalid")
  }
  return trimmed
}

function units(value: string): string[] {
  const selected = [...new Set(value.split(/[\s,]+/).filter(Boolean))]
  if (selected.length > MAX_READ_UNITS
    || selected.some(unit => unit.length > MAX_READ_UNIT_LENGTH || !UNIT.test(unit))) {
    throw new InterfaceError("connections.sshReadUnitsInvalid", { count: MAX_READ_UNITS })
  }
  return selected
}

function knownHosts(value: string): string {
  const text = value.trim()
  if (!text) throw new InterfaceError("connections.sshKnownHostsInvalid")
  const lines = text.split(/\r?\n/).map(line => line.trim()).filter(line => line && !line.startsWith("#"))
  const usable = lines.length > 0 && lines.every(line => {
    const fields = line.split(/\s+/)
    return fields.length >= 3 && fields[2].length > 0
  })
  if (!usable) throw new InterfaceError("connections.sshKnownHostsInvalid")
  return text
}

/** Validate the non-secret SSH target fields shared by enrollment and settings edits. */
function sshTarget(enrollment: SshEnrollment) {
  const host = enrollment.host.trim()
  if (!host || host.length > 253 || /\s/.test(host)) throw new InterfaceError("connections.sshHostInvalid")
  const port = enrollment.port.trim() === "" ? 22 : Number(enrollment.port)
  if (!Number.isInteger(port) || port < 1 || port > 65_535) throw new InterfaceError("connections.sshPortInvalid")
  const username = enrollment.username.trim()
  if (!username || username.length > 32 || !/^[a-z_][a-z0-9_-]*$/.test(username)) throw new InterfaceError("connections.sshUsernameInvalid")
  return { host, port, username, known_hosts: knownHosts(enrollment.knownHosts), read_units: units(enrollment.readUnits) }
}

/** One exact SSH host, read-only: no write units or writable paths are offered. */
export function sshConnectionBody(enrollment: SshEnrollment): SshConnectionBody {
  const privateKey = enrollment.privateKey
  if (!privateKey.trim()) throw new InterfaceError("connections.sshKeyRequired")
  if (bytes(privateKey) > MAX_PRIVATE_KEY_BYTES) throw new InterfaceError("connections.sshKeyTooLarge")
  if (!PEM_BEGIN.test(privateKey) || !PEM_END.test(privateKey)) throw new InterfaceError("connections.sshKeyInvalid")
  return { hosts: [{ ...sshTarget(enrollment), private_key: privateKey }] }
}

/** Non-secret target fields for an existing SSH connection; the saved key stays on the server. */
export function sshSettingsBody(enrollment: SshEnrollment) {
  return sshTarget(enrollment)
}

/** Explicit Kubernetes namespaces and the kinds an operator selected, never every kind. */
export function kubernetesConnectionBody(enrollment: KubernetesEnrollment): KubernetesConnectionBody {
  const apiServer = httpsOrigin(enrollment.apiServer)
  const namespaces = enrollment.namespaces.split(/[\s,]+/).filter(Boolean)
  if (!namespaces.length || namespaces.length > 64 || new Set(namespaces).size !== namespaces.length
    || namespaces.some(namespace => !NAMESPACE.test(namespace))) {
    throw new InterfaceError("connections.kubernetesNamespaceInvalid")
  }
  const kinds = [...new Set(enrollment.kinds)]
  if (!kinds.length || kinds.some(kind => !kubernetesKinds.includes(kind))) {
    throw new InterfaceError("connections.kubernetesKindsInvalid")
  }
  return {
    api_server: apiServer, token: token(enrollment.token), ca_pem: certificate(enrollment.caPem),
    namespaces, kinds,
  }
}

/** One HTTPS origin and one absolute path prefix; the site root is a separate, wider grant. */
export function apiConnectionBody(enrollment: ApiEnrollment): ApiConnectionBody {
  const baseUrl = httpsOrigin(enrollment.baseUrl)
  const prefix = enrollment.pathPrefix.trim()
  if (!prefix) throw new InterfaceError("connections.apiPathRequired")
  if (prefix === "/") throw new InterfaceError("connections.apiPathRoot")
  const segments = prefix.split("/")
  if (!prefix.startsWith("/") || prefix.includes("//") || /[?#\\%\s]/.test(prefix)
    || prefix.endsWith("/") || segments.includes(".") || segments.includes("..") || bytes(prefix) > 1024) {
    throw new InterfaceError("connections.apiPathInvalid")
  }
  return { base_url: baseUrl, token: token(enrollment.token), paths: [prefix] }
}

/**
 * Non-secret settings carried into the credential replacement form for an already
 * configured connection. New/unconnected instances start empty; secrets are never read.
 */
export function credentialReplacementSettings<T extends Partial<ConnectionSettings>>(
  connected: boolean,
  settings?: T | null,
): T | undefined {
  return connected && settings ? settings : undefined
}

export function productConnectionInitialState(
  initial?: Partial<ConnectionSettings> | null,
  editing = false,
) {
  return {
    token: "",
    baseUrl: initial?.base_url ?? "",
    projectIds: initial?.project_ids?.join("\n") ?? "",
    projectNumbers: initial?.project_numbers?.join("\n") ?? "",
    libraryRefs: initial?.library_refs?.join("\n") ?? "",
    projectRefs: initial?.project_refs?.join("\n") ?? "",
    projectScope: (initial?.account_scope === "full" ? "all" : "projects") as "projects" | "all",
    accountConsent: editing,
    // Never auto-enable write scope when replacing credentials or enrolling anew.
    writeConsent: editing ? initial?.write === true : false,
  }
}
