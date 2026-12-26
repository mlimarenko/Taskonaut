export const en = {
  "task.preview.title": "What the model sees",
  "task.preview.help": "Step template. Actual values are supplied at runtime.",
  "task.preview.empty": "No instructions yet",
  "task.preview.read": "Read-only connection tools",
  "task.preview.contract": "Process result requirements",
} as const

export const ru: Record<keyof typeof en, string> = {
  "task.preview.title": "Что увидит модель",
  "task.preview.help": "Шаблон шага. Значения подставятся при запуске.",
  "task.preview.empty": "Инструкция пока не задана",
  "task.preview.read": "Инструменты подключений для чтения",
  "task.preview.contract": "Требования к результату процесса",
}
