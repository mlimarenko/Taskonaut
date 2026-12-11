import React, { useEffect, useId, useRef, useState } from "react"
import { Label } from "@/components/ui/label"
import { Input } from "@piping-space/ui"
import { parseGraphInteger } from "./agent-graph-fields-model"
import { usePendingField, type PendingChange } from "./agent-graph-pending-fields"

/**
 * The one integer editor for graph numeric inputs. The local text stays
 * authoritative while the operator types: an empty or malformed draft never
 * becomes a number, and the last committed value is never written back over
 * the cleared text. Such a draft stays pending so save and validate stop.
 */
export function GraphNumberField({ id: givenId, label, value, onChange, min = 1, max, hint, report }: {
  id?: string; label: string; value: number; onChange: (value: number) => void
  min?: number; max: number; hint?: string; report: PendingChange
}) {
  const generatedId = useId()
  const id = givenId ?? generatedId
  const [text, setText] = useState(() => String(value))
  const [invalid, setInvalid] = useState(false)
  const focused = useRef(false)
  const reportedValue = useRef(value)
  const setPending = usePendingField(report, id)
  useEffect(() => {
    if (focused.current || value === reportedValue.current) return
    reportedValue.current = value
    setText(String(value))
    setInvalid(false)
    setPending(false)
  }, [value, setPending])
  const change = (next: string) => {
    setText(next)
    const parsed = parseGraphInteger(next, min, max)
    setInvalid(parsed.value === null && next !== "")
    setPending(parsed.value === null)
    if (parsed.value !== null) {
      reportedValue.current = parsed.value
      onChange(parsed.value)
    }
  }
  return <div className="ns-field"><Label htmlFor={id}><span>{label}<span className="ns-required" aria-hidden="true"> *</span></span></Label>
    <Input id={id} type="number" required min={min} max={max} step={1} value={text} aria-invalid={invalid || undefined}
      onFocus={() => { focused.current = true }}
      onBlur={() => {
        focused.current = false
        const parsed = parseGraphInteger(text, min, max)
        if (parsed.value !== null) setText(String(parsed.value))
      }}
      onChange={event => change(event.target.value)} />
    {hint && <p className="ns-muted">{hint}</p>}
  </div>
}
