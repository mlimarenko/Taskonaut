import { createGraphNode } from "./agent-graph-fields-model.ts"
import type { AgentGraphDefinitionOutput, AgentNodeOutput, GraphLimitsOutput } from "./generated/api"

export type ProcessStarterTemplateTitleKey =
  | "editor.starterTemplate.delivery.title"
  | "editor.starterTemplate.incident.title"
  | "editor.starterTemplate.review.title"

export type ProcessStarterTemplateDescriptionKey =
  | "editor.starterTemplate.delivery.description"
  | "editor.starterTemplate.incident.description"
  | "editor.starterTemplate.review.description"

export type ProcessStarterTemplate = {
  id: string
  titleKey: ProcessStarterTemplateTitleKey
  descriptionKey: ProcessStarterTemplateDescriptionKey
  build: (model: string, locale: string, newEdgeId: () => string) => AgentGraphDefinitionOutput
}

const DEFAULT_LIMITS: GraphLimitsOutput = {
  visits: 32,
  transitions: 32,
  model_steps: 100,
  inference_requests: 100,
  tool_calls: 256,
  deadline_seconds: 3600,
}

function agentStep(id: string, label: string, model: string, instructions: string): AgentNodeOutput {
  const base = createGraphNode("agent", id, model) as AgentNodeOutput
  return {
    ...base,
    label,
    instructions,
  }
}

function chainGraph(
  id: string,
  name: string,
  steps: AgentNodeOutput[],
  starters: { label: string; prompt: string }[],
  newEdgeId: () => string,
): AgentGraphDefinitionOutput {
  const edges = steps.flatMap((step, index) => {
    const nextId = index + 1 < steps.length ? steps[index + 1].id : null
    return step.outcomes.map(on_outcome => ({
      id: newEdgeId(),
      source_node_id: step.id,
      on_outcome,
      target_node_id: on_outcome === "done" ? nextId : null,
    }))
  })
  return {
    id,
    name,
    entry_node_id: steps[0].id,
    nodes: steps,
    edges,
    limits: { ...DEFAULT_LIMITS },
    allow_entry_override: false,
    require_youtrack_issue: false,
    result_contract: null,
    system_policy: "native-v1",
    entries: [],
    artifact_outputs: [],
    needs: [],
    parameters: [],
    starters,
    internal: false,
    retired: false,
  }
}

