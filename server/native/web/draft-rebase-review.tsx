import { useId, useLayoutEffect, useRef, type ReactNode } from "react"
import { Button } from "@/components/ui"
import { rebaseValuePreview, type RebaseChoice } from "./draft-rebase"
import { formatNumber, useI18n } from "./i18n"

export type DraftChange = { field: string; label: string; conflict: boolean; local: ReactNode; saved: ReactNode }

function RebaseValue({ text, other, label }: { text: ReactNode; other: ReactNode; label: string }) {
  const { t } = useI18n()
  if (typeof text !== "string" || typeof other !== "string") return <dd>{text}</dd>
  const { preview, full } = rebaseValuePreview(text, other)
  if (!full) return <dd>{preview}</dd>
  const characters = [...text], others = [...other]
  let start = 0
  while (start < characters.length && start < others.length && characters[start] === others[start]) start += 1
  let left = characters.length, right = others.length
  while (left > start && right > start && characters[left - 1] === others[right - 1]) { left -= 1; right -= 1 }
  return <dd>{preview}
    <details className="ns-rebase-full">
      <summary aria-label={`${t("draft.showFull")}: ${label}`}>{t("draft.showFull")}</summary>
      <pre tabIndex={0}>{characters.slice(0, start).join("")}<mark>{characters.slice(start, left).join("")}</mark>{characters.slice(left).join("")}</pre>
    </details>
  </dd>
}

export function DraftRebaseReview({ changes, choices, busy, loading, unavailable, notice, issue, paused, onChoose, onApply, onPause, onRetry }: {
  changes?: DraftChange[]; choices: Readonly<Record<string, RebaseChoice>>; busy: boolean
  loading: boolean; unavailable: boolean; notice?: ReactNode; issue?: string; paused: boolean
  onChoose: (field: string, choice: RebaseChoice) => void
  onApply: () => void; onPause: (paused: boolean) => void; onRetry: () => void
}) {
  const { t } = useI18n()
  const titleId = useId()
  const heading = useRef<HTMLHeadingElement>(null)
  const remaining = changes?.filter(item => item.conflict && !choices[item.field]).length ?? 0
  useLayoutEffect(() => {
    heading.current?.scrollIntoView({ block: "nearest", inline: "nearest" })
    heading.current?.focus({ preventScroll: true })
  }, [loading, paused])
  if (paused) return <div className="ns-rebase-paused" role="status">
    <p>{t("draft.held")}</p>
    <Button type="button" variant="outline" autoFocus disabled={busy} onClick={() => onPause(false)}>{t("draft.reopen")}</Button>
  </div>
  return <section className="ns-rebase" aria-labelledby={titleId}>
    <h3 id={titleId} ref={heading} tabIndex={-1}>{t("draft.title")}</h3>
    {loading ? <p className="ns-muted" role="status">{t("draft.loading")}</p>
      : unavailable ? <div role="alert">
        <p>{t("draft.unavailable")}</p>
        <Button type="button" variant="outline" disabled={busy} onClick={onRetry}>{t("draft.retry")}</Button>
      </div> : <>
        {notice && <p role="status">{notice}</p>}
        {issue && <p className="ns-error" role="alert">{issue}</p>}
        {changes && (changes.length === 0 ? <p className="ns-muted">{t("draft.noChanges")}</p> : <>
          <p>{t("draft.help")}</p>
          <ul className="ns-rebase-changes">{changes.map(change =>
            <li key={change.field}>
              <p className="ns-rebase-field">{change.label}</p>
              <dl className="ns-rebase-values">
                <div><dt>{t("draft.local")}</dt><RebaseValue text={change.local} other={change.saved} label={`${change.label}, ${t("draft.local")}`} /></div>
                <div><dt>{t("draft.saved")}</dt><RebaseValue text={change.saved} other={change.local} label={`${change.label}, ${t("draft.saved")}`} /></div>
              </dl>
              {change.conflict && <div className="ns-rebase-choice" role="group" aria-label={t("draft.choose", { field: change.label })}>
                {(["local", "saved"] as const).map(choice => <Button type="button" size="sm" key={choice}
                  variant={choices[change.field] === choice ? "default" : "outline"} aria-pressed={choices[change.field] === choice}
                  disabled={busy} onClick={() => onChoose(change.field, choice)}>
                  {t(choice === "local" ? "draft.keepDraft" : "draft.takeSaved")}
                </Button>)}
              </div>}
            </li>)}</ul>
          {remaining > 0 && <p role="status">{t("draft.chooseAll", { remaining: formatNumber(remaining) })}</p>}
        </>)}
      </>}
    <div className="ns-dialog-actions">
      <Button type="button" variant="ghost" disabled={busy} onClick={() => onPause(true)}>{t("draft.cancel")}</Button>
      {!loading && !unavailable && <Button type="button" disabled={busy || !changes || remaining > 0} onClick={onApply}>{t("draft.apply")}</Button>}
    </div>
  </section>
}
