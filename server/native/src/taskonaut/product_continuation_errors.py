"""Public blocked-operation notices; never expose arbitrary provider exception text."""

from pydantic_ai.exceptions import (
    ModelHTTPError,
    ModelOverloadedError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelUnavailableError,
)
from temporalio.exceptions import ApplicationError

PREPARATION_BLOCKED_TYPE = "ProductPreparationBlocked"
GATEWAY_BUDGET_EXCEEDED_TYPE = "TaskonautGatewayBudgetExceeded"
GATEWAY_BUDGET_EXCEEDED_MESSAGE = (
    "The model gateway reported that its budget is exhausted. "
    "Check the gateway budget and review saved activity before continuing."
)
INFERENCE_RATE_LIMIT_MESSAGE = (
    "Check Activity to see what already ran before another request. The model gateway reported "
    "a rate limit for this step, so it may have stopped before or during the model response."
)
INFERENCE_OVERLOAD_MESSAGE = (
    "Check Activity to see what already ran before another request. The model gateway reported "
    "an overload for this step, so it may have stopped before or during the model response."
)
INFERENCE_UNAVAILABLE_MESSAGE = (
    "Check Activity to see what already ran before another request. The model gateway reported "
    "that the selected model route is unavailable for this step, so it may have stopped before "
    "or during the model response."
)
INFERENCE_QUOTA_EXCEEDED_MESSAGE = (
    "Check Activity to see what already ran before another request. The model gateway reported "
    "an exhausted provider quota for this step, so it may have stopped before or during the "
    "model response."
)
INFERENCE_GRAPH_MODEL_STEPS_MESSAGE = (
    "This task reached the process model-step limit. The next model request was not sent. "
    "Check Activity to see what already ran before another request."
)
INFERENCE_GRAPH_REQUESTS_MESSAGE = (
    "This process reached its physical model-request limit. The next model request was not sent. "
    "Check Activity to see what already ran."
)
INFERENCE_NODE_REQUESTS_MESSAGE = (
    "This process step reached its physical model-request limit. The next model request was not sent. "
    "Check Activity to see what already ran."
)
INFERENCE_AUTHORITY_REQUESTS_MESSAGE = (
    "This task reached its retained authority's physical model-request limit. The next model request was not sent. "
    "Check Activity to see what already ran."
)
INFERENCE_ADMISSION_DENIED_MESSAGE = (
    "The installation refused the next model request before dispatch, so it was not sent. "
    "Check the inference budget and the model route, then try again."
)
INFERENCE_NON_TEXT_INPUT_MESSAGE = (
    "This installation sends only text to models. The request was not sent. "
    "Start a new conversation and describe the attachment in text instead."
)
INFERENCE_BUDGET_EXHAUSTED_MESSAGE = (
    "The installation's standing inference budget is exhausted. The next model request was not sent. "
    "Increase the budget before retrying."
)
INFERENCE_BUDGET_HOLDS_MESSAGE = (
    "Other active requests are holding the inference budget. The next model request was not sent "
    "after waiting for capacity. Check Activity before continuing."
)
INFERENCE_INCOMPLETE_COVERAGE_MESSAGE = (
    "An earlier model request has an unresolved cost record, so new paid model requests are blocked. "
    "The next model request was not sent. Ask an administrator to review and resolve the cost record "
    "before continuing."
)
INFERENCE_PRIOR_DISPATCH_MESSAGE = (
    "An earlier model request for this step was already dispatched. No repeat request was sent, "
    "and the earlier result or charge may remain unknown. Check the current Activity and its receipt "
    "before another request."
)
PENDING_EFFECT_MESSAGE = (
    "An earlier action is still pending reconciliation before another write can run. "
    "Check Activity before continuing."
)
INFERENCE_ADMISSION_DENIED_TYPE = "TaskonautInferenceAdmissionDenied"
INFERENCE_CATALOG_UNAVAILABLE_TYPE = "TaskonautInferenceCatalogUnavailable"
INFERENCE_ACCESS_DENIED_TYPE = "TaskonautInferenceAccessDenied"
INFERENCE_ADMISSION_TIMEOUT_TYPE = "TaskonautInferenceAdmissionTimeout"
INFERENCE_NON_TEXT_INPUT_TYPE = "TaskonautInferenceNonTextInput"
INFERENCE_BUDGET_EXHAUSTED_TYPE = "TaskonautInferenceBudgetExhausted"
INFERENCE_BUDGET_HOLDS_TYPE = "TaskonautInferenceBudgetHolds"
INFERENCE_INCOMPLETE_COVERAGE_TYPE = "TaskonautInferenceIncompleteCoverage"
INFERENCE_PRIOR_DISPATCH_TYPE = "TaskonautInferencePriorDispatch"
GRAPH_MODEL_STEPS_EXHAUSTED_TYPE = "TaskonautGraphModelStepsExhausted"
GRAPH_REQUESTS_EXHAUSTED_TYPE = "TaskonautGraphInferenceRequestsExhausted"
NODE_REQUESTS_EXHAUSTED_TYPE = "TaskonautNodeInferenceRequestsExhausted"
AUTHORITY_REQUESTS_EXHAUSTED_TYPE = "TaskonautAuthorityInferenceRequestsExhausted"
ADMISSION_ERROR_TYPES = {
    "catalog_unavailable": INFERENCE_CATALOG_UNAVAILABLE_TYPE,
    "access_denied": INFERENCE_ACCESS_DENIED_TYPE,
    "admission_timeout": INFERENCE_ADMISSION_TIMEOUT_TYPE,
    "standing_budget": INFERENCE_BUDGET_EXHAUSTED_TYPE,
    "budget_holds": INFERENCE_BUDGET_HOLDS_TYPE,
    "incomplete_coverage": INFERENCE_INCOMPLETE_COVERAGE_TYPE,
    "graph_model_steps": GRAPH_MODEL_STEPS_EXHAUSTED_TYPE,
    "graph_inference_requests": GRAPH_REQUESTS_EXHAUSTED_TYPE,
    "node_inference_requests": NODE_REQUESTS_EXHAUSTED_TYPE,
    "authority_inference_requests": AUTHORITY_REQUESTS_EXHAUSTED_TYPE,
    "prior_dispatch": INFERENCE_PRIOR_DISPATCH_TYPE,
    "non_text_input": INFERENCE_NON_TEXT_INPUT_TYPE,
}

