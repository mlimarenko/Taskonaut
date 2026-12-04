import React from "react"
import { Plus, Workflow } from "lucide-react"
import { Button } from "@piping-space/ui"
import { useI18n } from "./i18n"
import "./shell-nav.css"

export function ShellNavigation({ onNewChat, showProcesses, processesOpen, onNavigate }: {
  onNewChat: () => void
  showProcesses: boolean
  processesOpen: boolean
  onNavigate: () => void
}) {
  const { t } = useI18n()
  return <nav className="shell-sections" aria-label={t("shell.sections")}>
    <Button type="button" variant="secondary" className="rail-button new-chat" aria-label={t("nav.newSession")}
      title={t("nav.newSession")} aria-keyshortcuts="Control+Shift+O Meta+Shift+O" onClick={onNewChat}>
      <Plus aria-hidden="true" /><span className="nav-label">{t("nav.newSession")}</span>
    </Button>
    {showProcesses && <Button asChild variant="ghost" className="rail-button">
      <a href="#settings/agent-graphs" aria-current={processesOpen ? "page" : undefined}
        aria-label={t("shell.processes")} title={t("shell.processes")} onClick={onNavigate}>
        <Workflow aria-hidden="true" /><span className="nav-label">{t("shell.processes")}</span>
      </a>
    </Button>}
  </nav>
}
