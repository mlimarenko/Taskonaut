import { createGraphNode } from "./agent-graph-fields-model.ts"
import type { AgentGraphDefinitionOutput, AgentNodeOutput, DecisionNodeOutput, GraphLimitsOutput } from "./generated/api"

type TemplateNode = AgentNodeOutput | DecisionNodeOutput

export type ProcessStarterTemplateTitleKey =
  | "editor.starterTemplate.delivery.title"
  | "editor.starterTemplate.codeReview.title"
  | "editor.starterTemplate.security.title"
  | "editor.starterTemplate.incident.title"
  | "editor.starterTemplate.stackedFeature.title"

export type ProcessStarterTemplateDescriptionKey =
  | "editor.starterTemplate.delivery.description"
  | "editor.starterTemplate.codeReview.description"
  | "editor.starterTemplate.security.description"
  | "editor.starterTemplate.incident.description"
  | "editor.starterTemplate.stackedFeature.description"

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
    connector_tools_default: false,
    connector_reads_only: false,
  }
}

function decisionGate(
  id: string,
  label: string,
  model: string,
  instructions: string,
  choices: Record<string, string>,
): DecisionNodeOutput {
  const base = createGraphNode("decision", id, model) as DecisionNodeOutput
  const outcomes = Object.keys(choices)
  return {
    ...base,
    label,
    instructions,
    outcomes,
    choices,
  }
}

