import { t } from "./i18n"

const DEFAULT_SESSION_TITLE = "New conversation"
const AUTOMATION_PREFIX = "Automation · "

/** Localize server-generated titles for display, without changing stored titles. */
export function sessionTitleText(title: string, newChatLabel: string, automation = false): string {
  if (title === DEFAULT_SESSION_TITLE) return newChatLabel
  return automation && title.startsWith(AUTOMATION_PREFIX)
    ? t("nav.automationSessionTitle", { name: title.slice(AUTOMATION_PREFIX.length) })
    : title
}
