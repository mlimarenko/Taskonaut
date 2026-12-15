import React from "react"
import { Checkbox } from "@/components/ui"

export function GraphVisibilityFields({ internal, retired, disabled, internalLabel, retiredLabel, onChange }: {
  internal: boolean; retired: boolean; disabled: boolean; internalLabel: string; retiredLabel: string
  onChange: (field: "internal" | "retired", value: boolean) => void
}) {
  return <>
    <label className="agent-graph-check"><Checkbox checked={internal} disabled={disabled} onChange={event => onChange("internal", event.target.checked)} />{internalLabel}</label>
    {retired && <label className="agent-graph-check"><Checkbox checked disabled={disabled} onChange={event => onChange("retired", event.target.checked)} />{retiredLabel}</label>}
  </>
}
