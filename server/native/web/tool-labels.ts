import { t } from "./i18n.ts"
import { providerNames } from "./connection-instances.ts"

/**
 * Connection-scoped tool names carry an opaque grant segment, the same rule as
 * the server's capability lookup (gitlab_b5400c9d_projects -> gitlab_projects).
 * Presentation never shows that segment; the recorded name stays in details.
 */
const scopedName = /^([a-z]+)_[a-z0-9]{8}_(.+)$/
export function toolIdentity(name: string): string {
  const match = scopedName.exec(name)
  return match ? `${match[1]}_${match[2]}` : name
}

const acronyms = new Set(["api", "ci", "http", "https", "url", "id", "pr", "mr", "sso", "mcp", "yaml", "json", "sql", "jwt", "oidc", "saml", "ssh", "aws", "gcp", "ip", "dns", "tls"])
function operationText(operation: string): string {
  return operation.split(" ").map((word, index) => {
    if (acronyms.has(word.toLowerCase())) return word.toUpperCase()
    return index === 0 ? word.charAt(0).toUpperCase() + word.slice(1) : word
  }).join(" ")
}

const readActions = {
  sentry_projects: "connections.listSentryProjects",
  sentry_error_groups: "connections.readErrorGroups",
  grafana_dashboards: "connections.findDashboards",
  grafana_dashboard: "connections.readDashboard",
  prometheus_query: "connections.instantQuery",
  victoriametrics_query: "connections.instantQuery",
  prometheus_query_range: "connections.rangeQuery",
  victoriametrics_query_range: "connections.rangeQuery",
  zabbix_problems: "connections.readProblems",
  zabbix_alerts: "connections.summarizeAlerts",
  wazuh_status: "connections.wazuhStatus",
  wazuh_summary: "connections.wazuhSummary",
  wazuh_agents: "connections.wazuhAgents",
  wazuh_agent: "connections.wazuhAgent",
  bookstack_search: "connections.findPages",
  confluence_search: "connections.findPages",
  bookstack_page: "connections.readPage",
  confluence_page: "connections.readPage",
} as const

export function readActionLabel(identity: string): string | undefined {
  if (Object.hasOwn(readActions, identity)) return t(readActions[identity as keyof typeof readActions])
}

function operationLabel(identity: string): string | undefined {
  if (identity === "piping_mcp") return providerNames.piping
  const match = /^([a-z]+)_(.+)$/.exec(identity)
  if (!match || !Object.hasOwn(providerNames, match[1])) return undefined
  const operation = match[2].replace(/_/g, " ").trim()
  return operation ? `${providerNames[match[1]]} · ${readActionLabel(identity) ?? operationText(operation)}` : undefined
}

/** Translate known controls without rewriting external tool identifiers. */
export function toolLabel(name: string): string {
  const labels = {
    shell: "workspace.toolShell", read_file: "workspace.toolReadFile", list_files: "workspace.toolListFiles", grep: "workspace.toolGrep",
    write_file: "workspace.toolWriteFile", edit_file: "workspace.toolEditFile", apply_patch: "workspace.toolApplyPatch",
    delegate_task: "workspace.toolDelegate", write_plan: "workspace.toolWritePlan", read_plan: "workspace.toolReadPlan",
    browser_open: "workspace.toolBrowserOpen", browser_read: "workspace.toolBrowserRead", browser_action: "workspace.toolBrowserAction",
    request_browser_login: "workspace.toolBrowserLogin", search_conversation_history: "workspace.toolSearchHistory",
  } as const
  const identity = toolIdentity(name)
  if (Object.hasOwn(labels, identity)) return t(labels[identity as keyof typeof labels])
  return operationLabel(identity) ?? identity
}
