import { useLayoutEffect, useRef, useState, type MouseEvent } from "react"

export function useLoadMoreFocus<T>({
  loading, disabled = false, snapshot, resolve, onMore,
}: {
  loading: boolean
  disabled?: boolean
  snapshot: () => T
  resolve: (before: T) => HTMLElement | null
  onMore: () => void
}) {
  const [before, setBefore] = useState<T | null>(null)
  const button = useRef<HTMLButtonElement>(null)
  useLayoutEffect(() => {
    if (before === null || loading) return
    setBefore(null)
    if (disabled) return
    const target = resolve(before) ?? button.current
    target?.focus({ preventScroll: true })
    target?.scrollIntoView({ block: target === button.current ? "nearest" : "center", inline: "nearest" })
  }, [before, loading, disabled, resolve])

  return {
    before,
    buttonProps: {
      ref: button,
      disabled,
      "aria-disabled": disabled || loading,
      onBlur: () => setBefore(null),
      onClick(event: MouseEvent<HTMLButtonElement>) {
        if (loading) return
        event.currentTarget.focus({ preventScroll: true })
        setBefore(snapshot())
        onMore()
      },
    },
  }
}
