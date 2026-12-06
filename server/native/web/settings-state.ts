import { useCallback, useEffect, useRef, useState } from "react"
import { ApiError, csrfToken } from "./api"
import { localizedError, t, useI18n } from "./i18n"

export type Resource<T> = { data: T | undefined; loading: boolean; error: string; refresh: () => void }
export const errorText = (error: unknown) => error instanceof ApiError && error.status === 404
  ? t("settings.endpointUnavailable")
  : localizedError(error)

export function useResource<T>(path: string | null, load: (signal: AbortSignal) => Promise<T>): Resource<T> {
  useI18n()
  const loader = useRef(load)
  loader.current = load
  const [revision, setRevision] = useState(0)
  const [state, setState] = useState<{ path: string | null; data?: T; loading: boolean; error: unknown }>({ path, loading: Boolean(path), error: null })
  useEffect(() => {
    if (!path) { setState({ path, loading: false, error: "" }); return }
    const controller = new AbortController()
    setState(previous => ({ path, data: previous.path === path ? previous.data : undefined, loading: true, error: "" }))
    void loader.current(controller.signal).then(
      data => { if (!controller.signal.aborted) setState({ path, data, loading: false, error: "" }) },
      error => { if (!controller.signal.aborted) setState({ path, loading: false, error }) },
    )
    return () => controller.abort()
  }, [path, revision])
  const refresh = useCallback(() => setRevision(value => value + 1), [])
  return { data: state.path === path ? state.data : undefined, loading: state.path !== path || state.loading, error: state.path === path && state.error ? errorText(state.error) : "", refresh }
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
      if (alive.current && csrfToken() === requestAuth) {
        setError(error)
        if (error instanceof ApiError && error.status === 403) window.dispatchEvent(new Event("taskonaut:access-changed"))
      }
    }
    finally { pending.current = false; if (alive.current && csrfToken() === requestAuth) setBusy(false) }
  }
  const reset = () => setError(null)
  return { busy, error: error ? errorText(error) : "", reason: error, run, reset }
}
