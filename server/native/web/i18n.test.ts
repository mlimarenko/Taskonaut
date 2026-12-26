import assert from "node:assert/strict"
import test from "node:test"
import { catalogs, currentLocale, formatDate, formatNumber, formatRelativeTime, i18n, inferenceAdmissionDeniedMessage, inferenceAuthorityRequestsMessage, inferenceBudgetExhaustedMessage, inferenceBudgetHoldsMessage, inferenceGraphModelStepsMessage, inferenceGraphRequestsMessage, inferenceIncompleteCoverageMessage, inferenceNodeRequestsMessage, inferenceNonTextInputMessage, inferenceOverloadMessage, inferencePriorDispatchMessage, inferenceQuotaExceededMessage, inferenceRateLimitMessage, inferenceUnavailableMessage, InterfaceError, localizedError, localizedTurnError, pendingEffectMessage, runtimeConnectionMessage, runtimeGraphBudgetMessage, runtimeNotFoundMessage, runtimePermissionRefusedMessage, runtimeRefreshRefusedMessage, runtimeTimeoutMessage, runtimeValidationMessage, setLocale, t } from "./i18n.ts"
import { browserLocale, isLocale, localeStorageKey, readPublicLocale, resolveLocale, writePublicLocale } from "./locale-preference.ts"
import { toolIdentity, toolLabel } from "./tool-labels.ts"
import { activityEventLabel } from "./activity-events.ts"
import { ApiError, SendFailure } from "./api.ts"
import { reconcileAccountPreferences, type GeneralPreferences } from "./general-preferences.ts"

test("activity labels require an exact event and distinguish explicit timeouts", () => {
  const note = { kind: "note", id: "n", name: "AskUserAnsweredEvent", data: {} } as const
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    assert.equal(activityEventLabel({ ...note, data: { timed_out: true } }), t("chat.activityQuestionTimedOut"))
    assert.equal(activityEventLabel({ ...note, data: { timed_out: false } }), t("chat.activityQuestionWaitEnded"))
    assert.equal(activityEventLabel({ ...note, name: "EnqueuedMessagesEvent" }), t("chat.activityMessagesAdded"))
    for (const name of ["EnqueuedMessages", "PlanPausedEvent", "constructor"]) {
      assert.equal(activityEventLabel({ ...note, name, data: { timed_out: true } }), undefined)
    }
  }
})

test("only supported literal preferences cross the boundary", () => {
  for (const value of ["ru", "en"]) assert.equal(isLocale(value), true)
  for (const value of ["RU", "ru-RU", "fr", "", null, {}, 1]) assert.equal(isLocale(value), false)
  assert.equal(browserLocale(["ru-RU", "en-US"]), "ru")
  assert.equal(browserLocale(["ru"]), "ru")
  assert.equal(browserLocale(["fr-FR", "ru-RU"]), "en")
  assert.equal(browserLocale([]), "en")
})

test("explicit account preference wins without mutating the public choice", () => {
  const values = new Map<string, string>()
  const storage = { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => { values.set(key, value) }, removeItem: (key: string) => { values.delete(key) } }
  assert.equal(writePublicLocale(storage, "ru"), true)
  assert.equal(readPublicLocale(storage), "ru")
  assert.equal(resolveLocale("en", readPublicLocale(storage), ["ru-RU"]), "en")
  assert.equal(resolveLocale(null, readPublicLocale(storage), ["en-US"]), "ru")
  assert.equal(readPublicLocale(storage), "ru")
  assert.equal(writePublicLocale(storage, null), true)
  assert.equal(resolveLocale(null, readPublicLocale(storage), ["en-US"]), "en")
  storage.setItem(localeStorageKey, '{"locale":"ru"}')
  assert.equal(readPublicLocale(storage), null)
  assert.equal(resolveLocale("xx", readPublicLocale(storage), ["ru-RU"]), "ru")
})

