import i18next from "i18next"
import type { TOptions } from "i18next"
import { initReactI18next, useTranslation } from "react-i18next"
import { en as commonEn, ru as commonRu } from "./locales/common.ts"
import { en as chatEn, ru as chatRu } from "./locales/chat.ts"
import { en as settingsEn, ru as settingsRu } from "./locales/settings.ts"
import { en as workspaceEn, ru as workspaceRu } from "./locales/workspace.ts"
import { en as parametersEn, ru as parametersRu } from "./locales/graph-parameters.ts"
import { en as graphRunEn, ru as graphRunRu } from "./locales/graph-run.ts"
import { en as usageEn, ru as usageRu } from "./locales/usage.ts"
import { en as shellEn, ru as shellRu } from "./locales/shell.ts"
import { en as runOutcomeEn, ru as runOutcomeRu } from "./locales/run-outcome.ts"
import { en as retryEn, ru as retryRu } from "./locales/connector-retry.ts"
import { en as routesEn, ru as routesRu } from "./locales/step-routes.ts"
import { en as previewEn, ru as previewRu } from "./locales/task-preview.ts"
import { publicStorage } from "./browser-preferences.ts"
import { isLocale, preferredLanguages, readPublicLocale, resolveLocale, type Locale } from "./locale-preference.ts"

export const catalogs = {
  en: { ...commonEn, ...chatEn, ...settingsEn, ...workspaceEn, ...parametersEn, ...graphRunEn, ...usageEn, ...shellEn, ...runOutcomeEn, ...retryEn, ...routesEn, ...previewEn },
  ru: { ...commonRu, ...chatRu, ...settingsRu, ...workspaceRu, ...parametersRu, ...graphRunRu, ...usageRu, ...shellRu, ...runOutcomeRu, ...retryRu, ...routesRu, ...previewRu },
} as const

declare module "i18next" {
  interface CustomTypeOptions {
    defaultNS: "translation"
    keySeparator: false
    returnNull: false
    resources: { translation: typeof catalogs.en }
  }
}

// Catalogs are bundled, so changing language is synchronous and needs no network.
export const i18n = i18next.createInstance()
void i18n.use(initReactI18next).init({
  resources: { en: { translation: catalogs.en }, ru: { translation: catalogs.ru } },
  lng: resolveLocale(null, readPublicLocale(publicStorage()), preferredLanguages()),
  supportedLngs: ["en", "ru"], fallbackLng: "en", keySeparator: false,
  initAsync: false, returnNull: false,
  parseMissingKeyHandler: () => catalogs[currentLocale()]["common.unavailable"],
  interpolation: { escapeValue: false },
  react: { useSuspense: false },
})

export const t = i18n.t.bind(i18n)
export function currentLocale(): Locale { return isLocale(i18n.language) ? i18n.language : "en" }
export function setLocale(locale: Locale): void {
  if (!isLocale(locale)) return
  void i18n.changeLanguage(locale)
  if (typeof document !== "undefined") document.documentElement.lang = locale
}
setLocale(currentLocale())

export function useI18n() {
  const { t } = useTranslation(undefined, { i18n })
  return { t, locale: currentLocale() }
}

export function formatNumber(value: number, options?: Intl.NumberFormatOptions): string {
  return new Intl.NumberFormat(currentLocale(), options).format(value)
}
export function formatDate(value: Date | string | number, options?: Intl.DateTimeFormatOptions): string {
  const date = value instanceof Date ? value : new Date(value)
  return Number.isNaN(date.valueOf()) ? "—" : new Intl.DateTimeFormat(currentLocale(), options).format(date)
}
export function formatRelativeTime(value: number, unit: Intl.RelativeTimeFormatUnit): string {
  return new Intl.RelativeTimeFormat(currentLocale(), { numeric: "auto" }).format(value, unit)
}
/** Bounded age label for a saved timestamp; empty when the value is not a date. */
export function formatAge(value?: string): string {
  if (!value) return ""
  const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(value)) / 60000))
  if (!Number.isFinite(minutes)) return ""
  const days = Math.floor(minutes / 1440)
  return minutes < 1 ? formatRelativeTime(0, "minute") : minutes < 60 ? formatRelativeTime(-minutes, "minute")
    : minutes < 1440 ? formatRelativeTime(-Math.floor(minutes / 60), "hour") : formatRelativeTime(-days, "day")
}

