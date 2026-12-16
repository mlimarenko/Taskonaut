/** Display names only. A provider string never selects an account anywhere. */
export const providerNames: Record<string, string> = {
  github: "GitHub", gitlab: "GitLab", youtrack: "YouTrack", ironrag: "IronRAG",
  slack: "Slack", linear: "Linear", notion: "Notion", ssh: "SSH",
  kubernetes: "Kubernetes", api: "API", piping: "Piping", sonarqube: "SonarQube",
  glitchtip: "GlitchTip", planfix: "Planfix", sentry: "Sentry", grafana: "Grafana",
  victoriametrics: "VictoriaMetrics", prometheus: "Prometheus", zabbix: "Zabbix",
  bookstack: "BookStack", confluence: "Confluence", toolbox: "Toolbox",
  jira: "Jira", pagerduty: "PagerDuty", pylon: "Pylon",
}

export function connectionProviderLabel(provider: string): string {
  return providerNames[provider] ?? provider
}
