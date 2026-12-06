import React, { createContext, useCallback, useContext, useLayoutEffect, useRef, useState } from "react"
import { ChevronDown, Languages } from "lucide-react"
import { UtilityAction } from "./utility-action"
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "@piping-space/ui"
import { updateSettingsGeneral, type Me } from "./generated/api"
import type { GeneralPreferences } from "./general-preferences"
import { localizedError, setLocale, useI18n } from "./i18n"
import { isLocale, preferredLanguages, publicStorage, readPublicLocale, resolveLocale, writePublicLocale, type Locale } from "./locale-preference"
import "./language-selector.css"

type Account = { scope: string; preferences: GeneralPreferences; onPreferences: (preferences: Partial<GeneralPreferences>) => void }
type LanguageContextValue = { bind: (account: Account | null) => void; choose: (locale: Locale | null) => void; automatic: boolean; busy: boolean; error: unknown }
const LanguageContext = createContext<LanguageContextValue | null>(null)

export function LanguageProvider({ children }: { children: React.ReactNode }) {
  const account = useRef<Account | null>(null)
  const publicChoice = useRef(readPublicLocale(publicStorage()))
  const pending = useRef<AbortController | null>(null)
  const [automatic, setAutomatic] = useState(publicChoice.current === null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const apply = useCallback((choice: Locale | null) => {
    setAutomatic(choice === null)
    setLocale(resolveLocale(choice, account.current ? publicChoice.current : null, preferredLanguages()))
  }, [])
  const bind = useCallback((next: Account | null) => {
    const previous = account.current
    const changed = previous?.scope !== next?.scope
    account.current = next
    if (changed) {
      pending.current?.abort()
      pending.current = null
      setBusy(false)
      setError(null)
    }
    if (changed || (!pending.current && previous?.preferences.locale !== next?.preferences.locale)) {
      apply(next ? next.preferences.locale : publicChoice.current)
    }
  }, [apply])
  const choose = useCallback((choice: Locale | null) => {
    if (choice !== null && !isLocale(choice)) return
    const target = account.current
    pending.current?.abort()
    setError(null)
    apply(choice)
    if (!target) {
      publicChoice.current = choice
      writePublicLocale(publicStorage(), choice)
      return
    }
    const request = new AbortController()
    pending.current = request
    setBusy(true)
    void updateSettingsGeneral({ body: { locale: choice }, signal: request.signal }).then(({ data }) => {
      if (pending.current !== request || account.current?.scope !== target.scope) return
      account.current = { ...account.current, preferences: { ...account.current.preferences, locale: data.locale } }
      target.onPreferences({ locale: data.locale })
      apply(data.locale)
    }).catch((failure: unknown) => {
      if (request.signal.aborted || pending.current !== request || account.current?.scope !== target.scope) return
      apply(account.current.preferences.locale)
      setError(failure)
    }).finally(() => {
      if (pending.current !== request) return
      pending.current = null
      setBusy(false)
    })
  }, [apply])
  return <LanguageContext.Provider value={{ bind, choose, automatic, busy, error }}>{children}</LanguageContext.Provider>
}

/** Bind the existing authenticated preference owner without keying or replacing the application. */
export function useAccountLocale(me: Me | null, onPreferences: (preferences: Partial<GeneralPreferences>) => void) {
  const context = useContext(LanguageContext)
  const callback = useRef(onPreferences)
  callback.current = onPreferences
  const bind = context?.bind
  useLayoutEffect(() => {
    bind?.(me ? { scope: `${me.user.id}:${me.csrf}`, preferences: me.preferences, onPreferences: value => callback.current(value) } : null)
  }, [bind, me?.user.id, me?.csrf, me?.preferences])
}

export function LanguageSelector({ showLabel = false }: { showLabel?: boolean } = {}) {
  const context = useContext(LanguageContext)
  const { t, locale } = useI18n()
  const trigger = useRef<HTMLButtonElement>(null)
  const restoreFocus = useRef(false)
  if (!context) throw new Error("LanguageSelector requires LanguageProvider")
  const { choose, automatic, busy, error } = context
  useLayoutEffect(() => {
    if (busy || !restoreFocus.current) return
    restoreFocus.current = false
    // A disabled trigger loses focus; do not steal it from another control.
    if (document.activeElement === document.body) trigger.current?.focus()
  }, [busy])
  const current = automatic ? "auto" : locale
  const currentLabel = automatic ? t("common.languageAutomatic") : locale === "ru" ? "Русский" : "English"
  const label = `${t("common.language")}: ${currentLabel}`
  return <div className="language-selector">
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        {showLabel
          ? <Button ref={trigger} type="button" variant="outline" size="sm" className="language-trigger-labelled"
              aria-label={label} aria-busy={busy} data-error={error !== null} disabled={busy}>
              <Languages size={15} aria-hidden="true" />
              <span>{currentLabel}</span>
              <ChevronDown size={14} aria-hidden="true" />
            </Button>
          : <UtilityAction ref={trigger} type="button" className="language-trigger" label={label}
              tooltip={error === null ? label : `${label}. ${t("common.languageSaveFailed")}`}
              aria-busy={busy} data-error={error !== null} disabled={busy}>
              <Languages aria-hidden="true" />
            </UtilityAction>}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="language-menu" aria-label={t("common.language")}>
        <DropdownMenuRadioGroup value={current} onValueChange={value => {
          if (value !== "auto" && !isLocale(value)) return
          restoreFocus.current = true
          choose(value === "auto" ? null : value)
        }}>
          <DropdownMenuRadioItem value="auto">{t("common.languageAutomatic")}</DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="ru"><span lang="ru">Русский</span></DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="en"><span lang="en">English</span></DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
    {busy && <span role="status" className="visually-hidden">{t("common.languageSaving")}</span>}
    {error !== null && <span role="alert" className="visually-hidden">{t("common.languageSaveFailed")} {localizedError(error)}</span>}
  </div>
}
