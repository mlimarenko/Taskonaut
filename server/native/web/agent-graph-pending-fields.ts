import { useCallback, useEffect, useId, useRef, useState } from "react"
import { updatePendingFields } from "./agent-graph-fields-model"

/** Reports one unfinished draft control so the editor can block a write. */
export type PendingChange = (key: string, fieldId: string, pending: boolean) => void

/**
 * Aggregates the unfinished controls owned by one editor scope and names the
 * last one the operator still has to finish. Unmounting a scope clears its
 * reports so a removed control cannot keep save disabled.
 */
export function usePendingFieldReport(onPendingChange?: (pending: boolean, fieldId: string | null) => void) {
  const fields = useRef<ReadonlyMap<string, string>>(new Map())
  const callback = useRef(onPendingChange)
  callback.current = onPendingChange
  const reported = useRef<string | null | undefined>(undefined)
  const [pending, setPending] = useState(false)
  const report = useCallback<PendingChange>((key, fieldId, value) => {
    fields.current = updatePendingFields(fields.current, key, fieldId, value)
    const remaining = [...fields.current.values()]
    const last = remaining.at(-1) ?? null
    if (reported.current === last) return
    reported.current = last
    setPending(remaining.length > 0)
    callback.current?.(remaining.length > 0, last)
  }, [])
  useEffect(() => () => { if (fields.current.size) callback.current?.(false, null) }, [])
  return { pending, report }
}

/** One pending key per mounted field; its cleanup releases the report. */
export function usePendingField(report: PendingChange, fieldId: string) {
  const id = useId()
  useEffect(() => () => report(id, fieldId, false), [id, fieldId, report])
  return useCallback((pending: boolean) => report(id, fieldId, pending), [id, fieldId, report])
}
