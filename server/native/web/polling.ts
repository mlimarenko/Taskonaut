import { ApiError } from "./api"

/** One cancellable read at a time; hidden tabs resume with a fresh read. */
export function pollVisible(
  read: (signal: AbortSignal) => Promise<unknown>,
  delay: () => number,
  onError: (reason: unknown) => void | false,
  resumeEvent?: string,
) {
  let stopped = false, paused = false, generation = 0
  let timer: ReturnType<typeof setTimeout> | undefined
  let controller: AbortController | undefined
  const cancel = () => { generation++; clearTimeout(timer); controller?.abort() }
  const poll = async () => {
    if (stopped || paused || document.hidden) return
    const version = ++generation, request = new AbortController()
    controller = request
    try { await read(request.signal) }
    catch (reason) { if (!request.signal.aborted && version === generation) paused = onError(reason) === false }
    if (!stopped && !paused && !document.hidden && version === generation) timer = setTimeout(poll, delay())
  }
  const visibility = () => { cancel(); if (!document.hidden) void poll() }
  const resume = () => {
    if (!paused || stopped) return
    paused = false
    if (!document.hidden) timer = setTimeout(poll, delay())
  }
  document.addEventListener("visibilitychange", visibility)
  if (resumeEvent) window.addEventListener(resumeEvent, resume)
  void poll()
  return () => { stopped = true; cancel(); document.removeEventListener("visibilitychange", visibility); if (resumeEvent) window.removeEventListener(resumeEvent, resume) }
}

export function pollPullRequestStatuses(read: (signal: AbortSignal) => Promise<unknown>, clear: () => void) {
  return pollVisible(read, () => 20000, reason => {
    clear()
    if (reason instanceof ApiError && (reason.status === 401 || reason.status === 403)) {
      if (reason.sessionRefreshed) return
      return false
    }
  }, "taskonaut:credential-rotated")
}

export const activeSession = (status?: string) =>
  Boolean(status && ["queued", "starting", "running", "saving", "stopping"].includes(status))
