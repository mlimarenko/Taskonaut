import * as React from "react"
import { Dialog as DialogPrimitive } from "radix-ui"
import { X } from "lucide-react"
import { cn } from "@/lib/utils"
import { ActionGroup } from "@/components/ui/action-group"
import { Button } from "@/components/ui/button"

const Dialog = DialogPrimitive.Root
const DialogTrigger = DialogPrimitive.Trigger
const DialogPortal = DialogPrimitive.Portal
const DialogClose = DialogPrimitive.Close

// Controlled dialogs without a trigger can restore focus to their opener.
function useDialogFocusReturn(
  preferredTarget?: React.RefObject<HTMLElement | null>,
  shouldRestore?: () => boolean
) {
  const opener = React.useRef<HTMLElement | null>(null)
  return {
    onOpenAutoFocus() {
      const focused = document.activeElement
      opener.current = focused instanceof HTMLElement ? focused : null
    },
    onCloseAutoFocus(event: Event) {
      if (shouldRestore && !shouldRestore()) {
        event.preventDefault()
        return
      }
      const target = preferredTarget?.current ?? opener.current
      if (target?.isConnected) {
        event.preventDefault()
        target.focus()
      }
    },
  }
}

// Reveal focus only within the container; do not scroll the page or other layers.
const FOCUS_REVEAL_MARGIN = 8

function scrollIntoViewWithin(target: HTMLElement, scroller: HTMLElement) {
  if (
    scroller.scrollHeight <= scroller.clientHeight &&
    scroller.scrollWidth <= scroller.clientWidth
  )
    return
  const targetRect = target.getBoundingClientRect()
  const scrollerRect = scroller.getBoundingClientRect()
  const margin = FOCUS_REVEAL_MARGIN
  if (scroller.scrollHeight > scroller.clientHeight) {
    const top = scrollerRect.top + scroller.clientTop + margin
    const bottom = top + scroller.clientHeight - margin * 2
    if (targetRect.top < top) {
      scroller.scrollTop -= top - targetRect.top
    } else if (targetRect.bottom > bottom) {
      const tallerThanViewport = targetRect.height > scroller.clientHeight - margin * 2
      if (!tallerThanViewport) scroller.scrollTop += targetRect.bottom - bottom
      else if (targetRect.top >= bottom) scroller.scrollTop += targetRect.top - top
    }
  }
  if (scroller.scrollWidth > scroller.clientWidth) {
    const left = scrollerRect.left + scroller.clientLeft + margin
    const right = left + scroller.clientWidth - margin * 2
    if (targetRect.left < left) {
      scroller.scrollLeft -= left - targetRect.left
    } else if (targetRect.right > right) {
      const widerThanViewport = targetRect.width > scroller.clientWidth - margin * 2
      if (!widerThanViewport) scroller.scrollLeft += targetRect.right - right
      else if (targetRect.left >= right) scroller.scrollLeft += targetRect.left - left
    }
  }
}

function revealFocusedElement(container: HTMLElement, target: HTMLElement) {
  if (target === container || !container.contains(target)) return
  for (let node = target.parentElement; node; node = node.parentElement) {
    scrollIntoViewWithin(target, node)
    if (node === container) break
  }
}

function isPartiallyVisible(container: HTMLElement, target: HTMLElement) {
  const targetRect = target.getBoundingClientRect()
  const containerRect = container.getBoundingClientRect()
  const top = containerRect.top + container.clientTop
  const left = containerRect.left + container.clientLeft
  return (
    targetRect.bottom > top &&
    targetRect.top < top + container.clientHeight &&
    targetRect.right > left &&
    targetRect.left < left + container.clientWidth
  )
}

// Keep the same focused element visible when the viewport, text scale or any
// surrounding layout changes without a new focus event.
function useFocusVisibility() {
  const container = React.useRef<HTMLElement | null>(null)
  const focused = React.useRef<HTMLElement | null>(null)
  const visible = React.useRef(false)
  const observer = React.useRef<ResizeObserver | null>(null)
  const revealScroll = React.useRef<{ top: number; left: number } | null>(null)

  const getObserver = React.useCallback(() => {
    if (!observer.current) {
      observer.current = new ResizeObserver(() => {
        const parent = container.current
        const target = focused.current
        if (!parent || !target || !visible.current) return
        if (!parent.contains(target) || parent.ownerDocument.activeElement !== target) return
        revealFocusedElement(parent, target)
        revealScroll.current = { top: parent.scrollTop, left: parent.scrollLeft }
        visible.current = isPartiallyVisible(parent, target)
      })
    }
    return observer.current
  }, [])

  const setContainer = React.useCallback(
    (node: HTMLElement | null) => {
      container.current = node
      const current = getObserver()
      current.disconnect()
      focused.current = null
      visible.current = false
      revealScroll.current = null
      if (node) current.observe(node)
    },
    [getObserver]
  )

  const handleFocus = React.useCallback(
    (event: React.FocusEvent<HTMLElement>) => {
      const parent = event.currentTarget
      const target = parent.ownerDocument.activeElement
      const current = getObserver()
      if (!(target instanceof HTMLElement) || target === parent || !parent.contains(target)) {
        if (focused.current) current.unobserve(focused.current)
        focused.current = null
        visible.current = false
        return
      }
      if (focused.current !== target) {
        if (focused.current) current.unobserve(focused.current)
        focused.current = target
        current.observe(target)
      }
      revealFocusedElement(parent, target)
      revealScroll.current = { top: parent.scrollTop, left: parent.scrollLeft }
      visible.current = isPartiallyVisible(parent, target)
    },
    [getObserver]
  )

  const handleBlur = React.useCallback(
    (event: React.FocusEvent<HTMLElement>) => {
      const parent = event.currentTarget
      const next = event.relatedTarget
      if (next instanceof HTMLElement && parent.contains(next)) {
        visible.current = isPartiallyVisible(parent, next)
        return
      }
      if (focused.current) getObserver().unobserve(focused.current)
      focused.current = null
      visible.current = false
    },
    [getObserver]
  )

  const handleScroll = React.useCallback(() => {
    const parent = container.current
    const target = focused.current
    const lastReveal = revealScroll.current
    revealScroll.current = null
    if (parent && lastReveal && parent.scrollTop === lastReveal.top && parent.scrollLeft === lastReveal.left)
      return
    visible.current = Boolean(parent && target && isPartiallyVisible(parent, target))
  }, [])

  React.useEffect(() => () => observer.current?.disconnect(), [])

  return { setContainer, handleFocus, handleBlur, handleScroll }
}

