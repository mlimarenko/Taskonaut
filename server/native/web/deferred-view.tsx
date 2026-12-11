import { lazy, type ComponentType } from "react"
import { Button } from "@piping-space/ui"
import { useI18n } from "./i18n"
import { recordBrowserError } from "./rum"

function DeferredViewError() {
  const { t } = useI18n()
  return <div className="deferred-view-error">
    <p role="alert">{t("nav.viewLoadFailed")}</p>
    <Button type="button" size="lg" variant="outline" onClick={() => location.reload()}>{t("nav.reloadPage")}</Button>
  </div>
}

export function deferredView<Module, Props extends object>(
  load: () => Promise<Module>,
  select: (module: Module) => ComponentType<Props>,
) {
  return lazy<ComponentType<Props>>(async () => {
    try {
      return { default: select(await load()) }
    } catch {
      recordBrowserError()
      return { default: DeferredViewError }
    }
  })
}
