import React, { useState } from "react"
import { Redo2, Undo2 } from "lucide-react"
import { Button } from "@/components/ui"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { useI18n } from "./i18n"
import { replayGraphEdit, type GraphEdit } from "./agent-graph-editor-state"

const editKeys = {
  add: "editor.historyAdd", remove: "editor.historyRemove",
  connect: "editor.historyConnect", duplicate: "editor.historyDuplicate", transition: "editor.historyTransition",
} as const

export function useGraphHistory(definition: GraphEdit["before"], disabled: boolean,
  apply: (next: GraphEdit["after"], selection: string | null, reveal: boolean) => void) {
  const { t } = useI18n()
  const [past, setPast] = useState<GraphEdit[]>([])
  const [future, setFuture] = useState<GraphEdit[]>([])
  const [error, setError] = useState<string | null>(null)
  const [removed, setRemoved] = useState<string | null>(null)

  function reset() {
    setPast([])
    setFuture([])
    setRemoved(null)
    setError(null)
  }

  function record(edit: Omit<GraphEdit, "before">) {
    setPast([...past, { ...edit, before: definition }].slice(-50))
    setFuture([])
    setError(null)
    setRemoved(edit.kind === "remove" ? edit.label : null)
    apply(edit.after, edit.kind === "transition" ? null : edit.afterSelection, false)
  }

  function replay(direction: "undo" | "redo", reveal = false) {
    const undo = direction === "undo"
    const edit = (undo ? past : future).at(-1)
    if (!edit || disabled) return
    const next = replayGraphEdit(definition, edit, direction)
    if (!next) { setError(t("editor.historyConflict")); return }
    setError(null)
    setPast(undo ? past.slice(0, -1) : [...past, edit])
    setFuture(undo ? [...future, edit] : future.slice(0, -1))
    setRemoved(!undo && edit.kind === "remove" ? edit.label : null)
    apply(next, undo ? edit.beforeSelection : edit.afterSelection, reveal)
  }

  function onKeyDown(event: React.KeyboardEvent) {
    if (disabled || event.defaultPrevented || event.altKey || !(event.ctrlKey || event.metaKey)) return
    if (!(event.target instanceof HTMLElement) || event.target.closest("input, textarea, select, [contenteditable], [role=dialog], [data-connecting]")) return
    if (event.code !== "KeyZ" && event.code !== "KeyY") return
    event.preventDefault()
    replay(event.shiftKey || event.code === "KeyY" ? "redo" : "undo")
  }

  const controls = <div className="agent-graph-history" role="group" aria-label={t("editor.history")}>
    {(["undo", "redo"] as const).map(direction => {
      const undo = direction === "undo"
      const edit = (undo ? past : future).at(-1)
      const action = t(undo ? "editor.undoRemoveNode" : "editor.redo")
      const label = edit ? `${action}: ${t(editKeys[edit.kind], { name: edit.label })}` : action
      const Icon = undo ? Undo2 : Redo2
      return <Tooltip key={direction}>
        <TooltipTrigger asChild>
          <Button type="button" size="icon-sm" variant="ghost" aria-label={label} data-graph-history={direction}
            aria-keyshortcuts={undo ? "Control+z Meta+z" : "Control+Shift+z Meta+Shift+z Control+y"}
            disabled={disabled || !edit} onClick={() => replay(direction)}>
            <Icon aria-hidden="true" />
          </Button>
        </TooltipTrigger>
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
    })}
  </div>
  return { controls, onKeyDown, record, reset, replay, error, setError, removed, dismiss: () => setRemoved(null) }
}
