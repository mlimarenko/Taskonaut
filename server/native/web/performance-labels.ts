import { t } from "./i18n"

const timingReasons = {
  measured: "usage.measured", waiting: "usage.waitingStage", steering_input: "usage.steeringTiming", control: "usage.controlTiming",
  not_instrumented: "usage.noInstrumentation", ended_before_preparation: "usage.endedPreparation", ended_without_observation: "usage.endedObservation",
  missing_start: "usage.missingStart", missing_telemetry: "usage.missingTiming", invalid_timestamps: "usage.invalidTimes",
  no_acquisition: "usage.noAcquisition", acquisition_failed: "usage.acquisitionFailed", acquisition_incomplete: "usage.acquisitionIncomplete", outside_range: "usage.outsideRange",
} as const

export function timingReason(status?: string) {
  return status ? t(timingReasons[status as keyof typeof timingReasons] ?? "usage.unknownTiming") : ""
}

export function timingSource(source?: string | null) {
  return t(source === "http" ? "usage.httpReceipt" : source === "admission" ? "usage.nativeAdmission" : source === "control" ? "usage.controlNotice" : "usage.notRecorded")
}
