import React, { useId } from "react"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"

export function Choice({ id: givenId, label, value, options, onChange, disabled = false, hint }: {
  id?: string
  label: string
  value: string
  options: readonly { value: string; label: string }[]
  onChange: (value: string) => void
  disabled?: boolean
  hint?: string
}) {
  const generatedId = useId()
  const id = givenId ?? generatedId
  return <div className="ns-field">
    <Label htmlFor={id}>{label}</Label>
    <Select value={value} onValueChange={onChange} disabled={disabled}>
      <SelectTrigger id={id} aria-describedby={hint ? `${id}-hint` : undefined}><SelectValue placeholder={label} /></SelectTrigger>
      <SelectContent>
        {!options.some(option => option.value === value) && value && <SelectItem value={value}>{value}</SelectItem>}
        {options.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}
      </SelectContent>
    </Select>
    {hint && <p id={`${id}-hint`} className="ns-muted">{hint}</p>}
  </div>
}