/** Keep authored validation messages translatable while a form remains open. */
export class InterfaceError extends Error {
  readonly key: keyof typeof catalogs.en
  readonly values: TOptions
  constructor(key: keyof typeof catalogs.en, values: TOptions = {}) {
    super("")
    this.key = key
    this.values = values
    Object.defineProperty(this, "message", { configurable: true, get: () => this.localizedMessage() })
  }
  localizedMessage(): string {
    return i18n.t(this.key, { ...this.values, defaultValue: catalogs.en[this.key] })
  }
}

// Exact application-owned turn messages only; unknown diagnostics stay verbatim.
export const inferenceRateLimitMessage = "Check Activity to see what already ran before another request. The model gateway reported a rate limit for this step, so it may have stopped before or during the model response." as const
export const inferenceOverloadMessage = "Check Activity to see what already ran before another request. The model gateway reported an overload for this step, so it may have stopped before or during the model response." as const
export const inferenceUnavailableMessage = "Check Activity to see what already ran before another request. The model gateway reported that the selected model route is unavailable for this step, so it may have stopped before or during the model response." as const
export const inferenceQuotaExceededMessage = "Check Activity to see what already ran before another request. The model gateway reported an exhausted provider quota for this step, so it may have stopped before or during the model response." as const
export const inferenceNonTextInputMessage = "This installation sends only text to models. The request was not sent. Start a new conversation and describe the attachment in text instead." as const
export const gatewayBudgetExhaustedMessage = "The model gateway reported that its budget is exhausted. Check the gateway budget and review saved activity before continuing." as const
export const inferenceBudgetExhaustedMessage = "The installation's standing inference budget is exhausted. The next model request was not sent. Increase the budget before retrying." as const
export const inferenceBudgetHoldsMessage = "Other active requests are holding the inference budget. The next model request was not sent after waiting for capacity. Check Activity before continuing." as const
export const inferenceIncompleteCoverageMessage = "An earlier model request has an unresolved cost record, so new paid model requests are blocked. The next model request was not sent. Ask an administrator to review and resolve the cost record before continuing." as const
export const inferenceAdmissionDeniedMessage = "The installation refused the next model request before dispatch, so it was not sent. Check the inference budget and the model route, then try again." as const
export const inferencePriorDispatchMessage = "An earlier model request for this step was already dispatched. No repeat request was sent, and the earlier result or charge may remain unknown. Check the current Activity and its receipt before another request." as const
export const inferenceGraphModelStepsMessage = "This task reached the process model-step limit. The next model request was not sent. Check Activity to see what already ran before another request." as const
export const inferenceGraphRequestsMessage = "This process reached its physical model-request limit. The next model request was not sent. Check Activity to see what already ran." as const
export const inferenceNodeRequestsMessage = "This process step reached its physical model-request limit. The next model request was not sent. Check Activity to see what already ran." as const
export const inferenceAuthorityRequestsMessage = "This task reached its retained authority's physical model-request limit. The next model request was not sent. Check Activity to see what already ran." as const
export const pendingEffectMessage = "An earlier action is still pending reconciliation before another write can run. Check Activity before continuing." as const
export const runtimeGraphBudgetMessage = "The process reached an execution or output budget limit. Inspect the saved activity before continuing." as const
export const runtimeRefreshRefusedMessage = "The current task does not authorize refreshing this merge request. Inspect the saved activity before retrying." as const
export const runtimePermissionRefusedMessage = "An operation was refused because the current task does not have the required authorization. Inspect the saved activity before retrying." as const
export const runtimeTimeoutMessage = "The step exceeded its time limit before completing. Inspect the saved activity before retrying." as const
export const runtimeValidationMessage = "A step returned data that did not match the expected contract. Inspect the saved activity before retrying." as const
export const runtimeNotFoundMessage = "A required file or resource could not be found. Inspect the saved activity before retrying." as const
export const runtimeConnectionMessage = "A required service connection was interrupted. Inspect the saved activity before retrying." as const

