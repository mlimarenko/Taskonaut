import type { FailureRuntimeView } from "./generated/api"

/** Only whitelisted exception identifiers decide the cause; provider prose never does. */
export type OutcomeCause = "deadline" | "model_timeout" | "connection" | "budget" | "gateway_budget" | "rejected" | "holds" | "admission" | "catalog_unavailable" | "inference_access_denied" | "admission_timeout" | "prior_dispatch" | "limit" | "permission" | "missing" | "unknown_effect" | "provider" | "reasoning" | "unknown"

export function outcomeCause(chain: FailureRuntimeView["exception_chain"] | undefined, reasoningOnly = false): OutcomeCause {
  const kinds = (chain ?? []).map(cause => cause.application_type ?? cause.type)
  if (kinds.includes("TaskonautInferencePriorDispatch")) return "prior_dispatch"
  if (kinds.includes("UncertainToolOutcome") || kinds.includes("PendingEffectError")) return "unknown_effect"
  if (kinds.includes("TaskonautGatewayBudgetExceeded")) return "gateway_budget"
  if (kinds.includes("ModelRequestRejectedError")) return "rejected"
  if (kinds.includes("ModelTimeoutError")) return "model_timeout"
  if (kinds.includes("TaskonautInferenceCatalogUnavailable")) return "catalog_unavailable"
  if (kinds.includes("TaskonautInferenceAccessDenied")) return "inference_access_denied"
  if (kinds.includes("TaskonautInferenceAdmissionTimeout")) return "admission_timeout"
  const connection = kinds.includes("ModelConnectionError")
  for (const [index, kind] of kinds.entries()) {
    if (kind === "TaskonautInferenceBudgetExhausted") return "budget"
    if (kind === "TaskonautInferenceBudgetHolds") return "holds"
    if (kind === "TaskonautGraphModelStepsExhausted") return "limit"
    if (kind === "TaskonautInferenceAdmissionDenied" || kind === "InferenceAdmissionError") return "admission"
    if (kind === "GraphBudgetExceeded" || kind === "UsageLimitExceeded" || kind === "InsufficientQuota") return "limit"
    if (kind === "PermissionError" || kind === "CapabilityExpired") return "permission"
    if (kind === "FileNotFoundError" || kind === "WorkspaceUnavailableError") return "missing"
    if (kind === "UnexpectedModelBehavior" && reasoningOnly) return "reasoning"
    if (kind === "TimeoutError" || kind === "DeadlineExceeded") {
      const wrapper = chain?.[index - 1]
      return wrapper?.type === "ActivityError" && /__model_request(?:_stream)?$/.test(wrapper.activity_type ?? "")
        ? "model_timeout" : "deadline"
    }
    if ((kind === "ModelError" || kind === "ModelHTTPError" || kind === "UnexpectedModelBehavior") && !connection) return "provider"
  }
  return connection ? "connection" : "unknown"
}
