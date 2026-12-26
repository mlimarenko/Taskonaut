"""One durable execution owner. Pydantic AI owns every agent step."""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    ChildWorkflowError,
    WorkflowAlreadyStartedError,
    is_cancelled_exception,
)

with workflow.unsafe.imports_passed_through():
    # Connector descriptors are host-owned metadata. Load them before workflow
    # activation so lazy policy lookups do not reload adapters in the sandbox.
    import app.capabilities
    import app.connectors

    # The Piping adapter decrypts its selected credential and owns an HTTP
    # client. Load its dependencies in the worker process before workflow
    # activation so the sandbox never imports the Rust cryptography binding.
    import app.piping_mcp  # noqa: F401

    # Modal's import-time client setup belongs to the worker process. Workspace
    # I/O still runs in the native SDK's activities, never in workflow code.
    import modal  # noqa: F401
    from cryptography.fernet import Fernet  # noqa: F401
    from pydantic_ai import (
        Conversation,
        ConversationTypeAdapter,
        DeferredToolRequests,
        ModelRequestNode,
        RunCancelled,
    )
    from pydantic_ai._agent_graph import build_run_context
    from pydantic_ai.agent import AbstractAgent
    from pydantic_ai.durable_exec.temporal import AgentEventStream, PydanticAIWorkflow
    from pydantic_ai.exceptions import UserError
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.output import OutputSpec
    from pydantic_ai.run import AgentRun
    from pydantic_ai.usage import UsageLimits
    from pydantic_ai.workspaces import WorkspaceUnavailableError

    from .agent_graph_contracts import (
        AgentNode,
        ConditionNode,
        ConnectorRetry,
        DecisionNode,
        DeterministicNode,
        EvidenceGateNode,
        NodeResult,
        SubworkflowJoin,
        SubworkflowNode,
        SubworkflowPlan,
        WaitDecision,
        WaitNode,
        WorkspaceNode,
        graph_result_instruction,
        graph_result_output,
        subworkflow_workflow_id,
    )
    from .agent_messages import (
        AgentMail,
        MailObsolete,
        MailReady,
        model_message,
        read_agent_mail_v2,
        receipts,
    )
    from .computer_keepalive import Keepalive
    from .contracts import (
        DEFERRED_RESULTS,
        WORKSPACE_REF,
        CompletedTurn,
        PreparedTurn,
        RunScope,
        SteeringInput,
    )
    from .deployment_handoff import DeploymentHandoff
    from .failure_diagnostics import (
        capture_failure,
        exhausted_output_error,
        output_failure_notice,
        public_runtime_failure_message,
    )
    from .graph_frontier import GraphFrontier, GraphTerminalReceipt
    from .history_handoff import (
        HISTORY_HANDOFF,
        AgentCheckpoint,
        CheckpointSave,
        HistoryHandoff,
        HistoryLimits,
    )
    from .images import prompt_content
    from .input_identity import identified_prompt
    from .live_events import public_event_sink
    from .maintenance_workspace import MaintenanceResume, wait_reason
    from .product_continuation_errors import public_inference_message, public_preparation_message
    from .product_drain import DrainDecision
    from .runtime import current


