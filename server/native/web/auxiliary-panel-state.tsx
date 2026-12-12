import React from "react"
import { Button } from "@/components/ui"
import type { SessionActivity } from "./generated/api"
import { useI18n } from "./i18n"

/** Independent read state for an auxiliary panel tab (Plan or Activity). */
export type AuxiliaryReadState = {
  loaded: boolean
  loading: boolean
  error: unknown
}

export const initialAuxiliaryReadState: AuxiliaryReadState = {
  loaded: false,
  loading: false,
  error: null,
}

export type ActivityRead = AuxiliaryReadState & {
  sessionId?: string
  observedId?: string
  snapshot?: SessionActivity
}

/** Keep an open row when the conversation catches up to its journal or the same turn finishes. */
export function activityForTurn(read: ActivityRead, sessionId: string, observedId?: string): ActivityRead {
  if (read.sessionId !== sessionId) return initialAuxiliaryReadState
  if (read.observedId === observedId || (observedId && read.snapshot?.turn?.id === observedId)) return read
  return initialAuxiliaryReadState
}

export type AuxiliaryPanelMode = "loading" | "error" | "stale" | "empty" | "ready"

/**
 * Determine what state a Plan or Activity tab should display.
 * Never presents a load failure as an empty list; empty state is shown ONLY
 * after a successful empty response.
 */
export function auxiliaryPanelMode(state: AuxiliaryReadState, hasItems: boolean): AuxiliaryPanelMode {
  if (state.error) return hasItems ? "stale" : "error"
  if (hasItems) return "ready"
  if (state.loaded) return "empty"
  return "loading"
}

export function AuxiliaryPanelNotice({
  mode,
  errorText,
  onRetry,
  retrying,
}: {
  mode: AuxiliaryPanelMode
  errorText: string
  onRetry: () => void
  retrying: boolean
}) {
  const { t } = useI18n()
  if (mode !== "error" && mode !== "stale") return null
  return <div className="panel-load-error" role="alert">
    <p className="error">{errorText}</p>
    {mode === "stale" && <p className="muted">{t("graphRun.panelStale")}</p>}
    <Button type="button" variant="outline" size="sm" disabled={retrying} onClick={onRetry}>
      {t("graphRun.panelRetry")}
    </Button>
  </div>
}
