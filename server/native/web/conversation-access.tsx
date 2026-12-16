import { useLayoutEffect, useRef, useState } from "react"
import { LockKeyhole, Users } from "lucide-react"
import { ActionGroup, Button, Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui"
import { useI18n } from "./i18n"
import type { SessionDetailSession } from "./generated/api"

type Access = Pick<SessionDetailSession, "visibility" | "pending_visibility" | "can_change_visibility">

export function ConversationAccess({ session, change }: {
  session: Access
  change: (target: "private" | "shared", expected: Access) => Promise<"ok" | "conflict" | "error" | "refresh">
}) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const [confirmation, setConfirmation] = useState<{ target: "private" | "shared"; expected: Access } | null>(null)
  const [busy, setBusy] = useState(false)
  const [issue, setIssue] = useState<"conflict" | "error" | "refresh" | null>(null)
  const action = useRef<HTMLButtonElement>(null)
  const back = useRef<HTMLButtonElement>(null)
  const previousConfirmation = useRef(false)
  const current = session.visibility === "private" ? "private" : "shared"
  const changed = Boolean(confirmation && (confirmation.expected.visibility !== session.visibility || confirmation.expected.pending_visibility !== session.pending_visibility))
  useLayoutEffect(() => {
    if (!open) { previousConfirmation.current = false; return }
    const confirming = Boolean(confirmation) && !changed
    if (confirming !== previousConfirmation.current || (!busy && issue && document.activeElement === document.body)) {
      ;(confirming ? back : action).current?.focus()
      previousConfirmation.current = confirming
    }
  }, [open, confirmation, changed, busy, issue])
  async function submit(target: "private" | "shared", expected: Access) {
    setBusy(true); setIssue(null)
    const result = await change(target, expected)
    setBusy(false)
    if (result === "ok") { setConfirmation(null); setOpen(false) }
    else { setConfirmation(null); setIssue(result) }
  }
  return <Dialog open={open} onOpenChange={next => { setOpen(next); if (!busy) { setConfirmation(null); if (!next) setIssue(null) } }}>
    <DialogTrigger asChild>
      <Button type="button" variant="ghost" size="sm" className="conversation-access-trigger">
        {current === "private" ? <LockKeyhole aria-hidden="true" /> : <Users aria-hidden="true" />}
        <span>{t(current === "private" ? "chat.private" : "chat.public")}</span>
      </Button>
    </DialogTrigger>
    <DialogContent closeLabel={t("chat.close")}>
      <DialogHeader>
        <DialogTitle>{t("chat.accessTitle")}</DialogTitle>
        <DialogDescription>{t(current === "private" ? "chat.accessPrivateDescription" : "chat.accessSharedDescription")}</DialogDescription>
      </DialogHeader>
      {session.pending_visibility && <p role="status">{t(session.pending_visibility === "private" ? "chat.accessPendingPrivate" : "chat.accessPendingShared")}</p>}
      {busy && <p role="status">{t("chat.accessSaving")}</p>}
      {issue && <p role="alert">{t(issue === "conflict" ? "chat.accessConflict" : issue === "refresh" ? "chat.accessRefreshError" : "chat.accessError")}</p>}
      {confirmation && !changed ? <>
        <p>{t(confirmation.target === "shared" ? "chat.accessConfirmShared" : "chat.accessConfirmPrivate")}</p>
        <p>{t("chat.accessDeferredHelp")}</p>
        <ActionGroup align="end">
          <Button ref={back} type="button" variant="outline" disabled={busy} onClick={() => setConfirmation(null)}>{t("chat.accessBack")}</Button>
          <Button type="button" disabled={busy} onClick={() => void submit(confirmation.target, confirmation.expected)}>{t(busy ? "chat.saving" : "chat.accessConfirm")}</Button>
        </ActionGroup>
      </> : <>
        {changed && <p role="alert">{t("chat.accessConflict")}</p>}
        {session.can_change_visibility && <ActionGroup align="end">
          {session.pending_visibility
            ? <Button ref={action} type="button" variant="outline" disabled={busy} onClick={() => void submit(current, session)}>{t("chat.accessCancelPending")}</Button>
            : <Button ref={action} type="button" variant="outline" disabled={busy} onClick={() => setConfirmation({ target: current === "private" ? "shared" : "private", expected: session })}>{t(current === "private" ? "chat.accessMakeShared" : "chat.accessMakePrivate")}</Button>}
        </ActionGroup>}
      </>}
    </DialogContent>
  </Dialog>
}
