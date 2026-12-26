import React, { useEffect, useRef, useState } from "react"
import { Check, Circle, Info, MessageSquare, Plus, X } from "lucide-react"
import { Button } from "@/components/ui"
import { createSession, searchSessions, type SessionDetail, type SessionSearchPage, type TerminalDeliveryResult } from "./generated/api"
import { ProductListPages, ProductListSearch, RefreshButton, useRemoteListSearch } from "./product-list"
import { sessionReferenceHash } from "./route-hash"
import { type ActivityItem } from "./live-transcript"
import { toolLabel } from "./tool-labels"
import { activityEventLabel, capabilityName } from "./activity-events"
import { formatDate, formatNumber, localizedError, useI18n } from "./i18n"
import { sessionTitleText } from "./session-title-text"

import { closeDetailsOnEscape } from "./disclosure"
import { type Session } from "./conversation-state"

const issueText = localizedError

export type SideChatSelection = (session: Pick<Session, "id" | "title">) => void

export function SlackDeliveryNotice({ delivery, onRetry }: { delivery: NonNullable<SessionDetail["slack_delivery"]>; onRetry?: () => void }) {
  const { t } = useI18n()
  const { rejected, rejected_files: files, file_error_codes: codes, pending, sending } = delivery
  const messages = rejected - files
  return <div className="composer-hint slack-delivery-status" role="status">
    {rejected > 0 ? <>
      <p>{[
        files > 0 && t('chat.slackFiles', { count: files, formattedCount: formatNumber(files) }),
        messages > 0 && t('chat.slackMessages', { count: messages, formattedCount: formatNumber(messages) }),
        codes.includes("missing_scope") && t('chat.slackPermissions'),
      ].filter(Boolean).join(" ")}</p>
      {onRetry && <Button type="button" variant="ghost" size="sm" onClick={onRetry}>{t('chat.retryDelivery')}</Button>}
    </> : sending > 0 ? t('chat.confirmingDelivery') : pending > 0 ? t('chat.waitingDelivery') : null}
  </div>
}

export function TerminalDeliveryReply({ delivery }: { delivery: TerminalDeliveryResult }) {
  const { t } = useI18n()
  const mr = delivery.merge_request
  const states = {
    running: "chat.terminalDeliveryRunning",
    checking: "chat.terminalDeliveryChecking",
    blocked: "chat.terminalDeliveryBlocked",
    awaiting_decision: "chat.terminalDeliveryAwaitingDecision",
    accepted: "chat.terminalDeliveryAccepted",
  } as const
  return <div className="terminal-delivery-result">
    <span role="status">{mr && delivery.state === "blocked" ? t("chat.terminalDeliveryBlockedWithMr") : t(states[delivery.state])}</span>
    <Button asChild variant="outline" size="sm">
      <a href={mr?.url ?? `#${sessionReferenceHash({ id: delivery.session_id })}`}
        target={mr ? "_blank" : undefined} rel={mr ? "noreferrer" : undefined}>
        {mr ? t("chat.terminalDeliveryMergeRequest", { iid: mr.iid }) : t("chat.terminalDeliveryDetails")}
      </a>
    </Button>
  </div>
}

export function SideChatPicker({ parentId, onCreated, onSelect }: { parentId: string; onCreated: () => Promise<void>; onSelect: SideChatSelection }) {
  const { t } = useI18n()
  const search = useRemoteListSearch()
  const { query } = search
  const [error, setError] = useState<unknown>(null)
  const [busy, setBusy] = useState(false)
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  return <div className="side-chat-picker"><h2>{t('chat.sideChat')}</h2><p>{t('chat.sideChatDescription')}</p>
    <Button className="side-chat-new" disabled={busy} onClick={async () => {
      setBusy(true); setError(null)
      try {
        // The process and step choose the model; the shell never sends a global default.
        const { data: next } = await createSession({ body: { visibility: "shared" } })
        if (alive.current) onSelect(next)
        // The session already exists; a sidebar refresh failure must not turn
        // a confirmed creation into an invitation to create it again.
        void onCreated().catch(() => {})
      } catch (reason) { if (alive.current) setError(reason) }
      finally { if (alive.current) setBusy(false) }
    }}><Plus size={16} />{busy ? t('chat.creating') : t('chat.newSideChat')}</Button>
    {error != null && <p role="alert">{localizedError(error)}</p>}
    <ProductListSearch search={search} label={t('chat.findSideChat')} placeholder={t('chat.searchConversations')} />
    {query.kind === "ready" && <SideChatResults key={JSON.stringify([parentId, query.term])} parentId={parentId} term={query.term} busy={busy} onSelect={onSelect} input={search.input} />}
    {query.kind === "pending" && <p role="status">{t('chat.loadingConversations')}</p>}
  </div>
}

