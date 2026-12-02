"""Execute canonical connectors with invocation-local helpers and current authority."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from app.connector_errors import ConnectorError
from app.connectors import (
    CONTEXT_OPERATIONS,
    SCOPED_ADAPTERS,
    TOOLS,
    dispatch_authorization,
    fenced_transport,
)
from app.db import database as source_database
from app.infrastructure_connections import INFRASTRUCTURE_WRITE_OPERATIONS, redacted_input
from app.personal_slack import Selection
from app.piping_mcp import MCP_OPERATION
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ToolFailed

from .connection_policy import ConnectionPolicy
from .connections import scoped_operation_name
from .connector_effects import OPERATIONS, ConnectorBinding, ConnectorEffect
from .contracts import Grant, RunScope, native_receipt_payload
from .input_identity import input_identity

if TYPE_CHECKING:
    from .product_connections import ProductConnections


@dataclass(frozen=True)
class HostInvocation:
    run_id: str
    call_id: str
    input_id: str
    tool_name: str
    arguments: dict[str, Any]


class _Invocation:
    def __init__(
        self, connectors: Any, authorize: Callable[[], Awaitable[None]] | None, *, recheck: bool,
        github_instance: str | None = None,
    ):
        self.connectors, self.authorize, self.recheck = connectors, authorize, recheck
        self.github_instance = github_instance
        self.loop = asyncio.get_running_loop()
        self.effect: ConnectorEffect | None = None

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
            if (self.effect is not None and self.effect.binding.operation != MCP_OPERATION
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
                    from app.gitlab import GitLab, redacted_evidence

                    token = GitLab.configuration(kwargs["credentials"]).token
                    payload = cast(dict[str, Any], redacted_evidence(payload, token))
                    params = cast(dict[str, Any] | None, redacted_evidence(params, token))
                await self.effect.claim(method, path, payload, params=params)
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


class CanonicalConnectorExecution:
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
        from pydantic_ai.tools import ToolDefinition

        from .connections import canonical_connection_operation

        full_name = scoped_operation_name(grant.kind, grant.id, name)
        if (scope.graph is None or not isinstance(host, HostInvocation)
                or not all(isinstance(value, str) and value for value in (host.run_id, host.call_id, host.input_id))
                or host.run_id != scope.root_run_id or not (
                    host.call_id == f"visit_{scope.graph.visit}"
                    or host.call_id.startswith(f"wait_{scope.graph.visit}_")
                )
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
        if policy.needs_approval(descriptor.approval):
            raise PermissionError("This operation requires an approved agent tool invocation.")
        args = descriptor.schema.model_validate(arguments).model_dump(exclude_unset=True)
        return full_name, args

    async def _authorize(self, scope: RunScope, grant: Grant, name: str, args: dict[str, Any],
                         input_id: str, host: HostInvocation | None, effect: ConnectorEffect | None,
                         ctx: RunContext[RunScope] | None = None, *, claim: bool = True) -> None:
        service = self.connections
        if name == MCP_OPERATION and (host is not None or scope.graph is None or scope.authority_id is None):
            raise PermissionError("Piping MCP requires an explicitly admitted agent-node connection.")
        await service.check(scope, grant)
        if effect is not None:
            await effect.check_requester()
        await service.database.authorize_scope(scope, input_id=input_id)
        if scope.authority_id is not None:
            if scope.graph is None:
                raise PermissionError("Retained authority requires a graph binding.")
            from sqlalchemy import select

            from .agent_graph_models import AgentGraphReservation
            from .contracts import NativeToolInvocation

            receipt: NativeToolInvocation | None = None
            if host is None:
                from app.capabilities import descriptor_for

                if ctx is None:
                    raise PermissionError("The connector call has no native invocation context.")
                receipt = NativeToolInvocation.model_validate(native_receipt_payload(ctx.metadata, ctx.tool_call_id))
                descriptor = descriptor_for(name)
                if (descriptor is None or receipt.root_id != scope.graph.run_id
                        or receipt.authority_id != scope.authority_id or receipt.visit != scope.graph.visit
                        or receipt.run_id != str(ctx.run_id or "") or receipt.call_id != ctx.tool_call_id
                        or receipt.input_id != input_id or receipt.operation != name or receipt.grant_id != grant.id
                        or receipt.definition_digest != descriptor.authority_digest()
                        or receipt.fingerprint != NativeToolInvocation.request_fingerprint(
                            operation=name, grant_id=grant.id, definition_digest=receipt.definition_digest,
                            arguments=args, input_id=input_id)):
                    raise PermissionError("The connector call does not match its retained invocation.")
                fingerprint = hashlib.sha256(receipt.fingerprint.encode()).hexdigest()
                identity = receipt.reservation_identity
            else:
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
                await service.database.graphs.authorize_authority(
                    db, scope, operation=name, grant_id=grant.id, tool_definition=definition,
                )
                rows = list((await db.scalars(select(AgentGraphReservation).where(
                    AgentGraphReservation.turn_id == scope.graph.run_id,
                    AgentGraphReservation.identity.in_([
                        hashlib.sha256(identity.encode()).hexdigest(),
                        hashlib.sha256((identity + ":output").encode()).hexdigest(),
                    ]),
                ))).all())
                output_mismatch = False
                if host is None:
                    assert receipt is not None
                    output_mismatch = next(
                        row.reserved_units for row in rows if row.kind == "output"
                    ) != receipt.output_hold
                if ({row.kind for row in rows} != {"tool", "output"}
                        or any(row.authority_id != scope.authority_id or row.fingerprint != fingerprint
                               or row.visit != scope.graph.visit for row in rows)
                        or output_mismatch):
                    raise PermissionError("The connector invocation lacks its original accounting reservations.")
        if host is not None:
            from .agent_graph_contracts import DeterministicNode, PredicateWait, WaitNode

            if scope.graph is None:
                raise PermissionError("Missing graph binding.")
            async with service.database.sessions() as db:
                if input_id != await service.database.goals.acceptance_input_frontier(db, scope.turn_id):
                    raise PermissionError("New guidance superseded this connector operation's input.")
                node = await service.database.graphs.authorize(db, scope)
                deterministic = (isinstance(node, DeterministicNode) and node.operation == name
                                 and node.grant_id == grant.id and host.call_id == f"visit_{scope.graph.visit}")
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
        await service.database.authorize_goal_tool(
            scope, name, args, input_id=input_id, grant_id=grant.id, claim=claim,
        )
        if effect is not None and claim:
            from .goals import Goals
            from .target_claims import inputs_digest

            admission = Goals.uncontracted_admission(scope, name, args, grant_id=grant.id)
            if admission is not None and admission.effect != "read":
                effect.claim_fence = (
                    admission.target, admission.effect,
                    inputs_digest(name, args, grant_id=grant.id),
                )

    async def recover_host_result(self, scope: RunScope, grant: Grant, name: str, arguments: dict[str, Any], *,
                                  host_invocation: HostInvocation) -> Any:
        """Return only an already-confirmed host receipt; never dispatch or reserve."""
        try:
            full_name, args = self._host_request(scope, grant, name, arguments, host_invocation)
        except (TypeError, ValueError, KeyError):
            raise ToolFailed("The connector request is invalid.") from None
        await self._authorize(scope, grant, name, args, host_invocation.input_id, host_invocation, None,
                              claim=False)
        if name not in OPERATIONS:
            raise ToolFailed("This operation has no recoverable connector receipt.")
        binding = ConnectorBinding(scope=scope, operation=name, grant_id=grant.id, run_id=host_invocation.run_id,
                                   call_id=host_invocation.call_id, input_id=host_invocation.input_id)
        identity = binding.effect_id()
        async def authorize() -> None:
            await self._authorize(scope, grant, name, args, host_invocation.input_id, host_invocation, None,
                                  claim=False)

        effect = ConnectorEffect(self.connections.database, identity, binding, full_name, arguments, authorize)
        await self._authorize(scope, grant, name, args, host_invocation.input_id, host_invocation, effect,
                              claim=False)
        state, evidence = await effect.retained_state()
        if (state != "confirmed" or not evidence.observations or evidence.observations[-1].outcome != "confirmed"
                or evidence.host_result is None or set(evidence.host_result) != {"value"}):
            raise ToolFailed("The confirmed connector result is unavailable and will not be repeated.")
        try:
            encoded = json.dumps(evidence.host_result["value"], ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":")).encode()
            if len(encoded) > 256 * 1024:
                raise ValueError("Result exceeds the retention limit.")
        except (TypeError, ValueError, OverflowError):
            raise ToolFailed("The confirmed connector result is unavailable and will not be repeated.") from None
        return evidence.host_result["value"]

    async def call[T](
        self, operation: Callable[[Any], Awaitable[T]], *,
        authorize: Callable[[], Awaitable[None]] | None = None, recheck: bool = False,
    ) -> T:
        """Run a canonical helper off-loop, guarding each request when scoped.

        Reads may require a result recheck; writes must retain received evidence
        after revocation. Unscoped account/setup calls retain their own admission.
        Each invocation owns its locks; SQL CAS remains the cross-process fence.
        Cancellation drains the helper before propagating to its caller.
        """
        invocation = _Invocation(self.connections.connectors, authorize, recheck=recheck)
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
        if descriptor is None or descriptor.remote_inference:
            raise ToolFailed("This operation is not confirmed mechanical and cannot run without inference accounting.")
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
        write = descriptor.write
        effect = None

        async def authorize(claim: bool = True) -> None:
            await self._authorize(
                scope, grant, name, args, current_input, host_invocation, effect, ctx, claim=claim,
            )

        await authorize()
        selected_instance = await service.instance_id_for_grant(grant)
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
            credentials = await service.credentials(scope, grant, write=write)
            bot_token = None
        invocation = _Invocation(
            service.connectors, request_authority, recheck=not write,
            github_instance=selected_instance if grant.kind == "github" else None,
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
                                       input_id=current_input)
            eff_id = (effect_id(ctx, ToolCallPart(full_name, arguments, tool_call_id=tool_call_id)) if ctx
                      else binding.effect_id())
            if host_invocation is not None:
                from .effects import EffectReceipts

                try:
                    await EffectReceipts(service.database).reserve(scope, eff_id, full_name, arguments, connector=binding)
                except ValueError:
                    raise ToolFailed("The connector call does not match its original request.") from None
            effect = ConnectorEffect(
                service.database, eff_id, binding, full_name, args if name == MCP_OPERATION else arguments, authorize,
            )
            state, retained = await effect.retained_state()
            if state != "pending" or retained.phase != "reserved":
                await authorize(claim=False)
                if host_invocation is not None and (
                    not retained.observations or retained.observations[-1].outcome != "confirmed"
                ):
                    raise ToolFailed("The earlier connector action is not confirmed and will not be repeated.")
                if host_invocation is not None:
                    if retained.host_result is None or set(retained.host_result) != {"value"}:
                        raise ToolFailed("The confirmed connector result is unavailable and will not be repeated.")
                    return retained.host_result["value"]
                return {"retained_effect": effect.identity,
                        "observation": retained.observations[-1].model_dump() if retained.observations else None,
                        "acknowledgement": retained.acknowledgement}
            invocation.effect = effect

        async def operate(bound: Any) -> Any:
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
                if collection is not None:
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
                if name == "linear_my_issues":
                    return await bound.my_linear_issues(
                        {"active_user_id": scope.actor_id}, args, instance_id=selected_instance,
                    )
                if bot_history:
                    await invocation.check()
                personal_owner = grant.policy["product"]["personal_owner"]
                result = await bound.call(
                    name, provider_args, instance_id=selected_instance, personal_owner=personal_owner,
                    run={"id": scope.session_id, "active_user_id": scope.actor_id}
                    if name in {"slack_me", "slack_send"} else None,
                )
            except ConnectorError as error:
                if effect is not None:
                    retained = await effect.native(effect.retained())
                    if retained.phase == "reserved" and error.dispatched is False:
                        await effect.observe("not_dispatched", "stale_before_image" if error.code == "stale_before_image"
                                             else "refused", None)
                    elif not retained.observations:
                        await effect.observe("unknown", "insufficient_evidence", None)
                # Raising retains EffectReceipts' uncertain-write barrier.
                raise ToolFailed(str(error)) from None
            if write and isinstance(result, dict) and (
                result.get("outcome_uncertain") or result.get("error") or result.get("complete") is False
            ):
                raise ToolFailed("The provider did not confirm the complete action. Verify before retrying.")
            return result

        invocation_started_at = datetime.now(UTC)
        with dispatch_authorization(invocation.check):
            result = await source_database(invocation.run, operate)
        if name == MCP_OPERATION:
            await authorize(claim=False)
        invocation_finished_at = datetime.now(UTC)

        async def check_reserved_output(value: Any) -> None:
            if scope.authority_id is None or scope.graph is None:
                return
            if host_invocation is None:
                from pydantic import TypeAdapter

                from .contracts import NativeToolInvocation

                if ctx is None:
                    raise PermissionError("The connector result has no invocation context.")
                receipt = NativeToolInvocation.model_validate(native_receipt_payload(ctx.metadata, ctx.tool_call_id))
                if len(TypeAdapter(Any).dump_json(value)) > receipt.output_hold:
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
                binding, node = await service.database.graphs.binding(db, scope.turn_id)
                row = await db.scalar(select(AgentGraphReservation).where(
                    AgentGraphReservation.turn_id == scope.graph.run_id,
                    AgentGraphReservation.kind == "output",
                    AgentGraphReservation.identity == hashlib.sha256(identity.encode()).hexdigest(),
                ))
                if (binding != scope.graph or not (isinstance(node, DeterministicNode)
                        or isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait))
                        or row is None or row.authority_id != scope.authority_id):
                    raise PermissionError("The connector result has no retained output reservation.")
                if isinstance(node, DeterministicNode):
                    result_bytes = len(service.database.graphs.deterministic_result(node, value).model_dump_json().encode())
                else:
                    result_bytes = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
                if row.reserved_units is None or result_bytes > row.reserved_units:
                    raise GraphBudgetExceeded("The connector output exceeds its reserved allowance.")

        await check_reserved_output(result)
        if host_invocation is not None and effect is not None:
            retained = await effect.retained()
            if not retained.observations or retained.observations[-1].outcome != "confirmed":
                raise ToolFailed("The connector action is not confirmed and will not be repeated.")
            from .presentation import redact
            from .source_captures import credential_secrets

            if name == "gitlab_api_write":
                from app.gitlab import redacted_evidence

                result = redacted_evidence(result)
            result = redact(result, [service.database.settings.gateway_key.get_secret_value(),
                                     *credential_secrets(credentials)])
            await check_reserved_output(result)
            try:
                encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
                if len(encoded) > 256 * 1024:
                    raise ValueError("Result exceeds the retention limit.")
                result = json.loads(encoded)
            except (TypeError, ValueError, OverflowError):
                raise ToolFailed("The confirmed connector result cannot be retained and will not be repeated.") from None
            await effect.retain_host_result(result)
        if not write:
            await authorize()
        if run_id and tool_call_id and not write:
            from .source_captures import CaptureBinding, capture_result

            binding = CaptureBinding(scope, grant, run_id, tool_call_id, name,
                                     current_input, invocation_started_at, invocation_finished_at)
            await capture_result(service, ctx, binding, args, result, credentials, host_invocation=host_invocation)
            await authorize()
        return result
