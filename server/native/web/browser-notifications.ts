import type { Session } from "./conversation-state"
import type { HistoryTurnStatus } from "./generated/api"
import { activeSession } from "./polling"

/**
 * Opt-in browser notifications for background runs that wait for human input,
 * finish or fail. Never requests permission on page load; requires an explicit
 * toggle in General settings.
 */

export const NOTIFICATIONS_STORAGE_KEY = "taskonaut:notifications-enabled"

type NotificationSupportState = "unsupported" | "denied" | "enabled" | "disabled" | "storage-error"
export type NotificationPreference = { state: NotificationSupportState; error?: "permission" | "enable" | "disable" }

export class RunWatch {
  private active: string | null = null
  private readonly pending = new Set<string>()

  get turnIds() { return this.active ? [this.active, ...this.pending] : [...this.pending] }
  get watching() { return this.active !== null || this.pending.size > 0 }

  admit(turnId: string) { if (turnId !== this.active) this.pending.add(turnId) }

  observe(
    row: Pick<Session, "status" | "active_turn">, turns: readonly HistoryTurnStatus[] = [], requested: string[] = [],
  ) {
    const outcomes = new Set<"waiting" | "failed" | "idle">()
    const record = (status: string) => {
      if (status === "waiting" || status === "failed" || status === "idle") outcomes.add(status)
    }
    const previous = this.active
    let active = activeSession(row.status) && row.status !== "stopping" ? row.active_turn ?? "" : null
    // A sidebar row can settle a known active run, never a queued receipt.
    if (previous !== null && active === null && !requested.includes(previous) && !turns.some(t => t.id === previous)) {
      record(row.status)
    }
    // A may have finished while B started. Check A before replacing its ID.
    for (const id of this.turnIds) {
      const turn = turns.find(item => item.id === id)
      if (!turn && !requested.includes(id)) continue
      if (turn && activeSession(turn.status)) {
        if (id !== active) this.pending.add(id)
        continue
      }
      this.pending.delete(id)
      if (active === id) active = null
      if (turn) record(turn.status === "completed" ? "idle" : turn.status)
    }
    if (active) this.pending.delete(active)
    this.active = active
    return [...outcomes]
  }
}

export function notificationSupportState(): NotificationSupportState {
  if (typeof Notification !== "function") return "unsupported"
  if (Notification.permission === "denied") return "denied"
  try {
    const enabled = localStorage.getItem(NOTIFICATIONS_STORAGE_KEY) === "1"
    return Notification.permission === "granted" && enabled ? "enabled" : "disabled"
  } catch { return "storage-error" }
}

export async function setNotificationsEnabled(enabled: boolean, signal?: AbortSignal): Promise<NotificationPreference> {
  if (typeof Notification !== "function") return { state: "unsupported" }
  if (enabled && Notification.permission === "default") {
    try {
      const permission = await Notification.requestPermission()
      if (permission === "default") return { state: notificationSupportState(), error: "permission" }
      if (permission === "denied") return { state: notificationSupportState() }
    } catch { return { state: notificationSupportState(), error: "permission" } }
  }
  // A different tab may have withdrawn consent while the prompt was open.
  if (signal?.aborted || (enabled && Notification.permission !== "granted")) return { state: notificationSupportState() }
  const error = enabled ? "enable" : "disable"
  try {
    if (enabled) localStorage.setItem(NOTIFICATIONS_STORAGE_KEY, "1")
    else localStorage.removeItem(NOTIFICATIONS_STORAGE_KEY)
  } catch { return { state: notificationSupportState(), error } }
  const state = notificationSupportState()
  return state === (enabled ? "enabled" : "disabled") ? { state } : { state, error }
}

export function notifyRunState({
  title,
  body,
  sessionId,
  tag,
}: {
  title: string
  body: string
  sessionId: string
  tag: string
}): boolean {
  if (!globalThis.document?.hidden || notificationSupportState() !== "enabled") return false
  try {
    const notice = new Notification(title, { body, tag })
    notice.onclick = () => {
      try { window.focus() } catch {}
      if (sessionId) window.location.hash = sessionId
      notice.close()
    }
    return true
  } catch {
    return false
  }
}
