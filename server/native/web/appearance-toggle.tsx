import React, { useSyncExternalStore } from "react"
import { Moon, Sun } from "lucide-react"
import { currentAppearance, setAppearance, subscribeAppearance } from "./appearance"
import { useI18n } from "./i18n"
import { UtilityAction } from "./utility-action"

export function AppearanceToggle() {
  const { t } = useI18n()
  const appearance = useSyncExternalStore(subscribeAppearance, currentAppearance)
  const next = appearance === "dark" ? "light" : "dark"
  const label = t(next === "light" ? "common.lightMode" : "common.darkMode")
  return <UtilityAction type="button" className="appearance-toggle" label={label} onClick={() => setAppearance(next)}>
    {appearance === "dark" ? <Sun aria-hidden="true" /> : <Moon aria-hidden="true" />}
  </UtilityAction>
}
