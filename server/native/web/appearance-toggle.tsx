import React, { useCallback, useRef, useState, useSyncExternalStore } from "react"
import { Moon, Sun } from "lucide-react"
import { currentAppearance, setAppearance, subscribeAppearance, type Appearance } from "./appearance"
import { useI18n } from "./i18n"
import { PreferenceRetry } from "./preference-retry"
import { UtilityAction } from "./utility-action"

export function AppearanceToggle() {
  const { t } = useI18n()
  const trigger = useRef<HTMLButtonElement>(null)
  const [unsaved, setUnsaved] = useState(false)
  const subscribe = useCallback((update: () => void) => subscribeAppearance(() => {
    setUnsaved(false)
    update()
  }), [])
  const appearance = useSyncExternalStore(subscribe, currentAppearance)
  const choose = (value: Appearance) => setUnsaved(!setAppearance(value))
  const next = appearance === "dark" ? "light" : "dark"
  const label = t(next === "light" ? "common.lightMode" : "common.darkMode")
  return <>
    <UtilityAction ref={trigger} type="button" className="appearance-toggle" label={label} onClick={() => choose(next)}>
      {appearance === "dark" ? <Sun aria-hidden="true" /> : <Moon aria-hidden="true" />}
    </UtilityAction>
    {unsaved && <PreferenceRetry trigger={trigger} message={t("common.themeNotSaved")}
      retry={() => choose(appearance)} onDismiss={() => setUnsaved(false)} />}
  </>
}
