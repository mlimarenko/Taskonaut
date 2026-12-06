import React from "react"
import { Button, Checkbox } from "@piping-space/ui"
import { Trash2, Upload } from "lucide-react"

export function requestPublication(revision: number | undefined, publish: () => void, confirm: () => void) {
  if (revision === undefined) publish()
  else confirm()
}

export function GraphVisibilityFields({ internal, retired, disabled, internalLabel, retiredLabel, onChange }: {
  internal: boolean; retired: boolean; disabled: boolean; internalLabel: string; retiredLabel: string
  onChange: (field: "internal" | "retired", value: boolean) => void
}) {
  return <>
    <label className="agent-graph-check"><Checkbox checked={internal} disabled={disabled} onChange={event => onChange("internal", event.target.checked)} />{internalLabel}</label>
    <label className="agent-graph-check"><Checkbox checked={retired} disabled={disabled} onChange={event => onChange("retired", event.target.checked)} />{retiredLabel}</label>
  </>
}

export function GraphLifecycleActions({ disabledPublish, disabledRetire, publishTitle, publishLabel, retireLabel, onPublish, onRetire }: {
  disabledPublish: boolean; disabledRetire: boolean; publishTitle: string; publishLabel: string; retireLabel: string
  onPublish: () => void; onRetire: () => void
}) {
  return <>
    <Button type="button" size="sm" className="agent-graph-publish" title={publishTitle} aria-label={publishLabel} disabled={disabledPublish} onClick={onPublish}>
      <Upload /><span>{publishLabel}</span>
    </Button>
    <Button type="button" variant="outline" size="sm" disabled={disabledRetire} onClick={onRetire}>
      <Trash2 /><span>{retireLabel}</span>
    </Button>
  </>
}