def _is_missing_durable_reservation(error: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = error
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        if (
            isinstance(current, ApplicationError)
            and current.type == "ToolFailed"
            and "This connector write has no durable reservation." in str(current)
        ):
            return True
        cause = getattr(current, "cause", None) or current.__cause__
        current = cause if isinstance(cause, BaseException) else None
    return False


CONTROL = {
    "start_to_close_timeout": timedelta(seconds=60),
    "schedule_to_close_timeout": timedelta(minutes=3),
    "retry_policy": RetryPolicy(maximum_attempts=3),
}
PREPARE = {
    **CONTROL,
    "start_to_close_timeout": timedelta(minutes=20),
    "schedule_to_close_timeout": timedelta(minutes=20),
    "heartbeat_timeout": timedelta(seconds=30),
}
DETERMINISTIC = {
    **CONTROL,
    # A worker timeout is not proof that a remote write did not happen. The
    # separate recovery activity can only read its canonical settled receipt.
    "retry_policy": RetryPolicy(maximum_attempts=1),
}
DETERMINISTIC_SETTLEMENT_ALLOWANCE = timedelta(seconds=30)
DECISION = {
    # A paid Decisions answer is never retried by Temporal.
    "start_to_close_timeout": timedelta(minutes=10),
    "schedule_to_close_timeout": timedelta(minutes=10),
    "retry_policy": RetryPolicy(maximum_attempts=1),
}
MAINTENANCE_FILES = {
    "start_to_close_timeout": timedelta(minutes=17),
    "schedule_to_close_timeout": timedelta(minutes=20),
    "retry_policy": RetryPolicy(maximum_attempts=1),
}
MAINTENANCE_RESTORE = {
    # Lambda permits 3 minutes to run, 3 to bootstrap, then 15 to restore.
    # Leave bounded room for provider/storage requests and publication.
    "start_to_close_timeout": timedelta(minutes=25),
    "schedule_to_close_timeout": timedelta(minutes=30),
    "retry_policy": RetryPolicy(maximum_attempts=1),
}
# Readiness is a pure projection of durable visits. A refusal is the serial
# admission contract, never an uncertain effect, so it is not retried.
FRONTIER = {
    **CONTROL,
    "retry_policy": RetryPolicy(maximum_attempts=1),
}
# Bounded like the authored subworkflow fan-out. The frontier still owns which
# visits are ready; this only caps one dispatch wave.
MAX_CONCURRENT_ROOT_VISITS = 16
ROOT_VISIT_PATCH = "taskonaut-root-visits-v1"
SUBWORKFLOW_CHILD_FAILURE_PATCH = "taskonaut-subworkflow-child-failure-v1"
PUBLIC_STREAM_LIFETIME_PATCH = "taskonaut-turn-public-stream-lifetime-v1"
PREDICATE_WAIT_BUDGET_PATCH = "taskonaut-predicate-wait-budget-v1"


def _decode_history_handoff(value: HistoryHandoff | None) -> HistoryHandoff | None:
    # Temporal drops all hints when the recorded argument count omits a default.
    if isinstance(value, dict):
        return HISTORY_HANDOFF.validate_python(value)
    return value


@workflow.defn(name="TaskonautPydanticTurnV1")
class TurnWorkflow(PydanticAIWorkflow):
    __pydantic_ai_agents__: Sequence[AbstractAgent[Any, Any]] = ()

    @staticmethod
    def turn_workflow_id(turn_id: str) -> str:
        """The canonical top-level workflow identity assigned at admission."""
        return f"taskonaut-turn-{turn_id}"

    @staticmethod
    def root_visit_workflow_id(turn_id: str, ordinal: int) -> str:
        """The canonical child identity for one admitted root visit."""
        return f"taskonaut-root-visit:{turn_id}:{ordinal}"

    def require_root_visit_identity(self, turn_id: str, ordinal: int) -> None:
        """Only the canonical turn parent may run one canonical visit child."""
        info = workflow.info()
        parent = info.parent
        if (
            parent is None
            or parent.workflow_id != self.turn_workflow_id(turn_id)
            or info.workflow_id != self.root_visit_workflow_id(turn_id, ordinal)
        ):
            raise ApplicationError(
                "A root visit requires its canonical turn parent and child identity.",
                type="TaskonautRootVisitUnauthorized", non_retryable=True,
            )

    def require_subworkflow_identity(self, turn_id: str, invocation_id: str) -> None:
        """Bind a subworkflow child to its canonical persisted invocation identity."""
        if workflow.info().workflow_id != subworkflow_workflow_id(turn_id, invocation_id):
            raise ApplicationError(
                "A subworkflow child requires its canonical invocation identity.",
                type="TaskonautSubworkflowUnauthorized", non_retryable=True,
            )

    def require_caller_scope(self, prepared: PreparedTurn) -> None:
        """The prepared scope names the exact Temporal parent and invocation."""
        if self.invocation_id is not None and (
            prepared.scope.graph is None
            or prepared.scope.graph.invocation_id != self.invocation_id
        ):
            raise ApplicationError(
                "The prepared scope belongs to another subworkflow invocation.",
                type="TaskonautCallerUnauthorized", non_retryable=True,
            )
        expected = prepared.scope.caller_workflow_id
        if expected is not None:
            parent = workflow.info().parent
            if parent is None or parent.workflow_id != expected:
                raise ApplicationError(
                    "The prepared scope belongs to another Temporal caller.",
                    type="TaskonautCallerUnauthorized", non_retryable=True,
                )
        self.caller_authorized = True

    @workflow.init
    def __init__(
        self, turn_id: str, handoff: HistoryHandoff | None = None,
        invocation: str | None = None, root_visit: int | None = None,
    ):
        handoff = _decode_history_handoff(handoff)
        self.turn_id = turn_id
        self.invocation_id = invocation
        self.caller_authorized = False
        # A root visit child owns exactly one immutable visit ordinal.
        self.root_visit = root_visit
        # One probe per execution decides whether the admission is a DAG.
        self.root_dag: bool | None = None
        self.events = AgentEventStream(
            prior_state=handoff.stream_state if handoff else None,
            drain_timeout=timedelta(seconds=1),
        )
        self.stream_lives_with_execution = False
        self.event_handlers_settled = False
        self.agent_run: AgentRun[RunScope, str | NodeResult | DeferredToolRequests] | None = None
        self.scope: RunScope | None = None
        self.pending_agent_mail: list[int] = list(handoff.pending_agent_mail) if handoff else []
        self.enqueued_agent_mail: set[int] = set()
        self.mail_handlers: set[int] = set()
        self.mail_closing = False
        self.finished = False
        self.steered: set[str] = set(handoff.steered) if handoff else set()
        self.steering_handlers: set[str] = set()
        self.pending_steering: list[str] = list(handoff.pending_steering) if handoff else []
        self.handing_off = False
        self.maintenance_notice = 0
        self.graph_wait_id: str | None = None
        self.graph_wait_notice = 0
        self.deployment_handoff = handoff.pending_deployment_handoff if handoff else None
        self.previous_deployment_handoff = handoff.deployment_handoff if handoff else None

    @workflow.signal
    def wake_graph_wait(self, wait_id: str) -> None:
        """A matching hint wakes the persisted check; it supplies no authority."""
        if wait_id == self.graph_wait_id:
            self.graph_wait_notice += 1

    @workflow.signal
    def checkpoint_handoff(self, request: DeploymentHandoff) -> None:
        if (
            request != self.previous_deployment_handoff
            and request.applies_to(workflow.info().get_current_deployment_version())
        ):
            self.deployment_handoff = request

    @workflow.query
    def deployment_checkpoint(self) -> dict[str, Any]:
        version = workflow.info().get_current_deployment_version()
        return {
            "deployment_name": version.deployment_name if version else None,
            "build_id": version.build_id if version else None,
            "request_id": self.deployment_handoff.request_id if self.deployment_handoff else None,
            "previous_request_id": (
                self.previous_deployment_handoff.request_id if self.previous_deployment_handoff else None
            ),
            "saving": self.handing_off,
        }

    @workflow.signal
    def maintenance_changed(self, generation: int) -> None:
        # A signal is only a wake-up hint; the activity rechecks persisted CAS
        # intent. Duplicate, delayed or future hints never authorize execution.
        if type(generation) is int and generation >= 0:
            self.maintenance_notice += 1

    async def maintenance_checkpoint(self, turn_id: str, boundary: str) -> None:
        while True:
            notice = self.maintenance_notice
            decision = await workflow.execute_activity(
                "taskonaut_product_drain_checkpoint_v1", args=[turn_id, boundary],
                result_type=DrainDecision, **CONTROL,
            )
            if not decision.paused:
                return
            if decision.generation < 0:
                raise ApplicationError("The maintenance control row is missing.", non_retryable=True)
            if self.invocation_id is not None or self.root_visit is not None:
                # An already admitted bounded child or dispatched root visit may
                # finish its current work under a running/unparked root. Neither
                # parks the root or writes a root snapshot; a stopped, parked or
                # foreign owner is already refused by checkpoint_owner.
                return
            await workflow.wait_condition(lambda notice=notice: self.maintenance_notice != notice)

    async def keep_computer_alive(self, scope: RunScope) -> None:
        while True:
            try:
                state = await workflow.execute_activity(
                    "taskonaut_keep_computer_alive_v1", scope, result_type=Keepalive,
                    start_to_close_timeout=timedelta(seconds=20),
                    schedule_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
            except ActivityError as error:
                if is_cancelled_exception(error):
                    raise asyncio.CancelledError from error
                # Do not confuse a maintenance transport failure with a failed
                # agent action, or keep a worker activity slot while waiting.
                workflow.logger.warning("Active computer maintenance will retry.")
                state = Keepalive(True)
            if not state.active:
                return
            await workflow.sleep(state.delay)

    async def resume_maintenance_workspace(self, handoff: HistoryHandoff) -> AgentCheckpoint:
        previous = workflow.info().continued_run_id
        if previous is None:
            raise ValueError("A maintenance workspace requires its direct workflow continuation.")
        while True:
            notice = self.maintenance_notice
            try:
                state = await workflow.execute_activity(
                    "taskonaut_load_maintenance_checkpoint_v1",
                    args=[self.turn_id, handoff.checkpoint, previous],
                    result_type=MaintenanceResume, **MAINTENANCE_RESTORE,
                )
            except ActivityError as error:
                if (
                    isinstance(error.cause, ApplicationError)
                    and error.cause.type == "TaskonautMaintenanceRestorePending"
                ):
                    await workflow.sleep(5)
                    continue
                raise
            if not state.paused:
                if state.checkpoint is None:
                    raise ValueError("The maintenance continuation has no verified workspace binding.")
                return state.checkpoint
            await workflow.wait_condition(lambda notice=notice: self.maintenance_notice != notice)

    async def preserve_maintenance_workspace(
        self, checkpoint: AgentCheckpoint, boundary: str,
    ) -> CheckpointSave:
        """Keep the live graph quiescent when a lease/provider refuses capture."""
        while True:
            notice = self.maintenance_notice
            try:
                return await workflow.execute_activity(
                    "taskonaut_save_maintenance_checkpoint_v1",
                    args=[checkpoint, boundary],
                    result_type=CheckpointSave, **MAINTENANCE_FILES,
                )
            except ActivityError as error:
                if is_cancelled_exception(error):
                    raise asyncio.CancelledError from error
                if error.cause is None or wait_reason(error.cause) is None:
                    raise
                workflow.logger.warning("Workspace capture is blocked; the settled graph remains waiting.")
            # A lease expiry or provider recovery need not change the maintenance
            # generation. A durable timer makes those cases retryable as well.
            try:
                await workflow.wait_condition(
                    lambda notice=notice: self.maintenance_notice != notice,
                    timeout=timedelta(seconds=5),
                )
            except TimeoutError:
                pass

    @workflow.signal
    async def agent_message(self, message_id: int) -> None:
        if message_id in self.enqueued_agent_mail or message_id in self.mail_handlers:
            return
        if message_id not in self.pending_agent_mail:
            self.pending_agent_mail.append(message_id)
        if self.handing_off:
            return
        self.mail_handlers.add(message_id)
        try:
            # Signal order is durable. Preserve it while loading encrypted
            # payloads so a quick completion read cannot overtake progress.
            await workflow.wait_condition(lambda: (
                self.finished or self.handing_off or self.mail_closing
                or (self.agent_run is not None and self.pending_agent_mail[0] == message_id)
            ))
            if (
                self.finished or self.handing_off or self.mail_closing
                or self.agent_run is None or self.scope is None
            ):
                return
            mail = await self.load_agent_mail(message_id)
            if self.handing_off or self.finished or self.mail_closing:
                return
            if mail is not None:
                try:
                    self.agent_run.enqueue(model_message(mail), priority="asap")
                except UserError:
                    return  # Preserve durable mail without starting another turn.
                self.enqueued_agent_mail.add(message_id)
            self.pending_agent_mail.remove(message_id)
        finally:
            self.mail_handlers.discard(message_id)

    async def load_agent_mail(self, message_id: int) -> AgentMail | None:
        """Resolve the queue head without surrendering ownership on a failed read."""
        while True:
            if self.finished or self.handing_off or self.mail_closing:
                return None
            try:
                result = await workflow.execute_activity(
                    read_agent_mail_v2, args=[self.scope, message_id], **CONTROL,
                )
                if isinstance(result, MailReady):
                    return result.mail
                if isinstance(result, MailObsolete):
                    return None
                # Unavailable is a live authorization refusal, not a receipt.
            except ActivityError:
                workflow.logger.warning("Agent mail read failed; retaining delivery intent.")
            if self.finished or self.handing_off or self.mail_closing:
                return None
            # Retry through Temporal, without waking the model or delaying
            # shutdown/history handoff behind a non-interruptible timer.
            with suppress(TimeoutError):
                await workflow.wait_condition(
                    lambda: self.finished or self.handing_off or self.mail_closing, timeout=5,
                )

    @asynccontextmanager
    async def agent_visit_lifetime(self) -> AsyncGenerator[None]:
        # Replay older histories with the original SDK close at each visit.
        async with (nullcontext() if self.stream_lives_with_execution else self.events):
            try:
                yield
            except BaseException as error:
                if self.stream_lives_with_execution:
                    self.finished = True
                if diagnostic := exhausted_output_error(error):
                    raise diagnostic from None
                raise
            finally:
                self.mail_closing = True
                if self.stream_lives_with_execution:
                    # Settle inputs before the next agent takes over, without
                    # detaching the readers of the current Temporal execution.
                    await workflow.wait_condition(
                        lambda: not self.mail_handlers and not self.steering_handlers,
                    )

    async def settle_event_handlers(self) -> None:
        """Release read-only stream polls before waiting for every handler.

        A Workflow Stream poll is a long-running update handler, so the workflow
        cannot observe ``all_handlers_finished`` while one is parked.
        ``detach_pollers`` is the SDK's documented release for read-only polls;
        mutating signal handlers and required delivery still settle below.
        """
        self.events.stream.detach_pollers()
        await workflow.wait_condition(workflow.all_handlers_finished)
        self.event_handlers_settled = True

    @workflow.signal
    async def steer(self, turn_id: str) -> None:
        if turn_id in self.steered:
            return
        if turn_id not in self.pending_steering:
            self.pending_steering.append(turn_id)
        if self.handing_off:
            return
        self.steered.add(turn_id)
        self.steering_handlers.add(turn_id)
        try:
            await self.settle_steering_input(turn_id)
        finally:
            self.steering_handlers.discard(turn_id)

    async def settle_steering_input(self, turn_id: str) -> None:
        try:
            value = await workflow.execute_activity(
                "taskonaut_prepare_steering_v1",
                args=[self.turn_id, turn_id], result_type=SteeringInput, **CONTROL,
            )
        except ActivityError:
            self.steered.discard(turn_id)
            if not self.handing_off:
                self.pending_steering.remove(turn_id)
            workflow.logger.warning("Steering preparation did not settle; the saved input remains pending.")
            return
        await workflow.wait_condition(lambda: self.agent_run is not None or self.finished)
        if self.handing_off:
            self.steered.discard(turn_id)
            return
        enqueue_id = None
        if not self.finished and self.agent_run is not None:
            try:
                content = prompt_content(value.prompt, value.images) or ""
                content = identified_prompt(content, value.turn_id, self.turn_id)
                enqueue_id = self.agent_run.enqueue(
                    ModelRequest(
                        parts=[UserPromptPart(content=content)],
                        metadata={
                            "taskonaut_input_id": value.turn_id, "taskonaut_parent_turn_id": self.turn_id,
                        },
                    ),
                    priority=value.mode,
                )
            except UserError:
                pass  # Native final drain won the race; preserve it as a queued follow-up.
        await workflow.execute_activity(
            "taskonaut_steering_receipt_v1", args=[turn_id, enqueue_id], **CONTROL
        )
        self.pending_steering.remove(turn_id)

    @workflow.run
    async def run(
        self, turn_id: str, handoff: HistoryHandoff | None = None,
        invocation: str | None = None, root_visit: int | None = None,
    ) -> dict:
        self.stream_lives_with_execution = workflow.patched(PUBLIC_STREAM_LIFETIME_PATCH)
        try:
            return await self._run_turn(turn_id, handoff, invocation, root_visit)
        finally:
            # Normal settlement and continue-as-new already drain their
            # readers before saving the answer or taking the handoff snapshot.
            if self.stream_lives_with_execution and not self.event_handlers_settled:
                self.finished = True
                await self.settle_event_handlers()

    async def _run_turn(
        self, turn_id: str, handoff: HistoryHandoff | None,
        invocation: str | None, root_visit: int | None,
    ) -> dict:
        handoff = _decode_history_handoff(handoff)
        if root_visit is None:
            root_visit = self.root_visit
        if root_visit is not None:
            # One isolated root visit per child workflow. Only the canonical
            # turn parent may start its canonical ordinal child; a direct
            # top-level start or a foreign parent fails before any work.
            self.require_root_visit_identity(turn_id, root_visit)
            self.root_visit = root_visit
            self.finished = False
            return await self.run_visit(turn_id, handoff, root_visit=root_visit)
        if invocation is not None:
            self.require_subworkflow_identity(turn_id, invocation)
        # Each visit uses the same native iterator and lifecycle below. Only a
        # committed structured handoff may advance this serial coordinator.
        while True:
            self.finished = False
            # The patch marker keeps every recorded serial history on its exact
            # original command path. Only a new execution may probe readiness.
            result = await self.run_visit(
                turn_id, handoff,
                coordinate=handoff is None and workflow.patched(ROOT_VISIT_PATCH),
            )
            if result.get("status") != "graph_continue":
                return result
            handoff = None

    async def run_visit(
        self, turn_id: str, handoff: HistoryHandoff | None = None, *,
        root_visit: int | None = None, coordinate: bool = False,
    ) -> dict:
        self.root_visit = root_visit
        parent = workflow.info().parent if workflow.in_workflow() else None
        parent_workflow_id = parent.workflow_id if parent is not None else None
        prepared: PreparedTurn | None = None
        keepalive: asyncio.Task[None] | None = None
        try:
            if self.deployment_handoff and not self.deployment_handoff.applies_to(
                workflow.info().get_current_deployment_version(),
            ):
                self.deployment_handoff = None
            if not (handoff is not None and handoff.maintenance_workspace):
                await self.maintenance_checkpoint(turn_id, "before_prepare")
            resumed: AgentCheckpoint | None = None
            if handoff is not None and handoff.maintenance_workspace:
                resumed = await self.resume_maintenance_workspace(handoff)
                prepared = resumed.prepared
            elif handoff is not None:
                resumed = await workflow.execute_activity(
                    "taskonaut_load_history_checkpoint_v1",
                    args=[turn_id, handoff.checkpoint, parent_workflow_id, True],
                    result_type=AgentCheckpoint, **CONTROL,
                )
                assert resumed is not None
                prepared = resumed.prepared
            else:
                if root_visit is not None:
                    # The root visit scope binds one explicit ready ordinal.
                    prepare_args = [
                        turn_id, False, self.invocation_id, root_visit, parent_workflow_id, True,
                    ]
                elif self.invocation_id is not None:
                    prepare_args = [
                        turn_id, False, self.invocation_id, None, parent_workflow_id, True,
                    ]
                else:
                    prepare_args = [turn_id, True, None, None, parent_workflow_id, True]
                prepared = await workflow.execute_activity(
                    "taskonaut_prepare_turn_v1",
                    args=prepare_args, result_type=PreparedTurn, **PREPARE,
                )
            if prepared is None:
                raise ValueError("Turn preparation returned no authorized input.")
            self.require_caller_scope(prepared)
            if prepared.scope.acceptance_review_id is None and prepared.scope.graph is None:
                raise PermissionError("This task has no published graph admission. Submit a newly authorized root turn.")
            if root_visit is not None:
                # A resumed root visit owns exactly the binding saved in its
                # checkpoint. A different ordinal, run or child invocation must
                # fail instead of falling into the serial coordinator.
                binding = prepared.scope.graph
                if (
                    binding is None
                    or binding.visit != root_visit
                    or binding.run_id != turn_id
                    or binding.invocation_id is not None
                ):
                    raise ApplicationError(
                        "The resumed root visit does not match its saved binding.",
                        type="TaskonautRootVisitBindingChanged", non_retryable=True,
                    )
            if (
                coordinate and self.invocation_id is None and handoff is None and resumed is None
                and prepared.scope.acceptance_review_id is None
                and prepared.scope.graph is not None
                and self.root_dag is None
            ):
                # The shipped frontier is the only scheduling source. A serial
                # admission answers its own typed status and keeps the recorded
                # cursor path; any authority failure stays an error.
                frontier = await self.root_frontier(turn_id)
                self.root_dag = frontier.status != "serial"
                if self.root_dag:
                    return await self.coordinate_root_visits(turn_id, frontier, prepared)
            if prepared.scope.acceptance_review_id is None and resumed is None:
                prepared = await workflow.execute_activity(
                    "taskonaut_begin_graph_visit_v1", prepared, result_type=PreparedTurn, **CONTROL,
                )
                assert prepared is not None
            if prepared.scope.acceptance_review_id is None and resumed is not None:
                prepared = await workflow.execute_activity(
                    "taskonaut_resume_graph_context_v1", prepared, result_type=PreparedTurn, **CONTROL,
                )
                assert prepared is not None
            self.require_caller_scope(prepared)
            if (prepared.graph_node is None or isinstance(prepared.graph_node, AgentNode)) and (
                prepared.scope.graph is None or prepared.scope.graph.invocation_id is None
                or prepared.workspace is not None
            ):
                keepalive = asyncio.create_task(self.keep_computer_alive(prepared.scope))
            limits = await workflow.execute_activity(
                "taskonaut_history_limits_v1", result_type=HistoryLimits, **CONTROL,
            )
            runtime = current()
            conversation = (
                ConversationTypeAdapter.validate_json(resumed.conversation) if resumed else
                ConversationTypeAdapter.validate_json(prepared.conversation)
                if prepared.conversation else Conversation(conversation_id=prepared.scope.conversation_id)
            )
            workspace_value = resumed.workspace if resumed else prepared.workspace
            workspace = (
                WORKSPACE_REF.validate_python(workspace_value)
                if workspace_value else None
            )
            deferred_results = (
                DEFERRED_RESULTS.validate_python(prepared.deferred_results)
                if prepared.deferred_results and resumed is None else None
            )
            initial_requests = conversation.usage.requests
            checkpoint_ref: str | None = None
            checkpoint_release: DeploymentHandoff | None = None
            checkpoint_maintenance = False
            if prepared.graph_node is not None and not isinstance(prepared.graph_node, AgentNode):
                return await self.run_non_agent_node(prepared, conversation, workspace_value)


            output_spec: OutputSpec[str | NodeResult | DeferredToolRequests] = (
                [graph_result_output(prepared.graph_node, prepared.contract_outcomes, prepared.artifact_outputs), DeferredToolRequests]
                if prepared.scope.graph else [str, DeferredToolRequests]
            )
            node_prompt = None if resumed else prompt_content(prepared.prompt, prepared.images)
            if node_prompt is not None and prepared.guidance_input_id:
                node_prompt = identified_prompt(node_prompt, prepared.guidance_input_id, turn_id)
            async with (
                self.agent_visit_lifetime(),
                public_event_sink(self.events.stream),
                (runtime.acceptance_agent if prepared.scope.acceptance_review_id else runtime.agent).iter(
                    node_prompt,
                    conversation=conversation,
                    run_id=prepared.scope.root_run_id,
                    model=runtime.models[prepared.scope.model],
                    output_type=output_spec,
                    instructions=((getattr(prepared.graph_node, "instructions", "")
                                     + graph_result_instruction(
                                         prepared.graph_node, prepared.contract_outcomes, prepared.chat_final_outcomes,
                                     ))
                                  if prepared.graph_node else None),
                    deps=prepared.scope,
                    deferred_tool_results=deferred_results,
                    # Capability hooks write the native tool receipt here; the SDK
                    # drops an empty dict, and a run without a metadata dict would
                    # strand the receipt on a hook copy instead of the tool wire.
                    metadata={
                        "taskonaut_turn_id": self.turn_id,
                        **({"taskonaut_correct_handoff": True} if resumed and resumed.correct_handoff else {}),
                        **({"taskonaut_chat_started_at": prepared.chat_started_at} if prepared.chat_started_at else {}),
                    },
                    workspace=workspace,
                    usage_limits=UsageLimits(
                        request_limit=None,
                    ),
                ) as agent_run,
            ):
                self.agent_run = agent_run
                self.scope = prepared.scope
                if resumed is not None:
                    # These are the pinned SDK's exported graph/context records.
                    # Carry budgets and step IDs instead of granting fresh retries.
                    agent_run.ctx.state.run_step = resumed.run_step
                    agent_run.ctx.state.output_retries_used = resumed.output_retries_used
                    agent_run.ctx.deps.tool_manager.ctx = replace(
                        build_run_context(agent_run.ctx), run_step=-1, retries=resumed.tool_retries,
                    )
                for steering_id in list(self.pending_steering):
                    await self.steer(steering_id)
                for message_id in list(self.pending_agent_mail):
                    await self.agent_message(message_id)
                # This is the public SDK iterator, not another model/tool dispatch loop.
                boundary = 0
                async for node in agent_run:
                    # This is an SDK graph boundary, not another agent loop.
                    # A running delegation batch settles before this returns.
                    # Completed answers/deferrals still finish their bookkeeping.
                    maintenance_generation = None
                    # A new SDK run can resume a settled request, carrying its
                    # original tool results and retry budgets. Do not snapshot
                    # an unfinished model/tool batch.
                    if (
                        agent_run.result is None and isinstance(node, ModelRequestNode)
                        and not agent_run.pending_messages
                    ):
                        decision = await workflow.execute_activity(
                            "taskonaut_maintenance_boundary_v1",
                            args=(
                                [turn_id, f"native_node:{boundary}", prepared.scope]
                                if self.root_visit is not None else [turn_id, f"native_node:{boundary}"]
                            ),
                            result_type=DrainDecision, **CONTROL,
                        )
                        if (
                            decision.paused and self.root_visit is None
                            and self.invocation_id is None
                        ):
                            # An invoked child may finish under the running root;
                            # it never enters the root workspace snapshot path.
                            maintenance_generation = decision.generation
                    if (
                        limits is not None and isinstance(node, ModelRequestNode)
                        and (maintenance_generation is not None or agent_run.usage.requests > initial_requests)
                        and not agent_run.pending_messages
                        and (
                            maintenance_generation is not None or self.history_full(limits)
                            or self.deployment_handoff is not None
                        )
                    ):
                        # No model request or tool batch is active here. Freeze
                        # steering before the first await; later signals carry
                        # into the next execution without an enqueue receipt.
                        self.handing_off = True
                        # Poll handlers do not mutate the agent. Keep them live
                        # until persistence succeeds; detaching is irreversible.
                        await workflow.wait_condition(
                            lambda: not self.steered.intersection(self.pending_steering) and not self.mail_handlers,
                        )
                        checkpoint = self.checkpoint(prepared, agent_run, node)
                        checkpoint.deployment_handoff = self.deployment_handoff
                        checkpoint.allow_history_only = self.history_full(limits)
                        try:
                            if maintenance_generation is not None:
                                saved = await self.preserve_maintenance_workspace(
                                    checkpoint, f"native_node:{boundary}",
                                )
                            else:
                                saved = await workflow.execute_activity(
                                    "taskonaut_save_history_checkpoint_v1",
                                    checkpoint,
                                    result_type=CheckpointSave, **CONTROL,
                                )
                        except ActivityError as error:
                            if maintenance_generation is not None:
                                raise  # Only cancellation/authority failures escape the waiting loop.
                            if (
                                isinstance(error.cause, ApplicationError)
                                and error.cause.type == "TaskonautHistoryAuthorizationDenied"
                            ):
                                raise
                            workflow.logger.warning(
                                "History checkpoint could not be saved; continuing the live agent.",
                            )
                            saved = CheckpointSave()
                        if saved.reference is not None:
                            checkpoint_ref = saved.reference
                            checkpoint_maintenance = maintenance_generation is not None
                            # Recorded v1 saves lack deployment_allowed. Their
                            # successful reference already passed the v1 gate.
                            checkpoint_release = (
                                checkpoint.deployment_handoff
                                if not checkpoint_maintenance and saved.deployment_allowed is not False else None
                            )
                            await self.settle_event_handlers()
                            break
                        # An uncertain receipt or storage outage must not turn
                        # a still-live read/finalization path into a failed turn.
                        self.handing_off = False
                        for steering_id in list(self.pending_steering):
                            await self.steer(steering_id)
                        for message_id in list(self.pending_agent_mail):
                            await self.agent_message(message_id)
                    boundary += 1
                result = agent_run.result
                if result is None and checkpoint_ref is None:
                    raise RuntimeError("The SDK ended without a run result.")
            if checkpoint_ref is not None:
                if keepalive is not None:
                    keepalive.cancel()
                    with suppress(asyncio.CancelledError):
                        await keepalive
                    keepalive = None
                await self.settle_event_handlers()
                continue_args: list[Any] = [
                    turn_id, HistoryHandoff(
                        checkpoint=checkpoint_ref, stream_state=self.events.stream.get_state(),
                        steered=sorted(self.steered), pending_steering=list(self.pending_steering),
                        pending_agent_mail=list(self.pending_agent_mail),
                        deployment_handoff=checkpoint_release or self.previous_deployment_handoff,
                        # A signal can arrive while the snapshot is being
                        # saved. Carry the latest unconsumed intent after
                        # handlers settle; do not grant it an unchecked
                        # version change on that already-saved snapshot.
                        pending_deployment_handoff=(
                            self.deployment_handoff
                            if self.deployment_handoff != checkpoint_release else None
                        ),
                        maintenance_workspace=checkpoint_maintenance,
                    ),
                    self.invocation_id,
                ]
                if self.root_visit is not None:
                    # Preserve the ordinal only for root-visit children; serial
                    # and invocation runs keep their recorded three-argument wire.
                    continue_args.append(self.root_visit)
                workflow.continue_as_new(
                    args=continue_args,
                    # Ordinary history rollover retains its pinned version.
                    # Only an explicit request may select the deployment's
                    # reviewed current/ramping destination at this boundary.
                    initial_versioning_behavior=(
                        workflow.ContinueAsNewVersioningBehavior.USE_RAMPING_VERSION
                        if checkpoint_release is not None else None
                    ),
                )
            assert result is not None
            reference = (
                WORKSPACE_REF.dump_python(result.workspace.ref, mode="json")
                if result.workspace.ref else None
            )
            return await self.settle_visit(
                prepared, result.output, result.conversation, reference,
                asdict(result.usage),
            )
        except RunCancelled as error:
            self.finished = True
            if self.root_visit is not None:
                # A branch never settles the shared turn; its failure is the
                # parent's single terminal decision.
                raise ApplicationError(
                    "The root visit was cancelled.", type="RunCancelled", non_retryable=True,
                ) from error
            if self.invocation_id is not None:
                if self.caller_authorized:
                    with suppress(ActivityError):
                        await workflow.execute_activity(
                            "taskonaut_cancel_graph_invocation_v1",
                            args=[self.turn_id, self.invocation_id, "cancelled"], **CONTROL,
                        )
                raise ApplicationError(
                    "The child invocation was cancelled.", type="RunCancelled", non_retryable=True,
                ) from error
            conversation = ConversationTypeAdapter.dump_json(Conversation(
                messages=error.all_messages(), usage=error.usage,
                conversation_id=prepared.scope.conversation_id if prepared else turn_id,
            )).decode()
            await workflow.execute_activity(
                "taskonaut_stopped_turn_v1", args=[turn_id, conversation], **CONTROL
            )
            return {"turn_id": turn_id, "status": "stopped"}
        except asyncio.CancelledError as error:
            self.finished = True
            if self.root_visit is not None:
                raise
            if self.invocation_id is not None:
                if self.caller_authorized:
                    with suppress(ActivityError):
                        await asyncio.shield(workflow.execute_activity(
                            "taskonaut_cancel_graph_invocation_v1",
                            args=[self.turn_id, self.invocation_id, "cancelled"], **CONTROL,
                        ))
                raise
            cancelled = RunCancelled.from_cancellation(error)
            conversation = None
            if cancelled is not None and prepared is not None:
                conversation = ConversationTypeAdapter.dump_json(Conversation(
                    messages=cancelled.all_messages(), usage=cancelled.usage,
                    conversation_id=prepared.scope.conversation_id,
                )).decode()
            await asyncio.shield(workflow.execute_activity(
                "taskonaut_stopped_turn_v1", args=[turn_id, conversation], **CONTROL
            ))
            # Temporal remains the cancellation and recovery authority.
            raise
        except Exception as error:
            self.finished = True
            if self.root_visit is not None:
                # The parent fails the run once, after every owned child settles.
                if isinstance(error, ApplicationError):
                    raise
                raise ApplicationError(
                    "The root visit failed; inspect its durable receipt.",
                    type=type(error).__name__, non_retryable=True,
                ) from error
            if self.invocation_id is not None:
                if not self.caller_authorized:
                    # A rejected/foreign caller must not settle the invocation it
                    # merely names. Identity refusal stays a workflow failure.
                    if isinstance(error, ApplicationError):
                        raise
                    raise ApplicationError(
                        "The child invocation caller was not authorized; no receipt was changed.",
                        type="TaskonautCallerUnauthorized", non_retryable=True,
                    ) from error
                with suppress(ActivityError):
                    await workflow.execute_activity(
                        "taskonaut_fail_graph_invocation_v1",
                        args=[self.turn_id, self.invocation_id, self.invocation_error_code(error)], **CONTROL,
                    )
                if isinstance(error, ApplicationError):
                    raise
                raise ApplicationError(
                    "The child invocation failed; inspect its durable receipt.",
                    type=type(error).__name__, non_retryable=True,
                ) from error
            message = (
                "The conversation's computer is no longer available. "
                "Your saved answers and downloads are preserved."
            ) if isinstance(error, WorkspaceUnavailableError) else (
                "The agent could not complete this turn. "
                "Inspect the saved activity before repeating a possibly completed action."
            )
            message = output_failure_notice(error) or public_preparation_message(error) or message
            message = public_inference_message(error) or public_runtime_failure_message(error) or message
            if prepared is not None:
                # Capture before failure settlement clears active ownership. A
                # capture failure must never prevent the original error settling.
                with suppress(ActivityError):
                    await workflow.execute_activity(
                        "taskonaut_preserve_failed_workspace_v1", turn_id,
                        start_to_close_timeout=timedelta(
                            minutes=17 if prepared.workspace and prepared.workspace.get("provider") == "lambda" else 3,
                        ),
                        retry_policy=RetryPolicy(maximum_attempts=1),
                    )
            await workflow.execute_activity(
                "taskonaut_fail_turn_v1",
                args=[turn_id, message, capture_failure(error)],
                **CONTROL,
            )
            if isinstance(error, ApplicationError):
                raise
            raise ApplicationError(
                "The agent turn failed; inspect its recorded activity before retrying.",
                type=type(error).__name__, non_retryable=True,
            ) from error
        finally:
            # Keep maintenance running through answer/checkpoint settlement,
            # including deferred answers, but never beyond this execution.
            if keepalive is not None:
                keepalive.cancel()
                with suppress(asyncio.CancelledError):
                    await keepalive

    async def root_frontier(self, turn_id: str) -> GraphFrontier:
        """Read the typed durable frontier; a serial admission answers 'serial'."""
        return await workflow.execute_activity(
            "taskonaut_graph_frontier_v1", turn_id, result_type=GraphFrontier, **FRONTIER,
        )

    async def coordinate_root_visits(
        self, turn_id: str, frontier: GraphFrontier, prepared: PreparedTurn,
    ) -> dict:
        """Ready visits run as children; durable receipts, not local timing, settle."""
        dispatched: set[int] = set()
        active: dict[int, Any] = {}
        failures: dict[int, tuple[str, dict | None]] = {}
        while True:
            if frontier.status == "completed":
                if active:
                    # A durable visit may already hold its output while its
                    # handle is still delivering the result. Never settle or
                    # cancel from this partial local view.
                    await self.drain_root_visits(turn_id, active, failures)
                    frontier = await self.active_frontier(turn_id)
                    continue
                return await self.settle_root_run(turn_id, prepared)
            if frontier.status == "blocked":
                if active:
                    await self.drain_root_visits(turn_id, active, failures)
                    frontier = await self.active_frontier(turn_id)
                    continue
                return await self.fail_root_run(
                    turn_id, "The graph is blocked: " + (frontier.reason or "no ready visit."),
                    status="blocked",
                )
            if (failed := next((ordinal for ordinal in frontier.ready_visits if ordinal in failures), None)) is not None:
                await self.cancel_root_visits(active)
                message, diagnostics = failures[failed]
                return await self.fail_root_run(
                    turn_id, message, status="failed", diagnostics=diagnostics,
                )
            ready = [ordinal for ordinal in frontier.ready_visits if ordinal not in dispatched]
            if ready or active:
                if not active and dispatched.isdisjoint(frontier.ready_visits):
                    # The prior children settled their individual results. No live SDK
                    # or mutable child workspace has to cross the worker shutdown.
                    await self.maintenance_checkpoint(turn_id, "root_frontier")
                else:
                    # An AlreadyStarted visit without a local handle also owns work.
                    intent = await workflow.execute_activity(
                        "taskonaut_product_drain_checkpoint_v1", args=[turn_id, "root_frontier", True],
                        result_type=DrainDecision, **CONTROL,
                    )
                    if intent.paused:
                        if active:
                            await self.drain_root_visits(turn_id, active, failures)
                        else:
                            await workflow.sleep(timedelta(seconds=1))
                        frontier = await self.active_frontier(turn_id)
                        continue
            for ordinal in ready[: max(0, MAX_CONCURRENT_ROOT_VISITS - len(active))]:
                dispatched.add(ordinal)
                handle = await self.start_root_visit(turn_id, ordinal)
                if handle is not None:
                    active[ordinal] = handle
            if not active:
                if any(ordinal in frontier.ready_visits for ordinal in dispatched):
                    # A duplicate identity owns this visit elsewhere. Wait for
                    # the durable settlement; a second start would repeat it.
                    await workflow.sleep(timedelta(seconds=1))
                    frontier = await self.active_frontier(turn_id)
                    continue
                raise ApplicationError(
                    "A ready graph visit has no dispatchable identity.", non_retryable=True,
                )
            done, _ = await workflow.wait(
                list(active.values()), return_when=asyncio.FIRST_COMPLETED,
            )
            for ordinal in sorted(
                ordinal for ordinal, handle in active.items() if handle in done
            ):
                await self.record_root_visit(turn_id, ordinal, active.pop(ordinal), failures)
            frontier = await self.active_frontier(turn_id)

    async def drain_root_visits(
        self, turn_id: str, active: dict[int, Any], failures: dict[int, tuple[str, dict | None]],
    ) -> None:
        """Wait for every expected handle before any terminal decision."""
        if not active:
            return
        await workflow.wait(list(active.values()), return_when=asyncio.ALL_COMPLETED)
        for ordinal in sorted(active):
            await self.record_root_visit(turn_id, ordinal, active.pop(ordinal), failures)

    @staticmethod
    async def record_root_visit(
        turn_id: str, ordinal: int, handle: Any, failures: dict[int, tuple[str, dict | None]],
    ) -> None:
        from .failure_diagnostics import capture_failure

        try:
            result = await handle
        except (ChildWorkflowError, asyncio.CancelledError) as error:
            message = (
                output_failure_notice(error) or public_preparation_message(error)
                or public_inference_message(error)
                or "A root visit ended before its durable result."
            )
            failures[ordinal] = (message, capture_failure(error))
            return
        outcome = TurnWorkflow.root_visit_outcome(result)
        graph = outcome.get("scope", {}).get("graph") if outcome is not None else None
        if outcome is None or outcome.get("ordinal") != ordinal or (
            not isinstance(graph, dict) or graph.get("run_id") != turn_id
        ):
            failures[ordinal] = ("A root visit child returned another receipt.", None)

    @staticmethod
    async def cancel_root_visits(active: dict[int, Any]) -> None:
        """``ChildWorkflowHandle`` is an ``asyncio.Task``: cancel is synchronous."""
        handles = list(active.values())
        for handle in handles:
            handle.cancel()
        for handle in handles:
            try:
                await handle
            except (ChildWorkflowError, asyncio.CancelledError):
                pass
        active.clear()

    async def active_frontier(self, turn_id: str) -> GraphFrontier:
        frontier = await self.root_frontier(turn_id)
        if frontier.status == "serial":
            raise ApplicationError(
                "The active graph admission is no longer a DAG.", non_retryable=True,
            )
        return frontier

    async def start_root_visit(self, turn_id: str, ordinal: int):
        """Start one visit under its durable root+ordinal identity."""
        try:
            return await workflow.start_child_workflow(
                TurnWorkflow.run,
                args=[turn_id, None, None, ordinal],
                id=self.root_visit_workflow_id(turn_id, ordinal),
                task_queue=workflow.info().task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                cancellation_type=workflow.ChildWorkflowCancellationType.WAIT_CANCELLATION_COMPLETED,
                parent_close_policy=workflow.ParentClosePolicy.REQUEST_CANCEL,
            )
        except WorkflowAlreadyStartedError:
            # The deterministic identity already owns this visit; the durable
            # frontier and its receipt, not a local handle, remain authoritative.
            return None

    @staticmethod
    def root_visit_outcome(result: Any) -> dict[str, Any] | None:
        """Accept only a child's complete visit receipt, never a shared answer."""
        if not isinstance(result, dict) or result.get("status") != "visit_complete":
            return None
        if not isinstance(result.get("scope"), dict) or not isinstance(result.get("output"), dict):
            return None
        if not isinstance(result.get("conversation"), str):
            return None
        return result

    async def settle_root_run(self, turn_id: str, prepared: PreparedTurn) -> dict:
        """One public answer, read from the canonical terminal receipts."""
        receipts = await workflow.execute_activity(
            "taskonaut_graph_terminal_v1", turn_id,
            result_type=tuple[GraphTerminalReceipt, ...], **CONTROL,
        )
        if not receipts:
            return await self.fail_root_run(
                turn_id, "The graph completed without a settled terminal visit.", status="failed",
            )
        # The service returns declaration order (then ordinal); an explicit join
        # is the only terminal, so its own answer is unchanged.
        primary = receipts[0]
        binding = primary.binding
        scope = replace(
            prepared.scope, graph=binding,
            model=binding.selection.model if binding.selection is not None else prepared.scope.model,
        )
        if len(receipts) == 1:
            output_text = primary.summary
            serialized = (
                primary.conversation if primary.feedback is None
                else self.terminal_conversation(prepared, output_text)
            )
        else:
            output_text = self.terminal_summary(receipts)
            serialized = self.terminal_conversation(prepared, output_text)
        reference = prepared.workspace
        self.finished = True
        await self.settle_event_handlers()
        usage = await workflow.execute_activity(
            "taskonaut_graph_usage_v1", args=[scope, primary.conversation],
            result_type=dict, **CONTROL,
        )
        accepted = await workflow.execute_activity(
            "taskonaut_save_answer_v1",
            CompletedTurn(
                scope=scope, conversation=serialized, output=output_text,
                workspace=reference, usage=usage, deferred=False,
                checkpoint_workspace=True,
            ),
            result_type=bool, **CONTROL,
        )
        if not accepted:
            await workflow.execute_activity(
                "taskonaut_stopped_turn_v1", args=[turn_id, serialized], **CONTROL,
            )
            return {"turn_id": turn_id, "status": "stopped"}
        if workflow.patched("terminal-delivery-after-accepted-answer-v1"):
            await workflow.execute_activity(
                "taskonaut_terminal_delivery_v1", turn_id, result_type=str | None, **CONTROL,
            )
        try:
            await workflow.execute_activity(
                "taskonaut_save_computer_v1", args=[turn_id, reference],
                start_to_close_timeout=timedelta(
                    minutes=17 if reference and reference.get("provider") == "lambda" else 3,
                ),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError:
            await workflow.execute_activity("taskonaut_settle_answer_v1", turn_id, **CONTROL)
        return {"turn_id": turn_id, "status": "completed"}

    @staticmethod
    def terminal_summary(receipts: Sequence[GraphTerminalReceipt]) -> str:
        """Summarize only the terminal receipts."""
        lines = [
            f"- {receipt.label} ({receipt.binding.node_id}): {receipt.summary}"
            for receipt in receipts
        ]
        return "The graph completed these terminal branches:\n" + "\n".join(lines)

    @staticmethod
    def terminal_conversation(prepared: PreparedTurn, output_text: str) -> str:
        """Append the aggregate answer to the root's public conversation only."""
        base = (
            ConversationTypeAdapter.validate_json(prepared.conversation)
            if prepared.conversation
            else Conversation(conversation_id=prepared.scope.conversation_id)
        )
        return ConversationTypeAdapter.dump_json(Conversation(
            messages=[
                *base.messages,
                ModelResponse(
                    parts=[TextPart(output_text)], timestamp=workflow.now(),
                    conversation_id=prepared.scope.conversation_id,
                ),
            ],
            conversation_id=prepared.scope.conversation_id,
        )).decode()

    async def fail_root_run(
        self, turn_id: str, message: str, *, status: str, diagnostics: dict | None = None,
    ) -> dict:
        """The coordinator's single terminal failure settlement."""
        self.finished = True
        await self.settle_event_handlers()
        await workflow.execute_activity(
            "taskonaut_fail_turn_v1", args=[turn_id, message, diagnostics], **CONTROL,
        )
        return {"turn_id": turn_id, "status": status}

    async def drive_graph_wait(
        self, prepared: PreparedTurn, conversation: Conversation,
    ) -> tuple[NodeResult | DeferredToolRequests, Conversation]:
        """Temporal owns time; every wake rechecks persisted wait authority."""
        node = prepared.graph_node
        budgeted_wait = (
            isinstance(node, WaitNode) and node.wait.kind == "read_predicate"
            and (not workflow.in_workflow() or workflow.patched(PREDICATE_WAIT_BUDGET_PATCH))
        )
        wait_deadline: datetime | None = None
        if budgeted_wait:
            assert isinstance(node, WaitNode)
            # One absolute deadline bounds both the persisted wait and the
            # Temporal activity that performs its dispatch and provider read.
            wait_deadline = workflow.now() + timedelta(
                seconds=min(node.timeout_seconds, node.limits.deadline_seconds),
            )
            advance_activity = "taskonaut_advance_graph_wait_deadline_v1"
            recover_activity = "taskonaut_recover_graph_wait_deadline_v1"
        else:
            advance_activity = "taskonaut_advance_graph_wait_v1"
            recover_activity = "taskonaut_recover_graph_wait_v1"
        try:
            while True:
                invocation = [prepared.scope, prepared.guidance_input_id or prepared.scope.turn_id]
                if wait_deadline is not None:
                    invocation = [*invocation, wait_deadline.isoformat()]
                # The wait identity is derived from the pinned visit, so the
                # signal handler must accept it before the check activity runs.
                if prepared.scope.graph is not None:
                    self.graph_wait_id = (
                        f"graph-wait:{prepared.scope.graph.run_id}:{prepared.scope.graph.visit}"
                    )
                # Read the notice before the activity: a wake delivered while it
                # runs must not become the new baseline and be lost.
                notice = self.graph_wait_notice
                options = DETERMINISTIC
                if wait_deadline is not None:
                    remaining = wait_deadline - workflow.now()
                    if remaining > timedelta(0):
                        options = {
                            **DETERMINISTIC,
                            "start_to_close_timeout": remaining,
                            "schedule_to_close_timeout": remaining,
                        }
                    # Once the shared deadline is spent, only the short
                    # authoritative expiry check remains.
                try:
                    decision = await workflow.execute_activity(
                        advance_activity, args=invocation,
                        result_type=WaitDecision, **options,
                    )
                except ActivityError:
                    decision = await workflow.execute_activity(
                        recover_activity, args=invocation,
                        result_type=WaitDecision, **CONTROL,
                    )
                self.graph_wait_id = decision.wait_id
                if wait_deadline is not None:
                    wait_deadline = min(
                        wait_deadline, datetime.fromisoformat(decision.progress.deadline),
                    )
                if decision.kind == "complete":
                    if decision.result is None:
                        raise ValueError("The wait completed without its bound result.")
                    if prepared.deferred_results:
                        serialized = await workflow.execute_activity(
                            "taskonaut_consume_graph_wait_deferred_v1", prepared, result_type=str, **CONTROL,
                        )
                        conversation = ConversationTypeAdapter.validate_json(serialized)
                    return decision.result, conversation
                if decision.kind == "defer":
                    serialized = await workflow.execute_activity(
                        "taskonaut_prepare_graph_wait_deferred_v1", args=[prepared, decision],
                        result_type=str, **CONTROL,
                    )
                    conversation = ConversationTypeAdapter.validate_json(serialized)
                    if conversation.deferred_tool_requests is None:
                        raise ValueError("The wait did not retain its native pending request.")
                    return conversation.deferred_tool_requests, conversation
                if decision.wake_at is None:
                    raise ValueError("The wait has no finite wake time.")
                timeout = max(0.0, (datetime.fromisoformat(decision.wake_at) - workflow.now()).total_seconds())
                if self.graph_wait_notice != notice:
                    # A wake arrived while the check ran; re-read immediately
                    # instead of sleeping on the now stale wake time.
                    continue
                if timeout:
                    try:
                        await workflow.wait_condition(lambda seen=notice: self.graph_wait_notice != seen, timeout=timeout)
                    except TimeoutError:
                        pass  # The durable timer only permits another authoritative check.
        finally:
            self.graph_wait_id = None

    async def drive_subworkflow(self, prepared: PreparedTurn) -> NodeResult:
        """One caller visit dispatches bounded children and joins their receipts."""
        node = prepared.graph_node
        if not isinstance(node, SubworkflowNode):
            raise TypeError("The active node is not a subworkflow.")
        if prepared.scope.graph is None:
            raise PermissionError("The subworkflow visit has no graph binding.")
        plan = await workflow.execute_activity(
            "taskonaut_plan_subworkflow_v1", prepared.scope, result_type=SubworkflowPlan, **CONTROL,
        )
        if not plan.items:
            return NodeResult(
                outcome=node.success_outcome,
                summary="The subworkflow list was empty; no child was dispatched.",
                data={"results": []},
            )
        join = await self.dispatch_subworkflow_children(prepared.scope, plan)
        if not join.complete or join.result is None:
            raise ApplicationError(
                "Subworkflow children did not retain terminal receipts.", non_retryable=True,
            )
        return join.result

    async def dispatch_subworkflow_children(self, scope: RunScope, plan: SubworkflowPlan) -> SubworkflowJoin:
        """Respect the bounded concurrency and cancel undispatched siblings."""
        if scope.graph is None:
            raise PermissionError("The subworkflow dispatch has no graph binding.")
        root_run_id = scope.graph.run_id
        join = await workflow.execute_activity(
            "taskonaut_join_subworkflow_v1", scope, result_type=SubworkflowJoin, **CONTROL,
        )
        if join.complete:
            return join
        # Only durable pending rows are dispatched; completed receipts from an
        # earlier attempt restore the same identities instead of rerunning.
        # A rework attempt arrives as a new durable id after a later join.
        pending = list(join.pending)
        active: dict[str, Any] = {}
        # A recovered dispatcher has no local handle for a child that already
        # owns this durable identity. Pin that fact for this dispatcher so the
        # next join cannot feed it back into a start loop.
        already_started: set[str] = set()
        cancelled = False
        while True:
            if join.cancel_requested and not cancelled:
                cancelled = True
                pending.clear()
                await workflow.execute_activity(
                    "taskonaut_cancel_undispatched_subworkflow_v1", scope, result_type=int, **CONTROL,
                )
                for handle in list(active.values()):
                    handle.cancel()
                for handle in list(active.values()):
                    try:
                        await handle
                    except (ChildWorkflowError, asyncio.CancelledError):
                        workflow.logger.warning("A subworkflow child was already terminal at cancellation.")
            while pending and len(active) < plan.max_concurrency and not cancelled:
                invocation_id = pending.pop(0)
                try:
                    handle = await workflow.start_child_workflow(
                        TurnWorkflow.run,
                        args=[scope.turn_id, None, invocation_id],
                        id=subworkflow_workflow_id(root_run_id, invocation_id),
                        task_queue=workflow.info().task_queue,
                        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                        cancellation_type=workflow.ChildWorkflowCancellationType.WAIT_CANCELLATION_COMPLETED,
                        parent_close_policy=workflow.ParentClosePolicy.REQUEST_CANCEL,
                    )
                except WorkflowAlreadyStartedError:
                    # The deterministic identity already owns a child workflow;
                    # the durable join below remains authoritative. Never start
                    # this same identity again from this dispatcher.
                    already_started.add(invocation_id)
                    continue
                active[invocation_id] = handle
            if active:
                done, _ = await workflow.wait(
                    list(active.values()), return_when=asyncio.FIRST_COMPLETED,
                )
                for handle in sorted(
                    done, key=lambda value: next(
                        index for index, item in enumerate(active.values()) if item is value
                    ),
                ):
                    invocation_id = next(key for key, value in active.items() if value is handle)
                    active.pop(invocation_id)
                    try:
                        await handle
                    except (ChildWorkflowError, asyncio.CancelledError) as error:
                        if (
                            isinstance(error, ChildWorkflowError)
                            and error.workflow_id == subworkflow_workflow_id(root_run_id, invocation_id)
                            and workflow.patched(SUBWORKFLOW_CHILD_FAILURE_PATCH)
                        ):
                            # A child can fail before preparation binds its caller.
                            # Its dispatcher's handle proves which receipt to settle.
                            cancelled_child = is_cancelled_exception(error)
                            await workflow.execute_activity(
                                "taskonaut_cancel_graph_invocation_v1" if cancelled_child
                                else "taskonaut_fail_graph_invocation_v1",
                                args=[
                                    root_run_id, invocation_id,
                                    "cancelled" if cancelled_child else self.invocation_error_code(error),
                                ],
                                **CONTROL,
                            )
                        workflow.logger.warning("A subworkflow child settled without success.")
            join = await workflow.execute_activity(
                "taskonaut_join_subworkflow_v1", scope, result_type=SubworkflowJoin, **CONTROL,
            )
            if join.complete:
                return join
            known = set(active) | set(pending) | already_started
            for invocation_id in join.pending:
                if invocation_id not in known:
                    pending.append(invocation_id)
                    known.add(invocation_id)
            if not pending and not active:
                if not join.pending:
                    raise ApplicationError(
                        "Subworkflow children did not retain terminal receipts.", non_retryable=True,
                    )
                remaining = (plan.deadline - workflow.now()).total_seconds()
                if remaining <= 0:
                    raise ApplicationError(
                        "Subworkflow children did not settle before the call deadline.", non_retryable=True,
                    )
                # An already-owned child workflow has no local handle; its
                # durable receipt still governs the join.
                await workflow.sleep(min(5.0, remaining))

    async def run_non_agent_node(
        self, prepared: PreparedTurn, conversation: Conversation, workspace: dict[str, Any] | None,
    ) -> dict:
        node = prepared.graph_node
        self.scope = prepared.scope
        arguments = [prepared.scope, prepared.guidance_input_id or prepared.scope.turn_id]
        if isinstance(node, SubworkflowNode):
            output = await self.drive_subworkflow(prepared)
        elif isinstance(node, (DeterministicNode, WorkspaceNode)):
            # The visit includes authorization and receipt storage, not just the adapter request.
            timeout = timedelta(seconds=node.limits.deadline_seconds)
            if isinstance(node, WorkspaceNode):
                timeout = min(timeout, timedelta(seconds=node.command.timeout_seconds) + DETERMINISTIC_SETTLEMENT_ALLOWANCE)
            try:
                output = await workflow.execute_activity(
                    "taskonaut_execute_deterministic_node_v1",
                    args=arguments, result_type=NodeResult | ConnectorRetry, start_to_close_timeout=timeout,
                    schedule_to_close_timeout=timeout, retry_policy=DETERMINISTIC["retry_policy"],
                )
                while isinstance(output, ConnectorRetry):
                    delay = (output.wake_at - workflow.now()).total_seconds()
                    if delay > 0:
                        await workflow.sleep(delay)
                    remaining = output.deadline - workflow.now()
                    if remaining <= timedelta(0):
                        raise ApplicationError("Connector retry window expired.", non_retryable=True)
                    output = await workflow.execute_activity(
                        "taskonaut_retry_connector_v1", args=[*arguments, output.next_attempt],
                        result_type=NodeResult | ConnectorRetry, start_to_close_timeout=remaining,
                        schedule_to_close_timeout=remaining, retry_policy=DETERMINISTIC["retry_policy"],
                    )
            except ActivityError as error:
                if is_cancelled_exception(error) and (
                    not workflow.in_workflow() or workflow.patched("connector-cancel-without-recovery-v1")
                ):
                    raise asyncio.CancelledError from error
                cause = error.cause
                while cause is not None:
                    if isinstance(cause, ApplicationError) and (
                        cause.type in {
                            "GraphBudgetExceeded", "PermissionError", "ValueError", "RuntimeError",
                        }
                        or (
                            cause.type == "PendingEffectError"
                            and (
                                not workflow.in_workflow()
                                or workflow.patched("connector-pending-effect-without-recovery-v1")
                            )
                        )
                    ):
                        raise
                    cause = getattr(cause, "cause", None)
                try:
                    output = await workflow.execute_activity(
                        "taskonaut_recover_deterministic_node_v1",
                        args=arguments, result_type=NodeResult, **CONTROL,
                    )
                except ActivityError as recovery_error:
                    if _is_missing_durable_reservation(recovery_error):
                        raise error from None
                    raise
        elif isinstance(node, (ConditionNode, EvidenceGateNode)):
            output = await workflow.execute_activity(
                "taskonaut_execute_condition_node_v1" if isinstance(node, ConditionNode)
                else "taskonaut_execute_evidence_gate_v1",
                args=arguments, result_type=NodeResult, **CONTROL,
            )
        elif isinstance(node, DecisionNode):
            output = await workflow.execute_activity(
                "taskonaut_execute_decision_node_v1",
                args=[*arguments, prepared.prompt], result_type=NodeResult, **DECISION,
            )
        elif isinstance(node, WaitNode):
            output, conversation = await self.drive_graph_wait(prepared, conversation)
            if isinstance(output, DeferredToolRequests):
                return await self.settle_visit(
                    prepared, output, conversation, workspace, asdict(conversation.usage), verify_workspace=False,
                )
        else:
            raise TypeError(f"Unsupported non-agent node kind: {type(node).__name__}")

        conversation = replace(conversation, messages=[
            *conversation.messages,
            ModelRequest(parts=[UserPromptPart(prepared.prompt, timestamp=workflow.now())]),
            ModelResponse(
                parts=[TextPart(output.summary)], timestamp=workflow.now(),
                conversation_id=conversation.conversation_id,
                metadata={"taskonaut_graph_node": node.id, "taskonaut_execution_kind": node.kind},
            ),
        ])
        return await self.settle_visit(
            prepared, output, conversation, workspace, asdict(conversation.usage), verify_workspace=False,
        )


    async def settle_visit(
        self, prepared: PreparedTurn, output: str | NodeResult | DeferredToolRequests,
        conversation: Conversation, reference: dict[str, Any] | None,
        usage: dict[str, Any], *, verify_workspace: bool = True,
    ) -> dict:
        """Use one terminal lifecycle for agent and host-authored node results."""
        turn_id = prepared.scope.turn_id
        serialized = ConversationTypeAdapter.dump_json(conversation).decode()
        if self.root_visit is not None and (
            prepared.scope.graph is None or not isinstance(output, NodeResult)
        ):
            # A branch cannot defer to the shared turn or write its answer;
            # publication must refuse incompatible waits in a parallel graph.
            raise ApplicationError(
                "A parallel root visit cannot settle the shared turn.", non_retryable=True,
            )
        if prepared.scope.graph is not None and isinstance(output, NodeResult):
            terminal = await workflow.execute_activity(
                "taskonaut_complete_graph_visit_v1",
                args=[prepared.scope, output, serialized], result_type=bool, **CONTROL,
            )
            if self.root_visit is not None:
                # The child settles only its immutable visit. The coordinator
                # owns the run's single public answer.
                self.finished = True
                await self.settle_event_handlers()
                return {
                    "status": "visit_complete", "ordinal": self.root_visit,
                    "scope": prepared.scope, "conversation": serialized,
                    "output": output, "workspace": reference,
                }
            if not terminal:
                return {"turn_id": turn_id, "status": "graph_continue"}
            if prepared.scope.graph.invocation_id is not None:
                # A child settles only its invocation receipt; the root workflow
                # joins and owns the public answer.
                self.finished = True
                await self.settle_event_handlers()
                return {"turn_id": turn_id, "status": "invocation_complete"}
        self.finished = True
        await self.settle_event_handlers()
        waiting = isinstance(output, DeferredToolRequests)
        if prepared.scope.graph is not None:
            usage = await workflow.execute_activity(
                "taskonaut_graph_usage_v1", args=[prepared.scope, serialized],
                result_type=dict, **CONTROL,
            )
        accepted = await workflow.execute_activity(
            "taskonaut_save_answer_v1",
            CompletedTurn(
                scope=prepared.scope, conversation=serialized,
                output="" if waiting else output.summary if isinstance(output, NodeResult) else str(output),
                workspace=reference, usage=usage, deferred=waiting,
                checkpoint_workspace=True,
            ),
            result_type=bool, **CONTROL,
        )
        if not accepted:
            await workflow.execute_activity(
                "taskonaut_stopped_turn_v1", args=[turn_id, serialized], **CONTROL,
            )
            return {"turn_id": turn_id, "status": "stopped"}
        try:
            await workflow.execute_activity(
                "taskonaut_save_computer_v1", args=[turn_id, reference if verify_workspace else None],
                start_to_close_timeout=timedelta(
                    minutes=17 if reference and reference.get("provider") == "lambda" else 3,
                ),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError:
            await workflow.execute_activity("taskonaut_settle_answer_v1", turn_id, **CONTROL)
        return {"turn_id": turn_id, "status": "waiting" if waiting else "completed"}

    @staticmethod
    def invocation_error_code(error: BaseException) -> str:
        """Keep a known standing-budget refusal explicit through the activity chain."""
        current: BaseException | None = error
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if getattr(current, "type", None) == "TaskonautInferenceBudgetExhausted":
                return "budget_exhausted"
            if getattr(current, "type", None) == "TaskonautInferenceBudgetHolds":
                return "budget_holds"
            if type(current).__name__ == "InferenceAdmissionError":
                return {
                    "standing_budget": "budget_exhausted", "budget_holds": "budget_holds",
                }.get(getattr(current, "basis", None), "inference_admission_denied")
            current = getattr(current, "cause", None) or current.__cause__
        return type(error).__name__

    @staticmethod
    def history_full(limits: HistoryLimits) -> bool:
        info = workflow.info()
        return (
            info.is_continue_as_new_suggested()
            or info.get_current_history_size() >= limits.max_bytes
            or info.get_current_history_length() >= limits.max_events
        )

    @staticmethod
    def checkpoint(
        prepared: PreparedTurn, run: AgentRun[RunScope, str | NodeResult | DeferredToolRequests],
        node: ModelRequestNode[RunScope, str | NodeResult | DeferredToolRequests],
    ) -> AgentCheckpoint:
        # The next request holds the normalized results of the settled batch;
        # it has not been appended to all_messages() yet.
        messages = [*run.all_messages(), node.request]
        if prepared.scope.agent_messages:
            # The SDK can emit the final-drain event just before this graph
            # boundary. Its message is already in this snapshot even if the
            # event consumer has not yet acknowledged it.
            _, completed = receipts(messages)
            prepared = replace(prepared, scope=replace(
                prepared.scope, background_agents=[
                    child for child in prepared.scope.background_agents if child not in completed
                ],
            ))
        manager = run.ctx.deps.tool_manager
        retries = {
            name: count for name, count in (manager.ctx.retries if manager.ctx else {}).items()
            if name not in manager.succeeded_tools
        }
        for name in manager.failed_tools:
            retries[name] = (manager.ctx.retries.get(name, 0) if manager.ctx else 0) + 1
        workspace = run.ctx.deps.workspace
        reference = workspace.ref if workspace is not None else None
        return AgentCheckpoint(
            prepared=replace(prepared, prompt="", images=[], conversation=None, deferred_results=None),
            conversation=ConversationTypeAdapter.dump_json(Conversation(
                messages=messages, usage=run.usage, conversation_id=run.conversation_id,
            )).decode(),
            workspace=(
                WORKSPACE_REF.dump_python(reference, mode="json") if reference else None
            ),
            run_step=run.ctx.state.run_step,
            output_retries_used=run.ctx.state.output_retries_used,
            tool_retries=retries,
            correct_handoff=bool((run.ctx.state.metadata or {}).get("taskonaut_correct_handoff")),
        )