ADMISSION_NOTICES = {
    INFERENCE_CATALOG_UNAVAILABLE_TYPE: (
        "The next model request was not sent because the model catalog could not be verified. "
        "Check gateway availability and review Activity before continuing."
    ),
    INFERENCE_ACCESS_DENIED_TYPE: (
        "The next model request was not sent because access is no longer valid. "
        "Check the task, model and connection permissions before continuing."
    ),
    INFERENCE_ADMISSION_TIMEOUT_TYPE: (
        "The next model request timed out before dispatch and was not sent. "
        "Review Activity and check available capacity before continuing."
    ),
}
UNSENT_HANDOFF_TYPES = frozenset({
    INFERENCE_ADMISSION_DENIED_TYPE, INFERENCE_INCOMPLETE_COVERAGE_TYPE,
    INFERENCE_CATALOG_UNAVAILABLE_TYPE, INFERENCE_ACCESS_DENIED_TYPE, INFERENCE_ADMISSION_TIMEOUT_TYPE,
})


def admission_error_type(basis: object) -> str:
    """One finite application type for an admission refusal category."""
    if isinstance(basis, str) and basis in ADMISSION_ERROR_TYPES:
        return ADMISSION_ERROR_TYPES[basis]
    return INFERENCE_ADMISSION_DENIED_TYPE

MESSAGES = {
    "workspace_checkpoint_missing": (
        "This conversation's computer expired without a current, verified checkpoint. "
        "Saved messages, approvals and downloads are retained. No action was replayed "
        "and no empty replacement computer was started."
    ),
    "workspace_uncertain_effect": (
        "An earlier action still has an uncertain outcome. Resolve its existing receipt "
        "before restoring this computer; recovery will not repeat the action."
    ),
    "workspace_in_use": (
        "The computer is still controlled by a person or has an unsettled desktop action. "
        "Release control and let the action settle before restoring it."
    ),
    "workspace_checkpoint_invalid": (
        "Workspace recovery stopped because the saved checkpoint no longer matches this task. "
        "Saved messages and downloads are retained. No action was replayed or empty computer started."
    ),
    "workspace_authority_changed": (
        "Workspace recovery stopped because this task's permissions or ownership changed. "
        "No replacement was authorized and no action was replayed."
    ),
    "workspace_maintenance_recovery_required": (
        "A filesystem image and task checkpoint were preserved before this task stopped. "
        "They are retained, but resuming the stopped task requires a reviewed recovery. "
        "No old action was replayed and no empty computer was started."
    ),
    "workspace_maintenance_capture_unverified": (
        "This stopped task retains a maintenance capture record, but it has not been published "
        "as a verified filesystem checkpoint. Reviewed recovery is required; no capture or old action was repeated."
    ),
    "recovery_collection_incomplete": (
        "The earlier recovery collector could not read every visible file. "
        "The old computer has not been drained. Review its original recovery package "
        "and move the missing files before retrying continuation."
    ),
    "decision_unavailable": (
        "The decision step did not produce an accepted answer. "
        "No branch was selected and the graph did not advance. "
        "Check the model route and try again."
    ),
}


def preparation_blocked(code: str) -> ApplicationError:
    return ApplicationError(MESSAGES[code], code, type=PREPARATION_BLOCKED_TYPE, non_retryable=True)


def decision_blocked() -> ApplicationError:
    """One provider-independent notice for a decision step that produced no branch."""
    return preparation_blocked("decision_unavailable")


