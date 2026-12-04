import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react"
import Markdown from "react-markdown"
import remarkGfm from "remark-gfm"
import { ArrowLeft, ChevronRight, ExternalLink, GitMerge, GitPullRequest, RefreshCw } from "lucide-react"
import { Button, Tabs, TabsList, TabsTrigger, TabsContent } from "@piping-space/ui"
import { Badge } from "@/components/ui/badge"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { ApiError } from "./api"
import { closeLayerOnEscape } from "./disclosure"
import { useI18n, t, formatDate, formatNumber, localizedError } from "./i18n"
import {
  getPullRequest, type GetPullRequestResponse, type PullRequestChecksSection, type PullRequestCommitsSection,
  type PullRequestDiscussionSection, type PullRequestFilesSection, type PullRequestStatus,
} from "./generated/api"
import "./pull-request.css"

type PRSummary = Omit<PullRequestStatus, "origin">
type Detail = GetPullRequestResponse
type Sections = {
  files: PullRequestFilesSection; discussion: PullRequestDiscussionSection
  commits: PullRequestCommitsSection; checks: PullRequestChecksSection
}
type Tab = "description" | keyof Sections
const tabIds: Tab[] = ["files", "description", "discussion", "commits", "checks"]
type Props = { sessionId: string; url: string; onBack: () => void; onUpdated?: (summary: PRSummary) => void }

function Notice({ children, error = false, role }: { children: ReactNode; error?: boolean; role?: "status" }) {
  return <Alert className={`pr-notice${error ? " pr-error" : ""}`} variant={error ? "destructive" : "default"}
    role={error ? "alert" : role ?? "note"}>
    <AlertDescription>{children}</AlertDescription>
  </Alert>
}

export function PullRequestPanel(props: Props) {
  // Route changes destroy the previous request state before the next paint.
  return <Panel key={`${props.sessionId}:${props.url}`} {...props} />
}

