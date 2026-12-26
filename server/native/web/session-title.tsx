import React, { useLayoutEffect, useRef, useState } from "react"
import { Button, Input } from "@/components/ui"
import { sessionIsReadOnly, useSessionActions, type SidebarSession } from "./session-actions"
import { useI18n, t as translate } from "./i18n"
import { sessionTitleText } from "./session-title-text"

type Props = { session: SidebarSession }

export function SessionTitle(props: Props) {
  const { t } = useI18n()
  const actions = useSessionActions()
  const row = props.session
  return row.owner_id === actions.userId && !sessionIsReadOnly(row) && !row.deleted && !row.deleting
    ? <EditableTitle key={row.id} {...props} />
    : <>{sessionTitleText(row.title, t('nav.newSession'), row.surface === "automation")}</>
}

function EditableTitle({ session }: Props) {
  const { t } = useI18n()
  const actions = useSessionActions()
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState("")
  const input = useRef<HTMLInputElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const editingNow = useRef(false)
  const restoreFocus = useRef(false)
  useLayoutEffect(() => {
    if (editing) { input.current?.focus(); input.current?.select() }
    else if (restoreFocus.current) { trigger.current?.focus(); restoreFocus.current = false }
  }, [editing])

  function finish(focus: boolean) {
    editingNow.current = false
    restoreFocus.current = focus
    setEditing(false)
  }
  function save(focus: boolean) {
    if (!editingNow.current || actions.busy) return
    const title = draft.trim()
    finish(focus)
    if (title && title !== session.title) void actions.edit(session, { title }, () => translate('nav.sessionRenamed'))
  }

  const title = sessionTitleText(session.title, t('nav.newSession'), session.surface === "automation")
  return editing
    ? <Input ref={input} className="session-title-input" aria-label={t('nav.sessionName')}
      title={t('nav.sessionNameHint')} value={draft} maxLength={300}
      readOnly={actions.busy}
      onChange={event => setDraft(event.target.value)} onBlur={() => void save(false)}
      onKeyDown={event => {
        if (event.nativeEvent.isComposing || event.keyCode === 229) return
        if (event.key === "Enter") { event.preventDefault(); void save(true) }
        if (event.key === "Escape") {
          event.preventDefault(); event.stopPropagation()
          finish(true)
        }
      }} />
    : <Button ref={trigger} type="button" variant="ghost" className="session-title-trigger"
      aria-label={t('nav.renameSession', { name: title })} title={t('nav.renameSession', { name: title })} disabled={actions.busy}
      onClick={() => { setDraft(session.title); editingNow.current = true; setEditing(true) }}>
      <span>{title}</span>
    </Button>
}
