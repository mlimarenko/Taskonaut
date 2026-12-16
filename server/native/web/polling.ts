import { ApiError } from "./api"

/** Only temporary reader failures may retain an already-authorized snapshot. */
export const transientReadFailure = (reason: unknown) =>
  reason instanceof ApiError && ![401, 403, 404].includes(reason.status)
    && (reason.kind === "network" || reason.status === 429 || reason.status >= 500)

/** Consecutive background failures are counted up to this bound. */
export const backgroundFailureLimit = 3

/** Bounded retry delay for a reader that keeps failing in the background. */
export const backgroundRetryDelay = (base: number, failures: number) =>
  Math.min(base * 2 ** Math.min(Math.max(failures, 0), backgroundFailureLimit), Math.max(base, 60_000))

/** Only readers with an explicit background condition can run in a hidden tab. */
export function pollVisible(
  read: (signal: AbortSignal) => Promise<unknown>,
  delay: () => number,
  onError: (reason: unknown) => void | false,
  { resumeEvent, whileHidden }: { resumeEvent?: string; whileHidden?: () => boolean } = {},
) {
  let stopped = false, paused = false, generation = 0
  let timer: ReturnType<typeof setTimeout> | undefined
  let controller: AbortController | undefined
  const allowed = () => !stopped && !paused && (!document.hidden || whileHidden?.())
  const cancel = () => { generation++; clearTimeout(timer); controller?.abort() }
  const poll = async () => {
    if (!allowed()) return
    const version = ++generation, request = new AbortController()
    controller = request
    try { await read(request.signal) }
    catch (reason) { if (!request.signal.aborted && version === generation) paused = onError(reason) === false }
    if (version === generation && allowed()) timer = setTimeout(poll, delay())
  }
  const visibility = () => { cancel(); void poll() }
  const resume = () => {
    if (!paused || stopped) return
    paused = false
    if (allowed()) timer = setTimeout(poll, delay())
  }
  document.addEventListener("visibilitychange", visibility)
  if (resumeEvent) window.addEventListener(resumeEvent, resume)
  void poll()
  return () => { stopped = true; cancel(); document.removeEventListener("visibilitychange", visibility); if (resumeEvent) window.removeEventListener(resumeEvent, resume) }
}

export function pollPullRequestStatuses(
  read: (signal: AbortSignal) => Promise<unknown>,
  clear: () => void,
  { delay = (base: number) => base, onError }: {
    delay?: (base: number) => number
    onError?: (reason: unknown) => void
  } = {},
) {
  return pollVisible(read, () => delay(20000), reason => {
    if (transientReadFailure(reason)) {
      onError?.(reason)
      return
    }
    clear()
    onError?.(reason)
    if (reason instanceof ApiError && (reason.status === 401 || reason.status === 403)) {
      if (reason.sessionRefreshed) return
      return false
    }
  }, { resumeEvent: "taskonaut:credential-rotated" })
}

export const activeSession = (status?: string) =>
  Boolean(status && ["queued", "starting", "running", "saving", "stopping"].includes(status))
