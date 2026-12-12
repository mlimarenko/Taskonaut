import * as React from "react"
import { Popover as PopoverPrimitive } from "radix-ui"
import { cn } from "@/lib/utils"

export interface PopoverOverlayController {
  registerNestedDialog: () => () => void
}

export const PopoverOverlayContext = React.createContext<PopoverOverlayController | null>(null)

const Popover = PopoverPrimitive.Root
const PopoverTrigger = PopoverPrimitive.Trigger
const PopoverAnchor = PopoverPrimitive.Anchor
const PopoverClose = PopoverPrimitive.Close

const PopoverContent = React.forwardRef<
  React.ComponentRef<typeof PopoverPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof PopoverPrimitive.Content>
>(
  (
    {
      children,
      className,
      sideOffset = 6,
      collisionPadding = 8,
      onEscapeKeyDown,
      onInteractOutside,
      onPointerDownOutside,
      ...props
    },
    ref
  ) => {
    const nestedDialogs = React.useRef(0)
    const controller = React.useMemo<PopoverOverlayController>(
      () => ({
        registerNestedDialog() {
          nestedDialogs.current += 1
          return () => {
            nestedDialogs.current = Math.max(0, nestedDialogs.current - 1)
          }
        },
      }),
      []
    )
    return (
      <PopoverPrimitive.Portal>
        <PopoverPrimitive.Content
          {...props}
          ref={ref}
          sideOffset={sideOffset}
          collisionPadding={collisionPadding}
          data-slot="popover-content"
          className={cn(
            "ta-popover-content z-50 max-h-(--radix-popover-content-available-height) max-w-[min(calc(100vw-1rem),var(--radix-popover-content-available-width,100vw))] overflow-auto rounded-xl border bg-popover p-3 text-sm text-popover-foreground shadow-lg outline-none motion-safe:animate-in motion-safe:fade-in-0 motion-safe:zoom-in-95",
            className
          )}
          onEscapeKeyDown={(event) => {
            if (nestedDialogs.current > 0) {
              event.preventDefault()
              return
            }
            onEscapeKeyDown?.(event)
          }}
          onPointerDownOutside={(event) => {
            if (nestedDialogs.current > 0) {
              event.preventDefault()
              return
            }
            onPointerDownOutside?.(event)
          }}
          onInteractOutside={(event) => {
            if (nestedDialogs.current > 0) {
              event.preventDefault()
              return
            }
            onInteractOutside?.(event)
          }}
        >
          <PopoverOverlayContext.Provider value={controller}>{children}</PopoverOverlayContext.Provider>
        </PopoverPrimitive.Content>
      </PopoverPrimitive.Portal>
    )
  }
)
PopoverContent.displayName = "PopoverContent"

export {
  Popover,
  PopoverAnchor,
  PopoverClose,
  PopoverContent,
  PopoverTrigger,
}
