import assert from "node:assert/strict"
import test from "node:test"
import React from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { OutputOriginBar } from "./output-origin"
import { setLocale, t } from "./i18n"

test("TSK-946: OutputOriginBar renders step-created origin and back-to-step action", () => {
  setLocale("ru")
  const html = renderToStaticMarkup(
    <OutputOriginBar
      onOpenStep={() => {}}
      resource={{
        kind: "artifact",
        origin: { kind: "step-created", turnId: "turn-1", ordinal: 2, stepLabel: "Подготовка отчёта" },
      }}
    />,
  )
  assert.ok(html.includes(t("graphRun.fileOriginCreated", { number: "2", node: "Подготовка отчёта" })))
  assert.ok(html.includes(t("graphRun.openSpawningStep", { number: "2" })))
})

test("TSK-946: OutputOriginBar distinguishes step-opened, user attachment, and unknown origin", () => {
  setLocale("en")
  const opened = renderToStaticMarkup(
    <OutputOriginBar
      onOpenStep={() => {}}
      resource={{
        kind: "artifact",
        origin: { kind: "step-opened", turnId: "turn-1", ordinal: 3, stepLabel: "Review" },
      }}
    />,
  )
  assert.ok(opened.includes(t("graphRun.fileOriginOpened", { number: "3", node: "Review" })))

  const upload = renderToStaticMarkup(
    <OutputOriginBar resource={{ kind: "upload" }} />,
  )
  assert.ok(upload.includes(t("graphRun.fileOriginUserAttachment")))

  const unknown = renderToStaticMarkup(
    <OutputOriginBar resource={{ kind: "artifact" }} />,
  )
  assert.ok(unknown.includes(t("graphRun.fileOriginUnknown")))
})
