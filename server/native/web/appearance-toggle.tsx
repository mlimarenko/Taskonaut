import React, { useSyncExternalStore } from "react"
import { Moon, Sun } from "lucide-react"
import { Button } from "@piping-space/ui"
import { currentAppearance, setAppearance, subscribeAppearance } from "./appearance"
import "./appearance.css"
import { useI18n } from "./i18n"

export function AppearanceToggle() {
  const { t } = useI18n()
  const appearance = useSyncExternalStore(subscribeAppearance, currentAppearance)
  const next = appearance === "dark" ? "light" : "dark"
  const label = t(next === "light" ? "common.lightMode" : "common.darkMode")
  return <Button type="button" variant="ghost" size="icon-sm" className="appearance-toggle"
    aria-label={label} title={label} onClick={() => setAppearance(next)}>
    {appearance === "dark" ? <Sun aria-hidden="true" /> : <Moon aria-hidden="true" />}
  </Button>
}
