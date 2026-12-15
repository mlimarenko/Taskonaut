import { useMemo, useReducer } from "react"
import { notificationSupportState, notifyRunState, RunWatch } from "./browser-notifications"
import { definitiveReadDenial } from "./conversation-read-state"
import type { Session, Turn } from "./conversation-state"
import { getHistorySession, type HistoryTurnStatus, type SourcedHistorySession } from "./generated/api"
import { t } from "./i18n"
import { activeSession } from "./polling"
import { sessionIsReadOnly } from "./session-actions"

export function useRunNotifications(scope: string) {
  const [hiddenRun, wake] = useReducer(value => value + 1, 0)
  const notifications = useMemo(() => {
    // A different sidebar page or filter says nothing about a known run.
    const watched = new Map<string, RunWatch>()
    const watch = (id: string) => {
      const current = watched.get(id)
      if (current) return current
      // The first admission can arrive after visibilitychange paused the poll.
      if (!watched.size && document.hidden) wake()
      const next = new RunWatch()
      watched.set(id, next)
      return next
    }
    const admit = (id: string, turn: Pick<Turn, "id" | "status">) => {
      if (activeSession(turn.status)) watch(id).admit(turn.id)
    }
    const observe = (row: Session | SourcedHistorySession, turns?: readonly HistoryTurnStatus[], requested?: string[]) => {
      if (row.source === "legacy") return
      if (sessionIsReadOnly(row) || row.archived || row.deleted || row.deleting) {
        watched.delete(row.id)
        return
      }
      const run = activeSession(row.status) ? watch(row.id) : watched.get(row.id)
      if (!run) return
      const outcomes = run.observe(row, turns, requested)
      if (!run.watching) watched.delete(row.id)
      for (const outcome of outcomes) {
        const title = outcome === "waiting" ? t("notifications.waitingTitle")
          : outcome === "failed" ? t("notifications.failedTitle") : t("notifications.completedTitle")
        notifyRunState({ title, body: row.title || row.id, sessionId: row.id, tag: `taskonaut-run-${row.id}-${outcome}` })
      }
    }
    const whileHidden = () => watched.size > 0 && notificationSupportState() === "enabled"
    const poll = async (signal: AbortSignal) => {
      // Read only native metadata, never the transcript or the sidebar pages.
      for (const [id, run] of [...watched]) {
        if (signal.aborted || !whileHidden()) return
        if (watched.get(id) !== run) continue
        try {
          const ids = run.turnIds
          for (let offset = 0; offset < Math.max(ids.length, 1); offset += 100) {
            if (signal.aborted || watched.get(id) !== run || !whileHidden()) break
            const requested = ids.slice(offset, offset + 100)
            const { data: { session, turn_statuses } } = await getHistorySession({
              path: { run_id: id }, query: { source: "native", turn_id: requested }, signal,
            })
            if (signal.aborted || watched.get(id) !== run) break
            if (session.id !== id || session.source !== "native") watched.delete(id)
            else observe(session, turn_statuses, requested)
          }
        } catch (reason) {
          if (signal.aborted) return
          if (definitiveReadDenial(reason) && watched.get(id) === run) watched.delete(id)
        }
      }
    }
    return { admit, observe, whileHidden, poll, forget: (id: string) => watched.delete(id), clear: () => watched.clear() }
  }, [scope])
  return { notifications, hiddenRun }
}

export type RunObserver = Pick<ReturnType<typeof useRunNotifications>["notifications"], "admit" | "observe" | "forget">