function safeLink(value: string | null | undefined): string | undefined {
  if (!value) return
  try {
    const parsed = new URL(value)
    // URL normalizes empty userinfo away; check the original authority as well.
    const authority = value.match(/^https:\/\/([^/?#]*)/i)?.[1]
    if (parsed.protocol === "https:" && authority && !authority.includes("@") && !parsed.username && !parsed.password) return parsed.href
  } catch { /* no link */ }
}
function External({ url, children }: { url?: string | null; children: ReactNode }) {
  const { t } = useI18n()
  const href = safeLink(url)
  return href ? <a href={href} target="_blank" rel="noreferrer noopener">{children}<ExternalLink size={13} aria-label={t("workspace.opensNewTab")} /></a> : <span>{children}</span>
}
function Prose({ children }: { children: string }) {
  const { t } = useI18n()
  return <div className="pr-prose"><Markdown remarkPlugins={[remarkGfm]} components={{
    a: ({ href, children }) => <External url={href}>{children}</External>,
    // No tracking images or remote embeds from PR Markdown.
    img: ({ alt }) => <span className="pr-muted">{t("workspace.markdownImage", { alt: alt || t("workspace.viewOnGithub") })}</span>,
  }}>{children}</Markdown></div>
}
function date(value?: string) {
  if (!value) return ""
  const parsed = new Date(value)
  return Number.isNaN(parsed.valueOf()) ? "" : formatDate(parsed, { dateStyle: "short", timeStyle: "short" })
}
function sectionOf(value: Detail): Partial<Sections> | null {
  switch (value.tab) {
    case "files": return value.section ? { files: value.section } : null
    case "discussion": return value.section ? { discussion: value.section } : null
    case "commits": return value.section ? { commits: value.section } : null
    case "checks": return value.section ? { checks: value.section } : null
    default: return null
  }
}
function stateLabel(detail: PRSummary) {
  return !detail.accessible || detail.state === "unknown" ? t("workspace.unavailable") : detail.state === "merged" ? t("workspace.prMerged")
    : detail.state === "closed" ? t("workspace.prClosed") : detail.draft ? t("workspace.prDraft") : t("workspace.prReady")
}
function closeReviewDisclosure(event: KeyboardEvent<HTMLDivElement>) {
  if (event.key !== "Escape" || event.currentTarget.dataset.state !== "open") return
  const trigger = event.currentTarget.querySelector<HTMLButtonElement>('[data-slot="collapsible-trigger"][aria-expanded="true"]')
  if (trigger) closeLayerOnEscape(event, () => {
    trigger.click()
    trigger.focus({ preventScroll: true })
  })
}
function Panel({ sessionId, url, onBack, onUpdated }: Props) {
  const { t } = useI18n()
  const tabs = tabIds.map(id => ({ id, label: id === "files" ? t("workspace.prChanges") : id === "description" ? t("workspace.prDescription") : id === "discussion" ? t("workspace.prDiscussion") : id === "commits" ? t("workspace.prCommits") : t("workspace.prChecks") }))
  const [detail, setDetail] = useState<Detail | null>(null)
  const [tab, setTab] = useState<Tab>("files")
  const [sections, setSections] = useState<Partial<Sections>>({})
  const [error, setError] = useState<unknown>(null)
  const [sectionError, setSectionError] = useState<unknown>(null)
  const [loading, setLoading] = useState(true)
  const [sectionLoading, setSectionLoading] = useState(false)
  const [revision, setRevision] = useState(0)
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  const heading = useRef<HTMLHeadingElement>(null)
  const updated = useRef(onUpdated)
  updated.current = onUpdated

  useEffect(() => { heading.current?.focus() }, [])
  useEffect(() => {
    const controller = new AbortController()
    setLoading(true); setError(""); setSections({}); setSectionError(""); setSectionLoading(false)
    void getPullRequest({
      path: { session_id: sessionId }, query: { url, refresh: revision > 0 }, signal: controller.signal,
    }).then(
      ({ data: value }) => {
        if (controller.signal.aborted) return
        setDetail(value); setLoading(false); updated.current?.(value)
      },
      reason => {
        if (controller.signal.aborted) return
        setDetail(null); setError(reason); setLoading(false)
      },
    )
    return () => controller.abort()
  }, [sessionId, url, revision])

  useEffect(() => {
    setSectionError("")
    if (loading || !detail?.accessible || tab === "description" || sections[tab]) {
      setSectionLoading(false)
      return
    }
    const controller = new AbortController()
    const selected = tab
    setSectionLoading(true); setSectionError("")
    void getPullRequest({
      path: { session_id: sessionId }, query: { url, tab: selected, refresh: revision > 0 }, signal: controller.signal,
    }).then(({ data: value }) => {
      if (controller.signal.aborted) return
      // A subsequent tab read may discover loss of provider access or a new head.
      setDetail(value)
      const section = sectionOf(value)
      if (section) setSections(previous => ({
        ...(detail.head_sha === value.head_sha && detail.base_sha === value.base_sha ? previous : {}),
        ...section,
      }))
      else setSections({})
      setSectionLoading(false)
    }, reason => {
      if (controller.signal.aborted) return
      setSectionError(reason); setSectionLoading(false)
      if (reason instanceof ApiError && [401, 403, 404, 409].includes(reason.status)) {
        setDetail(null); setSections({}); setError(reason)
      }
    })
    return () => controller.abort()
    // Loaded sections stay mounted/cached only in this panel. Server scope checks
    // run on every request; Refresh discards all section snapshots.
  }, [sessionId, url, revision, tab, loading, detail?.accessible])

  const refresh = () => { setRevision(value => value + 1) }
  const state = detail ? stateLabel(detail) : t("workspace.prLoading")
  const active = tab === "description" ? null : sections[tab]
  const expansion = { values: expanded, update: (key: string, open: boolean) => setExpanded(previous => ({ ...previous, [key]: open })) }
  return <section className="pr-view" aria-label={t("workspace.pullRequest")}>
    <header className="pr-header">
      <div className="pr-actions">
        <Button variant="ghost" size="sm" onClick={onBack}><ArrowLeft size={16} />{t("workspace.back")}</Button>
        <div className="pr-actions">
          <Button variant="outline" size="sm" disabled={loading || sectionLoading} onClick={refresh}><RefreshCw size={15} />{t("workspace.refresh")}</Button>
          {safeLink(detail?.url || url) && <Button variant="outline" size="sm" asChild><a href={safeLink(detail?.url || url)} target="_blank" rel="noreferrer noopener"><ExternalLink size={15} />{t("workspace.openGithub")}</a></Button>}
        </div>
      </div>
      <div className="pr-identity">
        {detail?.state === "merged" ? <GitMerge size={16} /> : <GitPullRequest size={16} />}
        <h1 ref={heading} tabIndex={-1}>{detail?.title || t("workspace.prDetails")}</h1>
      </div>
       {detail && <Collapsible className="pr-metadata" onKeyDown={closeReviewDisclosure}>
        <div className="pr-summary">
          <Badge variant="outline" className={`pr-state pr-state-${detail.accessible ? detail.draft && detail.state === "open" ? "draft" : detail.state : "unknown"}`}>{state}</Badge>
          {detail.accessible && <span className="pr-stats">
            <span>{t("workspace.prFileCount", { count: detail.changed_files ?? 0 })}</span>
            <span className="pr-added">+{formatNumber(detail.additions ?? 0)}</span><span className="pr-removed">−{formatNumber(detail.deletions ?? 0)}</span>
          </span>}
          <CollapsibleTrigger asChild><Button variant="ghost" size="sm" className="pr-details-trigger" aria-label={t("workspace.reviewDetails")}><ChevronRight className="pr-chevron" aria-hidden="true" />{t("workspace.details")}</Button></CollapsibleTrigger>
        </div>
        <CollapsibleContent className="pr-metadata-content">
          <p className="pr-repository"><code>{detail.repository} #{detail.number}</code></p>
          {detail.author && <p className="pr-muted">{t("workspace.byAuthor", { name: detail.author.login })}</p>}
          {detail.head && <p className="pr-branches"><code>{detail.head}</code><span aria-label={t("workspace.into")}> → </span><code>{detail.base || t("workspace.unknownBase")}</code></p>}
          {detail.accessible && <div className="pr-meta">
            {detail.head_sha && <code title={detail.head_sha}>{detail.head_sha.slice(0, 7)}</code>}
            {detail.updated_at && <span className="pr-muted">{t("workspace.updatedAt", { date: date(detail.updated_at) })}</span>}
          </div>}
        </CollapsibleContent>
      </Collapsible>}
    </header>
    {loading && <Notice role="status">{t("workspace.loadingPullRequest")}</Notice>}
    {Boolean(error || detail?.error) && <Notice error><p>{error ? localizedError(error) : detail?.error}</p><Button variant="outline" size="sm" disabled={loading} onClick={refresh}>{t("workspace.retry")}</Button></Notice>}
    {detail?.accessible && !loading && <Tabs value={tab} onValueChange={value => { if (tabIds.some(id => id === value)) setTab(value as Tab) }}>
      <TabsList className="pr-tabs" aria-label={t("workspace.prSections")}>
        {tabs.map(item => <TabsTrigger key={item.id} value={item.id}>{item.label}</TabsTrigger>)}
      </TabsList>
      {tabs.map(item => <TabsContent className="pr-content" key={item.id} value={item.id}
        forceMount hidden={tab !== item.id}>
        {item.id === "description" ? <>
          {detail.description ? <Prose>{detail.description}</Prose> : <p className="pr-muted">{t("workspace.prNoDescription")}</p>}
          {detail.description_limited && <Notice>{t("workspace.prDescriptionShort")}</Notice>}
        </> : <>
          {tab === item.id && sectionLoading && !active && <p role="status">{t("workspace.prLoadingSection", { section: item.label })}</p>}
          {tab === item.id && Boolean(sectionError) && <Notice error>{localizedError(sectionError)}<Button variant="outline" size="sm" onClick={refresh}>{t("workspace.retry")}</Button></Notice>}
          {sections[item.id]?.error && <Notice error>{sections[item.id]?.error}</Notice>}
          {sections[item.id]?.limited && <Notice>{t("workspace.prLimited")}</Notice>}
          {item.id === "files" && sections.files && <Changes section={sections.files} expansion={expansion} />}
          {item.id === "discussion" && sections.discussion && <DiscussionList section={sections.discussion} />}
          {item.id === "commits" && sections.commits && <CommitList section={sections.commits} />}
          {item.id === "checks" && sections.checks && <Checks section={sections.checks} expansion={expansion} />}
        </>}
      </TabsContent>)}
    </Tabs>}
  </section>
}

type Expansion = { values: Record<string, boolean>; update: (key: string, open: boolean) => void }
function providerState(value: string) {
  const labels: Record<string, string> = { comment: t("workspace.prComment"), review: t("workspace.prReview"), inline: t("workspace.prInline"), added: t("workspace.prAdded"), modified: t("workspace.prModified"), removed: t("workspace.prRemoved"), renamed: t("workspace.prRenamed"), copied: t("workspace.prCopied"), changed: t("workspace.prChanged"), unchanged: t("workspace.prUnchanged"), success: t("workspace.prSuccess"), failure: t("workspace.prFailure"), error: t("workspace.statusFailed"), pending: t("workspace.prPending"), queued: t("workspace.statusQueued"), in_progress: t("workspace.progressRunning"), completed: t("workspace.statusCompleted"), neutral: t("workspace.prNeutral"), skipped: t("workspace.prSkipped"), cancelled: t("workspace.prCancelled"), timed_out: t("workspace.prTimedOut"), action_required: t("workspace.prActionRequired"), approved: t("workspace.prApproved"), changes_requested: t("workspace.prChangesRequested"), commented: t("workspace.prCommented"), dismissed: t("workspace.prDismissed") }
  return labels[value.toLowerCase()] ?? value
}

function Changes({ section, expansion }: { section: Sections["files"]; expansion: Expansion }) {
  const { t } = useI18n()
  return <div className="pr-files">
    {!section.items.length && !section.error && <p className="pr-muted">{t("workspace.prNoFiles")}</p>}
     {section.items.map(file => <Collapsible className="pr-file" key={file.filename} onKeyDown={closeReviewDisclosure}
      open={expansion.values[`file:${file.filename}`] ?? section.items.length <= 3}
      onOpenChange={open => expansion.update(`file:${file.filename}`, open)}>
      <CollapsibleTrigger className="pr-file-trigger"><span className="pr-filename"><ChevronRight className="pr-chevron" aria-hidden="true" />{file.filename}{file.previous_filename && <small>{t("workspace.prRenamedFrom", { name: file.previous_filename })}</small>}</span>
        <span className="pr-file-stats"><span>{providerState(file.status)}</span><span className="pr-added">+{formatNumber(file.additions)}</span><span className="pr-removed">−{formatNumber(file.deletions)}</span></span>
      </CollapsibleTrigger>
      <CollapsibleContent className="pr-file-content">
      {file.patch_status !== "available" && <Notice>{file.patch_status === "partial" ? t("workspace.prPartialPatch") : t("workspace.prPatchUnavailable")} {t("workspace.prFullChange")}</Notice>}
      {file.patch && <pre className="pr-diff" tabIndex={0} aria-label={t("workspace.prDiffFor", { name: file.filename })}><code>{file.patch.split("\n").map((line, index) =>
        <span key={index} className={line.startsWith("@@") ? "pr-hunk" : line.startsWith("+") ? "pr-diff-added" : line.startsWith("-") ? "pr-diff-removed" : ""}>{line}{"\n"}</span>,
      )}</code></pre>}
      </CollapsibleContent>
    </Collapsible>)}
    {section.notice && <p className="pr-muted pr-section-note">{section.notice}</p>}
  </div>
}
function DiscussionList({ section }: { section: Sections["discussion"] }) {
  const { t } = useI18n()
  return <div className="pr-list">
    {!section.items.length && !section.error && <p className="pr-muted">{t("workspace.prNoDiscussion")}</p>}
    {section.items.map(item => <article key={item.id} className="pr-entry">
      <div className="pr-entry-heading"><strong>{item.author.login}</strong>{item.author.bot && <Badge variant="secondary">{t("workspace.prBot")}</Badge>}
        <span>{providerState(item.kind)}{item.state ? ` · ${providerState(item.state)}` : ""}</span>
        <External url={item.url}>{date(item.created_at)}</External>
      </div>
      {item.path && <p><code>{item.path}{item.line ? `:${item.line}` : ""}</code></p>}
      {item.body ? <Prose>{item.body}</Prose> : <p className="pr-muted">{t("workspace.prNoComment")}</p>}
      {item.body_limited && <Notice>{t("workspace.prCommentShort")}</Notice>}
    </article>)}
  </div>
}
function CommitList({ section }: { section: Sections["commits"] }) {
  const { t } = useI18n()
  return <div className="pr-list">
    {!section.items.length && !section.error && <p className="pr-muted">{t("workspace.prNoCommits")}</p>}
    {section.items.map(item => <article key={item.sha} className="pr-entry">
      <div className="pr-entry-heading"><External url={item.url}><code>{item.sha.slice(0, 7)}</code></External><span>{item.author.login}</span><span className="pr-muted">{date(item.created_at)}</span></div>
      <pre>{item.message}</pre>
    </article>)}
  </div>
}
function Checks({ section, expansion }: { section: Sections["checks"]; expansion: Expansion }) {
  const { t } = useI18n()
  return <div className="pr-list">
    {section.head_sha && <p className="pr-muted">{t("workspace.prChecksFor")} <code>{section.head_sha.slice(0, 7)}</code></p>}
    {!section.items.length && !section.error && <p className="pr-muted">{t("workspace.prNoChecks")}</p>}
    {section.items.map(item => <article className="pr-entry" key={item.id}>
      <div className="pr-entry-heading"><External url={item.url}><strong>{item.name}</strong></External>
        <Badge variant="outline" className={`pr-check-${["success", "failure", "error"].includes(item.status) ? item.status : "pending"}`}>{providerState(item.status)}</Badge>
      </div>
      {item.title && <p>{item.title}</p>}
       {(item.summary || item.text) && <Collapsible open={expansion.values[`check:${item.id}`] ?? false} onKeyDown={closeReviewDisclosure}
        onOpenChange={open => expansion.update(`check:${item.id}`, open)}>
        <CollapsibleTrigger className="pr-disclosure-trigger"><ChevronRight className="pr-chevron" aria-hidden="true" />{t("workspace.prCheckOutput")}</CollapsibleTrigger>
        <CollapsibleContent><Prose>{[item.summary, item.text].filter(Boolean).join("\n\n")}</Prose></CollapsibleContent>
      </Collapsible>}
      {item.annotations > 0 && <p className="pr-muted">{t("workspace.prAnnotations", { count: item.annotations })}</p>}
      {item.output_limited && <Notice>{t("workspace.prOutputShort")}</Notice>}
    </article>)}
  </div>
}
