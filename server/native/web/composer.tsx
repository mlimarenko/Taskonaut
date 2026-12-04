import React from "react"
import { Button } from "@piping-space/ui"
import { Check, Send } from "lucide-react"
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
  return <Button type="submit" size="sm" className="composer-send" aria-label={t(accessibleLabel)} title={t(accessibleLabel)} disabled={disabled}>
    <span className="composer-send-label">{t(label)}</span><Icon size={16} aria-hidden="true" />
  </Button>
}

type ComposerProps = {
  editor: React.ReactNode
  attachments?: React.ReactNode
  attach?: React.ReactNode
  send: React.ReactNode
  process?: React.ReactNode
  mode?: React.ReactNode
  notice?: React.ReactNode
}

export function Composer({ editor, attachments, attach, send, process, mode, notice }: ComposerProps) {
  return <div className="composer">
    <div className="composer-entry">
      {attachments}
      {editor}
      {mode && <div className="composer-mode">{mode}</div>}
      <div className="composer-toolbar">
        {process && <div className="composer-process">{process}</div>}
        <div className="composer-message-actions">
          {attach}
          {send}
        </div>
      </div>
      {notice && <div className="composer-notice">{notice}</div>}
    </div>
  </div>
}
