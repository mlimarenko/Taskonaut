import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { AuxiliaryPanelNotice, auxiliaryPanelMode, initialAuxiliaryReadState } from "./auxiliary-panel-state"
import { setLocale, t } from "./i18n"

test("TSK-954: HTTP 503 with no prior data enters error mode, never empty mode", () => {
  const state = { loaded: false, loading: false, error: new Error("503 Service Unavailable") }
  assert.equal(auxiliaryPanelMode(state, false), "error")
  setLocale("ru")
  const html = renderToStaticMarkup(
    <AuxiliaryPanelNotice mode="error" errorText="Сервис временно недоступен" onRetry={() => {}} retrying={false} />,
  )
  assert.ok(html.includes("Сервис временно недоступен"))
  assert.ok(html.includes(t("graphRun.panelRetry")))
  assert.ok(!html.includes(t("chat.planEmpty")))
  assert.ok(!html.includes(t("chat.activityEmpty")))
  assert.ok(!html.includes(t("graphRun.panelStale")))
})

test("TSK-954: refresh failure with prior data enters stale mode and shows stale notice + Retry", () => {
  const state = { loaded: true, loading: false, error: new Error("503 Service Unavailable") }
  assert.equal(auxiliaryPanelMode(state, true), "stale")
  setLocale("en")
  const html = renderToStaticMarkup(
    <AuxiliaryPanelNotice mode="stale" errorText="Service unavailable" onRetry={() => {}} retrying={false} />,
  )
  assert.ok(html.includes("Service unavailable"))
  assert.ok(html.includes(t("graphRun.panelStale")))
  assert.ok(html.includes(t("graphRun.panelRetry")))
})

test("TSK-954: empty mode only appears after a successful empty response", () => {
  assert.equal(auxiliaryPanelMode(initialAuxiliaryReadState, false), "loading")
  assert.equal(auxiliaryPanelMode({ loaded: false, loading: true, error: null }, false), "loading")
  assert.equal(auxiliaryPanelMode({ loaded: true, loading: false, error: null }, false), "empty")
  assert.equal(auxiliaryPanelMode({ loaded: true, loading: false, error: null }, true), "ready")
})
