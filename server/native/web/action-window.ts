import type { WorkActionDetail } from "./generated/api"
import { InterfaceError } from "./i18n"

export type ActionSide = "input" | "output"

export function appendActionWindow(previous: WorkActionDetail, response: WorkActionDetail, side: ActionSide): WorkActionDetail {
  const key = `${side}_window` as const
  const window = response[key]
  const fragment = response[side]
  if (response.id !== previous.id || response.revision !== previous.revision || response.restricted ||
      response.source_capture?.id !== previous.source_capture?.id || window.state !== "partial" ||
      window.offset !== previous[key].next_offset || window.total_chars !== previous[key].total_chars ||
      !fragment || window.offset + Array.from(fragment).length !== (window.next_offset ?? window.total_chars)) {
    throw new InterfaceError("workspace.payloadChanged")
  }
  // The server describes just the fragment. Even the last one is partial at a nonzero offset.
  const partial = window.next_offset !== null
  return {
    ...previous,
    [side]: (previous[side] ?? "") + fragment,
    [key]: { ...window, offset: 0, state: partial ? "partial" : "complete" },
    [`${side}_truncated`]: partial,
  }
}