export const admissionNotices = {
  catalog_unavailable: "The next model request was not sent because the model catalog could not be verified. Check gateway availability and review Activity before continuing.",
  inference_access_denied: "The next model request was not sent because access is no longer valid. Check the task, model and connection permissions before continuing.",
  admission_timeout: "The next model request timed out before dispatch and was not sent. Review Activity and check available capacity before continuing.",
} as const

const turnFailureKeys = {
  [admissionNotices.catalog_unavailable]: "runOutcome.catalogUnavailableHelp",
  [admissionNotices.inference_access_denied]: "runOutcome.inferenceAccessDeniedHelp",
  [admissionNotices.admission_timeout]: "runOutcome.admissionTimeoutHelp",
  "The agent could not complete this turn. Inspect the saved activity before repeating a possibly completed action.": "workspace.turnFailureGeneric",
  [inferenceRateLimitMessage]: "workspace.turnFailureRateLimit",
  [inferenceOverloadMessage]: "workspace.turnFailureOverload",
  [inferenceUnavailableMessage]: "workspace.turnFailureUnavailable",
  [inferenceQuotaExceededMessage]: "workspace.turnFailureQuotaExceeded",
  [gatewayBudgetExhaustedMessage]: "runOutcome.gatewayBudgetHelp",
  [inferenceNonTextInputMessage]: "workspace.turnFailureNonTextInput",
  [inferenceBudgetExhaustedMessage]: "workspace.turnFailureBudgetExhausted",
  [inferenceBudgetHoldsMessage]: "workspace.turnFailureBudgetHolds",
  [inferenceIncompleteCoverageMessage]: "workspace.turnFailureIncompleteCoverage",
  [inferenceAdmissionDeniedMessage]: "workspace.turnFailureAdmissionDenied",
  [inferencePriorDispatchMessage]: "workspace.turnFailurePriorDispatch",
  [inferenceGraphModelStepsMessage]: "workspace.turnFailureGraphModelSteps",
  [inferenceGraphRequestsMessage]: "workspace.turnFailureGraphRequests",
  [inferenceNodeRequestsMessage]: "workspace.turnFailureNodeRequests",
  [inferenceAuthorityRequestsMessage]: "workspace.turnFailureAuthorityRequests",
  [pendingEffectMessage]: "workspace.turnFailurePendingEffect",
  [runtimeGraphBudgetMessage]: "workspace.turnFailureGraphBudget",
  [runtimeRefreshRefusedMessage]: "workspace.turnFailureRefreshRefused",
  [runtimePermissionRefusedMessage]: "workspace.turnFailurePermissionRefused",
  [runtimeTimeoutMessage]: "workspace.turnFailureTimeout",
  [runtimeValidationMessage]: "workspace.turnFailureValidation",
  [runtimeNotFoundMessage]: "workspace.turnFailureNotFound",
  [runtimeConnectionMessage]: "workspace.turnFailureConnection",
} as const

/** Localize a known application-owned turn failure without rewriting other diagnostics. */
export function localizedTurnError(message: string | null | undefined): string {
  if (!message) return ""
  return Object.hasOwn(turnFailureKeys, message) ? t(turnFailureKeys[message as keyof typeof turnFailureKeys]) : message
}

/** The exact notices own a distinct safe next step from unknown outcomes. */
export function turnFailureNotice(message: string | null | undefined): "rate-limit" | "overload" | "unavailable" | "quota-exceeded" | "non-text-input" | null {
  if (message === inferenceRateLimitMessage) return "rate-limit"
  if (message === inferenceOverloadMessage) return "overload"
  if (message === inferenceUnavailableMessage) return "unavailable"
  if (message === inferenceQuotaExceededMessage) return "quota-exceeded"
  if (message === inferenceNonTextInputMessage) return "non-text-input"
  return null
}

/** Localize the explanation, never modify provider text or infer meaning from it. */
export function localizedError(error: unknown): string {
  if (error instanceof Error && "localizedMessage" in error && typeof error.localizedMessage === "function") {
    return error.localizedMessage()
  }
  const details = error instanceof Error ? error.message : typeof error === "string" ? error : ""
  return details ? `${t("common.errorUnknown")} ${t("common.errorDetails", { details })}` : t("common.errorUnknown")
}
