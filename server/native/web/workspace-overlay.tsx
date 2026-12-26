import React, { forwardRef, useEffect, useEffectEvent, useState, useSyncExternalStore } from "react"
import { FolderCode } from "lucide-react"
import { Button, Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui"
import { cn } from "@/lib/utils"
import "./workspace-overlay.css"
import { useI18n } from "./i18n"

// Matches the existing workspace breakpoint: the resource panel covers chat
// below this width. Geometry still comes entirely from the parent grid.
const compactQuery = "(max-width: 1000px)"
const compactSnapshot = () => window.matchMedia(compactQuery).matches
const serverSnapshot = () => false
function subscribeCompact(change: () => void) {
  const query = window.matchMedia(compactQuery)
  query.addEventListener("change", change)
  return () => query.removeEventListener("change", change)
}

type WorkspaceOverlayProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  panelVisible?: boolean
  panelExpanded?: boolean
  children: React.ReactNode
}

/** Wrap the workspace grid; this shared Radix root adds no layout element. */
export function WorkspaceOverlay({
  open, onOpenChange, panelVisible = false, panelExpanded = false, children,
}: WorkspaceOverlayProps) {
  const compact = useSyncExternalStore(subscribeCompact, compactSnapshot, serverSnapshot)
  const covered = panelExpanded || (compact && panelVisible)
  const closeOverlay = useEffectEvent(() => onOpenChange(false))
  const shortcut = useEffectEvent((event: KeyboardEvent) => {
    if (covered || event.defaultPrevented || event.isComposing || event.repeat || event.altKey
      || !(event.metaKey || event.ctrlKey) || event.key !== ".") return
    if (document.querySelector('[data-slot="dialog-content"][data-state="open"]')) return
    event.preventDefault()
    onOpenChange(!open)
  })
  useEffect(() => {
    if (open && covered) closeOverlay()
  }, [open, covered])
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => shortcut(event)
    window.addEventListener("keydown", onKeyDown)
    return () => window.removeEventListener("keydown", onKeyDown)
  }, [])
  return <Dialog modal={false} open={open && !covered} onOpenChange={onOpenChange}>{children}</Dialog>
}

export const WorkspaceOverlayTrigger = DialogTrigger

/** The supplied orbit-key design, backed by the shared accessible Button. */
export const WorkspaceKey = forwardRef<HTMLButtonElement, React.ComponentProps<typeof Button> & { open: boolean; alert?: boolean }>(
  function WorkspaceKey({ open, alert = false, className, ...props }, ref) {
    const { t } = useI18n()
    return <Button {...props} ref={ref} type="button" variant="ghost" size="icon-xs"
      className={cn("workspace-toggle workspace-orbit-key", className)} data-open={open}
      title={t(alert ? "common.workspaceFailedShortcut" : "common.workspaceShortcut")}
      aria-description={alert ? t("common.workspaceFailed") : undefined} aria-keyshortcuts="Meta+. Control+.">
      <FolderCode size={16} aria-hidden="true" />
      {alert && <span className="workspace-orbit-alert" aria-hidden="true" />}
    </Button>
  },
)

type ContentProps = Pick<React.ComponentProps<typeof DialogContent>,
  "children" | "onOpenAutoFocus" | "onCloseAutoFocus" | "onFocusCapture" | "onBlurCapture">

/** Portal into the chat grid so the non-modal dialog reserves its own track. */
export function WorkspaceOverlayContent({ children, ...props }: ContentProps) {
  const { t } = useI18n()
  const [host, setHost] = useState<HTMLDivElement | null>(null)
  return <div ref={setHost} className="workspace-overlay-host">
    {host && <DialogContent
      {...props}
      container={host}
      className="workspace-overlay-content"
      aria-describedby={undefined}
    >
      <DialogTitle className="workspace-overlay-label">{t("common.workspaceResources")}</DialogTitle>
      {children}
    </DialogContent>}
  </div>
}
