import React from "react"
import { Button } from "@/components/ui"
import { Notice } from "@/components/ui/alert"
import { useI18n } from "./i18n"
import { backgroundFailureLimit, backgroundRetryDelay, transientReadFailure } from "./polling"

type ReadFailure = { failures: number; retry: () => void }
type ReadFailures = Map<string, ReadFailure>
type ReadContext = {
  failures: ReadFailures
  update: React.Dispatch<React.SetStateAction<ReadFailures>>
}
const BackgroundReads = React.createContext<ReadContext | null>(null)

export function BackgroundReadProvider({ children }: { children: React.ReactNode }) {
  const [failures, update] = React.useState<ReadFailures>(() => new Map())
  const value = React.useMemo(() => ({ failures, update }), [failures])
  return <BackgroundReads.Provider value={value}>{children}</BackgroundReads.Provider>
}

/** Each reader owns its recovery; unrelated successful polls cannot hide it. */
export function useBackgroundRead(scope: string, retry: () => void) {
  const context = React.useContext(BackgroundReads)
  if (!context) throw new Error("BackgroundReadProvider is required")
  const { update } = context
  const id = React.useId(), key = `${id}:${scope}`
  const failures = React.useRef({ key, count: 0 })
  if (failures.current.key !== key) failures.current = { key, count: 0 }
  const retryNow = React.useRef(retry)
  retryNow.current = retry
  const clear = React.useCallback(() => {
    update(previous => {
      if (!previous.has(key)) return previous
      const next = new Map(previous)
      next.delete(key)
      return next
    })
  }, [key, update])
  const success = React.useCallback(() => {
    failures.current.count = 0
    clear()
  }, [clear])
  React.useEffect(() => () => success(), [success])
  const fail = React.useCallback((reason: unknown, loaded: boolean) => {
    if (!transientReadFailure(reason)) {
      success()
      return false
    }
    failures.current.count = Math.min(backgroundFailureLimit, failures.current.count + 1)
    if (!loaded) {
      clear()
      return false
    }
    update(previous => {
      const next = new Map(previous)
      next.set(key, {
        failures: Math.min(backgroundFailureLimit, (previous.get(key)?.failures ?? 0) + 1),
        retry: () => retryNow.current(),
      })
      return next
    })
    return true
  }, [key, clear, success, update])
  const delay = React.useCallback((base: number) => backgroundRetryDelay(base, failures.current.count), [])
  return React.useMemo(() => ({ success, fail, delay }), [success, fail, delay])
}

/** One non-destructive announcement for all loaded background readers. */
export function BackgroundReadNotice() {
  const { t } = useI18n()
  const context = React.useContext(BackgroundReads)
  const retryHadFocus = React.useRef(false)
  const returnFocus = React.useRef<HTMLElement | null>(null)
  const entries = [...(context?.failures.values() ?? [])]
  const persistent = entries.some(entry => entry.failures >= backgroundFailureLimit)
  React.useLayoutEffect(() => {
    if (!persistent && retryHadFocus.current) {
      retryHadFocus.current = false
      if (document.activeElement === document.body && returnFocus.current?.isConnected) {
        returnFocus.current.focus({ preventScroll: true })
      }
    }
  }, [persistent])
  if (!entries.length) return null
  return <Notice role="status">
    <span style={{ minWidth: 0, overflowWrap: "anywhere" }}>{t(persistent ? "chat.backgroundReadFailed" : "chat.backgroundReconnecting")}</span>
    {persistent && <Button type="button" size="sm" variant="outline"
      onPointerDown={() => {
        const active = document.activeElement
        if (active instanceof HTMLElement && active !== document.body) returnFocus.current = active
      }}
      onFocus={event => {
        retryHadFocus.current = true
        if (event.relatedTarget instanceof HTMLElement) returnFocus.current = event.relatedTarget
      }}
      onBlur={() => { retryHadFocus.current = false }}
      onClick={() => { for (const entry of entries) entry.retry() }}>{t("chat.retry")}</Button>}
  </Notice>
}
