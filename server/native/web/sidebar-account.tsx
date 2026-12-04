import React from "react"
import { LogOut, Settings } from "lucide-react"
import { AppearanceToggle } from "./appearance-toggle"
import { LanguageSelector } from "./language-selector"
import { useI18n } from "./i18n"
import { UtilityAction } from "./utility-action"

/** Account footer shared by the expanded sidebar and its collapsed icon rail. */
export function SidebarAccount({ name, settingsActive, onNavigate, onSignOut }: {
  name: string; settingsActive: boolean; onNavigate: () => void; onSignOut: () => void
}) {
  const { t } = useI18n()
  return <div className="account">
    <span className="account-name">{name}</span>
    <AppearanceToggle />
    <LanguageSelector />
    <UtilityAction asChild label={t('nav.settings')}><a href="#settings/overview" aria-current={settingsActive ? "true" : undefined} onClick={onNavigate}><Settings aria-hidden="true" /></a></UtilityAction>
    <UtilityAction type="button" label={t('nav.signOut')} onClick={onSignOut}><LogOut aria-hidden="true" /></UtilityAction>
  </div>
}
