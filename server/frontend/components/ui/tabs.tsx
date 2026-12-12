import * as React from "react"
import { Tabs as TabsPrimitive } from "radix-ui"
import { cn } from "@/lib/utils"

type TabsProps = Omit<React.ComponentPropsWithoutRef<typeof TabsPrimitive.Root>, "orientation">

const Tabs = React.forwardRef<HTMLDivElement, TabsProps>(({ className, ...props }, ref) => (
  <TabsPrimitive.Root
    {...props}
    ref={ref}
    orientation="horizontal"
    data-slot="tabs"
    className={cn("ta-tabs flex min-w-0 flex-col", className)}
  />
))
Tabs.displayName = "Tabs"

function revealTab(viewport: HTMLElement, tab: HTMLElement) {
  const bounds = viewport.getBoundingClientRect()
  const item = tab.getBoundingClientRect()
  if (item.left < bounds.left) {
    viewport.scrollBy({ left: item.left - bounds.left, behavior: "instant" })
  } else if (item.right > bounds.right) {
    viewport.scrollBy({ left: item.right - bounds.right, behavior: "instant" })
  }
}

const TabsList = React.forwardRef<
  React.ComponentRef<typeof TabsPrimitive.List>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.List>
>(({ className, ...props }, ref) => {
  const stripRef = React.useRef<HTMLDivElement>(null)
  const viewportRef = React.useRef<HTMLDivElement>(null)

  React.useEffect(() => {
    const strip = stripRef.current
    const viewport = viewportRef.current
    const list = viewport?.firstElementChild
    if (!strip || !viewport || !list) return
    const updateEdges = () => {
      const position = Math.abs(viewport.scrollLeft)
      const end = viewport.scrollWidth - viewport.clientWidth
      strip.toggleAttribute("data-overflow-start", position > 1)
      strip.toggleAttribute("data-overflow-end", position < end - 1)
    }
    const revealCurrent = () => {
      const focused = viewport.ownerDocument.activeElement?.closest('[role="tab"]')
      const current =
        focused && list.contains(focused)
          ? focused
          : list.querySelector('[role="tab"][aria-selected="true"]')
      if (current) revealTab(viewport, current as HTMLElement)
      updateEdges()
    }
    revealCurrent()
    const resize = new ResizeObserver(revealCurrent)
    resize.observe(viewport)
    resize.observe(list)
    const selection = new MutationObserver(revealCurrent)
    selection.observe(list, { subtree: true, childList: true, attributeFilter: ["data-state"] })
    viewport.addEventListener("scroll", updateEdges, { passive: true })
    return () => {
      resize.disconnect()
      selection.disconnect()
      viewport.removeEventListener("scroll", updateEdges)
    }
  }, [])

  return (
    <div ref={stripRef} data-slot="tabs-strip" className="ta-tabs__strip relative min-w-0">
      <div
        ref={viewportRef}
        data-slot="tabs-viewport"
        className="ta-tabs__viewport overflow-x-auto overscroll-x-contain"
        onFocusCapture={(event) => {
          const tab = (event.target as HTMLElement).closest('[role="tab"]')
          if (tab && event.currentTarget.contains(tab)) revealTab(event.currentTarget, tab as HTMLElement)
        }}
      >
        <TabsPrimitive.List
          {...props}
          ref={ref}
          data-slot="tabs-list"
          className={cn(
            "ta-tabs__list inline-flex w-max min-w-full items-center gap-1 p-1",
            className
          )}
        />
      </div>
    </div>
  )
})
TabsList.displayName = "TabsList"

/** Keep a trigger and its sibling action together when the strip scrolls. */
const TabsItem = React.forwardRef<HTMLDivElement, React.ComponentPropsWithoutRef<"div">>(
  ({ className, ...props }, ref) => (
    <div
      ref={ref}
      data-slot="tabs-item"
      className={cn("ta-tabs__item inline-flex min-w-0 items-center", className)}
      {...props}
    />
  )
)
TabsItem.displayName = "TabsItem"

const TabsTrigger = React.forwardRef<
  React.ComponentRef<typeof TabsPrimitive.Trigger>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.Trigger>
>(({ className, ...props }, ref) => (
  <TabsPrimitive.Trigger
    {...props}
    ref={ref}
    data-slot="tabs-trigger"
    className={cn(
      "ta-tabs__trigger relative inline-flex min-h-9 flex-none items-center justify-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium whitespace-nowrap text-muted-foreground outline-none transition-colors hover:bg-accent hover:text-foreground focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:pointer-events-none disabled:opacity-50 data-[state=active]:bg-background data-[state=active]:text-foreground data-[state=active]:shadow-sm",
      className
    )}
  />
))
TabsTrigger.displayName = "TabsTrigger"

const TabsContent = React.forwardRef<
  React.ComponentRef<typeof TabsPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof TabsPrimitive.Content>
>(({ className, ...props }, ref) => (
  <TabsPrimitive.Content
    {...props}
    ref={ref}
    data-slot="tabs-content"
    className={cn("ta-tabs__content min-w-0 flex-1 outline-none", className)}
  />
))
TabsContent.displayName = "TabsContent"

export { Tabs, TabsContent, TabsItem, TabsList, TabsTrigger }
export type { TabsProps }
