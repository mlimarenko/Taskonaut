import * as React from "react"
import { Dialog as DialogPrimitive } from "radix-ui"
import { X } from "lucide-react"
import { Button } from "@piping-space/ui"
import { cn } from "@/lib/utils"
import "./navigation-drawer.css"
import { useI18n } from "./i18n"

type DrawerContextValue = { compact: boolean; contentId: string; expanded: boolean }

const DrawerContext = React.createContext<DrawerContextValue | null>(null)

function useDrawer(component: string) {
  const value = React.useContext(DrawerContext)
  if (!value) throw new Error(`${component} must be rendered inside NavigationDrawer.`)
  return value
}

// The compact breakpoint is the same one that owns the existing navigation
// geometry. Below it the drawer replaces the persistent rail; above it the
// rail stays mounted exactly as before.
function useCompact(breakpoint: string) {
  const subscribe = React.useCallback((onChange: () => void) => {
    const query = window.matchMedia(breakpoint)
    query.addEventListener("change", onChange)
    return () => query.removeEventListener("change", onChange)
  }, [breakpoint])
  return React.useSyncExternalStore(subscribe, () => window.matchMedia(breakpoint).matches, () => false)
}

type NavigationDrawerProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  breakpoint: string
  contentId: string
  modal?: boolean
  children: React.ReactNode
}

/**
 * Shared mobile navigation behavior for the workspace and Settings.
 *
 * Compact layouts render the navigation inside the shared Radix Dialog, so
 * opening moves focus into the drawer, Escape closes it, and closing returns
 * focus to the trigger. Modal drawers trap focus and hide the covered page;
 * a nonmodal drawer (an in-flow Settings disclosure) keeps the page usable.
 * Above the breakpoint the same children render as the persistent rail.
 */
export function NavigationDrawer({ open, onOpenChange, breakpoint, contentId, modal = true, children }: NavigationDrawerProps) {
  const compact = useCompact(breakpoint)
  const expanded = compact && open
  const value = React.useMemo(() => ({ compact, contentId, expanded }), [compact, contentId, expanded])
  return <DialogPrimitive.Root open={expanded} onOpenChange={onOpenChange} modal={modal}>
    <DrawerContext.Provider value={value}>{children}</DrawerContext.Provider>
  </DialogPrimitive.Root>
}

export function NavigationDrawerTrigger({ children }: { children: React.ReactElement }) {
  const { contentId, expanded } = useDrawer("NavigationDrawerTrigger")
  return <DialogPrimitive.Trigger asChild aria-controls={expanded ? contentId : undefined}>{children}</DialogPrimitive.Trigger>
}

type NavigationDrawerContentProps = {
  as?: "aside" | "nav" | "div"
  className?: string
  label: string
  closeLabel?: string
  showClose?: boolean
  elementProps?: React.HTMLAttributes<HTMLElement>
  children: React.ReactNode
}

/**
 * Renders the navigation as the persistent element above the breakpoint and as
 * the dialog content below it. The close control is only used by the modal
 * workspace drawer; it occupies the existing floating toggle position so the
 * overlay keeps its current geometry.
 */
export function NavigationDrawerContent({
  as = "div", className, label, closeLabel, showClose = false, elementProps, children,
}: NavigationDrawerContentProps) {
  const { t } = useI18n()
  const { compact, contentId } = useDrawer("NavigationDrawerContent")
  const Element: React.ElementType = as
  if (!compact) return <Element id={contentId} className={className} {...elementProps}>{children}</Element>
  return <DialogPrimitive.Content asChild aria-describedby={undefined} data-slot="navigation-drawer-content">
    <Element id={contentId} className={cn("navigation-drawer", className)} tabIndex={-1} {...elementProps}>
      <DialogPrimitive.Title className="visually-hidden">{label}</DialogPrimitive.Title>
      {showClose && <DialogPrimitive.Close asChild>
        <Button type="button" variant="outline" size="icon-xs" className="navigation-drawer-close" aria-label={closeLabel ?? t("common.closeNavigation")}><X aria-hidden="true" /></Button>
      </DialogPrimitive.Close>}
      {children}
    </Element>
  </DialogPrimitive.Content>
}
