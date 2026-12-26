"""Execute canonical connectors with invocation-local helpers and current authority."""

import asyncio
import copy
import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from app.connector_errors import ArgumentIssue, ConnectorError
from app.connectors import (
    CONTEXT_OPERATIONS,
    SCOPED_ADAPTERS,
    TOOLS,
    VICTORIALOGS_INFERENCE_STREAM,
    dispatch_authorization,
    fenced_transport,
)
from app.db import database as source_database
from app.infrastructure_connections import INFRASTRUCTURE_WRITE_OPERATIONS, redacted_input
from app.integrations.catalog import PREFLIGHT_RETRY_WRITES, READ_REFUSALS, write_refusal
from app.integrations.gitlab import PATCH_PREPARATIONS, REFRESH_OPERATION, prepare_commit
from app.integrations.youtrack import (
    CLOSE_DUPLICATE_OPERATION,
    PROJECT_WRITE_OPERATIONS,
    SETTLE_OPERATION,
    STOP_OPERATION,
    WORK_OPERATIONS,
)
from app.mcp_tools import MCP_NAMES, is_catalog_request
from app.personal_slack import Selection
from app.planfix import COMMENT_OPERATION
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ToolFailed

from .connection_policy import ConnectionPolicy
from .connections import (
    PINNED_CONNECTOR_OPERATIONS,
    GraphConnectorCall,
    agent_connector_operation,
    explicit_connector_selection,
    scoped_operation_name,
)
from .connector_effects import OPERATIONS, ConnectorBinding, ConnectorEffect
from .contracts import TOOL_PAYLOAD, Grant, RunScope, native_receipt_payload
from .input_identity import input_identity
from .integrations.confirmation import ConfirmationReconciliation
from .integrations.delivery import EngineeringDelivery
from .integrations.sonarqube import SonarQubeRules
from .integrations.workspace_commit import WorkspaceCommits
from .target_claims import TargetClaimBusy
from .telemetry import SafeTracer, database_phase, tracer

if TYPE_CHECKING:
    from .integrations.remediation_admission import RemediationPublication
    from .product_connections import ProductConnections


# VictoriaLogs keeps only the transport-safe code and, when the provider
# answered, its numeric status. Response bodies, provider messages and
# credentials never enter the deterministic receipt.
_VICTORIALOGS_READ_FAILURES = frozenset({
    "provider_http_error", "response_unavailable", "connection_unavailable",
    "outcome_unknown", "output_limit",
})
_HOST_TRANSIENT_CATEGORIES = frozenset(("network", "timeout", "rate_limit", "server_error"))
_HOST_TRANSIENT_STATUSES = {
    408: "timeout", 429: "rate_limit", 500: "server_error",
    502: "server_error", 503: "server_error", 504: "server_error",
}


def _transient_details(error: ConnectorError) -> tuple[str, int | None, int | None] | None:
    """Identify only allowlisted transient provider failures and safe metadata."""
    status = error.status_code
    status_code = status if type(status) is int and 100 <= status <= 599 else None
    category = _HOST_TRANSIENT_STATUSES.get(status_code) if status_code is not None else None
    if status is None and error.transient_category in ("network", "timeout"):
        category = error.transient_category
    if category is None:
        return None
    delay = error.retry_after
    retry_after: int | None = None
    if type(delay) is int and delay >= 0:
        retry_after = delay
    elif isinstance(delay, float) and math.isfinite(delay) and delay >= 0:
        retry_after = math.ceil(delay)
    return category, status_code, retry_after


async def _exact_pending_reservation(effect: ConnectorEffect) -> bool:
    state, evidence = await effect.retained_state()
    return (
        state == "pending" and evidence.phase == "reserved"
        and evidence.dispatch is None
        and not evidence.observations and not evidence.readbacks
        and not evidence.manual and not evidence.progress
        and evidence.acknowledgement is None and evidence.host_result is None
    )


def _owner_check_evidence(scope: RunScope, grant: Grant, args: dict[str, Any], result: Any) -> tuple[bool, tuple[int, ...]]:
    """Prove sealed MR owner checks only for the exact admitted delivery target and pipeline."""
    if grant.kind != "gitlab" or not isinstance(result, dict):
        return False, ()
    from app.integrations.gitlab import (
        MR_PIPELINE_SOURCE,
        delivery_ci_owner_evidence,
        delivery_pipeline_ref,
    )
    from pydantic import MISSING

    from .acceptance_contracts import DeliveryAcceptancePolicy, DeliveryCandidatePin

    contract = scope.goal_contract
    terms = contract.terms if contract is not None else None
    policy = terms.acceptance_policy if terms is not None else None
    if (not isinstance(policy, DeliveryAcceptancePolicy)
            or policy.default_branch_push is not None
            or policy.grant_id != grant.id
            or policy.pipeline_source != MR_PIPELINE_SOURCE
            or policy.project_id != args.get("project_id")
            or policy.target_branch != args.get("target_branch")):
        return False, ()
    if any(result.get(key) != args.get(key) for key in (
        "project_id", "iid", "mr_id", "sha", "source_branch", "target_branch",
    )):
        return False, ()
    pipeline = result.get("pipeline")
    if (not isinstance(pipeline, dict) or type(pipeline.get("id")) is not int or pipeline["id"] <= 0
            or str(pipeline.get("project_id")) != policy.project_id
            or pipeline.get("sha") != args.get("sha")
            or pipeline.get("ref") != delivery_pipeline_ref(
                args.get("iid"), args.get("source_branch"), MR_PIPELINE_SOURCE,
            )
            or pipeline.get("source") != policy.pipeline_source):
        return False, ()
    pin = policy.pinned_candidate
    if pin is not MISSING and (
        not isinstance(pin, DeliveryCandidatePin)
        or (args.get("iid"), args.get("sha"), args.get("mr_id"), pipeline["id"])
        != (pin.iid, pin.sha, pin.mr_id, pin.pipeline_id)
    ):
        return False, ()
    return delivery_ci_owner_evidence(result, policy.extra_required_checks)


class HostRefusal(ToolFailed):
    """A safe host failure reason without any provider message or payload."""

    def __init__(self, reason: str, *, status_code: int | None = None, issue: ArgumentIssue | None = None):
        super().__init__("Operation failed.")
        self.reason = reason
        self.issue = issue
        self.status_code = status_code


class HostTransient(ToolFailed):
    """A safe pre-dispatch transient failure owned by the host retry policy."""

    def __init__(self, category: str, *, status_code: int | None = None,
                 retry_after: int | None = None, effect: ConnectorEffect | None = None):
        if category not in _HOST_TRANSIENT_CATEGORIES:
            raise ValueError("Invalid transient failure category.")
        if status_code is not None and (type(status_code) is not int or not 100 <= status_code <= 599):
            raise ValueError("Invalid transient provider status.")
        if retry_after is not None and (type(retry_after) is not int or retry_after < 0):
            raise ValueError("Invalid transient retry interval.")
        super().__init__("Operation failed.")
        self.category = category
        self.status_code = status_code
        self.retry_after = retry_after
        self.effect = effect


@dataclass(frozen=True)
class HostInvocation:
    run_id: str
    call_id: str
    input_id: str
    tool_name: str
    arguments: dict[str, Any]
    # Set only by the server-side acceptance continuation. Ordinary graph hosts
    # leave these empty, so saved receipts and their identity are unchanged.
    input_turn_id: str = ""
    continuation_id: str = ""
    publication_source_sha: str | None = None
    acceptance_submission: Any = None
    retry_enabled: bool = False
    retry_deadline: datetime | None = None


def require_dispatch_time(deadline: datetime | None) -> None:
    if deadline is not None and datetime.now(UTC) >= deadline:
        raise PermissionError("The connector retry window expired.")


