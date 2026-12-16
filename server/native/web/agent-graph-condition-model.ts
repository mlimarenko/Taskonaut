import type { AgentGraphDefinitionOutput } from "./generated/api"
import { parseGraphNumber } from "./agent-graph-fields-model"
import { graphUsesDag } from "./agent-graph-node-wiring-model"

export type Condition = Extract<AgentGraphDefinitionOutput["nodes"][number], { kind: "condition" }>
export const conditionBranches = {
  true_outcome: "condition.matched", false_outcome: "condition.failed",
  missing_outcome: "condition.missing", error_outcome: "condition.error",
} as const
export type Branch = keyof typeof conditionBranches

// The four outcomes must remain distinct, including while editing a draft.
export function assignOutcome(node: Condition, branch: Branch, outcome: string): Condition {
  const other = (Object.keys(conditionBranches) as Branch[]).find(key => node[key] === outcome)
  return { ...node, ...(other && { [other]: node[branch] }), [branch]: outcome }
}

export const comparisons = {
  "!=": "condition.notText", "==": "condition.text",
  notBlank: "condition.filledText", blank: "condition.blankText",
  ">": "condition.gt", ">=": "condition.gte", "<": "condition.lt", "<=": "condition.lte",
  numberEqual: "condition.equal", numberDifferent: "condition.different",
  "is True": "condition.yes", "is False": "condition.no",
  "is None": "condition.null", "is not None": "condition.notNull",
  "length >": "condition.nonEmpty", "length ==": "condition.empty",
} as const
export type Comparison = keyof typeof comparisons
export type Check = { input: string; op: Comparison; value: string }
export type Rule = { join: "and" | "or"; checks: Check[] }
type Binding = Condition["inputs"][string]
type InputType = "number" | "boolean" | "string" | "container" | "null" | "unknown"

export function inputType(binding: Binding, parameters: AgentGraphDefinitionOutput["parameters"]): InputType {
  if (binding.kind === "reference" || binding.kind === "exclusive_reference") return "unknown"
  if (binding.kind === "input") {
    if (binding.key === "prompt") return "string"
    const type = parameters.find(item => item.key === binding.key)?.type
    return type === "integer" ? "number" : type ?? "unknown"
  }
  if (binding.value === null) return "null"
  if (typeof binding.value === "object") return "container"
  if (typeof binding.value === "boolean") return "boolean"
  return typeof binding.value === "number" ? "number" : "string"
}

export function allowedComparisons(type: InputType) {
  return (Object.keys(comparisons) as Comparison[]).filter(op => {
    if (type === "unknown") return true
    if (op.startsWith("length ")) return type === "string" || type === "container"
    if (op === "is None" || op === "is not None") return type === "null"
    if (op === "is True" || op === "is False") return type === "boolean"
    if (operand(op) === "number") return type === "number"
    return type === "string"
  })
}

export function conditionSources(node: Condition, { parameters, nodes, needs, artifact_outputs, edges }:
  Pick<AgentGraphDefinitionOutput, "parameters" | "nodes" | "needs" | "artifact_outputs" | "edges">) {
  // Decision nodes and DAGs require a root invocation.
  const canNest = !nodes.some(item => item.kind === "decision") && !graphUsesDag({ needs, artifact_outputs, edges })
  const bindings = new Map(Object.entries(node.inputs))
  const bound = new Set([...bindings.values()].flatMap(b => b.kind === "input" ? [b.key] : []))
  for (const key of [...parameters.map(item => item.key), "prompt"]) {
    if (!bindings.has(key) && !bound.has(key)) bindings.set(key, { kind: "input", key })
  }
  return [...bindings].filter(([name]) => conditionName(name)).map(([value, binding]) => {
    const direct = allowedComparisons(inputType(binding, parameters))
    const parentPrompt = canNest && binding.kind === "input" && binding.key === "prompt"
    const ops = parentPrompt ? allowedComparisons("unknown") : direct
    const initial: Comparison = ops.includes("notBlank") ? "notBlank" : ops[0]
    return { value, binding, ops, direct, parentPrompt, initial }
  })
}

