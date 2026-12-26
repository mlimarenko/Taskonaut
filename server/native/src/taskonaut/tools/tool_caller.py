"""Classify tool-call failures without failing the agent turn."""

import asyncio
import traceback
from builtins import TimeoutError as BuiltinTimeoutError
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any

from pydantic_ai.capabilities.abstract import WrapToolExecuteHandler
from pydantic_ai.exceptions import (
    ApprovalRequired,
    CallDeferred,
    ModelRetry,
    RunCancelled,
    SkipModelRequest,
    SkipToolExecution,
    SkipToolValidation,
    ToolFailed,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.workspaces import WorkspaceUnavailableError
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
)
from temporalio.exceptions import TimeoutError as TemporalTimeoutError

from .. import execution_budget
from ..connections import read_only_tool
from ..presentation import redact
from ..structured_logging import log_event


class Outcome(StrEnum):
    RETRY = "retry"
    TO_MODEL = "to_model"
    ESCALATE = "escalate"


MIN_ATTEMPT_SECONDS = 1.0
"""Shortest remaining window in which one more read attempt is still meaningful."""
TOOL_CALL_TIMEOUT_SECONDS = 120.0
"""A provider or queue call cannot hold one tool attempt forever."""


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    backoff: timedelta = timedelta(seconds=2)
    escalate: frozenset[str] = frozenset({
        "TaskonautHistoryAuthorizationDenied",
        "WorkspaceUnavailableError",
        "UnexpectedModelBehavior",
        "OutputTokenLimitExceeded",
        "UsageLimitExceeded",
    })


_DEFAULT_RETRY_POLICY = RetryPolicy()


class ToolCaller:
    """Runs one tool call and decides what a failure means for the turn."""

    def __init__(self, policy: RetryPolicy = _DEFAULT_RETRY_POLICY) -> None:
        self.policy = policy

    async def call(
        self,
        call: ToolCallPart,
        tool: ToolDefinition,
        args: dict[str, Any],
        handler: WrapToolExecuteHandler,
        *,
        once_only: bool = False,
    ) -> Any:
        for attempt in range(1, self.policy.attempts + 1):
            try:
                remaining = execution_budget.remaining()
                bound = TOOL_CALL_TIMEOUT_SECONDS
                if remaining is not None:
                    bound = min(bound, max(MIN_ATTEMPT_SECONDS, remaining))
                # Durable connector activities have their own bounded lifetime.
                # Do not cancel one midway through its dispatch on the shorter
                # generic tool timeout; an absolute attempt deadline still wins.
                if once_only:
                    bound = None if remaining is None else max(0, remaining)
                async with asyncio.timeout(bound):
                    return await handler(args)
            except asyncio.CancelledError:
                raise
            except (
                ApprovalRequired,
                CallDeferred,
                ModelRetry,
                RunCancelled,
                SkipModelRequest,
                SkipToolExecution,
                SkipToolValidation,
                ToolFailed,
            ):
                raise
            except Exception as error:
                cause = self._root_cause(error)
                if (
                    isinstance(error, ActivityError)
                    and isinstance(cause, ApplicationError)
                    and cause.type == "TaskonautGuidanceChanged"
                ):
                    raise ToolFailed(
                        "New guidance arrived before dispatch; this action did not execute."
                    ) from error

                tb = "".join(traceback.format_tb(cause.__traceback__)[-16:])
                log_event(
                    "tool_caller.unexpected_error",
                    f"Unexpected native tool error before its durable outcome: {type(cause).__name__}",
                    level="warn",
                    tool=call.tool_name,
                    error_type=type(cause).__name__,
                    attempt=attempt,
                    **({"stack": tb} if tb else {}),
                )
                outcome = self.outcome(cause, tool, attempt, once_only=once_only)
                if outcome is Outcome.RETRY:
                    await asyncio.sleep(self.policy.backoff.total_seconds() * attempt)
                    continue
                if outcome is Outcome.ESCALATE:
                    raise

                message = str(cause)
                sensitive_args = [
                    value
                    for key, value in args.items()
                    if isinstance(value, str)
                    and any(
                        marker in key.casefold()
                        for marker in ("auth", "credential", "password", "secret", "token", "api_key")
                    )
                ]
                message = str(redact(message, sensitive_args))[:300]
                error_type = (
                    cause.type or type(cause).__name__
                    if isinstance(cause, ApplicationError)
                    else type(cause).__name__
                )
                raise ToolFailed(f"{call.tool_name} failed ({error_type}): {message}") from error

        raise AssertionError("Tool call exited its retry loop without returning or raising.")

    def outcome(
        self, cause: BaseException, tool: ToolDefinition, attempt: int, *, once_only: bool = False,
    ) -> Outcome:
        root = self._root_cause(cause)
        # These are SDK termination decisions, including exhausted tool retries
        # and limits from a delegated run. Returning ToolFailed would let the
        # parent keep running after the SDK has explicitly stopped execution.
        if isinstance(root, (
            RunCancelled, CancelledError, asyncio.CancelledError, WorkspaceUnavailableError,
            UnexpectedModelBehavior, UsageLimitExceeded,
        )):
            return Outcome.ESCALATE

        error_type = root.type if isinstance(root, ApplicationError) and root.type else type(root).__name__
        if error_type in self.policy.escalate:
            return Outcome.ESCALATE

        if (
            isinstance(root, (TemporalTimeoutError, BuiltinTimeoutError, ConnectionError))
            and not once_only
            and read_only_tool(tool)
            and attempt < self.policy.attempts
            and self._fits_attempt_budget(attempt)
        ):
            return Outcome.RETRY
        return Outcome.TO_MODEL

    def _fits_attempt_budget(self, attempt: int) -> bool:
        """A repeat needs its backoff and a meaningful attempt left before the deadline."""
        remaining = execution_budget.remaining()
        if remaining is None:
            return True
        return remaining > self.policy.backoff.total_seconds() * attempt + MIN_ATTEMPT_SECONDS

    @staticmethod
    def _root_cause(error: BaseException) -> BaseException:
        while isinstance(error, ActivityError) and error.cause is not None:
            error = error.cause
        return error
