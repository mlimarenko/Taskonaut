export const en = {
  "retry.title": "Connector retries", "retry.default": "Process default", "retry.connection": "Connection override", "retry.step": "Step override",
  "retry.inherit": "Inherit", "retry.off": "Off", "retry.custom": "Custom", "retry.defaultOff": "Off (no process policy)",
  "retry.connectionSelect": "Connection used by a deterministic step", "retry.noConnections": "Add a deterministic step with a connection to configure an override.",
  "retry.attempts": "Maximum attempts (including the first)", "retry.window": "Available time (seconds)", "retry.initial": "Initial interval (seconds)", "retry.multiplier": "Interval multiplier", "retry.maximum": "Maximum interval (seconds)",
  "retry.categories": "Retry on", "retry.network": "Network errors", "retry.timeout": "Timeouts", "retry.rate_limit": "Rate limits", "retry.server_error": "Server errors",
  "retry.explanation": "The first retry is immediate unless Retry-After applies. Later delays grow exponentially, up to the maximum interval. The available time and all deadlines limit retries.",
  "retry.safety": "Retries apply only to deterministic connector steps, not models. Duplicate-write protection is still required.",
  "retry.deadline": "The step deadline ({{deadline}} seconds) is shorter than the retry window ({{window}} seconds).",
  "retry.categoryRequired": "Choose at least one error category.", "retry.intervalInvalid": "The initial interval cannot exceed the maximum interval.",
} as const
export const ru: Record<keyof typeof en, string> = {
  "retry.title": "Повторы коннекторов", "retry.default": "По умолчанию для процесса", "retry.connection": "Настройка подключения", "retry.step": "Настройка шага",
  "retry.inherit": "Наследовать", "retry.off": "Выключено", "retry.custom": "Настроить", "retry.defaultOff": "Выключено (правило процесса не задано)",
  "retry.connectionSelect": "Подключение в детерминированном шаге", "retry.noConnections": "Добавьте детерминированный шаг с подключением, чтобы настроить переопределение.",
  "retry.attempts": "Максимум попыток (включая первую)", "retry.window": "Доступное время (секунды)", "retry.initial": "Начальный интервал (секунды)", "retry.multiplier": "Множитель интервала", "retry.maximum": "Максимальный интервал (секунды)",
  "retry.categories": "Повторять при", "retry.network": "Ошибках сети", "retry.timeout": "Тайм-аутах", "retry.rate_limit": "Ограничении частоты", "retry.server_error": "Ошибках сервера",
  "retry.explanation": "Первый повтор выполняется сразу, если не задан Retry-After. Затем задержки растут экспоненциально до максимального интервала. Доступное время и все сроки ограничивают повторы.",
  "retry.safety": "Повторы применяются только к детерминированным шагам коннекторов, не к моделям. Защита от повторной записи обязательна.",
  "retry.deadline": "Срок шага ({{deadline}} с) короче окна повторов ({{window}} с).",
  "retry.categoryRequired": "Выберите хотя бы одну категорию ошибок.", "retry.intervalInvalid": "Начальный интервал не может превышать максимальный.",
}