const keywords = new Set("False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield".split(" "))
export function conditionName(name: string) {
  return /^[_\p{ID_Start}][_\p{ID_Continue}]*$/u.test(name) && name.normalize("NFKC") === name && !keywords.has(name)
}

export function operand(op: Comparison) {
  if (op === "==" || op === "!=") return "text"
  return op.startsWith("is ") || op.startsWith("length ") || op === "blank" || op === "notBlank" ? null : "number"
}

export function conditionNumber(value: string) {
  // The evaluator accepts numeric constants, not unary +/- expressions.
  return /^(?:0|[1-9]\d*)(?:\.\d*)?(?:[eE][+-]?\d+)?$/.test(value) && parseGraphNumber(value).error === null
}

// Read just the flat comparisons the form can write. Never split inside quoted
// text, guess the precedence of mixed operators, or translate arbitrary Python.
export function readRule(expression: string): Rule | null {
  const checks: Check[] = []
  let join: Rule["join"] | undefined
  let rest = expression.trim()
  while (rest) {
    const match = /^(?:len\(([_\p{ID_Start}][_\p{ID_Continue}]*)\)|([_\p{ID_Start}][_\p{ID_Continue}]*))[ \t]*(?:(is (?:not None|None|True|False))|(==|!=|>=|<=|>|<)[ \t]*("(?:[^"\\\r\n]|\\["\\t])*"|'[^'\\\r\n]*'|[\d.eE+-]+))/u.exec(rest)
    if (!match) return null
    const [part, length, name, identity, symbol, literal] = match
    const input = length || name
    if (!conditionName(input)) return null
    let op: Comparison, value = ""
    if (length) {
      if (literal !== "0" || ![">", "==", "!="].includes(symbol)) return null
      op = symbol === "==" ? "length ==" : "length >"
    } else if (identity) {
      op = identity as Comparison
    } else if (literal.startsWith('"') || literal.startsWith("'")) {
      if (symbol !== "==" && symbol !== "!=") return null
      value = literal.slice(1, -1).replace(/\\(["\\t])/g, (_, c) => c === "t" ? "\t" : c)
      op = value ? symbol : symbol === "==" ? "blank" : "notBlank"
    } else {
      if (!conditionNumber(literal)) return null
      op = symbol === "==" ? "numberEqual" : symbol === "!=" ? "numberDifferent" : symbol as Comparison
      value = literal
    }
    checks.push({ input, op, value })
    rest = rest.slice(part.length)
    if (!rest) break
    const separator = /^[ \t]+(and|or)[ \t]+/.exec(rest)
    if (!separator || (join && join !== separator[1])) return null
    join = separator[1] as Rule["join"]
    rest = rest.slice(separator[0].length)
  }
  return { join: join ?? "and", checks }
}

export function writeRule({ join, checks }: Rule): string {
  return checks.map(({ input, op, value }) => {
    if (op.startsWith("length ")) return `len(${input}) ${op.slice(7)} 0`
    if (op.startsWith("is ")) return `${input} ${op}`
    if (op === "blank" || op === "notBlank") return `${input} ${op === "blank" ? "==" : "!="} ""`
    const symbol = op === "numberEqual" ? "==" : op === "numberDifferent" ? "!=" : op
    return `${input} ${symbol} ${operand(op) === "text" ? JSON.stringify(value) : value}`
  }).join(` ${join} `)
}

export function ruleLimit(rule: Rule) {
  // Expression, optional BoolOp and And/Or, then Compare(Name, Load, op, Constant).
  // len adds Call, Name and Load. The server counts every AST node.
  const count = rule.checks.reduce((sum, check) => sum + (check.op.startsWith("length ") ? 8 : 5),
    rule.checks.length > 1 ? 3 : 1)
  if (count > 256) return "condition.tooMany"
  if ([...writeRule(rule)].length > 1000) return "condition.tooLong"
  return null
}

export function renameConditionInput(expression: string, from: string, to: string) {
  const rule = readRule(expression)
  if (from === to) return expression
  if (rule?.checks.some(check => check.input === to)) return null
  if (!rule?.checks.some(check => check.input === from)) return expression
  const next = { ...rule, checks: rule.checks.map(check => check.input === from ? { ...check, input: to } : check) }
  return ruleLimit(next) ? null : writeRule(next)
}
