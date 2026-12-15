import React, { useCallback, useId } from "react"
import { X } from "lucide-react"
import { Button, Popover, PopoverAnchor, PopoverClose, PopoverContent } from "@/components/ui"
import { focusUnclaimed } from "./disclosure"
import { useI18n } from "./i18n"

export function PreferenceRetry({ trigger, message, messageId, retry, busy, onDismiss }: {
  trigger: React.RefObject<HTMLButtonElement | null>
  message: string
  messageId?: string
  retry: () => void
  busy?: boolean
  onDismiss?: () => void
}) {
  const { t } = useI18n()
  const generated = useId()
  const id = messageId ?? generated
  const returnFocus = useCallback((button: HTMLButtonElement | null) => {
    if (!button) return
    // Saving in another tab can also remove the focused action.
    return () => { if (document.activeElement === button) trigger.current?.focus() }
  }, [trigger])
  const feedback = <div className="preference-retry">
    <span role="alert" id={id}>{message}</span>
    <Button ref={returnFocus} type="button" variant="outline" aria-describedby={id} aria-disabled={busy} aria-busy={busy || undefined}
      onClick={event => {
        if (busy) return
        event.currentTarget.focus({ preventScroll: true })
        retry()
      }}>{t("settings.tryAgain")}</Button>
    {onDismiss && <PopoverClose asChild>
      <Button ref={returnFocus} type="button" size="icon-sm" variant="ghost" aria-label={t("common.close")}><X aria-hidden="true" /></Button>
    </PopoverClose>}
  </div>
  if (!onDismiss) return feedback
  return <Popover open onOpenChange={open => { if (!open) onDismiss() }}>
    <PopoverAnchor virtualRef={trigger} />
    <PopoverContent className="preference-popover" aria-labelledby={id} side="top"
      onOpenAutoFocus={event => {
        if (!focusUnclaimed() && document.activeElement !== trigger.current) event.preventDefault()
      }}
      onCloseAutoFocus={event => event.preventDefault()}>
      {feedback}
    </PopoverContent>
  </Popover>
}
