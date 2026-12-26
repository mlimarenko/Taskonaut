/** Display names only. A provider string never selects an account anywhere. */
export const providerNames: Record<string, string> = {
  github: "GitHub", gitlab: "GitLab", youtrack: "YouTrack", ironrag: "IronRAG",
  slack: "Slack", linear: "Linear", notion: "Notion", ssh: "SSH",
  kubernetes: "Kubernetes", api: "API", piping: "Piping", sonarqube: "SonarQube",
  glitchtip: "GlitchTip", planfix: "Planfix", sentry: "Sentry", grafana: "Grafana",
  victoriametrics: "VictoriaMetrics", prometheus: "Prometheus", zabbix: "Zabbix", wazuh: "Wazuh",
  bookstack: "BookStack", confluence: "Confluence", toolbox: "Toolbox",
  jira: "Jira", pagerduty: "PagerDuty", pylon: "Pylon",
}

export function connectionProviderLabel(provider: string): string {
  return providerNames[provider] ?? provider
}

export function providerCaption(name: string, provider: string): string {
  const label = connectionProviderLabel(provider)
  const normalized = label.trim().toLowerCase()
  return name.split(" · ").some(segment => segment.trim().toLowerCase() === normalized) ? "" : label
}

export function connectionCaption(name: string, provider: string): string {
  return [name, providerCaption(name, provider)].filter(Boolean).join(" · ")
}

/** The operation label already identifies the provider, but not distinct account names. */
export function toolAccountCaption(label: string, account: string | undefined): string | undefined {
  const provider = label.split(" · ", 1)[0]?.trim().toLowerCase()
  return account?.trim().toLowerCase() === provider ? undefined : account
}