interface DialogContentProps
  extends Omit<React.ComponentPropsWithoutRef<typeof DialogPrimitive.Content>, "asChild"> {
  closeLabel?: string
  closeButtonClassName?: string
  container?: React.ComponentPropsWithoutRef<typeof DialogPrimitive.Portal>["container"]
}

const DialogOverlay = React.forwardRef<
  React.ComponentRef<typeof DialogPrimitive.Overlay>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Overlay>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Overlay
    ref={ref}
    data-slot="dialog-overlay"
    className={cn(
      "ta-dialog-overlay fixed inset-0 z-50 bg-black/50 motion-safe:animate-in motion-safe:fade-in-0",
      className
    )}
    {...props}
  />
))
DialogOverlay.displayName = "DialogOverlay"

const DialogContent = React.forwardRef<HTMLDivElement, DialogContentProps>(
  (
    { children, className, closeLabel, closeButtonClassName, container, onBlur, onFocus, onScroll, ...props },
    ref
  ) => {
    const { setContainer, handleFocus, handleBlur, handleScroll } = useFocusVisibility()
    const setContentRef = React.useCallback(
      (node: HTMLDivElement | null) => {
        setContainer(node)
        if (typeof ref === "function") ref(node)
        else if (ref) ref.current = node
      },
      [ref, setContainer]
    )
    return (
      <DialogPortal container={container}>
        <DialogOverlay />
        <DialogPrimitive.Content
          {...props}
          ref={setContentRef}
          data-slot="dialog-content"
          className={cn(
            "ta-dialog-content fixed top-1/2 left-1/2 z-50 grid max-h-[calc(100dvh-32px)] w-[min(520px,calc(100vw-32px))] max-w-[calc(100vw-32px)] -translate-x-1/2 -translate-y-1/2 gap-4 overflow-auto rounded-xl border bg-background p-6 wrap-anywhere shadow-lg outline-none motion-safe:animate-in motion-safe:fade-in-0 motion-safe:zoom-in-95",
            className
          )}
          onFocus={(event) => {
            onFocus?.(event)
            handleFocus(event)
          }}
          onBlur={(event) => {
            onBlur?.(event)
            handleBlur(event)
          }}
          onScroll={(event) => {
            onScroll?.(event)
            handleScroll()
          }}
        >
          {children}
          {closeLabel && (
            <DialogClose asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label={closeLabel}
                className={cn("ta-dialog-close absolute top-3 right-3", closeButtonClassName)}
              >
                <X aria-hidden="true" />
              </Button>
            </DialogClose>
          )}
        </DialogPrimitive.Content>
      </DialogPortal>
    )
  }
)
DialogContent.displayName = "DialogContent"

function DialogHeader({ className, ...props }: React.ComponentPropsWithoutRef<"div">) {
  return (
    <div
      data-slot="dialog-header"
      className={cn("ta-dialog-header flex flex-col gap-1.5 pe-8 text-start", className)}
      {...props}
    />
  )
}

function DialogFooter(props: React.ComponentPropsWithoutRef<"div">) {
  return <ActionGroup {...props} align="end" />
}

const DialogTitle = React.forwardRef<
  React.ComponentRef<typeof DialogPrimitive.Title>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Title>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Title
    ref={ref}
    data-slot="dialog-title"
    className={cn("ta-dialog-title text-lg font-semibold", className)}
    {...props}
  />
))
DialogTitle.displayName = "DialogTitle"

const DialogDescription = React.forwardRef<
  React.ComponentRef<typeof DialogPrimitive.Description>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Description>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Description
    ref={ref}
    data-slot="dialog-description"
    className={cn("ta-dialog-description text-sm text-muted-foreground", className)}
    {...props}
  />
))
DialogDescription.displayName = "DialogDescription"

export {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogOverlay,
  DialogPortal,
  DialogTitle,
  DialogTrigger,
  useDialogFocusReturn,
  useFocusVisibility,
}
export type { DialogContentProps }
