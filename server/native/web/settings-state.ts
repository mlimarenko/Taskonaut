import { useCallback, useEffect, useRef, useState } from "react"
import { ApiError, csrfToken } from "./api"
import { localizedError, t, useI18n } from "./i18n"

export type Resource<T> = { data: T | undefined; loading: boolean; error: string; refresh: () => void }
export const errorText = (error: unknown) => error instanceof ApiError && error.status === 404
  ? t("settings.endpointUnavailable")
  : localizedError(error)

export async function readResource<T>(signal: AbortSignal, read: () => Promise<T>): Promise<T> {
  signal.throwIfAborted()
  try {
    return await read()
  } catch (error) {
    const transient = error instanceof ApiError
      ? error.kind === "network" || error.status >= 500 || error.status === 429
      : error instanceof TypeError
    if (!transient) throw error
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
  const loader = useRef(load)
  loader.current = load
  const [revision, setRevision] = useState(0)
  const [state, setState] = useState<{ path: string | null; data?: T; loading: boolean; error: unknown }>({ path, loading: Boolean(path), error: null })
  useEffect(() => {
    if (!path) { setState({ path, loading: false, error: "" }); return }
    const controller = new AbortController()
    setState(previous => ({ path, data: previous.path === path ? previous.data : undefined, loading: true, error: "" }))
    const { signal } = controller
    void readResource(signal, () => loader.current(signal)).then(
      data => { if (!signal.aborted) setState({ path, data, loading: false, error: "" }) },
      error => { if (!signal.aborted) setState({ path, loading: false, error }) },
    )
    return () => controller.abort()
  }, [path, revision])
  const refresh = useCallback(() => {
    setState(previous => ({ ...previous, loading: true, error: "" }))
    setRevision(value => value + 1)
  }, [])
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
      if (alive.current && csrfToken() === requestAuth) setError(error)
    }
    finally { pending.current = false; if (alive.current && csrfToken() === requestAuth) setBusy(false) }
  }
  const reset = () => setError(null)
  return { busy, error: error ? errorText(error) : "", reason: error, run, reset }
}
