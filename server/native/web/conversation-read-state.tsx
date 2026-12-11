import React from "react"
import { Button } from "@piping-space/ui"
import { ApiError } from "./api"
import { localizedError, useI18n } from "./i18n"

/** A definitive denial cannot become readable by repeating the same background read. */
export const definitiveReadDenial = (error: unknown) =>
  error instanceof ApiError && (error.status === 401 || error.status === 403 || error.status === 404)

export function ConversationReadState({ error, sideMode, onRetry }: {
  error: unknown; sideMode?: boolean; onRetry: () => void
}) {
  const { t } = useI18n()
  const status = error instanceof ApiError ? error.status : undefined
  const missing = status === 404
  const traceId = error instanceof ApiError && /^[a-f0-9]{32}$/.test(error.traceId) ? error.traceId : ""
  const canRetry = status !== 401 && status !== 404
  const canGoHome = !sideMode && (status === 401 || status === 403 || status === 404)
  const Heading = sideMode ? "h2" : "h1"
  return <section className="conversation-read-state">
    <Heading>{t(error ? "chat.conversationUnavailable" : "nav.openingConversation")}</Heading>
    {error ? <p role="alert">{missing ? t("chat.conversationMissing") : localizedError(error)}</p> : <span className="visually-hidden" role="status">{t("nav.openingConversation")}</span>}
    {traceId && <p>{t("chat.conversationTraceId", { id: traceId })}</p>}
    {Boolean(error) && canRetry && <Button type="button" size="lg" variant="outline" onClick={onRetry}>{t("chat.retry")}</Button>}
    {canGoHome && <Button size="lg" variant={canRetry ? "ghost" : "outline"} asChild><a href="#">{t("chat.returnToHome")}</a></Button>}
  </section>
}
