"""Application authority at the Temporal activity execution boundary."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError
from pydantic_ai.durable_exec._workspace import WorkspaceCall, WorkspaceCallResult
from pydantic_ai.durable_exec.temporal._transports import _WorkspaceCallWire
from pydantic_ai.workspaces import WorkspaceRef
from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import ActivityInboundInterceptor, ExecuteActivityInput, Interceptor

from . import execution_budget
from .contracts import (
    MAX_OUTPUT_HOLD,
    TOOL_PAYLOAD,
    WORKSPACE_REF,
    GuidanceChanged,
    NativeToolInvocation,
    RunScope,
    native_receipt_payload,
)
from .database import Database
from .inference_usage import INFERENCE_ACTIVITY, InferenceActivity
from .performance import computer_timing, tool_timing
from .product_continuation_errors import (
    GATEWAY_BUDGET_EXCEEDED_MESSAGE,
    GATEWAY_BUDGET_EXCEEDED_TYPE,
    admission_error_type,
    gateway_budget_exceeded,
)
from .telemetry import activity_attributes

DECISION_ACTIVITY = "taskonaut_execute_decision_node_v1"


def attempt_deadline(info: Any, graph_remaining: float | None = None) -> float | None:
    """The one deadline of an attempt: the closer of the graph budget and start-to-close."""
    remaining = graph_remaining
    timeout = getattr(info, "start_to_close_timeout", None)
    started = getattr(info, "started_time", None)
    if timeout is not None and started is not None:
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        temporal = (started + timeout - datetime.now(UTC)).total_seconds()
        remaining = temporal if remaining is None else min(remaining, temporal)
    return None if remaining is None else asyncio.get_running_loop().time() + remaining


class AuthorizedActivity(ActivityInboundInterceptor):
    def __init__(self, next: ActivityInboundInterceptor, database: Database):
        super().__init__(next)
        self.database = database

    async def _authorize_graph_attempt(self, db, scope: RunScope, input_id: str | None, info):
        # Reuse the visit and policy from this transaction only. Each new attempt
        # must still observe grant revocation, steering and the current deadline.
        _, node, policy = await self.database._authorize_scope(scope, input_id=input_id, db=db)
        graphs = self.database.graphs
        if scope.authority_id is None:
            node = await graphs.authorize(db, scope)
        if node is None:
            raise PermissionError("The activity has no authorized graph visit.")
        remaining = await graphs._remaining_seconds(db, scope, node, policy)
        return node, attempt_deadline(info, remaining)

    async def _prepared_workspace_reference(
        self, db: Any, scope: RunScope, reference: WorkspaceRef | None,
    ) -> WorkspaceRef:
        """The exact reference a bound host preparation already published.

        Startup never allocates and never widens the retained binding.
        """
        from .models import Event

        if scope.authority_id is None:
            raise PermissionError("Workspace startup requires a retained binding.")
        ready_identity = "graph-computer-ready:" + hashlib.sha256(json.dumps(
            [scope.session_id, scope.turn_id, scope.authority_id]).encode()).hexdigest()
        row = await db.scalar(select(Event).where(Event.identity == ready_identity))
        if row is None or row.kind != "graph_computer_ready":
            raise PermissionError("Workspace startup requires host preparation.")
        prepared = json.loads(self.database.security.unseal(row.content))
        if (prepared.get("authority") != scope.authority_id
                or prepared.get("workspace_scope") != scope.workspace_key):
            raise PermissionError("The prepared computer binding changed.")
        prepared_ref = WORKSPACE_REF.validate_python(prepared["reference"])
        if reference is not None and reference != prepared_ref:
            raise PermissionError("The workspace reference differs from its preparation.")
        return prepared_ref

    async def _prepared_tool_attachment(
        self, db: Any, scope: RunScope, receipt: NativeToolInvocation,
    ) -> WorkspaceCallResult:
        from .computer_startup import preparation_binding, read_preparation
        from .models import Session
        from .workspace_operations import RUNNER_WORKING_DIR

        # A fresh SDK workspace asks for its ref inside the tool hook. Answer from
        # that invocation's completed preparation without dispatching a workspace call.
        prepared = await read_preparation(self.database, db, *preparation_binding(scope, receipt))
        ref = await self._prepared_workspace_reference(db, scope, None)
        session = await db.get(Session, scope.session_id)
        if (ref.provider != "runner" or session is None or session.workspace_scope != scope.workspace_key
                or not session.workspace or WORKSPACE_REF.validate_json(session.workspace) != ref
                or prepared != {"reference": WORKSPACE_REF.dump_python(ref, mode="json"), "working_dir": RUNNER_WORKING_DIR}):
            raise PermissionError("The tool has no current prepared workspace attachment.")
        return WorkspaceCallResult(ref=ref, text=RUNNER_WORKING_DIR)

    async def execute_activity(self, input: ExecuteActivityInput) -> Any:
        info = activity.info()
        name = info.activity_type
        from .worker_capacity import STEP_APPEND_ACTIVITY

        if name == STEP_APPEND_ACTIVITY:
            return await self.execute_step_append(input, info)
        model_activity = name.endswith(("__model_request", "__model_request_stream",
                                        "__capability__summarizing_compaction__summarize"))
        # These are SDK-persisted activity names, fixed by our pinned agent/capability IDs.
        # Evidence must still settle after Stop; business operations must recheck authority.
        evidence = (
            "__capability__step_persistence__" in name
            or name in {
                "agent__taskonaut__capability__taskonaut_effects__confirm",
                "agent__taskonaut__capability__taskonaut_effects__credential_refusal",
                "agent__taskonaut__capability__taskonaut_effects__record_pr_publication",
                "agent__taskonaut__capability__taskonaut_effects__not_dispatched",
                "agent__taskonaut__capability__taskonaut_effects__browser_state",
                "agent__taskonaut__capability__taskonaut_effects__connector_state",
            }
        )
        scope = None
        deadline = attempt_deadline(info)
        workspace_receipt: NativeToolInvocation | None = None
        prepared_attachment: WorkspaceCallResult | None = None
        startup_wire = None
        workspace_binding: WorkspaceRef | None = None
        if name.startswith(("agent__taskonaut__", "agent__taskonaut_acceptance_review__")) and not evidence:
            scope = next((arg for arg in input.args if isinstance(arg, RunScope)), None)
            if scope is None:
                raise ApplicationError(
                    "The SDK activity did not carry an authorized run scope.",
                    type="TaskonautMissingExecutionScope", non_retryable=True,
                )
            input_id = None
            # Delegation enforces guidance in admission with an explicit input
            # identity. Ordinary SDK tools carry it in their saved context.
            if input.args and (name.endswith("__call_tool") or "__workspace__" in name):
                context = getattr(input.args[0], "serialized_run_context", {})
                input_id = (context.get("metadata") or {}).get("taskonaut_input_id")
            try:
                # Admission owns both original-identity receipt recovery and
                # live authorization for NEW work. Prechecking a retry here
                # would discard a child committed before steering or Stop.
                if name not in {
                    "agent__taskonaut__capability__taskonaut_interactive_delegation__start",
                    "agent__taskonaut__capability__taskonaut_interactive_delegation__send_message",
                }:
                    if scope.graph is None:
                        await self.database.authorize_scope(scope, input_id=input_id)
                    else:
                        async with self.database.sessions.begin() as db:
                            node_policy, deadline = await self._authorize_graph_attempt(db, scope, input_id, info)
                            if scope.authority_id is not None and "__workspace__" in name:
                                wire = input.args[0] if input.args else None
                                if wire is None:
                                    raise PermissionError("Workspace work requires its native tool origin.")
                                serialized = getattr(wire, "serialized_run_context", {})
                                metadata = serialized.get("metadata") or {} if isinstance(serialized, dict) else {}
                                method = getattr(getattr(wire, "call", None), "method", None)
                                raw = native_receipt_payload(metadata, serialized.get("tool_call_id"))
                                if raw is None:
                                    from .models import Session

                                    session = await db.get(Session, scope.session_id)
                                    reference = getattr(wire, "ref", None)
                                    try:
                                        retained_ref = (WORKSPACE_REF.validate_json(session.workspace)
                                                        if session is not None and session.workspace else None)
                                    except ValueError:
                                        retained_ref = None
                                    retained = (session is not None and reference is not None
                                                and retained_ref == reference
                                                and session.workspace_scope == scope.workspace_key)
                                    if retained:
                                        workspace_binding = retained_ref
                                    else:
                                        if method != "ensure" or serialized.get("tool_call_id") is not None:
                                            raise PermissionError("Workspace work requires its native tool origin.")
                                        # Fresh startup attaches the exact reference a bound host
                                        # preparation already published for this authority; the
                                        # gate never allocates and never widens the binding.
                                        prepared_ref = await self._prepared_workspace_reference(
                                            db, scope, reference,
                                        )
                                        workspace_binding = prepared_ref
                                        startup_wire = _WorkspaceCallWire(call=wire.call, ref=prepared_ref,
                                                                         serialized_run_context=serialized)
                                else:
                                    from .agent_graph_models import AgentGraphReservation

                                    try:
                                        workspace_receipt = NativeToolInvocation.model_validate(raw)
                                        if (workspace_receipt.root_id != scope.graph.run_id
                                                or workspace_receipt.authority_id != scope.authority_id
                                                or workspace_receipt.visit != scope.graph.visit
                                                or workspace_receipt.run_id != str(serialized.get("run_id") or "")
                                                or workspace_receipt.call_id != serialized.get("tool_call_id")
                                                or workspace_receipt.input_id != (input_id or scope.turn_id)
                                                or workspace_receipt.grant_id is not None):
                                            raise ValueError("Workspace invocation mismatch.")
                                        definition, _, digest = self.database.graphs.builtin_snapshot(workspace_receipt.operation)
                                        if workspace_receipt.definition_digest != digest:
                                            raise ValueError("Workspace definition changed.")
                                        activity_owned = self.database.graphs.builtin_activity_config(
                                            workspace_receipt.operation,
                                        ) is not False
                                        if activity_owned and (wire.ref is not None or wire.call != WorkspaceCall(method="ensure")):
                                            raise PermissionError("An activity-owned tool cannot dispatch separate workspace calls.")
                                    except (TypeError, ValueError, ValidationError):
                                        raise PermissionError("The workspace tool origin is invalid.") from None
                                    if (workspace_receipt.operation == "shell"
                                            and any(grant.policy.get("browser_only", False) for grant in scope.grants)):
                                        raise PermissionError("Browser-only policy prohibits shell dispatch.")
                                    await self.database.graphs.authorize_authority(
                                        db, scope, operation=workspace_receipt.operation, tool_definition=definition,
                                    )
                                    identity = workspace_receipt.reservation_identity
                                    rows = (await db.scalars(select(AgentGraphReservation).where(
                                        AgentGraphReservation.turn_id == scope.graph.run_id,
                                        AgentGraphReservation.identity.in_([
                                            hashlib.sha256(identity.encode()).hexdigest(),
                                            hashlib.sha256((identity + ":output").encode()).hexdigest(),
                                        ]),
                                    ))).all()
                                    if ({row.kind for row in rows} != {"tool", "output"} or any(
                                            row.authority_id != scope.authority_id or row.visit != scope.graph.visit
                                            or row.fingerprint != hashlib.sha256(workspace_receipt.fingerprint.encode()).hexdigest()
                                            for row in rows) or next(row.reserved_units for row in rows
                                                                     if row.kind == "output") != workspace_receipt.output_hold):
                                        raise PermissionError("The workspace accounting receipt is unavailable.")
                                    reference = getattr(wire, "ref", None)
                                    if activity_owned:
                                        if any(row.kind == "output" and row.settled_units is not None for row in rows):
                                            raise PermissionError("The tool's output reservation is already settled.")
                                        prepared_attachment = await self._prepared_tool_attachment(db, scope, workspace_receipt)
                                    elif method == "ensure" and reference is None:
                                        # The root ensure of a workflow file tool carries the
                                        # enclosing call's receipt but no reference: attach the
                                        # exact reference host preparation already published.
                                        prepared_ref = await self._prepared_workspace_reference(
                                            db, scope, reference,
                                        )
                                        workspace_binding = prepared_ref
                                        startup_wire = _WorkspaceCallWire(
                                            call=wire.call, ref=prepared_ref,
                                            serialized_run_context=serialized,
                                        )
                                    # The workflow-file owner validates the complete payload after
                                    # this short authority transaction, before any dispatch.
                            if name.endswith("__call_tool"):
                                from .agent_graph_runtime import permits

                                wire = input.args[0] if input.args else None
                                if wire is None:
                                    raise PermissionError("The native tool dispatch has no wire binding.")
                                definition = getattr(wire, "tool_def", None)
                                if (definition is None or getattr(wire, "name", None) != definition.name
                                    or not permits(node_policy, scope, definition)):
                                    raise PermissionError("The active graph visit does not permit this tool dispatch.")
                                if scope.authority_id is not None:
                                    from app.capabilities import descriptor_for

                                    from .agent_graph_models import AgentGraphReservation
                                    from .connections import canonical_connection_operation

                                    serialized = getattr(wire, "serialized_run_context", {})
                                    try:
                                        receipt = NativeToolInvocation.model_validate(
                                            native_receipt_payload(
                                                serialized.get("metadata"), serialized.get("tool_call_id"),
                                            ))
                                        binding = canonical_connection_operation(scope, definition.name, definition)
                                        descriptor = descriptor_for(receipt.operation)
                                        if binding is not None:
                                            if binding != (receipt.operation, receipt.grant_id) or descriptor is None:
                                                raise ValueError("Invalid connector binding.")
                                            original = receipt.operation.removeprefix(descriptor.provider + "_")
                                            if getattr(wire, "original_name", None) not in {None, original}:
                                                raise ValueError("Connector original name changed.")
                                            normalized = descriptor.schema.model_validate(wire.tool_args).model_dump(
                                                exclude_unset=True, mode="json")
                                            if NativeToolInvocation.canonical_arguments(normalized) != receipt.arguments_json:
                                                raise ValueError("Connector arguments changed.")
                                            definition_digest = descriptor.authority_digest()
                                        else:
                                            from .agent import builtin_definition_digest

                                            if receipt.grant_id is not None or definition.name != receipt.operation:
                                                raise ValueError("Invalid native tool binding.")
                                            _, owner, definition_digest = self.database.graphs.builtin_snapshot(receipt.operation)
                                            if builtin_definition_digest(owner, definition, {}) != definition_digest:
                                                raise ValueError("Native tool definition changed.")
                                            _, toolset, registered = self.database.graphs.builtin_source(receipt.operation)
                                            if self.database.graphs.builtin_activity_config(receipt.operation) is False:
                                                raise ValueError("This native tool must execute in the workflow.")
                                            if (getattr(wire, "original_name", None) not in {None, receipt.operation}
                                                    or not info.activity_type.endswith(
                                                        f"__toolset__{toolset.id}__call_tool")):
                                                raise ValueError("Native tool owner changed.")
                                            from pydantic_ai_harness.file_system import (
                                                FileSystemToolset,
                                            )

                                            from .models import Session
                                            from .shell_recovery import ReadyShellToolset

                                            if isinstance(toolset, (FileSystemToolset, ReadyShellToolset)):
                                                session = await db.get(Session, scope.session_id)
                                                carried = serialized.get("workspace_ref")
                                                if session is None or not session.workspace or carried is None:
                                                    raise ValueError("Native workspace binding is missing.")
                                                retained = WORKSPACE_REF.validate_json(session.workspace)
                                                supplied = WORKSPACE_REF.validate_python(carried)
                                                if (retained != supplied or retained.provider != "runner"
                                                        or session.workspace_scope != scope.workspace_key):
                                                    raise ValueError("Native workspace binding changed.")
                                            normalized = registered.function_schema.validator.validate_python(wire.tool_args)
                                            normalized = TOOL_PAYLOAD.dump_python(normalized, mode="json")
                                            if NativeToolInvocation.canonical_arguments(normalized) != receipt.arguments_json:
                                                raise ValueError("Native tool arguments changed.")
                                        if (receipt.root_id != scope.graph.run_id or receipt.authority_id != scope.authority_id
                                                or receipt.visit != scope.graph.visit
                                                or receipt.run_id != str(serialized.get("run_id") or "")
                                                or receipt.call_id != serialized.get("tool_call_id")
                                                or receipt.input_id != (input_id or scope.turn_id)
                                                or receipt.definition_digest != definition_digest
                                                or receipt.fingerprint != NativeToolInvocation.request_fingerprint(
                                                    operation=receipt.operation, grant_id=receipt.grant_id,
                                                    definition_digest=receipt.definition_digest,
                                                    arguments=normalized, input_id=receipt.input_id)):
                                            raise ValueError("Invocation mismatch.")
                                    except (AttributeError, TypeError, ValueError, ValidationError):
                                        raise PermissionError("The native connector invocation is invalid.") from None
                                    await self.database.graphs.authorize_authority(
                                        db, scope, operation=receipt.operation, grant_id=receipt.grant_id,
                                        tool_definition=definition,
                                    )
                                    identity = receipt.reservation_identity
                                    rows = (await db.scalars(select(AgentGraphReservation).where(
                                        AgentGraphReservation.turn_id == scope.graph.run_id,
                                        AgentGraphReservation.identity.in_([
                                            hashlib.sha256(identity.encode()).hexdigest(),
                                            hashlib.sha256((identity + ":output").encode()).hexdigest(),
                                        ]),
                                    ))).all()
                                    if ({row.kind for row in rows} != {"tool", "output"} or any(
                                            row.authority_id != scope.authority_id or row.visit != scope.graph.visit
                                            or row.fingerprint != hashlib.sha256(receipt.fingerprint.encode()).hexdigest()
                                            for row in rows) or next(row.reserved_units for row in rows
                                                                     if row.kind == "output") != receipt.output_hold):
                                        raise PermissionError("The native connector accounting receipt is unavailable.")
                            if (name.endswith("__call_tool") and scope.authority_id is None
                                    or model_activity and scope.authority_id is None):
                                await self.database.graphs.reserve(
                                    db, scope, "tool" if name.endswith("__call_tool") else "model",
                                    f"{info.workflow_id}/{scope.root_run_id}/{info.activity_id}",
                                )
                    if scope.acceptance_review_id and (
                        "__workspace__" in name or name.endswith("__call_tool")
                        and "__toolset__taskonaut_acceptance__" not in name
                    ):
                        method = getattr(getattr(input.args[0], "call", None), "method", None) if input.args else None
                        raise PermissionError(f"The assigned acceptance reviewer has no general execution tools or computer ({method}).")
            except (PermissionError, HTTPException) as error:
                from .agent_graph_service import GraphBudgetExceeded

                if isinstance(error, GraphBudgetExceeded):
                    await self.database.graphs.exhaust(scope)
                raise ApplicationError(
                    "Execution authority changed before this activity attempt.",
                    type="TaskonautGuidanceChanged" if isinstance(error, GuidanceChanged) else "TaskonautPermissionDenied",
                    non_retryable=True,
                ) from error
        if name == DECISION_ACTIVITY:
            scope = next((arg for arg in input.args if isinstance(arg, RunScope)), None)
            input_id = input.args[1] if len(input.args) > 1 and isinstance(input.args[1], str) else None
            if scope is None or not input_id:
                raise ApplicationError(
                    "The decision activity did not carry an authorized graph input.",
                    type="TaskonautMissingExecutionScope", non_retryable=True,
                )
            try:
                if scope.graph is None:
                    raise PermissionError("The decision activity has no admitted graph visit.")
                async with self.database.sessions.begin() as db:
                    from .agent_graph_contracts import DecisionNode

                    node, deadline = await self._authorize_graph_attempt(db, scope, input_id, info)
                    if not isinstance(node, DecisionNode):
                        raise PermissionError("The active graph visit is not a decision node.")
            except (PermissionError, HTTPException) as error:
                from .agent_graph_service import GraphBudgetExceeded

                if isinstance(error, GraphBudgetExceeded):
                    await self.database.graphs.exhaust(scope)
                raise ApplicationError(
                    "Execution authority changed before this activity attempt.",
                    type="TaskonautGuidanceChanged" if isinstance(error, GuidanceChanged) else "TaskonautPermissionDenied",
                    non_retryable=True,
                ) from error
            assert scope.graph is not None
            return await self.execute_model_activity(
                input, scope, deadline, info,
                identity=f"{info.workflow_namespace}/{info.workflow_id}/{info.activity_id}",
                # The paid decision belongs to the visit, not a Temporal attempt:
                # a broker retry must not buy a second answer.
                logical_identity=(
                    f"{info.workflow_namespace}/{info.workflow_id}/"
                    f"{scope.graph.run_id}/{scope.graph.visit}"
                ),
                foreground=True,
            )
        if prepared_attachment is not None:
            assert scope is not None and workspace_receipt is not None
            async with asyncio.timeout_at(deadline):
                await self._check_workspace_result(scope, workspace_receipt, prepared_attachment)
            return prepared_attachment
        if scope is not None and model_activity:
            serialized = getattr(input.args[0], "serialized_run_context", {}) if input.args else {}
            return await self.execute_model_activity(
                input, scope, deadline, info,
                identity=(
                    f"{info.workflow_namespace}/{info.workflow_id}/"
                    f"{info.workflow_run_id}/{info.activity_id}/{info.attempt}"
                ),
                # A workflow retry/reset changes run_id, but does not authorize
                # paying again for this activity of the same admitted turn.
                logical_identity=f"{info.workflow_namespace}/{info.workflow_id}/{scope.root_run_id}/{info.activity_id}",
                foreground=(not name.endswith("__summarize") and isinstance(serialized, dict)
                            and serialized.get("run_id") == scope.root_run_id),
            )
        if scope is not None and name.endswith("__call_tool"):
            wire = input.args[0] if input.args else None
            serialized = getattr(wire, "serialized_run_context", {})
            call_id = serialized.get("tool_call_id") if isinstance(serialized, dict) else None
            attributes = activity_attributes(scope, info, call_id=call_id)
            with (
                self.database.tracer.start_as_current_span("taskonaut.tool.attempt", attributes=attributes),
                tool_timing(self.database, scope, getattr(wire, "tool_def", None), call_id),
            ):
                return await self.execute_with_deadline(input, deadline)
        if scope is not None and name.endswith("__workspace__call") and input.args:
            wire = input.args[0]
            serialized = getattr(wire, "serialized_run_context", {})
            attached = getattr(wire, "ref", None) is not None
            pinned = startup_wire is not None
            if pinned:
                # Attach the prepared reference before dispatch, so the root ensure
                # cannot allocate a second computer.
                input = ExecuteActivityInput(fn=input.fn, args=[startup_wire, *input.args[1:]],
                                             executor=input.executor, headers=input.headers)
                wire = startup_wire
            if workspace_receipt is not None:
                from .workspace_operations import WorkspaceOperations

                operations = WorkspaceOperations(self.database)
                if deadline is None:
                    raise ApplicationError("The workspace invocation has no deadline.",
                                           type="TaskonautPermissionDenied", non_retryable=True)
                async with asyncio.timeout_at(deadline), execution_budget.attempt(deadline):
                    try:
                        if not isinstance(wire.ref, WorkspaceRef):
                            raise PermissionError("The workflow file call has no retained reference.")
                        permit = await operations.authorize_workflow_file_call(
                            scope, workspace_receipt, wire.ref, wire.call,
                            activity_key=json.dumps([info.workflow_namespace, info.workflow_id,
                                                     info.workflow_run_id, info.activity_id]),
                        )
                        if permit.result is not None:
                            result = permit.result
                        else:
                            result = await self.next.execute_activity(input)
                            # Record a confirmed outcome even if permission is revoked after
                            # dispatch; the separate publication check still refuses its output.
                            await operations.observe_workflow_file_result(scope, permit, result)
                        await self._check_workspace_result(scope, workspace_receipt, result)
                        return result
                    except (PermissionError, ValueError, TypeError) as error:
                        raise ApplicationError("The workflow file request is not authorized.",
                                               type="TaskonautPermissionDenied", non_retryable=True) from error
            if (
                getattr(getattr(wire, "call", None), "method", None) == "ensure"
                and isinstance(serialized, dict) and serialized.get("run_id") == scope.root_run_id
            ):
                async with computer_timing(
                    self.database, scope, "reuse" if attached else "cold", ensure=True,
                ) as timing:
                    result = await self.execute_with_deadline(input, deadline)
                    if getattr(result, "error", None) is not None:
                        timing.status = "failed"
                    await self._check_workspace_result(
                        scope, workspace_receipt, result, binding=workspace_binding, pinned=pinned,
                    )
                    return result
            result = await self.execute_with_deadline(input, deadline)
            await self._check_workspace_result(
                scope, workspace_receipt, result, binding=workspace_binding, pinned=pinned,
            )
            return result
        return await self.execute_with_deadline(input, deadline)

    async def execute_model_activity(
        self, input: ExecuteActivityInput, scope: RunScope, deadline: float | None, info: Any,
        *, identity: str, logical_identity: str, foreground: bool,
    ) -> Any:
        """Run one admitted model activity under its usage capture and deadline."""
        usage = InferenceActivity(
            self.database, scope, identity,
            logical_identity=logical_identity, foreground=foreground,
        )
        token = INFERENCE_ACTIVITY.set(usage)
        try:
            attributes = activity_attributes(scope, info)
            with self.database.tracer.start_as_current_span("taskonaut.model.attempt", attributes=attributes):
                result = await self.execute_with_deadline(input, deadline)
                await usage.result(result)
                return result
        except Exception as error:
            if usage.admission_error is not None:
                raise ApplicationError(
                    "Product inference admission refused; no new model request was dispatched.",
                    type=admission_error_type(getattr(usage.admission_error, "basis", "other")),
                    non_retryable=True,
                ) from error
            if gateway_budget_exceeded(error):
                raise ApplicationError(
                    GATEWAY_BUDGET_EXCEEDED_MESSAGE, type=GATEWAY_BUDGET_EXCEEDED_TYPE, non_retryable=True,
                ) from None
            raise
        finally:
            INFERENCE_ACTIVITY.reset(token)

    async def execute_step_append(self, input: ExecuteActivityInput, info: Any) -> Any:
        from .stores import recovery_append

        if info.attempt not in (1, 2):
            raise ApplicationError("Invalid append attempt.", non_retryable=True)
        deadline = attempt_deadline(info)
        if info.schedule_to_close_timeout is None:
            raise ApplicationError("Append has no schedule deadline.", non_retryable=True)
        remaining = (info.scheduled_time + info.schedule_to_close_timeout - datetime.now(UTC)).total_seconds()
        schedule_deadline = asyncio.get_running_loop().time() + remaining
        deadline = schedule_deadline if deadline is None else min(deadline, schedule_deadline)
        count = [0]
        token = recovery_append.set(count if info.attempt == 2 else None)
        try:
            result = await self.execute_with_deadline(input, deadline)
            if info.attempt == 2 and count[0] != 1:
                raise ValueError("Recovery did not verify exactly one event.")
            return result
        except Exception as error:
            raise ApplicationError("Step event append failed.", type="TaskonautStepAppendFailed",
                                   non_retryable=True) from error
        finally:
            recovery_append.reset(token)

    async def _check_workspace_result(
        self, scope: RunScope, receipt: NativeToolInvocation | None, result: Any,
        *, binding: WorkspaceRef | None = None, pinned: bool = False,
    ) -> None:
        if receipt is None:
            if binding is None:
                raise PermissionError("The workspace result has no retained binding.")
            if pinned and (not isinstance(result, WorkspaceCallResult) or result.ref != binding):
                raise PermissionError("The workspace startup result differs from its prepared binding.")
            if len(TOOL_PAYLOAD.dump_json(result)) > MAX_OUTPUT_HOLD:
                raise PermissionError("The workspace result exceeds its reserved output allowance.")
        elif len(TOOL_PAYLOAD.dump_json(result)) > receipt.output_hold:
            raise PermissionError("The workspace result exceeds its reserved output allowance.")
        await self.database.authorize_scope(scope, input_id=receipt.input_id if receipt is not None else None)

    async def execute_with_deadline(self, input: ExecuteActivityInput, deadline: float | None) -> Any:
        if deadline is None:
            return await self.next.execute_activity(input)
        # Timeout cancellation still traverses the existing SDK/effect receipts;
        # subsequent infrastructure retries must pass the expired visit fence.
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("The admitted activity deadline expired before dispatch.")
        async with execution_budget.attempt(deadline), asyncio.timeout_at(deadline):
            return await self.next.execute_activity(input)


class ExecutionAuthority(Interceptor):
    """Run on every attempt, including infrastructure retries on another worker."""

    def __init__(self, database: Database):
        self.database = database

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        return AuthorizedActivity(next, self.database)