def public_preparation_message(error: BaseException) -> str | None:
    """Unwrap Temporal's activity failure without trusting its message/details."""
    seen: set[int] = set()
    current: BaseException | None = error
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        if isinstance(current, ApplicationError) and current.type == PREPARATION_BLOCKED_TYPE:
            if len(current.details) == 1 and isinstance(current.details[0], str):
                return MESSAGES.get(current.details[0])
            return None
        cause = getattr(current, "cause", None) or current.__cause__
        current = cause if isinstance(cause, BaseException) else None
    return None


def gateway_budget_exceeded(error: BaseException) -> bool:
    """Read the typed gateway refusal before Temporal serializes the SDK exception."""
    cause = error.__cause__ if isinstance(error, ApplicationError) and error.type == "ModelHTTPError" else error
    return (
        isinstance(cause, ModelHTTPError)
        and cause.status_code in {402, 422, 429}
        and isinstance(cause.body, dict)
        and cause.body.get("type") == "budget_exceeded"
    )


def public_inference_message(error: BaseException) -> str | None:
    """Name only the SDK-confirmed failure category, never a capacity guess.

    A 429 can be a short rate limit or persistent quota, and the SDK can report
    the category before a stream, inside a stream after public chunks, or after
    an unavailable server response. The notice therefore never claims that no
    model response, action or charge occurred. A child workflow carries only its
    re-raised application type, so that trusted class name is accepted too.
    A refused second dispatch has its own notice because an earlier request was
    already dispatched and its outcome is unknown. Unknown sends and unknown
    admission refusals keep the generic inspect-first notice.
    """
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        chain.append(current)
        cause = getattr(current, "cause", None) or current.__cause__
        current = cause if isinstance(cause, BaseException) else None
    # A nested dispatch or pending write takes priority over an outer refusal.
    for current in chain:
        if isinstance(current, ApplicationError) and current.type == INFERENCE_PRIOR_DISPATCH_TYPE:
            return INFERENCE_PRIOR_DISPATCH_MESSAGE
        if type(current).__name__ == "PendingEffectError" or (
            isinstance(current, ApplicationError) and current.type == "PendingEffectError"
        ):
            return PENDING_EFFECT_MESSAGE
    for current in chain:
        if isinstance(current, ModelRateLimitError):
            return INFERENCE_RATE_LIMIT_MESSAGE
        if isinstance(current, ModelOverloadedError):
            return INFERENCE_OVERLOAD_MESSAGE
        if isinstance(current, ModelUnavailableError):
            return INFERENCE_UNAVAILABLE_MESSAGE
        if isinstance(current, ModelQuotaExceededError):
            return INFERENCE_QUOTA_EXCEEDED_MESSAGE
        if isinstance(current, ApplicationError):
            if current.type in ADMISSION_NOTICES:
                return ADMISSION_NOTICES[current.type]
            if current.type == GATEWAY_BUDGET_EXCEEDED_TYPE:
                return GATEWAY_BUDGET_EXCEEDED_MESSAGE
            if current.type == "ModelOverloadedError":
                return INFERENCE_OVERLOAD_MESSAGE
            if current.type == "ModelRateLimitError":
                return INFERENCE_RATE_LIMIT_MESSAGE
            if current.type == "ModelUnavailableError":
                return INFERENCE_UNAVAILABLE_MESSAGE
            if current.type == "ModelQuotaExceededError":
                return INFERENCE_QUOTA_EXCEEDED_MESSAGE
            if current.type == GRAPH_MODEL_STEPS_EXHAUSTED_TYPE:
                return INFERENCE_GRAPH_MODEL_STEPS_MESSAGE
            if current.type == GRAPH_REQUESTS_EXHAUSTED_TYPE:
                return INFERENCE_GRAPH_REQUESTS_MESSAGE
            if current.type == NODE_REQUESTS_EXHAUSTED_TYPE:
                return INFERENCE_NODE_REQUESTS_MESSAGE
            if current.type == AUTHORITY_REQUESTS_EXHAUSTED_TYPE:
                return INFERENCE_AUTHORITY_REQUESTS_MESSAGE
            if current.type == INFERENCE_BUDGET_EXHAUSTED_TYPE:
                return INFERENCE_BUDGET_EXHAUSTED_MESSAGE
            if current.type == INFERENCE_BUDGET_HOLDS_TYPE:
                return INFERENCE_BUDGET_HOLDS_MESSAGE
            if current.type == INFERENCE_INCOMPLETE_COVERAGE_TYPE:
                return INFERENCE_INCOMPLETE_COVERAGE_MESSAGE
            if current.type == INFERENCE_ADMISSION_DENIED_TYPE:
                return INFERENCE_ADMISSION_DENIED_MESSAGE
            if current.type == INFERENCE_NON_TEXT_INPUT_TYPE:
                return INFERENCE_NON_TEXT_INPUT_MESSAGE
    return None
