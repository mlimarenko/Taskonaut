import React from "react"
import { Button } from "@piping-space/ui"
import type { OutputResource } from "./workspace-types"
import { formatNumber, useI18n } from "./i18n"

/** Displays the recorded step/upload origin for a file preview with a back-to-step link (TSK-946). */
export function OutputOriginBar({
  resource,
  onOpenStep,
}: {
  resource: Pick<OutputResource, "kind" | "origin">
  onOpenStep?: (turnId: string, ordinal: number) => void
}) {
  const { t } = useI18n()
  const origin = resource.origin
  const stepOrigin = origin && (origin.kind === "step-created" || origin.kind === "step-opened") ? origin : null
  const originText = stepOrigin
    ? t(stepOrigin.kind === "step-created" ? "graphRun.fileOriginCreated" : "graphRun.fileOriginOpened", {
      number: formatNumber(stepOrigin.ordinal), node: stepOrigin.stepLabel,
    })
    : resource.kind === "upload" || origin?.kind === "user-attachment"
      ? t("graphRun.fileOriginUserAttachment")
      : t("graphRun.fileOriginUnknown")
  return <div className="output-origin">
    <span className={stepOrigin ? undefined : "output-muted"}>{originText}</span>
    {stepOrigin && onOpenStep && <Button type="button" size="xs" variant="outline"
      onClick={() => onOpenStep(stepOrigin.turnId, stepOrigin.ordinal)}>
      {t("graphRun.openSpawningStep", { number: formatNumber(stepOrigin.ordinal) })}
    </Button>}
  </div>
}
