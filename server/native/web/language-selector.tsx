import React, { createContext, useCallback, useContext, useId, useLayoutEffect, useRef, useState } from "react"
import { ChevronDown, Languages } from "lucide-react"
import { UtilityAction } from "./utility-action"
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "@/components/ui"
import { updateSettingsGeneral, type Me } from "./generated/api"
import type { GeneralPreferences } from "./general-preferences"
import { publicStorage } from "./browser-preferences"
import { setLocale, useI18n } from "./i18n"
import { isLocale, preferredLanguages, readPublicLocale, resolveLocale, writePublicLocale, type Locale } from "./locale-preference"
import { PreferenceRetry } from "./preference-retry"

type Account = { scope: string; preferences: GeneralPreferences; onPreferences: (preferences: Partial<GeneralPreferences>) => void }
type LanguageChoice = { locale: Locale | null; labelled: boolean }
type LanguageContextValue = {
  bind: (account: Account | null) => void
  choose: (choice: LanguageChoice) => void
  automatic: boolean
  busy: boolean
  error: (LanguageChoice & { local: boolean }) | null
  dismiss: () => void
}
const LanguageContext = createContext<LanguageContextValue | null>(null)

export function LanguageProvider({ children }: { children: React.ReactNode }) {
  const account = useRef<Account | null>(null)
  const publicChoice = useRef(readPublicLocale(publicStorage()))
  const pending = useRef<AbortController | null>(null)
  const [automatic, setAutomatic] = useState(publicChoice.current === null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<LanguageContextValue["error"]>(null)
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
    }
    if (changed || (!pending.current && previous?.preferences.locale !== next?.preferences.locale)) {
      setError(null)
      apply(next ? next.preferences.locale : publicChoice.current)
    }
  }, [apply])
  const choose = useCallback((selection: LanguageChoice) => {
    const choice = selection.locale
    if (pending.current || (choice !== null && !isLocale(choice))) return
    const target = account.current
    apply(choice)
    if (!target) {
      publicChoice.current = choice
      setError(writePublicLocale(publicStorage(), choice) ? null : { ...selection, local: true })
      return
    }
    setError(current => current?.labelled === selection.labelled && current.locale === choice ? current : null)
    const request = new AbortController()
    pending.current = request
    setBusy(true)
    void updateSettingsGeneral({ body: { locale: choice }, signal: request.signal }).then(({ data }) => {
      if (pending.current !== request || account.current?.scope !== target.scope) return
      setError(data.locale === choice ? null : { ...selection, local: false })
      account.current = { ...account.current, preferences: { ...account.current.preferences, locale: data.locale } }
      target.onPreferences({ locale: data.locale })
      apply(data.locale)
    }).catch(() => {
      if (request.signal.aborted || pending.current !== request || account.current?.scope !== target.scope) return
      apply(account.current.preferences.locale)
      setError({ ...selection, local: false })
    }).finally(() => {
      if (pending.current !== request) return
      pending.current = null
      setBusy(false)
    })
  }, [apply])
  return <LanguageContext.Provider value={{ bind, choose, automatic, busy, error, dismiss: () => setError(null) }}>{children}</LanguageContext.Provider>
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

export function useLanguageControl(labelled = false) {
  const context = useContext(LanguageContext)
  const { t, locale } = useI18n()
  if (!context) throw new Error("useLanguageControl requires LanguageProvider")
  const { choose, automatic, busy, dismiss } = context
  const error = context.error?.labelled === labelled ? context.error : null
  const current = automatic ? "auto" : locale
  const optionLabel = (value: Locale | null) => value === null ? t("common.languageAutomatic") : value === "ru" ? "Русский" : "English"
  const select = (value: string) => {
    if (value !== "auto" && !isLocale(value)) return false
    choose({ locale: value === "auto" ? null : value, labelled })
    return true
  }
  return { current, automatic, busy, error, choose, select, dismiss, optionLabel }
}

export function LanguageSelector({ showLabel = false }: { showLabel?: boolean } = {}) {
  const { t, locale } = useI18n()
  const trigger = useRef<HTMLButtonElement>(null)
  const restoreFocus = useRef(false)
  const errorId = useId()
  const [menuActive, setMenuActive] = useState(false)
  const { current, automatic, busy, error, choose, select, dismiss, optionLabel } = useLanguageControl(showLabel)
  useLayoutEffect(() => {
    if (busy || !restoreFocus.current) return
    restoreFocus.current = false
    // A disabled trigger loses focus; do not steal it from another control.
    if (document.activeElement === document.body) trigger.current?.focus()
  }, [busy])
  const currentLabel = optionLabel(automatic ? null : locale)
  const label = `${t("common.language")}: ${currentLabel}`
  return <div className="language-selector">
    <DropdownMenu onOpenChange={open => { if (open) setMenuActive(true) }}>
      <DropdownMenuTrigger asChild>
        {showLabel
          ? <Button ref={trigger} type="button" variant="outline" size="sm" className="language-trigger-labelled"
              aria-label={label} aria-busy={busy} aria-describedby={error ? errorId : undefined} disabled={busy}>
              <Languages size={15} aria-hidden="true" />
              <span>{currentLabel}</span>
              <ChevronDown size={14} aria-hidden="true" />
            </Button>
          : <UtilityAction ref={trigger} type="button" className="language-trigger" label={label}
              aria-busy={busy} data-error={error !== null} disabled={busy}>
              <Languages aria-hidden="true" />
            </UtilityAction>}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="language-menu" aria-label={t("common.language")}
        onCloseAutoFocus={() => setMenuActive(false)}>
        <DropdownMenuRadioGroup value={current} onValueChange={value => {
          restoreFocus.current = true
          select(value)
        }}>
          <DropdownMenuRadioItem value="auto">{optionLabel(null)}</DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="ru"><span lang="ru">{optionLabel("ru")}</span></DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="en"><span lang="en">{optionLabel("en")}</span></DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
    {busy && <span role="status" className="visually-hidden">{t("common.languageSaving")}</span>}
    {error && (showLabel || !menuActive) && <PreferenceRetry trigger={trigger} messageId={errorId} busy={busy} onDismiss={showLabel ? undefined : dismiss}
      message={error.local ? t("common.languageNotSaved") : t("common.languageSaveFailed", { choice: optionLabel(error.locale) })}
      retry={() => { restoreFocus.current = true; choose(error) }} />}
  </div>
}
