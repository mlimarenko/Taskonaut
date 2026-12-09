import { t } from "./i18n.ts"

/**
 * Connection-scoped tool names carry an opaque grant segment, the same rule as
 * the server's capability lookup (gitlab_b5400c9d_projects -> gitlab_projects).
 * Presentation never shows that segment; the recorded name stays in details.
 */
const scopedName = /^([a-z]+)_[a-z0-9]{8}_(.+)$/
const providerNames: Record<string, string> = {
  gitlab: "GitLab", github: "GitHub", youtrack: "YouTrack", notion: "Notion",
  slack: "Slack", jira: "Jira", linear: "Linear", pagerduty: "PagerDuty", pylon: "Pylon",
  piping: "Piping MCP", sonarqube: "SonarQube",
}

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

/** A connected-service operation reads as "GitLab · Projects" without its grant. */
function operationLabel(identity: string): string | undefined {
  const match = /^([a-z]+)_(.+)$/.exec(identity)
  if (!match || !Object.hasOwn(providerNames, match[1])) return undefined
  const operation = match[2].replace(/_/g, " ").trim()
  return operation ? `${providerNames[match[1]]} · ${operationText(operation)}` : undefined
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
