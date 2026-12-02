import React, { useId } from "react"
import { Button, Popover, PopoverContent, PopoverTrigger } from "@piping-space/ui"
import { Check, ChevronDown, Send, SlidersHorizontal } from "lucide-react"
import { useI18n } from "./i18n"
import "./composer.css"

const submitActions = {
  send: { label: "chat.sendShort", accessibleLabel: "chat.sendMessage", Icon: Send },
  reply: { label: "chat.replyShort", accessibleLabel: "chat.answerQuestion", Icon: Send },
  save: { label: "chat.saveShort", accessibleLabel: "chat.saveQueued", Icon: Check },
} as const

export function ComposerSubmit({ mode = "send", disabled }: { mode?: keyof typeof submitActions; disabled: boolean }) {
  const { t } = useI18n()
  const { label, accessibleLabel, Icon } = submitActions[mode]
  return <Button type="submit" size="sm" className="composer-send" aria-label={t(accessibleLabel)} disabled={disabled}>
    <span className="composer-send-label">{t(label)}</span><Icon size={16} aria-hidden="true" />
  </Button>
}

export type ComposerProps = {
  editor: React.ReactNode
  attachments?: React.ReactNode
  attach?: React.ReactNode
  /** Task sources stay a direct toolbar action, never a request setting. */
  sources?: React.ReactNode
  send: React.ReactNode
  /** Goal mode remains visible outside the request-settings popover. */
  options?: { leading?: React.ReactNode; controls: React.ReactNode; summary: React.ReactNode }
  /** Readiness or failure feedback that must stay outside the collapsed options. */
  notice?: React.ReactNode
  hint?: React.ReactNode
  className?: string
}

export function Composer({ editor, attachments, attach, sources, send, options, notice, hint, className }: ComposerProps) {
  const { t } = useI18n()
  const optionsLabel = useId()
  return <div className={`composer${className ? ` ${className}` : ""}`}>
    {notice ? <div className="composer-notice">{notice}</div> : null}
    <div className="composer-entry">
      {attachments}
      {editor}
      <div className="composer-toolbar">
        {attach}
        {sources ? <div className="composer-sources">{sources}</div> : null}
        {options && <div className="composer-actions" role="group" aria-label={t('chat.nextRequestOptions')}>
          {options.leading}
          <Popover>
            <PopoverTrigger asChild>
              <Button type="button" variant="ghost" size="sm" className="composer-options-trigger"
                aria-label={t('chat.nextRequestOptions')} title={t('chat.nextRequestOptions')}
                 aria-describedby={optionsLabel}>
                 <SlidersHorizontal size={16} aria-hidden="true" />
                 <span className="composer-options-caption">{t('chat.requestOptionsShort')}</span>
                 <span id={optionsLabel} hidden>{options.summary}</span>
                <ChevronDown className="composer-options-chevron" size={13} aria-hidden="true" />
              </Button>
            </PopoverTrigger>
            <PopoverContent className="composer-options-panel" align="start" side="top" sideOffset={8}
              aria-label={t('chat.nextRequestOptions')} collisionPadding={12}>
              <p className="composer-options-heading">{t('chat.nextRequestOptions')}</p>
              {options.controls}
            </PopoverContent>
          </Popover>
        </div>}
        {send}
      </div>
    </div>
    {hint ? <div className="composer-status">{hint}</div> : null}
  </div>
}
