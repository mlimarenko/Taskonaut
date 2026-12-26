import * as React from "react"
import { Dialog as DialogPrimitive } from "radix-ui"
import { X } from "lucide-react"
import { Button } from "@/components/ui"
import "./navigation-drawer.css"
import { useI18n } from "./i18n"

export const compactWorkspaceNavigation = "(max-width: 600px)"
const contentId = "session-sidebar"

type DrawerContextValue = { compact: boolean; expanded: boolean }
const DrawerContext = React.createContext<DrawerContextValue | null>(null)

function useDrawer(component: string) {
  const value = React.useContext(DrawerContext)
  if (!value) throw new Error(`${component} must be rendered inside NavigationDrawer.`)
  return value
}

function subscribeCompact(onChange: () => void) {
  const query = window.matchMedia(compactWorkspaceNavigation)
  query.addEventListener("change", onChange)
  return () => query.removeEventListener("change", onChange)
}

type NavigationDrawerProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  children: React.ReactNode
}

export function NavigationDrawer({ open, onOpenChange, children }: NavigationDrawerProps) {
  const compact = React.useSyncExternalStore(subscribeCompact, () => window.matchMedia(compactWorkspaceNavigation).matches, () => false)
  React.useLayoutEffect(() => {
    if (!compact && open) onOpenChange(false)
  }, [compact, open, onOpenChange])
  const expanded = compact && open
  const value = React.useMemo(() => ({ compact, expanded }), [compact, expanded])
  return <DialogPrimitive.Root open={expanded} onOpenChange={onOpenChange}>
    <DrawerContext.Provider value={value}>{children}</DrawerContext.Provider>
  </DialogPrimitive.Root>
}

export function NavigationDrawerTrigger({ children }: { children: React.ReactElement }) {
  const { expanded } = useDrawer("NavigationDrawerTrigger")
  return <DialogPrimitive.Trigger asChild aria-controls={expanded ? contentId : undefined}>{children}</DialogPrimitive.Trigger>
}

export function NavigationDrawerContent({ label, children }: { label: string; children: React.ReactNode }) {
  const { t } = useI18n()
  const { compact } = useDrawer("NavigationDrawerContent")
  if (!compact) return <aside id={contentId} className="sidebar" aria-label={label}>{children}</aside>
  return <DialogPrimitive.Portal>
    <DialogPrimitive.Overlay className="navigation-drawer-overlay" />
    <DialogPrimitive.Content asChild aria-describedby={undefined} data-slot="navigation-drawer-content">
      <aside id={contentId} className="navigation-drawer sidebar" tabIndex={-1}>
        <DialogPrimitive.Title className="visually-hidden">{label}</DialogPrimitive.Title>
        <DialogPrimitive.Close asChild>
          <Button type="button" variant="outline" size="icon" className="navigation-drawer-close" aria-label={t("common.closeNavigation")}><X aria-hidden="true" /></Button>
        </DialogPrimitive.Close>
        {children}
      </aside>
    </DialogPrimitive.Content>
  </DialogPrimitive.Portal>
}
