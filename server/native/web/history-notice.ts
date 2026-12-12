import type { HistorySessionList, HistorySourceStates } from "./generated/api"
import { t as translate } from "./i18n"

export type { HistorySourceStates }
type HistorySource = keyof HistorySourceStates

const sourceOrder: readonly HistorySource[] = ["native", "legacy"]
const sourceLabelKeys = { native: "nav.historySourceNative", legacy: "nav.historySourceLegacy" } as const

// Exact application-owned sentences from product_routes.py. A response joins
// several of them with spaces, so match each sentence independently.
const knownNoticeKeys = {
  "Message search is limited to 1,000 native messages / 4 MiB and 100 matching continued histories per query. Narrow the search for older matches.": "nav.historySearchLimit",
  "History page limit reached. Narrow the search to find more sessions.": "nav.historyPageLimit",
  "Some parent conversations are temporarily unavailable. Refresh to retry.": "nav.historyParentsUnavailable",
  "Native history is temporarily unavailable. Refresh to retry.": "nav.historyUnavailable",
  "Legacy history is temporarily unavailable. Refresh to retry.": "nav.historyUnavailable",
} as const

export type HistoryNoticeKey = (typeof knownNoticeKeys)[keyof typeof knownNoticeKeys]

const retryableKeys: ReadonlySet<HistoryNoticeKey> = new Set(["nav.historyUnavailable", "nav.historyParentsUnavailable"])

/** The parts of history the server reported as unavailable, in display order. */
export function unavailableHistorySources(sources?: HistorySourceStates): HistorySource[] {
  return sourceOrder.filter(source => sources?.[source] === "unavailable")
}

/** Merge per-response source states for a multi-page listing; unavailable wins. */
export function mergeHistorySources(current: HistorySourceStates, next?: HistorySourceStates): HistorySourceStates {
  const merged = { ...current }
  for (const source of sourceOrder) {
    const state = next?.[source]
    if (state === "unavailable" || (state && !merged[source])) merged[source] = state
  }
  return merged
}

/** Localized keys for the known sentences contained in a joined notice. */
export function historyNoticeKeys(notice?: string | null): HistoryNoticeKey[] {
  if (!notice) return []
  return Object.entries(knownNoticeKeys)
    .map(([text, key]) => ({ key, index: notice.indexOf(text) }))
    .filter(item => item.index >= 0)
    .sort((left, right) => left.index - right.index)
    .map(item => item.key)
}

export type HistoryNoticeView = { text: string; retry: boolean }

/** Re-read from the first gap: recovery can change every subsequent cursor. */
export function historyPageNotice(pages: readonly Pick<HistorySessionList, "partial" | "sources" | "notice">[]) {
  const notice = historyNoticeView({
    partial: pages.some(page => page.partial),
    sources: pages.reduce<HistorySourceStates>((states, page) => mergeHistorySources(states, page.sources), {}),
    notice: pages.map(page => page.notice).filter(Boolean).join(" "),
  })
  return { notice, retryFrom: pages.findIndex(page => page.partial || historyNoticeKeys(page.notice).some(key => retryableKeys.has(key))) }
}

/** Localized notice for the current listing, or null when nothing is missing. */
export function historyNoticeView({ partial, sources, notice }: {
  partial?: boolean; sources?: HistorySourceStates; notice?: string | null
}): HistoryNoticeView | null {
  if (partial) {
    const unavailable = unavailableHistorySources(sources)
    const text = unavailable.length
      ? translate("nav.historyPartial", { sources: unavailable.map(source => translate(sourceLabelKeys[source])).join(", ") })
      : translate("nav.historyUnavailable")
    // Keep limit hints from the same response, but never repeat the source
    // failure that the structured message already names.
    const extra = historyNoticeKeys(notice).filter(key => key !== "nav.historyUnavailable")
    return { text: [text, ...extra.map(key => translate(key))].join(" "), retry: true }
  }
  const keys = historyNoticeKeys(notice)
  if (keys.length) return { text: keys.map(key => translate(key)).join(" "), retry: keys.some(key => retryableKeys.has(key)) }
  return notice ? { text: notice, retry: false } : null
}
