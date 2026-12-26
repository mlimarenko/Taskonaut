import React, { useCallback, useEffect, useState } from "react"
import { AlertTriangle, CheckCircle2, ExternalLink, HelpCircle, Inbox, RefreshCw, ShieldAlert, Wrench } from "lucide-react"
import { Button } from "@/components/ui"
import { ApiError, readJson, sendJson } from "./api"
import { formatDate, useI18n } from "./i18n"
import "./operator-inbox.css"

export type InboxQuestionItem = {
  id: string
  kind: "question" | "credentials" | "browser_login"
  session_id: string
  session_title: string
  turn_id: string
  tool_call_id: string
  tool_name: string
  prompt: string
  required: boolean
  deadline?: string | null
  created_at: string
}

export type InboxApprovalItem = {
  id: string
  session_id: string
  session_title: string
  turn_id: string
  tool_call_id: string
  tool_name: string
  summary: string
  created_at: string
}

export type InboxEffectItem = {
  id: string
  session_id: string
  session_title: string
  turn_id: string
  tool_name: string
  created_at: string
}

export type InboxReviewItem = {
  id: string
  session_id: string
  session_title: string
  turn_id?: string | null
  url: string
  title: string
  provider_label: string
  state?: string | null
  completed_at: string
}

export type InboxAutomationAlert = {
  id: string
  source: "binding" | "occurrence" | "automation" | "run"
  automation_id: string
  name: string
  status: string
  detail: string
  session_id?: string | null
  created_at: string
}

export type OperatorInboxResponse = {
  generated_at: string
  summary: {
    questions: number
    approvals: number
    pending_effects: number
    completed_reviews: number
    automation_alerts: number
    attention_count: number
  }
  questions: InboxQuestionItem[]
  approvals: InboxApprovalItem[]
  pending_effects: InboxEffectItem[]
  completed_reviews: InboxReviewItem[]
  automation_alerts: InboxAutomationAlert[]
}

export async function fetchOperatorInbox(signal?: AbortSignal): Promise<OperatorInboxResponse> {
  const response = await sendJson("/api/operator/inbox", { signal })
  return await readJson(response, signal) as OperatorInboxResponse
}

type FilterKey = "all" | "questions" | "approvals" | "effects" | "reviews" | "alerts"

function safeExternalUrl(raw: string): string | null {
  try {
    const parsed = new URL(raw)
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.toString() : null
  } catch {
    return null
  }
}

