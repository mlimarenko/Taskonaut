import { useEffect, useRef, useState, type MouseEvent, type PointerEvent, type RefObject } from "react"

type Point = { x: number; y: number }
type Connection = { source: string; target?: string; point?: Point }
type Gesture = { id: number; source: string; start: Point; moved: boolean }

/**
 * Map a client point to canvas-local coordinates. The rendered rect is
 * post-transform, so the overview scale derived from the layout width divides
 * the offset back into the unscaled drawing space of the preview path.
 */
export function canvasLocalPoint(pos: Point, rect: { left: number; top: number; width: number }, offsetWidth: number): Point {
  const scale = offsetWidth > 0 ? rect.width / offsetWidth : 1
  return { x: (pos.x - rect.left) / scale, y: (pos.y - rect.top) / scale }
}

/** Click and drag both pick a pair of existing steps. Only the editor can change a route. */
export function useGraphConnection(
  canvas: RefObject<HTMLDivElement | null>,
  viewport: RefObject<HTMLDivElement | null>,
  connect: ((source: string, target: string) => void) | undefined,
) {
  const [link, setLink] = useState<Connection | null>(null)
  const gesture = useRef<Gesture | null>(null)
  const pointer = useRef<Point | null>(null)
  const suppressClick = useRef(false)
  const frame = useRef(0)

  function reset() {
    gesture.current = null
    pointer.current = null
    cancelAnimationFrame(frame.current)
    setLink(null)
  }

  function cancel() {
    const source = link?.source ?? gesture.current?.source
    reset()
    if (source) canvas.current?.querySelector<HTMLElement>(`[data-topology-node="${CSS.escape(source)}"]`)?.focus()
  }

  useEffect(() => {
    if (!connect) reset()
    const plane = canvas.current
    // A native fling after a dragged arrow can consume the first tap on the outcome picker.
    const stopFling = (event: TouchEvent) => {
      if (gesture.current?.moved && event.cancelable) event.preventDefault()
    }
    if (connect) plane?.addEventListener("touchmove", stopFling, { passive: false })
    return () => {
      plane?.removeEventListener("touchmove", stopFling)
      cancelAnimationFrame(frame.current)
    }
  }, [Boolean(connect)])

  useEffect(() => {
    if (!link) return
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return
      event.preventDefault()
      event.stopPropagation()
      suppressClick.current = Boolean(gesture.current)
      cancel()
    }
    const outside = (event: globalThis.PointerEvent | FocusEvent) => {
      if (!(event.target instanceof Element) || (!viewport.current?.contains(event.target)
        && !event.target.closest(".agent-graph-link-prompt"))) reset()
    }
    window.addEventListener("keydown", escape, true)
    window.addEventListener("pointerdown", outside, true)
    window.addEventListener("focusin", outside, true)
    window.addEventListener("blur", reset)
    return () => {
      window.removeEventListener("keydown", escape, true)
      window.removeEventListener("pointerdown", outside, true)
      window.removeEventListener("focusin", outside, true)
      window.removeEventListener("blur", reset)
    }
  }, [link?.source])

  function hit({ x, y }: Point) {
    const step = document.elementFromPoint(x, y)?.closest<HTMLElement>("[data-graph-step]")
    return step && canvas.current?.contains(step) ? step.dataset.graphStep : undefined
  }

  function preview() {
    const drag = gesture.current, pos = pointer.current, area = viewport.current, plane = canvas.current
    if (!drag || !pos || !area || !plane) return
    const bounds = area.getBoundingClientRect()
    const speed = (at: number, start: number, end: number) =>
      at < start + 28 ? -8 : at > end - 28 ? 8 : 0
    const dx = speed(pos.x, bounds.left, bounds.right), dy = speed(pos.y, bounds.top, bounds.bottom)
    const left = area.scrollLeft, top = area.scrollTop
    if (dx || dy) area.scrollBy(dx, dy)
    const rect = plane.getBoundingClientRect()
    setLink({ source: drag.source, target: hit(pos), point: canvasLocalPoint(pos, rect, plane.offsetWidth) })
    if (area.scrollTop !== top || area.scrollLeft !== left) frame.current = requestAnimationFrame(preview)
  }

  function choose(target: string) {
    if (!link) return
    reset()
    connect?.(link.source, target)
  }

  function handle(source: string) {
    return {
      onPointerDown(event: PointerEvent<HTMLButtonElement>) {
        if (!event.isPrimary || event.button !== 0 || !connect) return
        suppressClick.current = false
        gesture.current = { id: event.pointerId, source, start: { x: event.clientX, y: event.clientY }, moved: false }
        event.currentTarget.setPointerCapture(event.pointerId)
      },
      onPointerMove(event: PointerEvent<HTMLButtonElement>) {
        const drag = gesture.current
        if (!drag || drag.id !== event.pointerId) return
        const x = event.clientX, y = event.clientY
        if (!drag.moved && Math.hypot(x - drag.start.x, y - drag.start.y) < 5) return
        drag.moved = true
        suppressClick.current = true
        pointer.current = { x, y }
        cancelAnimationFrame(frame.current)
        preview()
      },
      onPointerUp(event: PointerEvent<HTMLButtonElement>) {
        const drag = gesture.current
        if (!drag || drag.id !== event.pointerId) return
        gesture.current = null
        if (!drag.moved) return
        const target = hit({ x: event.clientX, y: event.clientY })
        if (!target) { cancel(); return }
        reset()
        connect?.(source, target)
      },
      onLostPointerCapture(event: PointerEvent<HTMLButtonElement>) {
        if (gesture.current?.id === event.pointerId) reset()
      },
      onPointerCancel: reset,
      onClick(event: MouseEvent<HTMLButtonElement>) {
        if (event.detail && suppressClick.current) return
        if (link) { cancel(); return }
        setLink({ source })
        canvas.current?.querySelector<HTMLElement>(`[data-topology-node="${CSS.escape(source)}"]`)?.focus({ preventScroll: true })
      },
    }
  }

  function aim(target?: string) {
    if (link && !link.point) setLink(current => current && { source: current.source, target })
  }

  return { link, handle, choose, aim, cancel }
}
