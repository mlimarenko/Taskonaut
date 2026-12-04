import type { GraphConfigurationOutput, GraphParameterOutput, NewMessage, NewSession } from "./generated/api"

export function parameterValue<T>(values: Record<string, T>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(values, key) ? values[key] : undefined
}

export function parseLaunchParameters(declarations: readonly GraphParameterOutput[], raw: Record<string, string>) {
  const values: NonNullable<NewMessage["parameters"]> = {}
  let valid = true
  for (const parameter of declarations) {
    const text = parameterValue(raw, parameter.key)
    if (text === undefined || (text === "" && parameter.type !== "string")) {
      if (parameter.required && parameter.default === null) valid = false
      continue
    }
    if (parameter.type === "string" && parameter.required && parameter.default === null && !text.trim()
      && !parameter.choices.some(choice => choice === text)) { valid = false; continue }
    if (parameter.type === "boolean" && text !== "true" && text !== "false") { valid = false; continue }
    const value = parameter.type === "boolean" ? text === "true" : parameter.type === "integer" ? Number(text) : text
    if (parameter.type === "integer" && (!/^-?\d+$/.test(text) || !Number.isSafeInteger(value))) { valid = false; continue }
    if (parameter.choices.length && !parameter.choices.some(choice => choice === value)) { valid = false; continue }
    values[parameter.key] = value
  }
  return { values, valid }
}

export function messageLaunchFields(configuration: GraphConfigurationOutput | null, parameters: NonNullable<NewMessage["parameters"]>,
  issue: NewMessage["youtrack_issue"], pinned: boolean, reply: boolean): Pick<NewMessage, "graph" | "selection" | "parameters" | "youtrack_issue"> {
  if (pinned || reply || !configuration) return {}
  return { ...configuration, parameters, ...(issue ? { youtrack_issue: issue } : {}) }
}

export function homeSubmission(prompt: string, graph: Pick<NewMessage, "graph" | "selection" | "parameters" | "youtrack_issue">,
  privateSession: boolean, attachments: string[]) {
  const body = { prompt, ...graph, attachments }
  const visibility: NonNullable<NewSession["visibility"]> = privateSession ? "private" : "shared"
  return { body, visibility, signature: JSON.stringify([visibility, body]) }
}

export function activeProcessConnections<T extends { id: string; kind: string }>(rows: readonly T[], issue: NewMessage["youtrack_issue"], issueScoped: boolean): T[] {
  return issue ? rows.filter(row => row.id === issue.grant_id) : issueScoped ? rows.filter(row => row.kind !== "youtrack") : [...rows]
}

export function processConnectionsReady(available: boolean, missingRequired: number, issueRequired: boolean, issueValid: boolean, issue: NewMessage["youtrack_issue"]): boolean {
  return available && missingRequired === 0 && issueValid && (!issueRequired || Boolean(issue))
}