export function OperatorInbox({
  onAttentionChange,
}: {
  onAttentionChange?: (count: number) => void
}) {
  const { t } = useI18n()
  const [data, setData] = useState<OperatorInboxResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState("")
  const [filter, setFilter] = useState<FilterKey>("all")

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true)
    setError("")
    try {
      const response = await fetchOperatorInbox(signal)
      setData(response)
      onAttentionChange?.(response.summary.attention_count)
    } catch (reason) {
      if (signal?.aborted) return
      if (reason instanceof ApiError && reason.status === 404) {
        setError(t("inbox.error"))
      } else {
        setError(reason instanceof Error ? reason.message : t("inbox.error"))
      }
    } finally {
      if (!signal?.aborted) setLoading(false)
    }
  }, [onAttentionChange, t])

  useEffect(() => {
    const controller = new AbortController()
    void load(controller.signal)
    return () => controller.abort()
  }, [load])

  const kindLabel = (kind: InboxQuestionItem["kind"]) => {
    if (kind === "credentials") return t("inbox.kindCredentials")
    if (kind === "browser_login") return t("inbox.kindBrowserLogin")
    return t("inbox.kindQuestion")
  }

  const summary = data?.summary ?? {
    questions: 0,
    approvals: 0,
    pending_effects: 0,
    completed_reviews: 0,
    automation_alerts: 0,
    attention_count: 0,
  }

  const show = (key: Exclude<FilterKey, "all">) => filter === "all" || filter === key
  const totalVisible = (
    (show("questions") ? summary.questions : 0)
    + (show("approvals") ? summary.approvals : 0)
    + (show("effects") ? summary.pending_effects : 0)
    + (show("reviews") ? summary.completed_reviews : 0)
    + (show("alerts") ? summary.automation_alerts : 0)
  )

  return (
    <div className="inbox-page">
      <header className="inbox-header">
        <div>
          <h1>{t("inbox.title")}</h1>
          <p className="inbox-subtitle">{t("inbox.subtitle")}</p>
        </div>
        <Button type="button" variant="outline" size="sm" disabled={loading} onClick={() => void load()}>
          <RefreshCw size={14} aria-hidden="true" />
          <span>{t("inbox.refresh")}</span>
        </Button>
      </header>

      <div className="inbox-stats" role="group" aria-label={t("inbox.title")}>
        <button type="button" className="inbox-chip" aria-pressed={filter === "all"} onClick={() => setFilter("all")}>
          <span>{t("inbox.filterAll")}</span>
          <span className="inbox-chip-count">{summary.attention_count + summary.completed_reviews}</span>
        </button>
        <button type="button" className="inbox-chip" aria-pressed={filter === "questions"} onClick={() => setFilter("questions")}>
          <span>{t("inbox.sectionQuestions")}</span>
          <span className="inbox-chip-count">{summary.questions}</span>
        </button>
        <button type="button" className="inbox-chip" aria-pressed={filter === "approvals"} onClick={() => setFilter("approvals")}>
          <span>{t("inbox.sectionApprovals")}</span>
          <span className="inbox-chip-count">{summary.approvals}</span>
        </button>
        <button type="button" className="inbox-chip" aria-pressed={filter === "effects"} onClick={() => setFilter("effects")}>
          <span>{t("inbox.sectionEffects")}</span>
          <span className="inbox-chip-count">{summary.pending_effects}</span>
        </button>
        <button type="button" className="inbox-chip" aria-pressed={filter === "reviews"} onClick={() => setFilter("reviews")}>
          <span>{t("inbox.sectionReviews")}</span>
          <span className="inbox-chip-count">{summary.completed_reviews}</span>
        </button>
        <button type="button" className="inbox-chip" aria-pressed={filter === "alerts"} onClick={() => setFilter("alerts")}>
          <span>{t("inbox.sectionAlerts")}</span>
          <span className="inbox-chip-count">{summary.automation_alerts}</span>
        </button>
      </div>

      {error && (
        <div className="inbox-empty" role="alert">
          <p>{error}</p>
        </div>
      )}

      {loading && !data && (
        <div className="inbox-empty" role="status">
          <p>{t("inbox.loading")}</p>
        </div>
      )}

      {data && totalVisible === 0 && (
        <div className="inbox-empty">
          <Inbox size={20} aria-hidden="true" />
          <p>{t("inbox.empty")}</p>
        </div>
      )}

      {data && show("questions") && data.questions.length > 0 && (
        <section className="inbox-section" aria-label={t("inbox.sectionQuestions")}>
          <h2 className="inbox-section-title"><HelpCircle size={16} aria-hidden="true" />{t("inbox.sectionQuestions")}</h2>
          <ul className="inbox-list">
            {data.questions.map(item => (
              <li key={item.id} className="inbox-card">
                <div className="inbox-card-main">
                  <div className="inbox-card-title">{item.prompt || item.session_title}</div>
                  <div className="inbox-card-meta">
                    <span className="inbox-badge">{kindLabel(item.kind)}</span>
                    {!item.required && <span className="inbox-badge">{t("inbox.optional")}</span>}
                    <span>{item.session_title}</span>
                    <span>{formatDate(item.created_at, { dateStyle: "short", timeStyle: "short" })}</span>
                  </div>
                </div>
                <div className="inbox-card-actions">
                  <Button asChild size="sm" variant="outline">
                    <a href={`#${encodeURIComponent(item.session_id)}`}>{t("inbox.openSession")}</a>
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}

      {data && show("approvals") && data.approvals.length > 0 && (
        <section className="inbox-section" aria-label={t("inbox.sectionApprovals")}>
          <h2 className="inbox-section-title"><ShieldAlert size={16} aria-hidden="true" />{t("inbox.sectionApprovals")}</h2>
          <ul className="inbox-list">
            {data.approvals.map(item => (
              <li key={item.id} className="inbox-card">
                <div className="inbox-card-main">
                  <div className="inbox-card-title">{item.summary || item.tool_name}</div>
                  <div className="inbox-card-meta">
                    <span className="inbox-badge">{item.tool_name}</span>
                    <span>{item.session_title}</span>
                    <span>{formatDate(item.created_at, { dateStyle: "short", timeStyle: "short" })}</span>
                  </div>
                </div>
                <div className="inbox-card-actions">
                  <Button asChild size="sm" variant="outline">
                    <a href={`#${encodeURIComponent(item.session_id)}`}>{t("inbox.openSession")}</a>
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}

      {data && show("effects") && data.pending_effects.length > 0 && (
        <section className="inbox-section" aria-label={t("inbox.sectionEffects")}>
          <h2 className="inbox-section-title"><Wrench size={16} aria-hidden="true" />{t("inbox.sectionEffects")}</h2>
          <ul className="inbox-list">
            {data.pending_effects.map(item => (
              <li key={item.id} className="inbox-card">
                <div className="inbox-card-main">
                  <div className="inbox-card-title">{item.tool_name}</div>
                  <div className="inbox-card-meta">
                    <span>{item.session_title}</span>
                    <span>{formatDate(item.created_at, { dateStyle: "short", timeStyle: "short" })}</span>
                  </div>
                </div>
                <div className="inbox-card-actions">
                  <Button asChild size="sm" variant="outline">
                    <a href={`#${encodeURIComponent(item.session_id)}`}>{t("inbox.openSession")}</a>
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}

      {data && show("reviews") && data.completed_reviews.length > 0 && (
        <section className="inbox-section" aria-label={t("inbox.sectionReviews")}>
          <h2 className="inbox-section-title"><CheckCircle2 size={16} aria-hidden="true" />{t("inbox.sectionReviews")}</h2>
          <ul className="inbox-list">
            {data.completed_reviews.map(item => {
              const href = safeExternalUrl(item.url)
              return (
                <li key={item.id} className="inbox-card">
                  <div className="inbox-card-main">
                    <div className="inbox-card-title">{item.title}</div>
                    <div className="inbox-card-meta">
                      <span className="inbox-badge">{item.provider_label}</span>
                      {item.state && <span className="inbox-badge">{item.state}</span>}
                      <span>{item.session_title}</span>
                      <span>{formatDate(item.completed_at, { dateStyle: "short", timeStyle: "short" })}</span>
                    </div>
                  </div>
                  <div className="inbox-card-actions">
                    <Button asChild size="sm" variant="ghost">
                      <a href={`#${encodeURIComponent(item.session_id)}`}>{t("inbox.openSession")}</a>
                    </Button>
                    {href && (
                      <Button asChild size="sm" variant="outline">
                        <a href={href} target="_blank" rel="noopener noreferrer">
                          <span>{t("inbox.openReview")}</span>
                          <ExternalLink size={13} aria-hidden="true" />
                        </a>
                      </Button>
                    )}
                  </div>
                </li>
              )
            })}
          </ul>
        </section>
      )}

      {data && show("alerts") && data.automation_alerts.length > 0 && (
        <section className="inbox-section" aria-label={t("inbox.sectionAlerts")}>
          <h2 className="inbox-section-title"><AlertTriangle size={16} aria-hidden="true" />{t("inbox.sectionAlerts")}</h2>
          <ul className="inbox-list">
            {data.automation_alerts.map(item => (
              <li key={item.id} className="inbox-card">
                <div className="inbox-card-main">
                  <div className="inbox-card-title">{item.name}</div>
                  <div className="inbox-card-meta">
                    <span className="inbox-badge inbox-badge-alert">{item.status}</span>
                    {item.detail && <span>{item.detail}</span>}
                    <span>{formatDate(item.created_at, { dateStyle: "short", timeStyle: "short" })}</span>
                  </div>
                </div>
                <div className="inbox-card-actions">
                  {item.session_id && (
                    <Button asChild size="sm" variant="ghost">
                      <a href={`#${encodeURIComponent(item.session_id)}`}>{t("inbox.openSession")}</a>
                    </Button>
                  )}
                  <Button asChild size="sm" variant="outline">
                    <a href="#settings/automations">{t("inbox.openAutomations")}</a>
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}
