import React from "react"
import { Clock3, Inbox, SquarePen, Workflow } from "lucide-react"
import { Button } from "@/components/ui"
import { useI18n } from "./i18n"
import "./shell-nav.css"

export function ShellNavigation({
  onNewChat,
  showInbox = false,
  inboxOpen = false,
  inboxAttentionCount = 0,
  showProcesses,
  processesOpen,
  showAutomations,
  automationsOpen,
  onNavigate,
  children,
}: {
  showInbox?: boolean
  inboxOpen?: boolean
  inboxAttentionCount?: number
  showAutomations: boolean
  automationsOpen: boolean
  children: React.ReactNode
  onNewChat: () => void
  showProcesses: boolean
  processesOpen: boolean
  onNavigate: () => void
}) {
  const { t } = useI18n()
  return <nav className="shell-sections" aria-label={t("shell.sections")}>
    <Button type="button" variant="ghost" className="rail-button new-chat" aria-label={t("nav.newSession")}
      title={t("nav.newSession")} aria-keyshortcuts="Control+Shift+O Meta+Shift+O" onClick={onNewChat}>
      <SquarePen aria-hidden="true" /><span className="nav-label">{t("nav.newSession")}</span>
    </Button>
    {children}
    {showInbox && <Button asChild variant="ghost" className="rail-button">
      <a href="#inbox" aria-current={inboxOpen ? "page" : undefined}
        aria-label={inboxAttentionCount > 0 ? `${t("shell.inbox")} (${inboxAttentionCount})` : t("shell.inbox")}
        title={inboxAttentionCount > 0 ? t("shell.inboxAttention", { count: inboxAttentionCount }) : t("shell.inbox")}
        onClick={onNavigate}>
        <Inbox aria-hidden="true" />
        <span className="nav-label">{t("shell.inbox")}</span>
        {inboxAttentionCount > 0 && <span className="inbox-nav-badge" aria-hidden="true">{inboxAttentionCount}</span>}
      </a>
    </Button>}
    {showProcesses && <Button asChild variant="ghost" className="rail-button">
      <a href="#settings/agent-graphs" aria-current={processesOpen ? "page" : undefined}
        aria-label={t("shell.processes")} title={t("shell.processes")} onClick={onNavigate}>
        <Workflow aria-hidden="true" /><span className="nav-label">{t("shell.processes")}</span>
      </a>
    </Button>}
    {showAutomations && <Button asChild variant="ghost" className="rail-button">
      <a href="#settings/automations" aria-current={automationsOpen ? "page" : undefined}
        aria-label={t("settings.navAutomations")} title={t("settings.navAutomations")} onClick={onNavigate}>
        <Clock3 aria-hidden="true" /><span className="nav-label">{t("settings.navAutomations")}</span>
      </a>
    </Button>}
  </nav>
}
