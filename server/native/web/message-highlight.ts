import { useEffect, useState } from "react"

export function useMessageHighlight() {
  const [messageId, highlight] = useState<string | null>(null)
  // Reloading the history must not restart or cancel the highlight.
  useEffect(() => {
    if (messageId === null) return
    const timer = window.setTimeout(() => highlight(null), 3000)
    return () => window.clearTimeout(timer)
  }, [messageId])
  return [messageId, highlight] as const
}