function buildGraph(
  id: string,
  name: string,
  nodes: TemplateNode[],
  edges: { source_node_id: string; on_outcome: string; target_node_id: string | null }[],
  starters: { label: string; prompt: string }[],
  newEdgeId: () => string,
): AgentGraphDefinitionOutput {
  return {
    id,
    name,
    entry_node_id: nodes[0].id,
    nodes,
    edges: edges.map(edge => ({ id: newEdgeId(), ...edge })),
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
      source_node_id: step.id,
      on_outcome,
      target_node_id: on_outcome === "done" ? nextId : null,
    }))
  })
  return buildGraph(id, name, steps, edges, starters, newEdgeId)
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
              { label: "Исправить и выложить", prompt: "Исправь проблему и проверь изменение. После ревью и обязательных проверок выложи его в согласованное окружение. Проверь там результат и укажи версию. Если цель выкладки не определена или не хватает прав, остановись до выкладки и сообщи, чего не хватает." },
              { label: "Исследовать проект", prompt: "Без изменений в проекте изучи код, документацию и историю решений. Найди причины проблем, дублирование и неиспользуемый код. Приведи доказательства и предложи порядок исправлений с учётом риска." },
            ]
          : [
              { label: "Implement a feature", prompt: "Analyze the requirements, draft an implementation plan, and verify the result against acceptance criteria." },
              { label: "Fix a defect", prompt: "Reproduce the issue, identify the root cause, and deliver a minimal verified fix." },
              { label: "Fix and deploy", prompt: "Fix the problem and test the change. After review and required checks, deploy to the agreed environment. Verify the result there and report the version. If the target is unclear or authorization is missing, stop before deployment and explain what is missing." },
              { label: "Investigate the project", prompt: "Without modifying the project, examine the code, documentation and decision history. Identify root causes, duplication and unused code. Cite evidence and prioritize fixes by risk." },
            ],
        newEdgeId,
      )
    },
  },
  {
    id: "code-review-merge",
    titleKey: "editor.starterTemplate.codeReview.title",
    descriptionKey: "editor.starterTemplate.codeReview.description",
    build: (model, locale, newEdgeId) => {
      const ru = locale.startsWith("ru")
      const nodes: TemplateNode[] = [
        agentStep(
          "inspect-change",
          ru ? "Разбор изменений" : "Inspect change",
          model,
          ru
            ? "Изучи diff, затронутые модули, тесты и критерии приёмки. Выдели риски регрессии и отсутствующие проверки."
            : "Inspect the diff, affected modules, tests, and acceptance criteria. Identify regression risks and missing checks.",
        ),
        decisionGate(
          "review-gate",
          ru ? "Готово к слиянию?" : "Ready to merge?",
          model,
          ru
            ? "Реши, можно ли принимать изменение или требуется доработка."
            : "Decide whether the change is ready to finalize or requires revisions.",
          ru
            ? {
                approve: "Обязательные проверки пройдены, блокирующих замечаний нет.",
                rework: "Есть дефекты, недостающие тесты или незакрытые замечания.",
              }
            : {
                approve: "Required checks pass and no blocking findings remain.",
                rework: "Defects, missing tests, or blocking findings remain.",
              },
        ),
        agentStep(
          "request-rework",
          ru ? "Список правок" : "Revision notes",
          model,
          ru
            ? "Сформулируй конкретные и минимальные правки по каждому блокирующему замечанию с указанием файлов и строк."
            : "List concrete, minimal fixes for each blocking finding with exact file and line references.",
        ),
        agentStep(
          "finalize-merge",
          ru ? "Итоговое одобрение" : "Finalize approval",
          model,
          ru
            ? "Подготовь краткое резюме проверки, перечисли остаточные риски и подтверди готовность к слиянию."
            : "Summarize the review findings, note any residual risks, and confirm readiness to merge.",
        ),
      ]
      return buildGraph(
        "code-review-merge",
        ru ? "Ревью и решение о слиянии" : "Code review & merge gate",
        nodes,
        [
          { source_node_id: "inspect-change", on_outcome: "done", target_node_id: "review-gate" },
          { source_node_id: "review-gate", on_outcome: "approve", target_node_id: "finalize-merge" },
          { source_node_id: "review-gate", on_outcome: "rework", target_node_id: "request-rework" },
          { source_node_id: "request-rework", on_outcome: "done", target_node_id: null },
          { source_node_id: "finalize-merge", on_outcome: "done", target_node_id: null },
        ],
        ru
          ? [
              { label: "Проверить запрос на слияние", prompt: "Проведи техническое ревью изменений, проверь риски и прими решение: одобрить или вернуть на доработку." },
            ]
          : [
              { label: "Review a change request", prompt: "Perform a technical review of the change, assess risks, and decide whether to approve or request revisions." },
            ],
        newEdgeId,
      )
    },
  },
  {
    id: "security-remediation",
    titleKey: "editor.starterTemplate.security.title",
    descriptionKey: "editor.starterTemplate.security.description",
    build: (model, locale, newEdgeId) => {
      const ru = locale.startsWith("ru")
      const nodes: TemplateNode[] = [
        agentStep(
          "assess-finding",
          ru ? "Оценка уязвимости" : "Assess finding",
          model,
          ru
            ? "Проверь воспроизводимость, поверхность атаки и реальное влияние находки. Отдели ложные срабатывания от подтверждённых рисков."
            : "Verify exploitability, attack surface, and real impact. Separate false positives from confirmed risks.",
        ),
        decisionGate(
          "severity-gate",
          ru ? "Требуется исправление?" : "Requires remediation?",
          model,
          ru
            ? "Оцени, нужно ли вносить правку в код/конфигурацию или достаточно документировать исключение."
            : "Determine whether a code/config fix is required or the finding can be dismissed with evidence.",
          ru
            ? {
                fix: "Подтверждённый риск безопасности, требуется исправление.",
                dismiss: "Ложное срабатывание или риск уже закрыт существующими мерами.",
              }
            : {
                fix: "Confirmed security risk requiring a fix.",
                dismiss: "False positive or already mitigated by existing controls.",
              },
        ),
        agentStep(
          "remediate",
          ru ? "Исправление и проверка" : "Remediate & verify",
          model,
          ru
            ? "Внеси минимальное безопасное исправление, добавь регрессионную проверку и подтверди закрытие уязвимости."
            : "Apply the smallest safe fix, add a regression check, and confirm the finding is resolved.",
        ),
        agentStep(
          "document-dismissal",
          ru ? "Обоснование исключения" : "Document dismissal",
          model,
          ru
            ? "Кратко зафиксируй доказательства, почему находка не представляет активного риска."
            : "Document concise evidence explaining why the finding poses no active risk.",
        ),
      ]
      return buildGraph(
        "security-remediation",
        ru ? "Устранение проблем безопасности" : "Security remediation",
        nodes,
        [
          { source_node_id: "assess-finding", on_outcome: "done", target_node_id: "severity-gate" },
          { source_node_id: "severity-gate", on_outcome: "fix", target_node_id: "remediate" },
          { source_node_id: "severity-gate", on_outcome: "dismiss", target_node_id: "document-dismissal" },
          { source_node_id: "remediate", on_outcome: "done", target_node_id: null },
          { source_node_id: "document-dismissal", on_outcome: "done", target_node_id: null },
        ],
        ru
          ? [
              { label: "Разобрать находку сканера", prompt: "Проверь уязвимость, оцени реальный риск, исправь подтверждённую проблему и приложи доказательство проверки." },
            ]
          : [
              { label: "Triage a security finding", prompt: "Verify the finding, assess real impact, remediate confirmed issues, and record verification evidence." },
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
      const nodes: TemplateNode[] = [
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
        decisionGate(
          "severity-branch",
          ru ? "Критичный сбой?" : "Immediate mitigation needed?",
          model,
          ru
            ? "Определи, нужна ли немедленная стабилизация сервиса или достаточно планового исправления."
            : "Decide whether immediate stabilization is needed or a planned fix is sufficient.",
          ru
            ? {
                stabilize: "Активное влияние на пользователей, требуется немедленная стабилизация.",
                followup: "Влияние локализовано, можно подготовить плановое исправление.",
              }
            : {
                stabilize: "Active user impact requires immediate stabilization.",
                followup: "Impact is contained; prepare a planned fix and prevention steps.",
              },
        ),
        agentStep(
          "mitigation",
          ru ? "План стабилизации" : "Stabilization plan",
          model,
          ru
            ? "Предложи безопасные шаги стабилизации, критерии восстановления и план последующей профилактики."
            : "Propose safe stabilization steps, recovery checks, and follow-up prevention actions.",
        ),
        agentStep(
          "postmortem",
          ru ? "Профилактика и разбор" : "Follow-up & prevention",
          model,
          ru
            ? "Оформи краткий разбор причины и приоритетные задачи для предотвращения повторения."
            : "Draft a concise root-cause note and prioritized follow-up tasks to prevent recurrence.",
        ),
      ]
      return buildGraph(
        "incident-triage",
        ru ? "Разбор инцидента" : "Incident triage",
        nodes,
        [
          { source_node_id: "triage", on_outcome: "done", target_node_id: "diagnose" },
          { source_node_id: "diagnose", on_outcome: "done", target_node_id: "severity-branch" },
          { source_node_id: "severity-branch", on_outcome: "stabilize", target_node_id: "mitigation" },
          { source_node_id: "severity-branch", on_outcome: "followup", target_node_id: "postmortem" },
          { source_node_id: "mitigation", on_outcome: "done", target_node_id: null },
          { source_node_id: "postmortem", on_outcome: "done", target_node_id: null },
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
    id: "stacked-feature-builder",
    titleKey: "editor.starterTemplate.stackedFeature.title",
    descriptionKey: "editor.starterTemplate.stackedFeature.description",
    build: (model, locale, newEdgeId) => {
      const ru = locale.startsWith("ru")
      const nodes: TemplateNode[] = [
        agentStep(
          "plan-slices",
          ru ? "Декомпозиция на слайсы" : "Plan vertical slices",
          model,
          ru
            ? "Разбей крупную задачу на последовательные независимые слайсы с чётким контрактом и проверками."
            : "Break the feature into ordered, independently reviewable slices with clear contracts and checks.",
        ),
        agentStep(
          "build-slice",
          ru ? "Реализация слайса" : "Build next slice",
          model,
          ru
            ? "Реализуй очередной слайс, сохраняя совместимость с предыдущими, и прогони целевые проверки."
            : "Implement the next slice cleanly on top of previous work and run targeted checks.",
        ),
        decisionGate(
          "more-slices",
          ru ? "Остались слайсы?" : "More slices left?",
          model,
          ru
            ? "Определи, завершена ли вся последовательность слайсов или нужен следующий шаг."
            : "Determine whether all planned slices are complete or another slice remains.",
          ru
            ? {
                next: "В плане остались нереализованные слайсы.",
                complete: "Все слайсы реализованы и проверены.",
              }
            : {
                next: "Additional planned slices remain.",
                complete: "All planned slices are implemented and verified.",
              },
        ),
        agentStep(
          "final-summary",
          ru ? "Итоговая сводка стека" : "Stack summary",
          model,
          ru
            ? "Перечисли выполненные слайсы, порядок слияния, результаты проверок и оставшиеся пробелы."
            : "Summarize completed slices, merge order, verification receipts, and any remaining gaps.",
        ),
      ]
      return buildGraph(
        "stacked-feature-builder",
        ru ? "Пошаговая сборка функции" : "Stacked feature builder",
        nodes,
        [
          { source_node_id: "plan-slices", on_outcome: "done", target_node_id: "build-slice" },
          { source_node_id: "build-slice", on_outcome: "done", target_node_id: "more-slices" },
          { source_node_id: "more-slices", on_outcome: "next", target_node_id: "build-slice" },
          { source_node_id: "more-slices", on_outcome: "complete", target_node_id: "final-summary" },
          { source_node_id: "final-summary", on_outcome: "done", target_node_id: null },
        ],
        ru
          ? [
              { label: "Собрать функцию серией изменений", prompt: "Разбей задачу на небольшие независимые слайсы и реализуй их последовательно с проверками." },
            ]
          : [
              { label: "Build a feature in slices", prompt: "Decompose the feature into small reviewable slices and build them sequentially with checks." },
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
