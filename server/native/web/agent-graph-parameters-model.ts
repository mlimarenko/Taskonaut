import type { AgentGraphDefinitionOutput } from "./generated/api"

/** The public launch-parameter scalar published by the backend contract. */
export type GraphParameter = AgentGraphDefinitionOutput["parameters"][number]
export type GraphParameterType = GraphParameter["type"]
export type GraphParameterValue = Exclude<GraphParameter["default"], null>

export const graphParameterTypes = ["string", "integer", "boolean"] as const
export const maxGraphParameters = 32
export const maxParameterChoices = 32
export const maxParameterStringLength = 65_536
export const maxParameterInteger = 9_007_199_254_740_991

const parameterKeyPattern = /^[a-z][a-z0-9_]{0,63}$/
const reservedParameterKey = /^(?:credential|secret|token|password|api_key|apikey|authorization|authority|identity|actor|grant|approval|permission|role|scope|connection)(?:_|$)/

export function authoredParameters(definition: AgentGraphDefinitionOutput): GraphParameter[] {
  return definition.parameters
}

export function withAuthoredParameters(
  definition: AgentGraphDefinitionOutput,
  parameters: readonly GraphParameter[],
): AgentGraphDefinitionOutput {
  return { ...definition, parameters: [...parameters] }
}

export function nextParameterKey(parameters: readonly Pick<GraphParameter, "key">[]): string {
  if (!parameters.some(parameter => parameter.key === "param")) return "param"
  for (let index = 2; ; index += 1) {
    const candidate = `param_${index}`
    if (!parameters.some(parameter => parameter.key === candidate)) return candidate
  }
}

export function newGraphParameter(
  parameters: readonly Pick<GraphParameter, "key">[],
  label = "Parameter",
): GraphParameter {
  return {
    key: nextParameterKey(parameters), label, type: "string", required: false,
    default: null, choices: [],
  }
}

export function addGraphParameter(
  definition: AgentGraphDefinitionOutput,
  label?: string,
): AgentGraphDefinitionOutput {
  const parameters = authoredParameters(definition)
  if (parameters.length >= maxGraphParameters) return withAuthoredParameters(definition, parameters)
  return withAuthoredParameters(definition, [...parameters, newGraphParameter(parameters, label)])
}

export function updateGraphParameter(
  definition: AgentGraphDefinitionOutput,
  index: number,
  patch: Partial<GraphParameter>,
): AgentGraphDefinitionOutput {
  return withAuthoredParameters(definition, authoredParameters(definition).map((parameter, current) => {
    if (current !== index) return parameter
    return { ...parameter, ...patch }
  }))
}

export function removeGraphParameter(definition: AgentGraphDefinitionOutput, index: number): AgentGraphDefinitionOutput {
  return withAuthoredParameters(definition, authoredParameters(definition).filter((_, current) => current !== index))
}

/** A type change clears values that no longer match; it never coerces them. */
export function changeGraphParameterType(parameter: GraphParameter, type: GraphParameterType): GraphParameter {
  if (parameter.type === type) return parameter
  const { folder_defaults, ...rest } = parameter
  return { ...rest, type, default: null, choices: [] }
}

export function setParameterDefault(parameter: GraphParameter, enabled: boolean): GraphParameter {
  if (!enabled) return { ...parameter, default: null }
  return {
    ...parameter,
    default: parameter.choices[0] ?? (parameter.type === "string" ? "" : parameter.type === "integer" ? 0 : false),
  }
}

export function setParameterDefaultValue(parameter: GraphParameter, value: GraphParameterValue): GraphParameter {
  return { ...parameter, default: value }
}

export function addParameterChoice(parameter: GraphParameter): GraphParameter {
  if (parameter.choices.length >= maxParameterChoices) return parameter
  return {
    ...parameter,
    choices: [...parameter.choices, parameter.type === "string" ? "" : parameter.type === "integer" ? 0 : true],
  }
}

export function updateParameterChoice(parameter: GraphParameter, index: number, value: GraphParameterValue): GraphParameter {
  return { ...parameter, choices: parameter.choices.map((choice, current) => current === index ? value : choice) }
}

export function removeParameterChoice(parameter: GraphParameter, index: number): GraphParameter {
  return { ...parameter, choices: parameter.choices.filter((_, current) => current !== index) }
}

export function parseParameterInteger(text: string): number | null {
  if (!/^-?(?:0|[1-9]\d*)$/.test(text)) return null
  const value = Number(text)
  return Number.isSafeInteger(value) && Math.abs(value) <= maxParameterInteger ? value : null
}

function matchesType(type: GraphParameterType, value: GraphParameterValue): boolean {
  if (type === "string") return typeof value === "string" && value.length <= maxParameterStringLength
  if (type === "integer") return typeof value === "number" && Number.isSafeInteger(value)
  return typeof value === "boolean"
}

const choiceIdentity = (value: GraphParameterValue) => `${typeof value}:${JSON.stringify(value)}`

export type GraphParameterIssue =
  | "invalidKey"
  | "duplicateKey"
  | "reservedKey"
  | "duplicateChoice"
  | "defaultNotChoice"

export const graphParameterIssueKeys = {
  invalidKey: "parameters.invalidKey",
  duplicateKey: "parameters.duplicateKey",
  reservedKey: "parameters.reservedKey",
  duplicateChoice: "parameters.duplicateChoice",
  defaultNotChoice: "parameters.defaultNotChoice",
} as const

/** Server-owned validity is the final word; these are the local preflight checks. */
export function graphParameterIssues(
  parameter: GraphParameter,
  parameters: readonly Pick<GraphParameter, "key">[],
): GraphParameterIssue[] {
  const issues = new Set<GraphParameterIssue>()
  if (!parameterKeyPattern.test(parameter.key)) issues.add("invalidKey")
  if (parameters.filter(item => item.key === parameter.key).length > 1) issues.add("duplicateKey")
  if (reservedParameterKey.test(parameter.key)) issues.add("reservedKey")
  if (parameter.default !== null && !matchesType(parameter.type, parameter.default)) issues.add("defaultNotChoice")
  if (parameter.default !== null && parameter.choices.length > 0 && !parameter.choices.some(choice => choiceIdentity(choice) === choiceIdentity(parameter.default as GraphParameterValue))) {
    issues.add("defaultNotChoice")
  }
  if (new Set(parameter.choices.map(choiceIdentity)).size !== parameter.choices.length) issues.add("duplicateChoice")
  if (parameter.choices.some(choice => !matchesType(parameter.type, choice))) issues.add("defaultNotChoice")
  return [...issues]
}
