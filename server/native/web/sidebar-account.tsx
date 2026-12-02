import React from "react"
import { LogOut, Settings } from "lucide-react"
import { Button } from "@piping-space/ui"
import { AppearanceToggle } from "./appearance-toggle"
import { LanguageSelector } from "./language-selector"
import { useI18n } from "./i18n"

/** Account footer shared by the expanded sidebar and its collapsed icon rail. */
export function SidebarAccount({ name, onSettings, onSignOut }: { name: string; onSettings: () => void; onSignOut: () => void }) {
  const { t } = useI18n()
  return <div className="account">
    <span className="account-name">{name}</span>
    <AppearanceToggle />
    <LanguageSelector />
    <Button variant="ghost" size="icon-xs" aria-label={t('nav.settings')} title={t('nav.settings')} onClick={onSettings}><Settings /></Button>
    <Button variant="ghost" size="icon-xs" aria-label={t('nav.signOut')} title={t('nav.signOut')} onClick={onSignOut}><LogOut /></Button>
  </div>
}
