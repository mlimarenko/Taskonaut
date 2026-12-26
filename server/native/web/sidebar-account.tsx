import React, { useId, useRef, useState } from "react"
import { ChevronsUpDown, LogOut, Moon, Settings, Sun, User } from "lucide-react"
import {
  Button,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui"
import { useAppearanceControl } from "./appearance-toggle"
import { useI18n } from "./i18n"
import { useLanguageControl } from "./language-selector"
import { PreferenceRetry } from "./preference-retry"

/** Account trigger and dropdown menu shared by the expanded sidebar, collapsed rail and mobile drawer. */
export function SidebarAccount({ name, settingsActive, onNavigate, onSignOut }: {
  name: string; settingsActive: boolean; onNavigate: () => void; onSignOut: () => void
}) {
  const { t } = useI18n()
  const trigger = useRef<HTMLButtonElement>(null)
  const errorId = useId()
  const [menuActive, setMenuActive] = useState(false)
  const theme = useAppearanceControl()
  const language = useLanguageControl(false)
  const triggerLabel = name ? `${t("shell.accountMenu")}: ${name}` : t("shell.accountMenu")
  const hasError = language.error !== null || theme.unsaved
  return <div className="account">
    <DropdownMenu onOpenChange={open => { if (open) setMenuActive(true) }}>
      <DropdownMenuTrigger asChild>
        <Button ref={trigger} type="button" variant="ghost" className="account-trigger"
          aria-label={triggerLabel} title={triggerLabel} aria-busy={language.busy || undefined}
          aria-describedby={hasError ? errorId : undefined} data-error={hasError || undefined}>
          <span className="account-avatar" aria-hidden="true"><User /></span>
          <span className="account-name">{name}</span>
          <ChevronsUpDown className="account-chevron" aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent side="top" align="start" sideOffset={8} collisionPadding={8}
        className="account-menu" aria-label={t("shell.accountMenu")}
        onCloseAutoFocus={() => setMenuActive(false)}>
        <DropdownMenuLabel className="account-menu-header">{name}</DropdownMenuLabel>
        <DropdownMenuSeparator />
        <DropdownMenuItem asChild className={settingsActive ? "account-menu-current" : undefined}>
          <a href="#settings/overview" aria-current={settingsActive ? "page" : undefined} onClick={onNavigate}>
            <Settings aria-hidden="true" />
            <span>{t("nav.settings")}</span>
          </a>
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        <DropdownMenuLabel className="account-menu-section">{t("shell.theme")}</DropdownMenuLabel>
        <DropdownMenuRadioGroup value={theme.appearance} onValueChange={value => {
          if (value === "light" || value === "dark") theme.choose(value)
        }}>
          <DropdownMenuRadioItem value="light">
            <Sun aria-hidden="true" />
            <span>{t("shell.brandLight")}</span>
          </DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="dark">
            <Moon aria-hidden="true" />
            <span>{t("shell.brandDark")}</span>
          </DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuLabel className="account-menu-section">{t("common.language")}</DropdownMenuLabel>
        <DropdownMenuRadioGroup value={language.current} onValueChange={value => { language.select(value) }}>
          <DropdownMenuRadioItem value="auto" disabled={language.busy}>{language.optionLabel(null)}</DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="ru" disabled={language.busy}><span lang="ru">{language.optionLabel("ru")}</span></DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="en" disabled={language.busy}><span lang="en">{language.optionLabel("en")}</span></DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuItem className="account-menu-danger" onSelect={() => onSignOut()}>
          <LogOut aria-hidden="true" />
          <span>{t("nav.signOut")}</span>
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
    {language.busy && <span role="status" className="visually-hidden">{t("common.languageSaving")}</span>}
    {!menuActive && language.error && <PreferenceRetry trigger={trigger} messageId={errorId} busy={language.busy}
      onDismiss={language.dismiss}
      message={language.error.local ? t("common.languageNotSaved") : t("common.languageSaveFailed", { choice: language.optionLabel(language.error.locale) })}
      retry={() => language.choose(language.error!)} />}
    {!menuActive && !language.error && theme.unsaved && <PreferenceRetry trigger={trigger} messageId={errorId}
      message={t("common.themeNotSaved")} retry={() => theme.choose(theme.appearance)} onDismiss={theme.dismiss} />}
  </div>
}
