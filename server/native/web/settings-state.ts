import { useCallback, useEffect, useEffectEvent, useRef, useState } from "react"
import { ApiError, csrfToken } from "./api"
import { useBackgroundRead } from "./background-read-state"
import { localizedError, t, useI18n } from "./i18n"
import { transientReadFailure } from "./polling"

export type Resource<T> = { data: T | undefined; loading: boolean; error: string; reason: unknown; refresh: () => void }
export const errorText = (error: unknown) => error instanceof ApiError && error.status === 404
  ? t("settings.endpointUnavailable")
  : localizedError(error)

/** Base cadence for a failed settings read while the automatic reconnect owner retries. */
const readRecoveryBase = 1_000

/** One targeted retry for per-connection tool catalogs without repeating a successful read. */
export async function readResource<T>(signal: AbortSignal, read: () => Promise<T>): Promise<T> {
  signal.throwIfAborted()
  try {
    return await read()
  } catch (error) {
    if (!transientReadFailure(error)) throw error
    signal.throwIfAborted()
    await new Promise<void>((resolve, reject) => {
      const cancel = () => { clearTimeout(timer); reject(signal.reason) }
      const timer = setTimeout(() => {
        signal.removeEventListener("abort", cancel)
        resolve()
      }, 400)
      signal.addEventListener("abort", cancel, { once: true })
    })
    signal.throwIfAborted()
    return read()
  }
}

export function useResource<T>(path: string | null, load: (signal: AbortSignal) => Promise<T>): Resource<T> {
  useI18n()
  const loadNow = useEffectEvent(load)
  const [revision, setRevision] = useState(0)
  const retry = useCallback(() => setRevision(value => value + 1), [])
  const recovery = useBackgroundRead(path ?? "", retry)
  const loaded = useRef<string | null>(null)
  const [state, setState] = useState<{ path: string | null; data?: T; loading: boolean; error: unknown }>({ path, loading: Boolean(path), error: null })
  useEffect(() => {
    if (!path) {
      loaded.current = null
      recovery.success()
      setState({ path, loading: false, error: "" })
      return
    }
    if (loaded.current !== path) loaded.current = null
    const controller = new AbortController()
    let timer: number | undefined
    setState(previous => ({ path, data: previous.path === path ? previous.data : undefined, loading: true, error: "" }))
    void loadNow(controller.signal).then(
      data => {
        if (controller.signal.aborted) return
        loaded.current = path
        recovery.success()
        setState({ path, data, loading: false, error: "" })
      },
      error => {
        if (controller.signal.aborted) return
        if (!transientReadFailure(error)) {
          loaded.current = null
          recovery.success()
          setState({ path, loading: false, error })
          return
        }
        const preserve = recovery.fail(error, loaded.current === path)
        if (preserve) setState(previous => previous.path === path ? { ...previous, loading: false, error: "" } : previous)
        else setState({ path, loading: false, error })
        timer = window.setTimeout(retry, recovery.delay(readRecoveryBase))
      },
    )
    return () => { controller.abort(); if (timer !== undefined) window.clearTimeout(timer) }
  }, [path, revision, recovery, retry])
  const refresh = useCallback(() => {
    setState(previous => ({ ...previous, loading: true, error: "" }))
    setRevision(value => value + 1)
  }, [])
  return { data: state.path === path ? state.data : undefined, loading: state.path !== path || state.loading, error: state.path === path && state.error ? errorText(state.error) : "", reason: state.path === path && state.error !== null && state.error !== "" ? state.error : null, refresh }
}

export function useMutation() {
  useI18n()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const alive = useRef(true)
  const pending = useRef(false)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const run = async (action: () => Promise<unknown>, done: () => void) => {
    if (pending.current) return
    const requestAuth = csrfToken()
    pending.current = true; setBusy(true); setError("")
    try { await action(); if (alive.current && csrfToken() === requestAuth) done() }
    catch (error) {
      if (alive.current && csrfToken() === requestAuth) setError(error)
    }
    finally { pending.current = false; if (alive.current && csrfToken() === requestAuth) setBusy(false) }
  }
  const reset = () => setError(null)
  return { busy, error: error ? errorText(error) : "", reason: error, run, reset }
}