test("unavailable and denied browser storage never break locale selection", () => {
  const denied = { getItem: () => { throw new Error("denied") }, setItem: () => { throw new Error("denied") }, removeItem: () => { throw new Error("denied") } }
  assert.equal(readPublicLocale(undefined), null)
  assert.equal(readPublicLocale(denied), null)
  const ignored = { getItem: () => "en", setItem() {}, removeItem() {} }
  for (const storage of [undefined, denied, ignored, { ...ignored, getItem: denied.getItem }]) {
    assert.equal(writePublicLocale(storage, "ru"), false)
    assert.equal(writePublicLocale(storage, null), false)
  }
})

test("every bundled message has matching Russian keys and interpolation names", () => {
  assert.deepEqual(Object.keys(catalogs.en).sort(), Object.keys(catalogs.ru).sort())
  const placeholders = (value: string) => [...value.matchAll(/{{\s*([^},\s]+)(?:,[^}]*)?\s*}}/g)].map(match => match[1]).sort()
  for (const key of Object.keys(catalogs.en) as (keyof typeof catalogs.en)[]) {
    assert.ok(catalogs.en[key].trim(), key)
    assert.ok(catalogs.ru[key].trim(), key)
    assert.deepEqual(placeholders(catalogs.en[key]), placeholders(catalogs.ru[key]), key)
  }
})

test("standard i18next renders Russian plural rules and interpolation without raw keys", () => {
  setLocale("ru")
  assert.equal(t("common.tasks", { count: 1 }), "1 задача")
  assert.equal(t("common.tasks", { count: 2 }), "2 задачи")
  assert.equal(t("common.tasks", { count: 5 }), "5 задач")
  assert.equal(t("common.tasks", { count: 21 }), "21 задача")
  assert.equal(t("common.tasks", { count: 1.5 }), "1,5 задачи")
  assert.equal(t("common.errorDetails", { details: "provider_code: E123" }), "Технические подробности: provider_code: E123")
  setLocale("en")
  assert.equal(t("common.tasks", { count: 1 }), "1 task")
  assert.equal(t("common.tasks", { count: 2 }), "2 tasks")
})

test("dates, numbers and relative time use the currently selected locale", () => {
  const date = new Date("2026-11-04T12:30:00Z")
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    assert.equal(formatNumber(12345.67), new Intl.NumberFormat(locale).format(12345.67))
    const options = { dateStyle: "long", timeZone: "UTC" } as const
    assert.equal(formatDate(date, options), new Intl.DateTimeFormat(locale, options).format(date))
    assert.equal(formatRelativeTime(-1, "day"), new Intl.RelativeTimeFormat(locale, { numeric: "auto" }).format(-1, "day"))
  }
})

test("unsupported language changes are ignored at runtime", () => {
  setLocale("ru")
  // Exercise untyped browser input rather than trusting a TypeScript annotation.
  setLocale("fr" as "ru")
  assert.equal(currentLocale(), "ru")
  assert.equal(i18n.t("not-a-catalog-key" as "common.language"), "Недоступно")
})

test("all bundled entries resolve and interpolate through i18next in both languages", () => {
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    for (const [key, message] of Object.entries(catalogs[locale])) {
      assert.equal(i18n.exists(key), true, `${locale}: ${key}`)
      const values: Record<string, string | number> = { count: 21 }
      for (const match of message.matchAll(/{{\s*([^},\s]+)(?:,([^}]*))?\s*}}/g)) {
        values[match[1]] = match[1] === "count" || match[2]?.includes("number") ? 21 : "synthetic-value"
      }
      const rendered = i18n.t(key as keyof typeof catalogs.en, { ...values, defaultValue: message })
      assert.notEqual(rendered, key, `${locale}: ${key}`)
      assert.equal(rendered.includes("{{"), false, `${locale}: ${key}`)
    }
  }
})

test("failure explanations translate without rewriting original technical details", () => {
  const detail = "External Provider: E_EXAMPLE / exact_code=17"
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    const output = localizedError(new Error(detail))
    assert.ok(output.startsWith(t("common.errorUnknown")))
    assert.ok(output.endsWith(detail))
  }
})

