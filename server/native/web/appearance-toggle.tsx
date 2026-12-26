import React, { useCallback, useRef, useState, useSyncExternalStore } from "react"
import { Moon, Sun } from "lucide-react"
import { currentAppearance, setAppearance, subscribeAppearance, type Appearance } from "./appearance"
import { useI18n } from "./i18n"
import { PreferenceRetry } from "./preference-retry"
import { UtilityAction } from "./utility-action"

export function useAppearanceControl() {
  const [unsaved, setUnsaved] = useState(false)
  const subscribe = useCallback((update: () => void) => subscribeAppearance(() => {
    setUnsaved(false)
    update()
  }), [])
  const appearance = useSyncExternalStore<Appearance>(subscribe, currentAppearance, () => "dark")
  const choose = useCallback((value: Appearance) => setUnsaved(!setAppearance(value)), [])
  const dismiss = useCallback(() => setUnsaved(false), [])
  return { appearance, unsaved, choose, dismiss }
}

export function AppearanceToggle() {
  const { t } = useI18n()
  const trigger = useRef<HTMLButtonElement>(null)
  const { appearance, unsaved, choose, dismiss } = useAppearanceControl()
  const next = appearance === "dark" ? "light" : "dark"
  const label = t(next === "light" ? "common.lightMode" : "common.darkMode")
  return <>
    <UtilityAction ref={trigger} type="button" className="appearance-toggle" label={label} onClick={() => choose(next)}>
      {appearance === "dark" ? <Sun aria-hidden="true" /> : <Moon aria-hidden="true" />}
    </UtilityAction>
    {unsaved && <PreferenceRetry trigger={trigger} message={t("common.themeNotSaved")}
      retry={() => choose(appearance)} onDismiss={dismiss} />}
  </>
}
