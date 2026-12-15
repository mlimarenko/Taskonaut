import React from "react"
import { Button } from "@/components/ui"
import { ApiError } from "./api"
import { localizedError, useI18n } from "./i18n"
import { RefreshButton } from "./product-list"

/** A definitive denial cannot become readable by repeating the same background read. */
export const definitiveReadDenial = (error: unknown) =>
  error instanceof ApiError && (error.status === 401 || error.status === 403 || error.status === 404)

export function ConversationReadState({ error, sideMode, onRetry }: {
  error: unknown; sideMode?: boolean; onRetry: () => void
}) {
  const { t } = useI18n()
  const [retrying, setRetrying] = React.useState(false)
  const retryRemoved = React.useRef(false)
  const trackRetry = React.useCallback((button: HTMLButtonElement | null) => {
    if (button) return () => { retryRemoved.current = button === document.activeElement }
  }, [])
  const home = React.useRef<HTMLAnchorElement>(null)
  const heading = React.useRef<HTMLHeadingElement>(null)
  const status = error instanceof ApiError ? error.status : undefined
  const missing = status === 404
  const traceId = error instanceof ApiError && /^[a-f0-9]{32}$/.test(error.traceId) ? error.traceId : ""
  const canRetry = status !== 401 && status !== 404
  const canGoHome = !sideMode && (Boolean(error) || retrying)
  React.useLayoutEffect(() => {
    if (error) setRetrying(false)
    if (!canRetry && retryRemoved.current) (home.current ?? heading.current)?.focus()
    retryRemoved.current = false
  }, [error, canRetry])
  const Heading = sideMode ? "h2" : "h1"
  return <section className="conversation-read-state">
    <Heading ref={heading} tabIndex={-1}>{t(error ? "chat.conversationUnavailable" : "nav.openingConversation")}</Heading>
    {error ? <p role="alert">{missing ? t("chat.conversationMissing") : localizedError(error)}</p> : <span className="visually-hidden" role="status">{t("nav.openingConversation")}</span>}
    {traceId && <p>{t("chat.conversationTraceId", { id: traceId })}</p>}
    {(Boolean(error) || retrying) && canRetry && <RefreshButton ref={trackRetry} size="lg" variant="outline" loading={retrying}
      onClick={() => { setRetrying(true); onRetry() }}>{t("chat.retry")}</RefreshButton>}
    {canGoHome && <Button size="lg" variant={canRetry ? "ghost" : "outline"} asChild><a ref={home} href="#">{t("chat.returnToHome")}</a></Button>}
  </section>
}
