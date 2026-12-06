/**
 * Opt-in browser notifications for background runs that wait for human input,
 * finish or fail. Never requests permission on page load; requires an explicit
 * toggle in General settings.
 */

export const NOTIFICATIONS_STORAGE_KEY = "taskonaut:notifications-enabled"

export type NotificationSupportState = "unsupported" | "denied" | "enabled" | "disabled"

function storage(): Storage | undefined {
  try { return globalThis.localStorage } catch { return undefined }
}

export function notificationsSupported(): boolean {
  return typeof globalThis !== "undefined" && typeof (globalThis as { Notification?: unknown }).Notification === "function"
}

export function notificationPermission(): NotificationPermission | "unsupported" {
  if (!notificationsSupported()) return "unsupported"
  return Notification.permission
}

export function notificationsPreferenceEnabled(): boolean {
  return storage()?.getItem(NOTIFICATIONS_STORAGE_KEY) === "1"
}

export function notificationSupportState(): NotificationSupportState {
  const perm = notificationPermission()
  if (perm === "unsupported") return "unsupported"
  if (perm === "denied") return "denied"
  return perm === "granted" && notificationsPreferenceEnabled() ? "enabled" : "disabled"
}

export async function setNotificationsEnabled(enabled: boolean): Promise<NotificationSupportState> {
  const store = storage()
  if (!enabled) {
    try { store?.removeItem(NOTIFICATIONS_STORAGE_KEY) } catch {}
    return notificationSupportState()
  }
  if (!notificationsSupported()) return "unsupported"
  let perm = Notification.permission
  if (perm === "default") {
    try { perm = await Notification.requestPermission() } catch { perm = "denied" }
  }
  if (perm === "granted") {
    try { store?.setItem(NOTIFICATIONS_STORAGE_KEY, "1") } catch {}
    return "enabled"
  }
  try { store?.removeItem(NOTIFICATIONS_STORAGE_KEY) } catch {}
  return perm === "denied" ? "denied" : "disabled"
}

export type RunNotificationKind = "waiting" | "completed" | "failed"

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
  if (notificationSupportState() !== "enabled") return false
  if (typeof document !== "undefined" && !document.hidden) return false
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