test("known application-owned turn failure localizes without rewriting unknown diagnostics", () => {
  const generic = "The agent could not complete this turn. Inspect the saved activity before repeating a possibly completed action."
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    assert.equal(localizedTurnError(generic), t("workspace.turnFailureGeneric"))
    assert.equal(localizedTurnError(inferenceRateLimitMessage), t("workspace.turnFailureRateLimit"))
    assert.equal(localizedTurnError(inferenceOverloadMessage), t("workspace.turnFailureOverload"))
    assert.equal(localizedTurnError(inferenceUnavailableMessage), t("workspace.turnFailureUnavailable"))
    assert.equal(localizedTurnError(inferenceQuotaExceededMessage), t("workspace.turnFailureQuotaExceeded"))
    assert.equal(localizedTurnError(inferenceNonTextInputMessage), t("workspace.turnFailureNonTextInput"))
    assert.equal(localizedTurnError(inferenceBudgetExhaustedMessage), t("workspace.turnFailureBudgetExhausted"))
    assert.equal(localizedTurnError(inferenceBudgetHoldsMessage), t("workspace.turnFailureBudgetHolds"))
    assert.equal(localizedTurnError(inferenceIncompleteCoverageMessage), t("workspace.turnFailureIncompleteCoverage"))
    assert.equal(localizedTurnError(inferenceAdmissionDeniedMessage), t("workspace.turnFailureAdmissionDenied"))
    assert.equal(localizedTurnError(inferencePriorDispatchMessage), t("workspace.turnFailurePriorDispatch"))
    assert.equal(localizedTurnError(inferenceGraphModelStepsMessage), t("workspace.turnFailureGraphModelSteps"))
    assert.equal(localizedTurnError(inferenceGraphRequestsMessage), t("workspace.turnFailureGraphRequests"))
    assert.equal(localizedTurnError(inferenceNodeRequestsMessage), t("workspace.turnFailureNodeRequests"))
    assert.equal(localizedTurnError(inferenceAuthorityRequestsMessage), t("workspace.turnFailureAuthorityRequests"))
    assert.equal(localizedTurnError(pendingEffectMessage), t("workspace.turnFailurePendingEffect"))
    assert.equal(localizedTurnError(runtimeGraphBudgetMessage), t("workspace.turnFailureGraphBudget"))
    assert.equal(localizedTurnError(runtimeRefreshRefusedMessage), t("workspace.turnFailureRefreshRefused"))
    assert.equal(localizedTurnError(runtimePermissionRefusedMessage), t("workspace.turnFailurePermissionRefused"))
    assert.equal(localizedTurnError(runtimeTimeoutMessage), t("workspace.turnFailureTimeout"))
    assert.equal(localizedTurnError(runtimeValidationMessage), t("workspace.turnFailureValidation"))
    assert.equal(localizedTurnError(runtimeNotFoundMessage), t("workspace.turnFailureNotFound"))
    assert.equal(localizedTurnError(runtimeConnectionMessage), t("workspace.turnFailureConnection"))
  }
  setLocale("ru")
  assert.equal(localizedTurnError(generic), "Агент не смог завершить этот запуск. Проверьте сохраненную активность, прежде чем повторять действие, которое, возможно, уже выполнено.")
  assert.equal(localizedTurnError(pendingEffectMessage), "Предыдущее действие ожидает сверки перед следующей записью. Проверьте «Активность» перед продолжением.")
  assert.equal(localizedTurnError(inferenceBudgetExhaustedMessage), "Постоянный бюджет на вызовы моделей исчерпан. Следующий запрос не отправлен. Увеличьте бюджет перед повтором.")
  const diagnostic = "provider_code: E123 / turn 3ea61e4b-c365-4dd9-8561-7e562ae5c7d6"
  assert.equal(localizedTurnError(diagnostic), diagnostic)
  assert.equal(localizedTurnError(null), "")
})

test("retained authored validation follows language changes without replacing form state", () => {
  setLocale("en")
  const error = new InterfaceError("common.pasteLimit", { count: 20000 })
  assert.equal(localizedError(error), "Paste up to 20,000 characters at a time.")
  setLocale("ru")
  assert.equal(localizedError(error), `Вставляйте не более ${new Intl.NumberFormat("ru").format(20000)} символов за раз.`)
  assert.equal(error.message, localizedError(error))
})