export const PROCESS_STARTER_TEMPLATES: readonly ProcessStarterTemplate[] = [
  {
    id: "task-delivery",
    titleKey: "editor.starterTemplate.delivery.title",
    descriptionKey: "editor.starterTemplate.delivery.description",
    build: (model, locale, newEdgeId) => {
      const ru = locale.startsWith("ru")
      return chainGraph(
        "task-delivery",
        ru ? "Анализ и выполнение задачи" : "Task analysis and delivery",
        [
          agentStep(
            "intake",
            ru ? "Постановка задачи" : "Task intake",
            model,
            ru
              ? "Уточни цель, ограничения и критерии приёмки. Зафиксируй чёткий план действий."
              : "Clarify the goal, constraints, and acceptance criteria. Produce a concise execution plan.",
          ),
          agentStep(
            "implement",
            ru ? "Реализация" : "Implementation",
            model,
            ru
              ? "Выполни согласованный план, проверь изменения и зафиксируй фактический результат."
              : "Execute the agreed plan, verify the changes, and record concrete evidence.",
          ),
          agentStep(
            "review",
            ru ? "Итоговая проверка" : "Final verification",
            model,
            ru
              ? "Проверь соответствие критериям приёмки, перечисли риски и оставшиеся пробелы."
              : "Verify the outcome against acceptance criteria and list any remaining gaps.",
          ),
        ],
        ru
          ? [
              { label: "Реализовать новую функцию", prompt: "Разбери требования, составь план реализации и проверь результат по критериям приёмки." },
              { label: "Исправить дефект", prompt: "Воспроизведи проблему, найди корневую причину и подготовь минимальное исправление с проверкой." },
            ]
          : [
              { label: "Implement a feature", prompt: "Analyze the requirements, draft an implementation plan, and verify the result against acceptance criteria." },
              { label: "Fix a defect", prompt: "Reproduce the issue, identify the root cause, and deliver a minimal verified fix." },
            ],
        newEdgeId,
      )
    },
  },
  {
    id: "incident-triage",
    titleKey: "editor.starterTemplate.incident.title",
    descriptionKey: "editor.starterTemplate.incident.description",
    build: (model, locale, newEdgeId) => {
      const ru = locale.startsWith("ru")
      return chainGraph(
        "incident-triage",
        ru ? "Разбор инцидента" : "Incident triage",
        [
          agentStep(
            "triage",
            ru ? "Сбор фактов" : "Fact gathering",
            model,
            ru
              ? "Собери симптомы, хронологию и затронутые компоненты. Отдели подтверждённые факты от гипотез."
              : "Gather symptoms, timeline, and affected components. Separate confirmed facts from hypotheses.",
          ),
          agentStep(
            "diagnose",
            ru ? "Диагностика причины" : "Root-cause diagnosis",
            model,
            ru
              ? "Определи наиболее вероятную корневую причину и проверь её доступными данными."
              : "Identify the most likely root cause and validate it against available evidence.",
          ),
          agentStep(
            "mitigation",
            ru ? "План устранения" : "Mitigation plan",
            model,
            ru
              ? "Предложи безопасные шаги по стабилизации, проверке восстановления и профилактике повторения."
              : "Propose safe stabilization steps, recovery checks, and follow-up prevention actions.",
          ),
        ],
        ru
          ? [
              { label: "Разобрать падение сервиса", prompt: "Собери симптомы сбоя, определи корневую причину и предложи безопасный план восстановления." },
              { label: "Проверить деградацию", prompt: "Проанализируй рост ошибок или задержек и выдели наиболее вероятный источник проблемы." },
            ]
          : [
              { label: "Investigate an outage", prompt: "Gather failure symptoms, isolate the root cause, and propose a safe recovery plan." },
              { label: "Analyze latency spike", prompt: "Inspect error and latency trends and pinpoint the most likely bottleneck." },
            ],
        newEdgeId,
      )
    },
  },
  {
    id: "document-review",
    titleKey: "editor.starterTemplate.review.title",
    descriptionKey: "editor.starterTemplate.review.description",
    build: (model, locale, newEdgeId) => {
      const ru = locale.startsWith("ru")
      return chainGraph(
        "document-review",
        ru ? "Ревью документа и рисков" : "Document and risk review",
        [
          agentStep(
            "analyze",
            ru ? "Разбор материала" : "Material analysis",
            model,
            ru
              ? "Изучи документ, выдели ключевые решения, допущения и неясные места."
              : "Review the document and extract key decisions, assumptions, and ambiguities.",
          ),
          agentStep(
            "risk-check",
            ru ? "Оценка рисков" : "Risk check",
            model,
            ru
              ? "Проверь противоречия, пробелы в требованиях и потенциальные операционные или технические риски."
              : "Check for contradictions, missing requirements, and operational or technical risks.",
          ),
          agentStep(
            "summary",
            ru ? "Итоговое заключение" : "Review summary",
            model,
            ru
              ? "Сформируй структурированное заключение с приоритетными правками и вопросами к автору."
              : "Produce a structured summary with prioritized edits and open questions for the author.",
          ),
        ],
        ru
          ? [
              { label: "Проверить ТЗ или RFC", prompt: "Проведи ревью документа: найди противоречия, риски и сформулируй конкретные правки." },
            ]
          : [
              { label: "Review an RFC or spec", prompt: "Review the specification for contradictions, risks, and concrete recommended edits." },
            ],
        newEdgeId,
      )
    },
  },
]

/** Duplicate an existing node inside a graph definition with a unique id and unlinked outgoing edges. */
export function duplicateGraphNode(
  definition: AgentGraphDefinitionOutput,
  nodeId: string,
  newEdgeId: () => string,
  copySuffix = "copy",
): { next: AgentGraphDefinitionOutput; duplicatedId: string } | null {
  if (definition.nodes.length >= 64) return null
  const source = definition.nodes.find(item => item.id === nodeId)
  if (!source) return null

  const baseId = `${source.id}-${copySuffix}`.slice(0, 56)
  let duplicatedId = baseId
  for (let index = 2; definition.nodes.some(item => item.id === duplicatedId); index++) {
    duplicatedId = `${baseId.slice(0, 52)}-${index}`
  }

  const clone = structuredClone(source)
  if (clone.kind === "agent") delete clone.handoff_sources
  clone.id = duplicatedId
  clone.label = `${source.label} (${copySuffix})`

  const newEdges = clone.outcomes.map(on_outcome => ({
    id: newEdgeId(),
    source_node_id: duplicatedId,
    on_outcome,
    target_node_id: null,
  }))

  const sourceIndex = definition.nodes.findIndex(item => item.id === nodeId)
  const nodes = [
    ...definition.nodes.slice(0, sourceIndex + 1),
    clone,
    ...definition.nodes.slice(sourceIndex + 1),
  ]

  return {
    next: {
      ...definition,
      nodes,
      edges: [...definition.edges, ...newEdges],
    },
    duplicatedId,
  }
}
