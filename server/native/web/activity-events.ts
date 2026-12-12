import { t } from "./i18n.ts"
import type { ActivityNote } from "./live-transcript"

const labels = {
  PlanCreatedEvent: "chat.activityPlanCreated",
  PlanUpdatedEvent: "chat.activityPlanUpdated",
  PlanStatusChangedEvent: "chat.activityPlanStatusChanged",
  PlanCompletedEvent: "chat.activityPlanCompleted",
  PlanDeletedEvent: "chat.activityPlanDeleted",
  DelegationStartEvent: "chat.activityDelegationStarted",
  DelegationEndEvent: "chat.activityDelegationFinished",
  AskUserRequestedEvent: "chat.activityQuestionAsked",
  AskUserAnsweredEvent: "chat.activityQuestionWaitEnded",
  EnqueuedMessagesEvent: "chat.activityMessagesAdded",
} as const

export function activityEventLabel({ name, data }: ActivityNote): string | undefined {
  // AskUserAnsweredEvent can also end a wait without an answer.
  if (name === "AskUserAnsweredEvent" && data.timed_out === true) return t("chat.activityQuestionTimedOut")
  return Object.hasOwn(labels, name) ? t(labels[name as keyof typeof labels]) : undefined
}

export function capabilityName(name: string): string {
  return name.replace(/Event$/, "").replace(/([a-z0-9])([A-Z])/g, "$1 $2").trim()
}