test("known tool labels switch without modifying unknown tool identifiers", () => {
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    assert.equal(toolLabel("read_file"), t("workspace.toolReadFile"))
    assert.equal(toolLabel("provider__Read_exact_code"), "provider__Read_exact_code")
    assert.equal(toolLabel("search_conversation_history"), t("workspace.toolSearchHistory"))
    assert.equal(toolLabel("piping_b5400c9d_mcp"), "Piping")
    assert.equal(toolLabel("confluence_page"), `Confluence · ${t("connections.readPage")}`)
  }
})

test("connection-scoped tool names keep their grant out of the label", () => {
  setLocale("en")
  assert.equal(toolIdentity("gitlab_b5400c9d_projects"), "gitlab_projects")
  assert.equal(toolLabel("gitlab_b5400c9d_projects"), "GitLab · Projects")
  assert.equal(toolLabel("gitlab_api_read"), "GitLab · API read")
  assert.equal(toolLabel("gitlab_ci_checks"), "GitLab · CI checks")
  assert.equal(toolLabel("piping_b5400c9d_read"), "Piping · Read")
  assert.equal(toolLabel("victoriametrics_b5400c9d_query"), `VictoriaMetrics · ${t("connections.instantQuery")}`)
  assert.equal(toolLabel("read_file"), t("workspace.toolReadFile"))
  assert.doesNotMatch(toolLabel("unknown_b5400c9d_operation"), /b5400c9d/)
})

test("incoming standing-budget counts use Russian plural rules", () => {
  setLocale("ru")
  for (const count of [1, 2, 5, 21, 22, 1000]) {
    const rendered = t("budget.unknownRequests", { count })
    assert.ok(rendered.includes(formatNumber(count)))
    assert.ok(rendered.includes(count === 1 || count === 21 ? "отправленного запроса" : "отправленных запросов"))
  }
})

test("API errors keep diagnostics but show only the localized explanation", () => {
  const details = "External Provider: E_EXAMPLE / exact_code=17"
  const denied = new ApiError(details, 403, "http", { detail: details })
  denied.traceId = "4bf92f3577b34da6a3ce929d0e0e4736"
  const unavailable = new ApiError("Synthetic service failure", 503, "http", { detail: "Synthetic service failure" })
  const rateLimited = new ApiError(details, 429)
  rateLimited.traceId = "6ba7b8109dad11d180b400c04fd430c8"
  const budgetRateLimited = new ApiError("The standing inference budget is exhausted.", 429)
  const network = new ApiError("", 0, "network")
  const budget = new ApiError("The standing inference budget has incomplete coverage.", 409)
  const process = new ApiError("Start a new chat to change the process or its launch parameters.", 409)
  assert.equal(process.isProcessInstanceConflict(), true)
  assert.equal(budget.isProcessInstanceConflict(), false)
  assert.equal(new ApiError(process.details, 503).isProcessInstanceConflict(), false)
  for (const locale of ["ru", "en"] as const) {
    setLocale(locale)
    assert.equal(denied.details, details)
    assert.deepEqual(denied.rawDetail, { detail: details })
    assert.equal(denied.status, 403)
    assert.equal(denied.traceId, "4bf92f3577b34da6a3ce929d0e0e4736")
    assert.equal(localizedError(denied), t("common.errorForbidden"))
    assert.equal(denied.message, t("common.errorForbidden"))
    assert.ok(!localizedError(denied).includes(details))
    assert.equal(localizedError(unavailable), t("common.errorUnavailable", { status: 503 }))
    assert.ok(!localizedError(unavailable).includes("Synthetic service failure"))
    assert.equal(unavailable.status, 503)
    assert.equal(localizedError(rateLimited), t("common.errorRateLimit"))
    assert.notEqual(localizedError(rateLimited), t("common.errorRequest", { status: 429 }))
    assert.equal(rateLimited.isGenericRateLimit(), true)
    assert.equal(budgetRateLimited.isGenericRateLimit(), false)
    assert.equal(localizedError(budgetRateLimited), t("budget.errorExhausted"))
    assert.equal(localizedError(new SendFailure(rateLimited)), t("common.errorRateLimitSend"))
    assert.equal(new SendFailure(denied).localizedMessage(), t("common.errorForbidden"))
    assert.equal(new SendFailure(budgetRateLimited).localizedMessage(), t("budget.errorExhausted"))
    assert.equal(new SendFailure(budget).localizedMessage(), t("budget.errorIncomplete"))
    assert.equal(new SendFailure(process).localizedMessage(), t("chat.processInstanceConflict"))
    assert.equal(new SendFailure(new ApiError("Resume the swarm before sending more work.", 409)).localizedMessage(), t("chat.resumeTeamFirst"))
    assert.equal(localizedError(new ApiError("The computer changed. Cancel this request and ask Taskonaut to reopen the sign-in page.", 409)), t("chat.signInComputerChanged"))
    assert.equal(new SendFailure(network).localizedMessage(), t("common.errorNetwork"))
    assert.equal((new SendFailure(rateLimited).cause as ApiError).status, 429)
    assert.equal((new SendFailure(rateLimited).cause as ApiError).traceId, "6ba7b8109dad11d180b400c04fd430c8")
    assert.equal(rateLimited.status, 429)
    assert.equal(rateLimited.traceId, "6ba7b8109dad11d180b400c04fd430c8")
    assert.ok(!localizedError(rateLimited).includes(details))
    assert.ok(!localizedError(new SendFailure(rateLimited)).includes(details))
    assert.equal(localizedError(network), t("common.errorNetwork"))
    assert.equal(localizedError(budget), t("budget.errorIncomplete"))
    assert.equal(budget.details, "The standing inference budget has incomplete coverage.")
  }
})

