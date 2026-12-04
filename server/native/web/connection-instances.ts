/** Display names only. A provider string never selects an account anywhere. */
const providerNames: Record<string, string> = {
  github: "GitHub", gitlab: "GitLab", youtrack: "YouTrack", ironrag: "IronRAG",
  slack: "Slack", linear: "Linear", notion: "Notion", ssh: "SSH",
  kubernetes: "Kubernetes", api: "API", piping: "Piping MCP", sonarqube: "SonarQube",
  glitchtip: "GlitchTip", planfix: "Planfix",
}

export function connectionProviderLabel(provider: string): string {
  return providerNames[provider] ?? provider
}
