import type { FailureRuntimeView } from "./generated/api"

/** Only whitelisted exception identifiers decide the cause; provider prose never does. */
export type OutcomeCause = "deadline" | "budget" | "holds" | "admission" | "prior_dispatch" | "limit" | "permission" | "missing" | "unknown_effect" | "provider" | "reasoning" | "unknown"

export function outcomeCause(chain: FailureRuntimeView["exception_chain"] | undefined, reasoningOnly = false): OutcomeCause {
  for (const cause of chain ?? []) {
    const kind = cause.application_type ?? cause.type
    if (kind === "TaskonautInferenceBudgetExhausted") return "budget"
    if (kind === "TaskonautInferenceBudgetHolds") return "holds"
    if (kind === "TaskonautGraphModelStepsExhausted") return "limit"
    if (kind === "TaskonautInferencePriorDispatch") return "prior_dispatch"
    if (kind === "TaskonautInferenceAdmissionDenied" || kind === "InferenceAdmissionError") return "admission"
    if (kind === "GraphBudgetExceeded" || kind === "UsageLimitExceeded" || kind === "InsufficientQuota") return "limit"
    if (kind === "UncertainToolOutcome") return "unknown_effect"
    if (kind === "PermissionError" || kind === "CapabilityExpired") return "permission"
    if (kind === "FileNotFoundError" || kind === "WorkspaceUnavailableError") return "missing"
    if (kind === "UnexpectedModelBehavior" && reasoningOnly) return "reasoning"
    if (kind === "TimeoutError" || kind === "DeadlineExceeded") return "deadline"
    if (kind === "ModelError" || kind === "ModelHTTPError" || kind === "UnexpectedModelBehavior") return "provider"
  }
  return "unknown"
}