const defaultSessionList = { mode: "folders" as const, sort: "recent" as const, time: true, folder: false, counts: true, unread_only: false, order: [] }

test("an account read started before a locale save cannot undo that save", () => {
  const preferences: GeneralPreferences = { locale: "en", delivery_mode: "when_idle", connection_ids: null, hidden_graph_ids: [], quick_action_templates: [], folder_deliveries: [], session_list: defaultSessionList }
  const current = { user: { id: "synthetic-account", name: "Before" }, csrf: "synthetic-scope", preferences: { ...preferences, locale: "ru" as const } }
  const incoming = { ...current, user: { ...current.user, name: "After" }, preferences: { ...preferences, delivery_mode: "asap" as const } }
  const adopted = reconcileAccountPreferences(current, incoming, 0, 1)
  assert.equal(adopted.preferences.locale, "ru")
  assert.equal(adopted.preferences.delivery_mode, "asap")
  assert.equal(adopted.user.name, "After")
  assert.equal(incoming.preferences.locale, "en")
})

test("fresh account reads still adopt server preferences", () => {
  const preferences: GeneralPreferences = { locale: "ru", delivery_mode: "when_idle", connection_ids: null, hidden_graph_ids: [], quick_action_templates: [], folder_deliveries: [], session_list: defaultSessionList }
  const current = { user: { id: "synthetic-account" }, csrf: "synthetic-scope", preferences }
  const incoming = { ...current, preferences: { ...preferences, locale: "en" as const } }
  assert.equal(reconcileAccountPreferences(current, incoming, 1, 1), incoming)
})

test("locale read fencing does not transfer preferences across actors or auth scopes", () => {
  const preferences: GeneralPreferences = { locale: "ru", delivery_mode: "when_idle", connection_ids: null, hidden_graph_ids: [], quick_action_templates: [], folder_deliveries: [], session_list: defaultSessionList }
  const current = { user: { id: "synthetic-account" }, csrf: "synthetic-scope", preferences }
  const otherActor = { ...current, user: { id: "different-account" }, preferences: { ...preferences, locale: "en" as const } }
  const otherScope = { ...current, csrf: "different-scope", preferences: { ...preferences, locale: "en" as const } }
  assert.equal(reconcileAccountPreferences(current, otherActor, 0, 1), otherActor)
  assert.equal(reconcileAccountPreferences(current, otherScope, 0, 1), otherScope)
  assert.equal(reconcileAccountPreferences(null, otherActor, 0, 1), otherActor)
})
