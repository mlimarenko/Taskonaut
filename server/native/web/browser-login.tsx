import { useId } from "react"
import { Monitor } from "lucide-react"
import { Button } from "@piping-space/ui"
import { useI18n } from "./i18n"

export type LoginOutcome = "signed_in" | "cancelled"
export type BrowserLoginMetadata = { kind?: string; site?: string; reason?: string; workspace_id?: string }

export function BrowserLoginCard({ metadata, outcome, disabled, onOpen, onAnswer }: {
  metadata?: BrowserLoginMetadata; outcome?: LoginOutcome; disabled: boolean
  onOpen: () => void; onAnswer: (outcome: LoginOutcome) => void
}) {
  const { t } = useI18n()
  const titleId = useId()
  return <section className="browser-login-request" aria-labelledby={titleId} tabIndex={-1}>
    <h3 id={titleId}><Monitor size={16} aria-hidden="true" />{t('chat.browserSignIn')}</h3>
    {metadata?.site && <p className="browser-login-site">{metadata.site}</p>}
    <p>{metadata?.reason || t('chat.browserSignInReason')}</p>
    <p>{t('chat.browserSignInInstructions')}</p>
    <div className="browser-login-actions">
      <Button type="button" variant="outline" onClick={onOpen}>{t('chat.openComputer')}</Button>
      <Button type="button" disabled={disabled} aria-pressed={outcome === "signed_in"} onClick={() => onAnswer("signed_in")}>{t('chat.signedIn')}</Button>
      <Button type="button" variant="ghost" disabled={disabled} aria-pressed={outcome === "cancelled"} onClick={() => onAnswer("cancelled")}>{t('chat.cancelSignIn')}</Button>
    </div>
  </section>
}