export function SideChatResults({ parentId, term, busy, onSelect, input }: {
  parentId: string; term: string; busy: boolean; onSelect: SideChatSelection; input: React.RefObject<HTMLInputElement | null>
}) {
  const { t } = useI18n()
  const [sessions, setSessions] = useState<SessionSearchPage["sessions"]>([])
  const [next, setNext] = useState<string | null>(null)
  const [request, setRequest] = useState<{ cursor?: string }>({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string>()
  useEffect(() => {
    const controller = new AbortController()
    void searchSessions({ query: { parent_id: parentId, query: term, cursor: request.cursor }, signal: controller.signal }).then(({ data }) => {
      if (controller.signal.aborted) return
      setSessions(previous => [...new Map([...previous, ...data.sessions].map(row => [row.id, row])).values()])
      setNext(data.next_cursor ?? null)
      setLoading(false)
    }, reason => {
      if (controller.signal.aborted) return
      setError(localizedError(reason))
      setLoading(false)
    })
    return () => controller.abort()
  }, [parentId, term, request])
  return <ProductListPages rows={sessions} hasMore={!!next || !!error} loading={busy} loadingMore={loading} error={error}
    emptyFocus={input} label={error ? t("chat.retry") : t("nav.loadMoreResults")} loadingLabel={t("chat.loadingConversations")}
    onMore={() => { setError(undefined); setLoading(true); setRequest({ cursor: next ?? undefined }) }}>
    {actionRef => <>
      {sessions.map(row => <Button ref={actionRef(row.id)} key={row.id} className="side-chat-choice" variant="ghost" disabled={busy} onClick={() => onSelect(row)}><MessageSquare size={16} /><span>{row.title}<small>{row.visibility === "shared" ? t('chat.sharedConversation') : t('chat.privateConversation')}</small></span></Button>)}
      {!loading && !error && !next && !sessions.length && <p role="status">{t('chat.noMatchingConversations')}</p>}
    </>}
  </ProductListPages>
}

export function ActivityRow({ item, onOpen }: { item: ActivityItem; onOpen?: () => void }) {
  const { t } = useI18n()
  if (item.kind === "note") {
    const event = activityEventLabel(item)
    return <details className="activity-row" onKeyDown={closeDetailsOnEscape}>
      <summary><Info size={13} aria-hidden="true" />{event
        ? <span className="activity-name">{event}</span>
        : <><span>{t('chat.activityUpdated')}</span><span className="activity-name">{capabilityName(item.name)}</span></>}
      </summary>
      <div className="activity-detail">
        <p className="activity-identity"><code>{item.name}</code></p>
        <pre>{jsonText(item.data)}</pre>
      </div>
    </details>
  }
  const State = item.status === "completed" ? Check : item.status === "failed" ? X : Circle
  const label = toolLabel(item.name)
  return <details className="activity-row" onKeyDown={closeDetailsOnEscape}>
    <summary>
      <State size={13} aria-hidden="true" className={`activity-state ${item.status}`} />
      <span>{t(item.status === "completed" ? 'chat.activityFinished' : item.status === "failed" ? 'chat.activityFailed' : 'chat.activityUsing')}</span>
      <span className="activity-name">{label}</span>
      {item.status === "running" && <span className="running-dot" aria-hidden="true" />}
    </summary>
    <div className="activity-detail">
      <p className="activity-identity"><code>{item.name}</code></p>
      {item.request != null && <><p className="activity-caption">{t('chat.activityRequest')}</p><pre>{jsonText(item.request)}</pre></>}
      {item.output != null
        ? <><p className="activity-caption">{t('chat.activityOutput')}</p><pre>{item.output || t('chat.activityNoOutput')}</pre></>
        : item.status === "running" ? <p className="muted">{t('chat.activityWaiting')}</p> : null}
      {onOpen && <Button type="button" variant="outline" size="sm" onClick={onOpen}>{t('chat.viewContext', { name: label })}</Button>}
    </div>
  </details>
}

export function jsonText(value: unknown): string {
  if (typeof value === "string") {
    try { return JSON.stringify(JSON.parse(value), null, 2) }
    catch { return value } // Show malformed arguments as text instead of crashing the request form.
  }
  return JSON.stringify(value, null, 2) ?? ""
}

type AnswerState = "sending" | "sent" | "stale"