class _Invocation:
    def __init__(
        self, connectors: Any, authorize: Callable[[], Awaitable[None]] | None, *, recheck: bool,
        github_instance: str | None = None, effect: ConnectorEffect | None = None,
        owned_tracer: SafeTracer | None = None, retry_enabled: bool = False,
        retry_deadline: datetime | None = None,
    ):
        self.connectors, self.authorize, self.recheck = connectors, authorize, recheck
        self.github_instance = github_instance
        self.retry_enabled = retry_enabled
        self.retry_deadline = retry_deadline
        self.loop = asyncio.get_running_loop()
        self.effect: ConnectorEffect | None = effect
        self.tracer = owned_tracer if owned_tracer is not None else tracer()

    async def check(self) -> None:
        authorize = self.authorize
        if authorize is not None:
            async def verify() -> None:
                await authorize()

            # Native SQL resources stay on their owning loop, even while the
            # canonical helper runs synchronous Store operations in a thread.
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(verify(), self.loop))

    def guarded(self, request: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def invoke(*args: Any, **kwargs: Any) -> Any:
            # A fenced credential rotation holds exclusive write ownership of the
            # exact instance and re-checks its generation and authority itself.
            # Its token exchange must not reborrow that Store transaction.
            fenced = fenced_transport()
            if not fenced:
                await self.check()
            method = args[0] if args else kwargs.get("method")
            if (self.effect is not None and self.effect.binding.operation not in MCP_NAMES
                    and method in {"POST", "PUT", "PATCH", "DELETE"}):
                path = args[1] if len(args) > 1 else kwargs["path"]
                payload, params = kwargs.get("json") or {}, kwargs.get("params")
                operation = self.effect.binding.operation
                if operation in INFRASTRUCTURE_WRITE_OPERATIONS:
                    # Retained dispatch keeps the exact target identity and hashes
                    # of the request, never bodies, keys or file contents.
                    payload = redacted_input(operation, self.effect.arguments)
                    params = None
                elif operation == "gitlab_api_write":
                    from app.integrations.gitlab import GitLab, redacted_evidence

                    token = GitLab.configuration(kwargs["credentials"]).token
                    payload = cast(dict[str, Any], redacted_evidence(payload, token))
                    params = cast(dict[str, Any] | None, redacted_evidence(params, token))
                await self.effect.claim(method, path, payload, params=params)
            require_dispatch_time(self.retry_deadline)
            with self.tracer.start_as_current_span("taskonaut.connector.request"):
                result = await request(*args, **kwargs)
            if not fenced and (self.recheck or method == "GET"):
                await self.check()
            return result
        return invoke

    def run[T](self, operation: Callable[[Any], Awaitable[T]]) -> T:
        bound = copy.copy(self.connectors)
        if self.github_instance is not None:
            bound.github = self.connectors.github.for_instance(self.github_instance)
        bound.locks = defaultdict(asyncio.Lock)
        bound.personal_slack = copy.copy(bound.personal_slack)
        bound.personal_slack.connectors, bound.personal_slack.locks = bound, {}
        for provider in ("github", *SCOPED_ADAPTERS):
            adapter = copy.copy(getattr(bound, provider))
            setattr(bound, provider, adapter)
            adapter.connectors = bound
            if self.effect is not None and provider == TOOLS[self.effect.binding.operation][0]:
                adapter.lifecycle = self.effect
            if self.retry_enabled and provider == "gitlab":
                # Host retry owns the attempt and any provider Retry-After;
                # never multiply it with the adapter's nested GET retry.
                adapter.transport_retry = False
            for key, value in vars(adapter).items():
                if isinstance(value, asyncio.Lock):
                    setattr(adapter, key, asyncio.Lock())
            if self.authorize is not None:
                adapter.request = self.guarded(adapter.request)
        if self.authorize is not None:
            bound.request = self.guarded(bound.request)

        async def execute() -> T:
            return await operation(bound)

        return asyncio.run(execute())


class CanonicalConnectorExecution(EngineeringDelivery, ConfirmationReconciliation, SonarQubeRules, WorkspaceCommits):
    def __init__(self, connections: ProductConnections):
        self.connections = connections

    def _context_read(self, scope: RunScope, grant: Grant, operation: str,
                      arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate each collection constituent without widening its outer grant."""
        from app.capabilities import descriptor_for
        from pydantic_ai.tools import ToolDefinition

        from .connections import canonical_connection_operation

        descriptor = descriptor_for(operation)
        if (descriptor is None or descriptor.provider != grant.kind or descriptor.effect != "read"
                or descriptor.remote_inference):
            raise ToolFailed("Context collection requires a confirmed mechanical read operation.")
        full_name = f"{grant.kind}_{grant.id[:8]}_" + operation.removeprefix(grant.kind + "_")
        canonical_connection_operation(scope, full_name, ToolDefinition(name=full_name, metadata={
            "taskonaut_connection": {"operation": operation, "grant_id": grant.id},
        }))
        policy = ConnectionPolicy.model_validate(grant.policy)
        if not policy.allows(operation) or policy.needs_approval(descriptor.approval):
            raise PermissionError("A context constituent is not permitted by the selected account policy.")
        return descriptor.schema.model_validate(arguments).model_dump(mode="json", exclude_unset=True)

    def _host_request(self, scope: RunScope, grant: Grant, name: str, arguments: dict[str, Any],
                      host: HostInvocation) -> tuple[str, dict[str, Any]]:
        from app.capabilities import descriptor_for
        from app.integrations.gitlab import PUSH_JOB_OPERATION
        from pydantic_ai.tools import ToolDefinition

        from .connections import canonical_connection_operation

        full_name = scoped_operation_name(grant.kind, grant.id, name)
        graph_ok = name != PUSH_JOB_OPERATION and scope.graph is not None and (
            host.call_id == f"visit_{scope.graph.visit}"
            or host.call_id.startswith(f"wait_{scope.graph.visit}_")
        )
        continuation_ok = (
            scope.graph is None and bool(scope.acceptance_continuation_id)
            and host.continuation_id == scope.acceptance_continuation_id
            and bool(host.input_turn_id)
            and ((name == "gitlab_merge_merge_request" and host.call_id == "acceptance_merge")
                 or (name == PUSH_JOB_OPERATION and host.call_id == f"acceptance_push_job:{arguments.get('job_id')}"))
        )
        if (not isinstance(host, HostInvocation)
                or not all(isinstance(value, str) and value for value in (host.run_id, host.call_id, host.input_id))
                or host.run_id != scope.root_run_id or not (graph_ok or continuation_ok)
                or host.tool_name != full_name or host.arguments != arguments):
            raise ToolFailed("The host invocation does not match the original tool request.")
        descriptor = descriptor_for(name)
        if descriptor is None or name not in TOOLS:
            raise ToolFailed("The connected operation is unavailable.")
        if descriptor.write and name not in OPERATIONS:
            raise ToolFailed("This connector write has no canonical dispatch fence.")
        canonical_connection_operation(scope, full_name, ToolDefinition(name=full_name, metadata={
            "taskonaut_connection": {"operation": name, "grant_id": grant.id},
        }))
        policy = ConnectionPolicy.model_validate(grant.policy)
        if not policy.allows(name):
            raise PermissionError("The selected account policy does not permit this operation.")
        if policy.needs_approval(descriptor.approval) and not continuation_ok:
            raise PermissionError("This operation requires an approved agent tool invocation.")
        from pydantic import ValidationError

        try:
            validated = descriptor.schema.model_validate(arguments)
        except ValidationError as error:
            explain = descriptor.explain_invalid_arguments
            raise HostRefusal("invalid_arguments", issue=explain(arguments, error) if explain else None) from None
        return full_name, validated.model_dump(exclude_unset=True)

    async def _remediation_publication(
        self, scope: RunScope, grant: Grant, name: str, args: dict[str, Any],
        host_invocation: HostInvocation,
    ) -> RemediationPublication:
        """Derive one commit or merge request only from the saved admitted finding."""
        from app.integrations.remediation import PUBLICATION_OPERATIONS

        from .integrations.remediation_admission import validate_saved_remediation_publication

        if name not in PUBLICATION_OPERATIONS:
            raise PermissionError("This operation is not a remediation publication.")
        if (scope.graph is None or grant.read_only
                or host_invocation.call_id != f"visit_{scope.graph.visit}"):
            raise PermissionError("This remediation publication requires the deterministic write grant.")
        product = grant.policy.get("product") if isinstance(grant.policy, dict) else None
        base_url = product.get("base_url") if isinstance(product, dict) else None
        if not isinstance(base_url, str) or not base_url:
            raise PermissionError("The remediation publication has no confirmed GitLab destination.")
        async with self.connections.database.sessions() as db:
            node = await self.connections.database.graphs.authorize(db, scope)
            _, definition, _ = await self.connections.database.graphs.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            outputs = await self.connections.database.graphs.previous_outputs(
                db, scope.graph, definition,
            )
        try:
            return validate_saved_remediation_publication(node, definition, outputs, args, base_url)
        except (TypeError, ValueError) as error:
            raise PermissionError(str(error)) from None

    async def _review_job_admission(self, scope: RunScope, grant: Grant, host_invocation: HostInvocation):
        """Resolve review job authority from the authorized deterministic visit."""
        from .integrations.review_job_admission import validate_saved_review_job

        if (scope.graph is None or grant.kind != "gitlab" or grant.read_only
                or host_invocation.call_id != f"visit_{scope.graph.visit}"):
            raise PermissionError("A review job requires an authorized deterministic GitLab write visit.")
        async with self.connections.database.sessions() as db:
            node = await self.connections.database.graphs.authorize(db, scope)
            _, definition, _ = await self.connections.database.graphs.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            outputs = await self.connections.database.graphs.previous_outputs(db, scope.graph, definition)
        if getattr(node, "grant_id", None) != grant.id:
            raise PermissionError("The review job visit does not use this grant.")
        try:
            return validate_saved_review_job(node, definition, outputs)
        except (TypeError, ValueError) as error:
            raise PermissionError(str(error)) from None

    async def _planfix_comment_admission(
        self, scope: RunScope, grant: Grant, args: dict[str, Any], host: HostInvocation,
    ) -> str:
        from .agent_graph_contracts import DeterministicNode
        from .planfix_comment_admission import planfix_comment_source, planfix_comment_target

        if scope.graph is None or host.call_id != f"visit_{scope.graph.visit}":
            raise PermissionError("A Planfix comment requires a saved deterministic visit.")
        policy = ConnectionPolicy.model_validate(grant.policy)
        reads = ("planfix_task_read", "planfix_task_comments")
        if not all(policy.allows(operation) for operation in reads):
            raise PermissionError("The Planfix comment connection must allow task and comment readback.")
        graphs = self.connections.database.graphs
        async with self.connections.database.sessions() as db:
            node = await graphs.authorize(db, scope)
            if not isinstance(node, DeterministicNode) or node.grant_id != grant.id:
                raise PermissionError("The Planfix comment visit does not use this grant.")
            _, definition, _ = await graphs.definition_for(db, scope.turn_id, invocation_id=scope.graph.invocation_id)
            try:
                source = planfix_comment_source(definition, node)
                outputs = await graphs.previous_outputs(db, scope.graph, definition)
                resolved = graphs.resolve_inputs(node, outputs, "", definition)
            except ValueError as error:
                raise PermissionError(str(error)) from None
        readers = [item for item in scope.grants if item.id == source.grant_id]
        if len(readers) != 1 or type(resolved.get("task_id")) is not int or resolved != args:
            raise PermissionError("The comment differs from the saved Planfix task read or publication intent.")
        return planfix_comment_target(grant, readers[0], args)

    async def _authorize(self, scope: RunScope, grant: Grant, name: str, args: dict[str, Any],
                         input_id: str, host: HostInvocation | None, effect: ConnectorEffect | None,
                         ctx: RunContext[RunScope] | None = None, *, claim: bool = True,
                         ) -> dict[str, Any] | None:
        service = self.connections
        # A delivery child may only use its approved project and typed operations.
        from app.capabilities import descriptor_for
        from sqlalchemy import exists, func, select

        from .goal_models import Goal, GoalReceipt
        from .models import Event, Turn

        if name == REFRESH_OPERATION:
            from .integrations.gitlab_issue_proof import require_refresh_authority

            if host is None or scope.graph is None or host.call_id != f"visit_{scope.graph.visit}":
                raise PermissionError("A source refresh requires a deterministic host visit.")
            require_refresh_authority(scope, grant, args)

        child_prefix = "graph-terminal-delivery-child:"
        request_prefix = "terminal-delivery:"
        direct = select(Event.id).where(Event.identity == child_prefix + scope.turn_id)
        inherited = (
            select(Turn.id).join(Goal, Goal.source_turn_id == Turn.id)
            .outerjoin(Event, Event.identity == child_prefix + Turn.id)
            .where(Goal.session_id == scope.session_id,
                   Event.id.is_not(None) | (func.substr(Turn.request_key, 1, len(request_prefix)) == request_prefix))
        )
        descriptor = descriptor_for(name)
        mutation = descriptor is None or descriptor.effect != "read" or descriptor.remote_inference
        async with service.database.sessions() as db:
            is_delivery = direct.exists() | inherited.exists()
            if mutation and not (scope.acceptance_continuation_id and scope.graph is None):
                from .delegation_models import DelegatedSession
                from .integrations.delivery_review_return import REPAIR_PREFIX
                from .review_repair_contracts import (
                    REPAIR_CONTRACT_PREFIX,
                    review_repair_attempt_record_id,
                )

                repair = select(Turn.id).where(
                    Turn.id == scope.turn_id,
                    Turn.request_key.startswith(REPAIR_PREFIX)
                    | Turn.request_key.startswith(REPAIR_CONTRACT_PREFIX)
                    | exists(select(GoalReceipt.id).where(
                        GoalReceipt.id == review_repair_attempt_record_id(scope.turn_id),
                        GoalReceipt.session_id == scope.session_id,
                    )),
                )
                delegated = select(DelegatedSession.session_id).where(DelegatedSession.session_id == scope.session_id)
                delivery, constrained = (await db.execute(select(
                    is_delivery, repair.exists() | delegated.exists(),
                ))).one()
            else:
                delivery, constrained = await db.scalar(select(is_delivery)), False
        if constrained:
            await self._review_repair_mutation(scope, grant, name, args, effect)
        if delivery and descriptor is not None and descriptor.effect == "read" and not descriptor.remote_inference:
            await self.terminal_delivery_fence(scope, grant, name, args)
        if delivery and mutation:
            if name in {"gitlab_create_commit", "gitlab_create_merge_request"}:
                fence, commit = await self.terminal_delivery_fence(scope, grant, name, args)
                if effect is not None:
                    effect.once_fence = fence
                    effect.delivery_constraint = {
                        "project_id": args["project_id"],
                        "target_ref": scope.goal_contract.terms.acceptance_policy.target_branch,
                        "commit": commit,
                    }
                    if name == "gitlab_create_commit" and service.database.settings.delivery_checks:
                        effect.delivery_constraint["check_session_id"] = scope.session_id
            else:
                raise PermissionError("Terminal delivery permits only its typed commit and merge request.")
        confirmed_issue = None
        if name in MCP_NAMES and (host is not None or scope.graph is None or scope.authority_id is None):
            raise PermissionError("MCP requires an explicitly admitted agent-node connection.")
        normal_read = (
            descriptor is not None
            and descriptor.effect == "read"
            and not descriptor.remote_inference
            and effect is None
            and not delivery
            and name not in MCP_NAMES
            and name not in WORK_OPERATIONS
            and name not in CONTEXT_OPERATIONS
            and not scope.acceptance_continuation_id
        )
        service.require_grant(scope, grant)
        product = grant.policy.get("product") or {}
        shared_tracker = name in PROJECT_WRITE_OPERATIONS and product.get("account_scope") == "full"
        if (name in WORK_OPERATIONS or shared_tracker) and (
            host is None or scope.graph is None or grant.kind != "youtrack"
            or grant.id != service.database.settings.youtrack_claim_grant
        ):
            raise PermissionError("YouTrack lifecycle operations require a deterministic step and the enrolled grant.")
        if name in WORK_OPERATIONS or (
            name == "youtrack_issue_comment" and grant.kind == "youtrack" and product.get("account_scope") != "full"
        ):
            confirmed_issue = await self._confirmed_tracker_issue(
                scope, grant, args, action=name,
                **({"current_effect_id": effect.identity} if name == STOP_OPERATION and effect is not None else {}),
            )
        if effect is not None:
            await effect.check_requester()
        connector_read = None
        if scope.authority_id is not None:
            if scope.graph is None:
                raise PermissionError("Retained authority requires a graph binding.")
            from .connections import require_connector_reservation, require_reservations

            if host is not None:
                fingerprint = hashlib.sha256(json.dumps(
                    [name, grant.id, host.arguments], sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False, allow_nan=False,
                ).encode()).hexdigest()
                identity = f"{scope.graph.run_id}:visit:{scope.graph.visit}"
            if host is not None and host.call_id.startswith("wait_"):
                parts = host.call_id.split("_")
                if (len(parts) != 3 or parts[1] != str(scope.graph.visit)
                        or not parts[2].isascii() or not parts[2].isdigit() or int(parts[2]) < 1):
                    raise PermissionError("Invalid retained wait invocation identity.")
                identity = f"{scope.graph.run_id}:wait:{scope.graph.visit}:{parts[2]}"
            async with service.database.sessions() as db:
                definition = None
                if host is None:
                    from pydantic_ai.tools import ToolDefinition

                    full_name = scoped_operation_name(grant.kind, grant.id, name)
                    definition = ToolDefinition(name=full_name, metadata={"taskonaut_connection": {
                        "operation": name, "grant_id": grant.id,
                    }})
                call = GraphConnectorCall(grant, name, args, definition)
                if normal_read:
                    connector_read = call
                else:
                    await call.authorize(service.database.graphs, db, scope)
                if host is None:
                    if ctx is None:
                        raise PermissionError("The connector call has no native invocation context.")
                    await require_connector_reservation(db, scope, grant, name, args, input_id, ctx)
                else:
                    await require_reservations(db, scope, identity, fingerprint, None)
        if host is not None and scope.graph is None:
            if not scope.acceptance_continuation_id:
                raise PermissionError("A host invocation without a graph is not an admitted continuation.")
            from app.integrations.gitlab import PUSH_JOB_OPERATION

            if name == PUSH_JOB_OPERATION:
                await service.database.acceptance.authorize_push_job_continuation(
                    scope, grant, name, args, host.input_turn_id,
                )
            else:
                await service.database.acceptance.authorize_merge_continuation(
                    scope, grant, name, args, host.input_turn_id,
                )
        elif host is not None:
            from .agent_graph_contracts import DeterministicNode, PredicateWait, WaitNode

            if scope.graph is None:
                raise PermissionError("The graph host invocation requires its binding.")
            async with service.database.sessions() as db:
                if input_id != await service.database.goals.acceptance_input_frontier(db, scope.turn_id):
                    raise PermissionError("New guidance superseded this connector operation's input.")
                node = await service.database.graphs.authorize(db, scope)
                deterministic = (isinstance(node, DeterministicNode) and node.operation == name
                                 and node.grant_id == grant.id and host.call_id == f"visit_{scope.graph.visit}")
                if deterministic and name == CLOSE_DUPLICATE_OPERATION:
                    from .integrations.youtrack_duplicate import check_close_duplicate_dispatch

                    _admission, definition, _routes = await service.database.graphs.definition_for(
                        db, scope.turn_id, invocation_id=scope.graph.invocation_id,
                    )
                    await check_close_duplicate_dispatch(
                        service.database, db, scope, definition, node, args,
                    )
                if shared_tracker:
                    from .agent_graph_contracts import InputBinding, LiteralBinding
                    from .agent_graph_instance import admitted_parameters

                    binding = node.inputs.get("project")
                    project = None
                    if isinstance(binding, LiteralBinding):
                        project = binding.value
                    elif isinstance(binding, InputBinding) and scope.graph.invocation_id is None:
                        project = (await admitted_parameters(service.database, db, scope.turn_id)).get(binding.key)
                    if not deterministic or not project or args.get("project") != project:
                        raise PermissionError("A shared YouTrack action requires a project pinned at admission.")
                wait = (isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait)
                        and node.wait.operation == name and node.wait.grant_id == grant.id)
                if wait:
                    from datetime import UTC, datetime

                    from app.capabilities import descriptor_for
                    from sqlalchemy import select

                    from .agent_graph_wait import GraphWaits
                    from .models import Event, User

                    descriptor = descriptor_for(name)
                    row = await db.scalar(select(Event).where(Event.identity == GraphWaits.identity(scope.graph)))
                    actor = await db.get(User, scope.actor_id, populate_existing=True)
                    try:
                        state = json.loads(service.database.security.unseal(row.content)) if row and row.kind == "graph_wait" else {}
                        pending, pins, progress = state["pending"], state["binding"], state["progress"]
                        wait = (descriptor is not None and descriptor.effect == "read" and not descriptor.remote_inference
                                and progress["state"] == "waiting"
                                and datetime.now(UTC) < datetime.fromisoformat(progress["deadline"])
                                and host.call_id == f"wait_{scope.graph.visit}_{progress['attempts']}"
                                and pending == {"call_id": host.call_id, "operation": name, "grant_id": grant.id,
                                                "arguments": host.arguments}
                                and pins["run_id"] == scope.graph.run_id and pins["visit"] == scope.graph.visit
                                and pins["node_id"] == scope.graph.node_id and pins["actor_id"] == scope.actor_id
                                and actor is not None and actor.enabled
                                and pins["actor_auth_version"] == actor.auth_version and pins["actor_role"] == actor.role
                                and pins["input_id"] == input_id and pins["manifest_digest"] == scope.graph.manifest_digest
                                and pins["policy_digest"] == scope.graph.policy_digest)
                    except (ValueError, TypeError, KeyError):
                        wait = False
                if not deterministic and not wait:
                    raise PermissionError("The active graph visit does not permit this operation.")
        # One pre-dispatch point for live authority, the engineering contract
        # (when present) and the durable target claim. A missing contract keeps
        # the existing connection policy; the claim still fences the dispatch.
        def validate_grants(current: list[Grant]) -> None:
            service.check_grants(scope, current)

        await service.database.authorize_goal_tool(
            scope, name, args, input_id=input_id, grant_id=grant.id, claim=claim,
            continuation=bool(scope.acceptance_continuation_id and scope.graph is None),
            validate_grants=validate_grants, connector_read=connector_read,
        )
        if effect is not None and claim:
            from .goals import Goals
            from .target_claims import inputs_digest

            admission = Goals.uncontracted_admission(scope, name, args, grant_id=grant.id)
            if admission is not None and admission.effect != "read":
                effect.claim_fence = (
                    admission.claim_target or admission.target, admission.effect,
                    inputs_digest(name, args, grant_id=grant.id),
                )
        return confirmed_issue

    async def _check_reserved_output(self, scope: RunScope, host_invocation: HostInvocation | None,
                                     value: Any, ctx: RunContext[RunScope] | None = None) -> None:
        """The existing output reservation and strict NodeResult limit of each host call."""
        if scope.authority_id is None or scope.graph is None:
            return
        service = self.connections
        if host_invocation is None:
            from .contracts import NativeToolInvocation

            if ctx is None:
                raise PermissionError("The connector result has no invocation context.")
            receipt = NativeToolInvocation.model_validate(native_receipt_payload(ctx.metadata, ctx.tool_call_id))
            if len(TOOL_PAYLOAD.dump_json(value)) > receipt.output_hold:
                from .agent_graph_service import GraphBudgetExceeded

                raise GraphBudgetExceeded("The connector output exceeds its reserved allowance.")
            return
        from sqlalchemy import select

        from .agent_graph_contracts import DeterministicNode, PredicateWait, WaitNode
        from .agent_graph_models import AgentGraphReservation
        from .agent_graph_service import GraphBudgetExceeded

        identity = f"{scope.graph.run_id}:visit:{scope.graph.visit}:output"
        if host_invocation.call_id.startswith("wait_"):
            parts = host_invocation.call_id.split("_")
            if len(parts) != 3 or parts[1] != str(scope.graph.visit) or not parts[2].isascii() or not parts[2].isdigit():
                raise PermissionError("Invalid retained wait invocation identity.")
            identity = f"{scope.graph.run_id}:wait:{scope.graph.visit}:{parts[2]}:output"
        async with service.database.sessions() as db:
            node = await service.database.graphs.connector_result_node(db, scope)
            row = await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == scope.graph.run_id,
                AgentGraphReservation.kind == "output",
                AgentGraphReservation.identity == hashlib.sha256(identity.encode()).hexdigest(),
            ))
            if (not (isinstance(node, DeterministicNode)
                    or isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait))
                    or row is None or row.visit != scope.graph.visit or row.authority_id != scope.authority_id):
                raise PermissionError("The connector result has no retained output reservation.")
            if isinstance(node, DeterministicNode):
                result_bytes = len(service.database.graphs.deterministic_result(node, value).model_dump_json().encode())
            else:
                result_bytes = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
            if row.reserved_units is None or result_bytes > row.reserved_units:
                raise GraphBudgetExceeded("The connector output exceeds its reserved allowance.")

    async def call[T](
        self, operation: Callable[[Any], Awaitable[T]], *,
        authorize: Callable[[], Awaitable[None]] | None = None, recheck: bool = False,
        effect: ConnectorEffect | None = None,
    ) -> T:
        """Run a canonical helper off-loop, guarding each request when scoped.

        Reads may require a result recheck; writes must retain received evidence
        after revocation. A host continuation supplies its already-reserved
        effect so the same connector lifecycle records and reconciles the write.
        """
        invocation = _Invocation(self.connections.connectors, authorize, recheck=recheck, effect=effect)
        with dispatch_authorization(invocation.check if authorize is not None else None):
            return await source_database(invocation.run, operation)

    async def tool(self, scope: RunScope, grant: Grant, name: str, arguments: dict[str, Any], *,
                   ctx: RunContext[RunScope] | None = None,
                   host_invocation: HostInvocation | None = None) -> Any:
        """Execute a selected canonical tool without exposing helper rebinding."""
        service = self.connections
        if (ctx is None) == (host_invocation is None):
            raise ToolFailed("A single admitted invocation identity is required.")
        from app.capabilities import descriptor_for

        descriptor = descriptor_for(name)
        if descriptor is None or (descriptor.remote_inference and (
            ctx is None or scope.graph is None or scope.authority_id is None or agent_connector_operation(name) is None
        )):
            raise ToolFailed("This operation is not confirmed mechanical and cannot run without inference accounting.")
        from .integrations.remediation_admission import requires_host_only

        if requires_host_only(name) and host_invocation is None:
            raise PermissionError("This operation requires its deterministic host binding.")
        full_name = scoped_operation_name(grant.kind, grant.id, name)
        if host_invocation is not None:
            full_name, args = self._host_request(scope, grant, name, arguments, host_invocation)
            run_id, tool_call_id, current_input = (host_invocation.run_id, host_invocation.call_id,
                                                   host_invocation.input_id)
        else:
            assert ctx is not None
            if ctx.deps != scope:
                raise ToolFailed("The invocation does not match its admitted scope.")
            if not ConnectionPolicy.model_validate(grant.policy).allows(name):
                raise PermissionError("The selected account policy does not permit this operation.")
            run_id = str(ctx.run_id) if ctx.run_id else None
            tool_call_id = ctx.tool_call_id
            current_input = (ctx.metadata or {}).get("taskonaut_input_id") or input_identity(ctx)
            _, _, model, _ = TOOLS[name]
            # Forward supplied fields, not defaults that a provider may treat as edits.
            args = model.model_validate(arguments).model_dump(exclude_unset=True)
        if name == "gitlab_create_commit" and args.get("host_materialized"):
            raise HostRefusal("invalid_arguments")
        resolution_error = None
        if name == "gitlab_create_commit" and any(
            isinstance(action, dict) and action.get("workspace_path") is not None
            for action in args.get("actions", ())
        ):
            from app.integrations.gitlab import CreateCommit

            from .integrations.workspace_commit import WorkspaceCommitLimit, resolve_workspace_commit

            try:
                args = await resolve_workspace_commit(
                    CreateCommit.model_validate(args), await self._workspace_commit_reader(scope),
                )
            except WorkspaceCommitLimit as error:
                resolution_error = error
        from app.integrations.gitlab import PUSH_JOB_OPERATION

        from .integrations.review_job_admission import REVIEW_JOB_OPERATION, review_job_target

        review_job = None
        if name == REVIEW_JOB_OPERATION:
            if host_invocation is None:
                raise PermissionError("Review job play requires a deterministic host visit.")
            review_job = await self._review_job_admission(scope, grant, host_invocation)
            expected = {
                "project_id": review_job.project_id, "job_id": review_job.job_id,
                "job_name": review_job.name, "pipeline_id": review_job.pipeline_id,
                "ref": review_job.ref, "sha": review_job.sha, "mr_iid": review_job.mr_iid,
                "source_branch": review_job.source_branch, "default_branch": review_job.default_branch,
                "protected": False,
            }
            if args != expected:
                raise PermissionError("The review job request differs from the saved authority.")
        if name == PUSH_JOB_OPERATION and host_invocation is None:
            raise PermissionError("Push job play requires an acceptance continuation.")
        from app.integrations.remediation import ADMISSION_OPERATION, COMMIT_OPERATION, PUBLICATION_OPERATIONS

        from .target_claims import inputs_digest

        comment_target = None
        if name == COMMENT_OPERATION:
            assert host_invocation is not None
            comment_target = await self._planfix_comment_admission(scope, grant, args, host_invocation)
        publication = (
            await self._remediation_publication(scope, grant, name, args, host_invocation)
            if host_invocation is not None and name in PUBLICATION_OPERATIONS else None
        )
        finding_digest = (
            inputs_digest(ADMISSION_OPERATION, publication.admission_args, grant_id=grant.id)
            if publication is not None else None
        )
        write = descriptor.write
        effect = None
        # An MCP session can open its GET stream alongside a POST. Both renew
        # the same target claim, so serialize this call's checks, not its I/O.
        authorization_lock = asyncio.Lock() if write else nullcontext()

        retry_deadline = host_invocation.retry_deadline if host_invocation is not None else None

        async def authorize(claim: bool = True) -> None:
            async with authorization_lock:
                if publication is not None and finding_digest is not None:
                    await service.database.target_claims.verify_finding_reservation(
                        scope, target=publication.target, intent=ADMISSION_OPERATION, digest=finding_digest,
                    )
                with database_phase("connector", "authorize", owned_tracer=service.database.tracer):
                    await self._authorize(
                        scope, grant, name, args, current_input, host_invocation, effect, ctx, claim=claim,
                    )
                if claim:
                    require_dispatch_time(retry_deadline)

        try:
            await authorize()
        except TargetClaimBusy:
            if host_invocation is None or name not in OPERATIONS:
                raise
            from .models import Effect

            binding = ConnectorBinding(
                scope=scope, operation=name, grant_id=grant.id, run_id=run_id, call_id=tool_call_id,
                input_id=current_input, input_turn_id=host_invocation.input_turn_id,
            )
            async with service.database.sessions() as db:
                if await db.get(Effect, binding.effect_id()) is not None:
                    raise
            raise HostRefusal("target_busy") from None
        if resolution_error is not None:
            draft_credentials: dict[str, Any] = {}
            try:
                draft_credentials = await service.credentials(scope, grant, write=descriptor.write)
            except Exception:  # noqa: BLE001 - the size refusal must still be returned safely
                from .structured_logging import log_event

                log_event(
                    "connector.commit_draft_credentials_unavailable",
                    "Commit draft redaction credentials were unavailable",
                    level="warn", provider="gitlab", operation="gitlab_create_commit",
                )
            await self._preserve_commit_draft_safely(
                scope, grant, arguments, None, reason=resolution_error.code,
                credentials=draft_credentials, detail=resolution_error.detail,
            )
            raise HostRefusal(resolution_error.code) from None
        selected_names = None
        if name in PINNED_CONNECTOR_OPERATIONS:
            async with service.database.sessions() as db:
                node = await service.database.graphs.authorize(db, scope)
            selected_names = explicit_connector_selection(node, grant.id, name, args)
        if name in PATCH_PREPARATIONS:
            try:
                prepared = prepare_commit(name, args)
            except ConnectorError as error:
                raise HostRefusal(error.code) from None
            await self._check_reserved_output(scope, host_invocation, prepared, ctx)
            await authorize()
            return prepared
        if name == ADMISSION_OPERATION:
            from app.integrations.remediation import (
                FINDINGS_FIELD,
                PILOT_PROJECT,
                admission_result,
                destination_identity,
                finding_identity,
                remediation_target,
            )

            from .integrations.remediation_admission import (
                publication_finding,
                validate_saved_remediation_source,
            )

            if (scope.graph is None or host_invocation is None or grant.read_only
                    or host_invocation.call_id != f"visit_{scope.graph.visit}"):
                raise PermissionError("This remediation admission requires the deterministic write grant.")
            async with service.database.sessions() as db:
                node = await service.database.graphs.authorize(db, scope)
                _, definition, _ = await service.database.graphs.definition_for(
                    db, scope.turn_id, invocation_id=scope.graph.invocation_id,
                )
                outputs = await service.database.graphs.previous_outputs(db, scope.graph, definition)
            try:
                report = validate_saved_remediation_source(node, definition, outputs, args[FINDINGS_FIELD])
            except (TypeError, ValueError) as error:
                raise PermissionError(str(error)) from None
            packet = report.packet
            product = grant.policy.get('product') if isinstance(grant.policy, dict) else None
            base_url = product.get('base_url') if isinstance(product, dict) else None
            if not isinstance(base_url, str) or not base_url:
                raise PermissionError("The remediation admission has no confirmed GitLab destination.")
            destination = destination_identity(base_url, packet)
            reservations = []
            reserved = False
            finding_keys = dict.fromkeys(finding_identity(destination, packet, finding)
                                         for finding in packet[FINDINGS_FIELD])
            finding_key = publication_finding(definition)
            if finding_key is not None:
                if finding_key not in finding_keys:
                    raise PermissionError("The approved finding was not present in the saved report.")
                finding_keys = dict.fromkeys([finding_key])
            if report.sonar is not None:
                self._remediation_sonar_grant(scope, report.sonar)
                credentials = await service.credentials(scope, grant, write=True)

                async def confirm_default(bound: Any) -> None:
                    await bound.gitlab.confirm_remediation_default(
                        packet["default_branch"], packet["default_sha"], bound.gitlab.configuration(credentials),
                    )

                try:
                    await self.call(confirm_default, authorize=authorize, recheck=True)
                except ConnectorError as error:
                    raise ToolFailed(str(error)) from None
            for finding_key in finding_keys:
                target = remediation_target(finding_key)
                reservation = await service.database.target_claims.reserve_once(
                    scope, target=target, effect='write', intent=name,
                    digest=inputs_digest(name, args, grant_id=grant.id),
                )
                reserved = reserved or reservation.status == 'reserved'
                reservations.append({'finding_key': finding_key, 'target': target,
                                     'status': reservation.status})
            return admission_result(PILOT_PROJECT,
                                    'reserved' if reserved else 'already_reserved',
                                    reservations)
        sonar_link = None
        if publication is not None and publication.sonar is not None:
            sonar_link = await self._recheck_remediation_sonar(scope, publication.sonar, authorize)
        from .product_connections import instance_binding_for_grant, reuse_grant_binding

        selected_instance, selected_binding = await instance_binding_for_grant(service, grant)
        collection = None
        planned_reads = ()
        repository_id = None
        if name in CONTEXT_OPERATIONS:
            from app.context_contracts import ContextRequirements

            if (host_invocation is None or scope.graph is None
                    or host_invocation.call_id != f"visit_{scope.graph.visit}"):
                raise PermissionError("Context collection requires an admitted deterministic visit.")
            if CONTEXT_OPERATIONS[name] != grant.kind:
                raise ToolFailed("The context collection does not select this provider account.")
            collection = ContextRequirements.model_validate(args)
            if grant.kind == "github":
                from .github_workflow_types import RepositoryTarget
                from .product_github_routing import RepositoryGrant, resolve_grant

                github = await source_database(service.connectors.github.for_instance, selected_instance)
                repository_id = RepositoryGrant.model_validate(grant.policy["product"]).repository_id
                for facet in collection.facets:
                    if not facet.operation.startswith("github_"):
                        raise ToolFailed("A collection cannot mix provider accounts.")
                    selected = facet.arguments.model_dump(mode="json")
                    target = RepositoryTarget(repository=selected.get("repository", ""),
                                              repository_id=selected.get("repository_id") or repository_id)
                    resolved = await resolve_grant(service, scope, (grant,), target, facet.operation, writing=False)
                    if resolved.id != grant.id:
                        raise ToolFailed("The context target changed its selected account.")
                planned_reads = await source_database(github.context_operations, collection, repository_id=repository_id)
            else:
                adapter = getattr(service.connectors, grant.kind)
                planned_reads = await source_database(adapter.context_operations, collection)
            for operation, requested in planned_reads:
                validated = self._context_read(scope, grant, operation, requested)
                if scope.goal_contract is not None:
                    await service.database.authorize_goal_tool(scope, operation, validated, grant_id=grant.id)
        if scope.authority_id is not None and ctx is not None and not write:
            from sqlalchemy import select, update

            from .agent_graph_models import AgentGraphReservation
            from .contracts import NativeToolInvocation

            receipt = NativeToolInvocation.model_validate(native_receipt_payload(ctx.metadata, ctx.tool_call_id))
            output_key = hashlib.sha256((receipt.reservation_identity + ":output").encode()).hexdigest()
            marker = hashlib.sha256(b"taskonaut/native-connector-dispatch-claimed/v1").hexdigest()
            async with service.database.sessions.begin() as db:
                await service.database.graphs.lock_run(db, receipt.root_id)
                row = await db.scalar(select(AgentGraphReservation).where(
                    AgentGraphReservation.turn_id == receipt.root_id,
                    AgentGraphReservation.kind == "output", AgentGraphReservation.identity == output_key,
                ))
                if row is None or row.result_digest is not None or row.settled_units is not None:
                    raise PermissionError("An earlier connector read cannot be safely repeated.")
                changed = await db.scalar(update(AgentGraphReservation).where(
                    AgentGraphReservation.id == row.id, AgentGraphReservation.result_digest.is_(None),
                    AgentGraphReservation.settled_units.is_(None),
                ).values(result_digest=marker).returning(AgentGraphReservation.id))
                if changed is None:
                    raise PermissionError("Another worker claimed this connector read.")
        bot_grant = grant.kind == "slack" and grant.policy["product"].get("access") == "bot"
        bot_history = grant.kind == "slack" and name in {"slack_channel", "slack_thread"} and (
            args.get("as_bot") is True or bot_grant
        )
        bot_only = grant.kind == "slack" and (name in {"slack_me", "slack_send"} or bot_history)
        if bot_grant and not bot_only:
            # A bot installation owns no shared user token: an as_bot=False
            # request would borrow the organization's user account instead.
            raise ToolFailed("The selected Slack bot reads and sends only as its own installation.")
        # The selected bot determines transport, not the retained request fingerprint.
        provider_args = {**args, "as_bot": True} if bot_history else args
        # The DM destination comes from this validated request, never from the
        # transport arguments; every request and the token mint revalidate the
        # same stored binding, so a handoff while waiting releases nothing.
        dm_channel: str | None = args["channel"] if bot_history else None

        async def request_authority() -> None:
            await authorize()
            if dm_channel is not None:
                await service.require_bot_dm(scope, grant, dm_channel)

        if bot_only:
            await service.check(scope, grant)
            if grant.policy["product"]["personal_owner"]:
                raise ToolFailed("Bot access requires the organization Slack account selection.")
            credentials = {}
            bot_token = await service.bot_token(scope, grant, authorize=request_authority)
        elif collection is not None and grant.kind == "github":
            # Resolve only the saved installation locally; token minting remains
            # inside the collector's guarded source budget.
            await authorize()
            credentials = await service.saved_source_credentials(grant)
            await authorize()
            bot_token = None
        else:
            with reuse_grant_binding(selected_binding):
                credentials = await service.credentials(scope, grant, write=write)
            if name in PROJECT_WRITE_OPERATIONS:
                # Only this invocation is narrowed. The stored account and its grant never change.
                if credentials.get("account_scope") == "full":
                    credentials = {**credentials, "project_ids": [args["project"]]}
                    del credentials["account_scope"]
                elif args.get("project") is not None and credentials.get("project_ids") != [args["project"]]:
                    raise PermissionError("The requested project differs from the selected YouTrack grant.")
            bot_token = None
        invocation = _Invocation(
            service.connectors, request_authority, recheck=not write,
            owned_tracer=service.database.tracer,
            github_instance=selected_instance if grant.kind == "github" else None,
            retry_enabled=host_invocation.retry_enabled if host_invocation is not None else False,
            retry_deadline=retry_deadline,
        )
        if name in OPERATIONS:
            from pydantic_ai.messages import ToolCallPart
            from pydantic_ai.tools import ToolDefinition

            from .connections import canonical_connection_operation
            from .effects import effect_id

            if not run_id or not tool_call_id:
                raise ToolFailed("Connector writes require the actual admitted run and call identity.")
            definition = ToolDefinition(name=full_name, metadata={"taskonaut_connection": {
                "operation": name, "grant_id": grant.id,
            }})
            canonical_connection_operation(scope, full_name, definition)
            binding = ConnectorBinding(scope=scope, operation=name, grant_id=grant.id,
                                       run_id=run_id, call_id=tool_call_id,
                                       input_id=current_input,
                                       input_turn_id=host_invocation.input_turn_id if host_invocation is not None else "")
            eff_id = (effect_id(ctx, ToolCallPart(full_name, arguments, tool_call_id=tool_call_id)) if ctx
                      else binding.effect_id())
            if host_invocation is not None:
                from .effects import EffectReceipts

                try:
                    await EffectReceipts(service.database).reserve(scope, eff_id, full_name, arguments, connector=binding)
                except ValueError:
                    raise ToolFailed("The connector call does not match its original request.") from None
            effect = ConnectorEffect(
                service.database, eff_id, binding, full_name, args if name in MCP_NAMES else arguments, authorize,
            )
            if name == "gitlab_create_merge_request" and host_invocation is not None:
                effect.publication_source_sha = host_invocation.publication_source_sha
            if host_invocation is not None and host_invocation.acceptance_submission is not None:
                effect.acceptance_submission = host_invocation.acceptance_submission
            if review_job is not None or name == PUSH_JOB_OPERATION:
                from app.integrations.accounts import gitlab_connection

                config = gitlab_connection(credentials)
                target = review_job_target(config, args["project_id"], args["job_id"])
                effect.once_fence = (target, "deploy", name, inputs_digest(name, args))
            if name == REFRESH_OPERATION:
                from app.integrations.accounts import gitlab_connection

                config = gitlab_connection(credentials)
                # Changing the requested base must not allow a second push
                # after an ambiguous acknowledgement for this source head.
                identity = [config.endpoint_identity, args["project_id"], args["source_branch"], args["source_sha"]]
                digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
                effect.once_fence = (f"grant:gitlab-refresh/{digest}", "write", name, inputs_digest(name, args))
            if comment_target is not None:
                effect.once_fence = (comment_target, "publish", name, inputs_digest(name, args))
            state, retained = await effect.retained_state()
            if state != "pending" or retained.phase != "reserved":
                await authorize(claim=False)
                if host_invocation is not None:
                    # The retained host result is the original proof of the
                    # action. A later state observation must not erase it, but
                    # a row with no confirming observation is never proof.
                    if (not any(item.outcome == "confirmed" for item in retained.observations)
                            or retained.host_result is None
                            or set(retained.host_result) != {"value"}):
                        raise ToolFailed("The confirmed connector result is unavailable and will not be repeated.")
                    return retained.host_result["value"]
                return {"retained_effect": effect.identity,
                        "observation": retained.observations[-1].model_dump() if retained.observations else None,
                        "acknowledgement": retained.acknowledgement}
            invocation.effect = effect

        branch_issue = None
        if effect is not None and name == "gitlab_create_commit" and not args.get("branch"):
            from .integrations.gitlab_issue_proof import claimed_issue_key

            branch_issue = await claimed_issue_key(service.database, scope)

        async def operate(bound: Any) -> Any:
            if effect is not None and name in {"gitlab_create_commit", "gitlab_create_merge_request"}:
                from app.integrations.gitlab import GitLabRunProvenance

                from .links import session_url

                bound.gitlab.run_provenance = GitLabRunProvenance(
                    turn_id=effect.binding.scope.turn_id,
                    session_url=session_url(service.database.settings.public_url, effect.binding.scope.session_id),
                    effect_id=effect.identity,
                    claimed_issue_key=branch_issue,
                )

            async def authorize_read(operation: str, requested: dict[str, Any]) -> None:
                if operation not in {item[0] for item in planned_reads}:
                    raise PermissionError("The collector attempted an undeclared constituent operation.")

                async def verify() -> None:
                    await authorize()
                    validated = self._context_read(scope, grant, operation, requested)
                    if scope.goal_contract is not None:
                        await service.database.authorize_goal_tool(scope, operation, validated, grant_id=grant.id)

                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(verify(), invocation.loop))

            async def selected_credentials(selected: str):
                if selected != selected_instance:
                    raise ToolFailed("This operation did not select that provider instance.")
                await invocation.check()
                return credentials

            async def selected_slack(_run: Any = None, _capability: Any = None, *, instance_id: str | None = None):
                await invocation.check()
                owner = grant.policy["product"]["personal_owner"]
                if not owner or instance_id != selected_instance:
                    raise ToolFailed("This operation did not select that personal Slack instance.")
                return Selection(owner, None, None, name, credentials,
                                 instance=selected_instance, personal=True)

            async def selected_bot_token(instance_id: str):
                await invocation.check()
                if bot_token is None or instance_id != selected_instance:
                    raise ToolFailed("The bot account was not selected for this operation.")
                return bot_token

            # Native current-scope checks replace the old run-bound policy;
            # no fabricated source execution or legacy authority is introduced.
            bound.credentials = selected_credentials
            # An organization user selection has no bot authority; only the exact selected bot does.
            bound.slack_bot_token = selected_bot_token
            bound.allowed = lambda selected_name, **_kwargs: (
                selected_name in TOOLS and TOOLS[selected_name][0] == grant.kind
                and (not TOOLS[selected_name][1] or not grant.read_only)
            )
            bound.check_execution = lambda _run: None
            bound.guard = lambda *_args, **_kwargs: None
            bound.personal_slack.select = selected_slack
            bound.personal_slack.recheck = lambda _selection: None
            bound.slack_identities = copy.copy(service.identities)
            bound.slack_identities.connectors = bound
            bound.slack_identities.check_requester = lambda *_args, **_kwargs: None
            try:
                if name in WORK_OPERATIONS:
                    assert effect is not None
                    target = await effect.native(self._confirmed_tracker_issue(
                        scope, grant, args, action=name,
                        **({"current_effect_id": effect.identity} if name == STOP_OPERATION else {}),
                    ))
                    if ((name == STOP_OPERATION and target["claim_turn_id"] != scope.turn_id)
                            or (name == SETTLE_OPERATION and target["decision"].review_comment_id is not None)):
                        async def guard_release(db: Any) -> None:
                            fresh = await self._confirmed_tracker_issue(
                                scope, grant, args, action=name, current_effect_id=effect.identity, dispatch_db=db,
                            )
                            if fresh != target:
                                raise PermissionError("The confirmed tracker claim changed before dispatch.")

                        effect.release_guard = guard_release
                    shared_account = grant.policy["product"].get("account_scope") == "full"
                    if name == CLOSE_DUPLICATE_OPERATION:
                        from .integrations.youtrack_duplicate import run_duplicate_close_operation

                        result = await run_duplicate_close_operation(
                            effect, target, await selected_credentials(selected_instance),
                            shared_account=shared_account,
                        )
                    else:
                        from .integrations.youtrack_claim import run_work_operation

                        result = await run_work_operation(
                            effect, target, await selected_credentials(selected_instance),
                            shared_account=shared_account,
                        )
                elif review_job is not None:
                    config = bound.gitlab.configuration(await selected_credentials(selected_instance))
                    result = await bound.gitlab.play_review_job(args, config, instance_id=selected_instance)
                elif name == REFRESH_OPERATION:
                    from .integrations.gitlab_issue_proof import require_refresh_origin

                    assert effect is not None
                    config = bound.gitlab.configuration(await selected_credentials(selected_instance))

                    async def prove(mr: dict[str, Any]) -> None:
                        await effect.native(require_refresh_origin(
                            service.database, scope, grant, args, mr, current_effect_id=effect.identity,
                        ))

                    result = await bound.gitlab.refresh_merge_request(args, config, authorize=invocation.check, prove=prove)
                elif name == PUSH_JOB_OPERATION:
                    config = bound.gitlab.configuration(await selected_credentials(selected_instance))
                    result = await bound.gitlab.play_push_job(args, config, instance_id=selected_instance)
                elif comment_target is not None:
                    result = await bound.planfix.create_task_comment(
                        args, credentials=await selected_credentials(selected_instance),
                    )
                elif publication is not None:
                    gitlab_args = publication.provider_args
                    config = bound.gitlab.configuration(await selected_credentials(selected_instance))
                    if name == COMMIT_OPERATION:
                        result = await bound.gitlab.create_commit(gitlab_args, config, finding_key=gitlab_args["finding_key"])
                    else:
                        if sonar_link is not None:
                            gitlab_args = {**gitlab_args, "description": (
                                gitlab_args["description"].rstrip() + "\n\nSonarQube finding: " + sonar_link
                            ).lstrip()}
                        result = await bound.gitlab.remediation_merge_request(gitlab_args, config)
                elif collection is not None:
                    from app.context_contracts import ContextCollection

                    adapter = getattr(bound, grant.kind)
                    kwargs = ({"repository_id": repository_id} if grant.kind == "github"
                              else {"instance_id": selected_instance})
                    observed = await adapter.collect_context(collection, authorize_read=authorize_read, **kwargs)
                    observed = ContextCollection.model_validate(observed)
                    if {item.facet for item in observed.observations} != {item.name for item in collection.facets}:
                        raise ToolFailed("The collector did not account for every requested facet.")
                    expected = {item.name: item.operation for item in collection.facets}
                    if any(item.operation != expected[item.facet] or item.selected.provider != grant.kind
                           for item in observed.observations):
                        raise ToolFailed("The collector changed a requested source identity.")
                    return observed.model_dump(mode="json")
                elif name == "linear_my_issues":
                    return await bound.my_linear_issues(
                        {"active_user_id": scope.actor_id}, args, instance_id=selected_instance,
                    )
                else:
                    if bot_history:
                        await invocation.check()
                    personal_owner = grant.policy["product"]["personal_owner"]
                    result = await bound.call(
                        name, provider_args, instance_id=selected_instance, personal_owner=personal_owner,
                        run={"id": scope.session_id, "active_user_id": scope.actor_id}
                        if name in {"slack_me", "slack_send"} else None,
                    )
            except ConnectorError as error:
                if name == "gitlab_create_commit" and error.dispatched is False:
                    from .integrations.workspace_commit import COMMIT_SIZE_CODES

                    if error.code in COMMIT_SIZE_CODES:
                        await self._preserve_commit_draft_safely(
                            scope, grant, arguments, args, reason=error.code,
                            credentials=credentials,
                        )
                if host_invocation is not None and host_invocation.retry_enabled:
                    transient = _transient_details(error)
                    if transient is not None:
                        category, status_code, retry_after = transient
                        if descriptor.effect == "read":
                            raise HostTransient(category, status_code=status_code,
                                                retry_after=retry_after, effect=effect) from None
                        if (name in PREFLIGHT_RETRY_WRITES and effect is not None
                                and await _exact_pending_reservation(effect)):
                            raise HostTransient(category, status_code=status_code,
                                                retry_after=retry_after, effect=effect) from None
                if effect is not None:
                    await effect.record_error(error)
                    refusal = write_refusal(grant.kind, name, error)
                    if host_invocation is not None and refusal is not None:
                        reason, basis, status = refusal
                        state, evidence = await effect.retained_state()
                        if state == "not_dispatched" and evidence.proves_refusal(basis):
                            raise HostRefusal(reason, status_code=status) from None
                reason = READ_REFUSALS.get(name)
                if (host_invocation is not None and descriptor.effect == "read"
                        and reason is not None and error.code == reason):
                    raise HostRefusal(reason) from None
                if (host_invocation is not None and descriptor.effect == "read"
                        and name == VICTORIALOGS_INFERENCE_STREAM
                        and error.code in _VICTORIALOGS_READ_FAILURES):
                    status = error.status_code
                    if type(status) is not int or not 100 <= status <= 599:
                        status = None
                    raise HostRefusal(error.code, status_code=status) from None
                # Raising retains EffectReceipts' uncertain-write barrier.
                raise ToolFailed(str(error)) from None
            if write and isinstance(result, dict) and (
                result.get("outcome_uncertain") or result.get("error") or result.get("complete") is False
            ):
                raise ToolFailed("The provider did not confirm the complete action. Verify before retrying.")
            return result

        invocation_started_at = datetime.now(UTC)
        with dispatch_authorization(invocation.check):
            try:
                result = await source_database(invocation.run, operate)
            except (HostRefusal, HostTransient):
                await authorize()
                raise
        if name == "gitlab_merge_request_ci" and isinstance(result, dict):
            ready, failed = _owner_check_evidence(scope, grant, args, result)
            result = {**result, "owner_checks_ready": ready, "failed_required_job_ids": list(failed)}
        if (
            name == "gitlab_merge_request" and grant.kind == "gitlab"
            and args.get("require_repair_branch") and isinstance(result, dict)
        ):
            from .integrations.gitlab_issue_proof import published_issue_key

            published = None
            if result.get("branch_issue_key") is None:
                published = await published_issue_key(
                    service.database, scope, grant, args, result,
                )
            result = {**result, "published_issue_key": published}
        if name in MCP_NAMES:
            await authorize(claim=False)
            if selected_names is not None and is_catalog_request(args):
                result = {
                    "tools": [tool for tool in result["tools"] if tool["name"] in selected_names],
                    **({"nextCursor": result["nextCursor"]} if result.get("nextCursor") else {}),
                }
        invocation_finished_at = datetime.now(UTC)

        await self._check_reserved_output(scope, host_invocation, result, ctx)
        if host_invocation is not None and effect is not None:
            retained = await effect.retained()
            if not retained.observations or retained.observations[-1].outcome != "confirmed":
                raise ToolFailed("The connector action is not confirmed and will not be repeated.")
            if name == "gitlab_api_write":
                from app.integrations.gitlab import redacted_evidence

                result = redacted_evidence(result)
            result = await self._retain_confirmed_result(scope, host_invocation, effect, result, credentials, ctx)
        if not write:
            await authorize()
        if run_id and tool_call_id and not write:
            from .source_captures import CaptureBinding, capture_result

            binding = CaptureBinding(scope, grant, run_id, tool_call_id, name,
                                     current_input, invocation_started_at, invocation_finished_at)
            await capture_result(service, ctx, binding, args, result, credentials, host_invocation=host_invocation)
            await authorize()
        return result
