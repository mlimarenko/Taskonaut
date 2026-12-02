import { useEffect, useMemo, useReducer } from "react"
import { updateSession } from "./generated/api"
import { SessionUpdates } from "./session-updates"

export function useSessionUpdates(scope: string) {
  const [, changed] = useReducer(value => value + 1, 0)
  const updates = useMemo(() => new SessionUpdates(
    (id, patch, signal) => updateSession({ path: { session_id: id }, body: patch, signal }), changed,
  ), [scope])
  useEffect(() => {
    const clear = () => updates.clear()
    window.addEventListener("taskonaut:access-changed", clear)
    window.addEventListener("taskonaut:signed-out", clear)
    return () => {
      window.removeEventListener("taskonaut:access-changed", clear)
      window.removeEventListener("taskonaut:signed-out", clear)
      updates.clear()
    }
  }, [updates])
  return updates
}
