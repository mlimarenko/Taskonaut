"""Bind selected accounts to Harness's native service capabilities."""

import hashlib
import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, assert_never

from app.connectors import CONTEXT_OPERATIONS, SCOPED_ADAPTERS
from app.integrations.catalog import PROVIDER_METERED
from app.mcp_tools import MCP_NAMES, is_catalog_request, mcp_operation, toolbox_operation
from pydantic import MISSING, BaseModel, ValidationError
from pydantic_ai import RunContext, Tool
from pydantic_ai.capabilities import Toolset, durable_operation
from pydantic_ai.exceptions import ApprovalRequired, ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, DynamicToolset, FunctionToolset
from pydantic_ai_harness.github import GitHub
from pydantic_ai_harness.linear import Linear
from pydantic_ai_harness.notion import Notion
from pydantic_ai_harness.slack import Slack

from .connection_catalog import CatalogToolset, ConnectionCatalog
from .connection_policy import ApprovalRequirement, ConnectionPolicy, approval_requirement, read_only_tool
from .contracts import Grant, NativeToolInvocation, RunScope, native_receipt_payload
from .github_workflow_types import RepositoryTarget, repository_target
from .security import Security

if TYPE_CHECKING:
    from app.capabilities import CapabilityDescriptor
    from sqlalchemy.ext.asyncio import AsyncSession

    from .agent_graph_contracts import GraphNode
    from .agent_graph_service import AgentGraphs
    from .product_connections import ProductConnections

SERVICES: dict[
    str, type[GitHub[RunScope] | Linear[RunScope] | Notion[RunScope] | Slack[RunScope]]
] = {
    "github": GitHub, "linear": Linear, "notion": Notion, "slack": Slack,
}
PRODUCT_ONLY_SERVICES = frozenset(SCOPED_ADAPTERS)
PINNED_CONNECTOR_OPERATIONS = PROVIDER_METERED.union(MCP_NAMES)


@dataclass(frozen=True, slots=True)
class GraphConnectorCall:
    grant: Grant
    operation: str
    arguments: dict[str, Any]
    definition: ToolDefinition | None

    async def authorize(self, graphs: AgentGraphs, db: AsyncSession, scope: RunScope) -> None:
        policy = await graphs.authorize_authority(
            db, scope, operation=self.operation, grant_id=self.grant.id, tool_definition=self.definition,
        )
        if policy.youtrack_issue is not None:
            from .integrations.youtrack_issue_scope import check_issue_dispatch

            check_issue_dispatch(policy.youtrack_issue, self.grant, self.operation, self.arguments)


@dataclass(frozen=True, slots=True)
class SelectedConnection:
    grant: Grant
    policy: ConnectionPolicy

    @property
    def prefix(self) -> str:
        return f"{self.grant.kind}_{self.grant.id[:8]}"

    @property
    def shared_github(self) -> bool:
        return self.grant.kind == "github" and self.policy.product is not None


def selected_connections(scope: RunScope) -> tuple[SelectedConnection, ...]:
    selected = tuple(
        SelectedConnection(grant, ConnectionPolicy.model_validate(grant.policy))
        for grant in sorted(scope.grants, key=lambda item: item.id)
    )
    if any(
        item.grant.kind not in SERVICES and item.grant.kind != "toolbox"
        and not (item.grant.kind in PRODUCT_ONLY_SERVICES and item.policy.product is not None)
        for item in selected
    ):
        raise ValueError("Unsupported connected service.")
    if scope.goal_contract is not None:
        allowed = set(scope.goal_contract.terms.allowed_targets)
        selected = tuple(item for item in selected if f"grant:{item.grant.id}" in allowed)
    if len({item.prefix for item in selected}) != len(selected):
        raise ValueError("Selected account tool prefixes collide.")
    return selected


def scoped_operation_name(provider: str, grant_id: str, operation: str) -> str:
    return f"{provider}_{grant_id[:8]}_" + operation.removeprefix(provider + "_")


def scoped_name(connection: SelectedConnection, operation: str) -> str:
    """The one wire name this selected account exposes for a canonical operation."""
    return scoped_operation_name(connection.grant.kind, connection.grant.id, operation)


def resolve_scoped_name(scope: RunScope, name: str) -> tuple[SelectedConnection, str] | None:
    """Resolve a wire name to exactly one selected account and its canonical operation.

    The provider and account prefix must match a selected grant; a bare
    prefix or an unrelated name resolves to nothing.
    """
    if not isinstance(name, str):
        return None
    for connection in selected_connections(scope):
        prefix = connection.prefix + "_"
        if name.startswith(prefix) and len(name) > len(prefix):
            return connection, connection.grant.kind + "_" + name[len(prefix):]
    return None


def _catalog_operation(operation: str) -> CapabilityDescriptor | None:
    from app.capabilities import descriptor_for

    from .integrations.remediation_admission import requires_host_only

    if operation in CONTEXT_OPERATIONS or requires_host_only(operation):
        return None
    descriptor = descriptor_for(operation)
    return descriptor if descriptor and descriptor.operation == operation else None


def agent_connector_operation(operation: str) -> CapabilityDescriptor | None:
    """Canonical operations executable by an explicitly bound agent tool."""
    from .connector_effects import OPERATIONS

    descriptor = _catalog_operation(operation)
    if descriptor is None or (descriptor.write and operation not in OPERATIONS):
        return None
    if descriptor.remote_inference and (
        descriptor.inference_classification != "inference" or operation not in PROVIDER_METERED
    ):
        return None
    return descriptor


def explicit_connector_selection(
    node: GraphNode, grant_id: str, operation: str, args: dict[str, Any],
) -> frozenset[str] | None:
    """Check the active node, not the union of grants retained by the run."""
    from .agent_graph_contracts import AgentNode

    if isinstance(node, AgentNode):
        for ref in node.tools:
            if ref.kind != "connector" or ref.operation != operation or ref.grant_id != grant_id:
                continue
            if ref.mcp_tools is MISSING:
                return None
            allowed = frozenset(ref.mcp_tools)
            if not is_catalog_request(args) and args.get("name") not in allowed:
                raise PermissionError("This MCP tool is not selected for the active step.")
            return allowed
    raise PermissionError("The active step must select this connection and operation explicitly.")


def admitted_catalog_operation(
    connection: SelectedConnection, operation: str, *, reads_only: bool = False,
) -> CapabilityDescriptor | None:
    """Return the descriptor when this selected account may expose the operation."""
    if (operation == "youtrack_issue_find_or_create"
            and (connection.policy.product or {}).get("account_scope") == "full"):
        return None
    descriptor = _catalog_operation(operation)
    if descriptor is None:
        return None
    if reads_only and descriptor.write:
        return None
    if not connection.policy.permits_connector(descriptor, kind=connection.grant.kind,
                                              read_only=connection.grant.read_only):
        return None
    return descriptor


def canonical_connection_operation(
    scope: RunScope, name: str, definition: ToolDefinition,
) -> tuple[str, str] | None:
    """Resolve host-authored operation bindings, never a model-supplied selector."""
    from app.capabilities import descriptor_for

    binding = (definition.metadata or {}).get("taskonaut_connection")
    if binding is None:
        return None
    if not isinstance(binding, dict) or not {"operation", "grant_id"} <= set(binding):
        raise ToolFailed("Invalid connected operation binding.")
    operation, identity = binding["operation"], binding["grant_id"]
    if not isinstance(operation, str) or not isinstance(identity, str):
        raise ToolFailed("Invalid connected operation binding.")
    selected = next((item for item in selected_connections(scope) if item.grant.id == identity), None)
    desc = descriptor_for(operation)
    if desc is None:
        raise ToolFailed("The connected operation has no valid capability descriptor.")
    if selected is None or desc.provider != selected.grant.kind:
        raise ToolFailed("The connected operation does not select an admitted account.")
    if "schema_name" in binding and binding["schema_name"] != desc.schema.__name__:
        raise ToolFailed("The connected operation schema does not match its descriptor.")
    if selected.grant.read_only and desc.effect != "read":
        raise ToolFailed("The admitted grant is read-only; mutation is not authorized.")
    if getattr(selected.policy, "browser_only", False):
        raise ToolFailed("Browser-only policy prohibits connector dispatch.")
    expected = scoped_name(selected, operation)
    if name != expected or definition.name != expected:
        raise ToolFailed("The connected operation name does not match its binding.")
    return operation, identity


def product_service() -> ProductConnections:
    from .runtime import current

    product = current().product_connections
    if product is None:
        raise PermissionError("Canonical product connections are not configured.")
    return product


async def require_connector_reservation(
    db: AsyncSession, scope: RunScope, grant: Grant, operation: str, args: dict[str, Any],
    input_id: str, ctx: RunContext[RunScope],
) -> None:
    from app.capabilities import descriptor_for

    receipt = NativeToolInvocation.model_validate(native_receipt_payload(ctx.metadata, ctx.tool_call_id))
    descriptor = descriptor_for(operation)
    if (descriptor is None or scope.graph is None or receipt.root_id != scope.graph.run_id
            or receipt.authority_id != scope.authority_id or receipt.visit != scope.graph.visit
            or receipt.run_id != str(ctx.run_id or "") or receipt.call_id != ctx.tool_call_id
            or receipt.input_id != input_id or receipt.operation != operation or receipt.grant_id != grant.id
            or receipt.definition_digest != descriptor.authority_digest()
            or receipt.arguments_json != NativeToolInvocation.canonical_arguments(args)):
        raise PermissionError("The connector call does not match its retained invocation.")
    await require_reservations(db, scope, receipt.reservation_identity,
                               hashlib.sha256(receipt.fingerprint.encode()).hexdigest(), receipt.output_hold)


async def require_reservations(
    db: AsyncSession, scope: RunScope, identity: str, fingerprint: str, output_hold: int | None,
) -> None:
    from sqlalchemy import select

    from .agent_graph_models import AgentGraphReservation

    assert scope.graph is not None
    rows = (await db.scalars(select(AgentGraphReservation).where(
        AgentGraphReservation.turn_id == scope.graph.run_id,
        AgentGraphReservation.identity.in_([
            hashlib.sha256(identity.encode()).hexdigest(),
            hashlib.sha256((identity + ":output").encode()).hexdigest(),
        ]),
    ))).all()
    if ({row.kind for row in rows} != {"tool", "output"}
            or any(row.authority_id != scope.authority_id or row.fingerprint != fingerprint
                   or row.visit != scope.graph.visit
                   or (output_hold is not None and row.kind == "output" and row.reserved_units != output_hold)
                   for row in rows)):
        raise PermissionError("The connector invocation lacks its original accounting reservations.")


def standalone_toolbox(scope: RunScope, grant: Grant, security: Security) -> AbstractToolset[RunScope]:
    """Bind the canonical Toolbox implementation to live standalone authority."""
    from app.capabilities import descriptor_for
    from app.connector_errors import ConnectorError
    from app.mcp_tools import MCPToolArgs
    from app.toolbox import Toolbox

    if scope.graph is None or scope.authority_id is None:
        return CombinedToolset([])
    operation = toolbox_operation(grant.read_only)
    descriptor = descriptor_for(operation)
    assert descriptor is not None

    async def invoke(
        ctx: RunContext[RunScope], method: Literal["tools/list", "tools/call"],
        cursor: str | None = None, name: str | None = None, arguments: dict[str, Any] | None = None,
    ) -> Any:
        from .runtime import current

        if ctx.deps != scope:
            raise PermissionError("The registered connector scope changed.")
        request = MCPToolArgs(method=method, cursor=cursor, name=name, arguments=arguments)
        args = request.model_dump(exclude_none=True)
        database = current().database
        adapter = Toolbox(None)
        full_name = scoped_operation_name(grant.kind, grant.id, operation)

        async def authorize() -> frozenset[str]:
            from .models import Connection

            async with database.sessions() as db:
                grants = await database.authorize_scope(scope, db=db)
                row = await db.get(Connection, grant.id)
                if (grant not in grants or row is None or not row.enabled or not row.shared
                        or row.read_only != grant.read_only):
                    raise PermissionError("The Toolbox grant changed.")
                selected = SelectedConnection(grant, ConnectionPolicy.model_validate(grant.policy))
                if admitted_catalog_operation(selected, operation) is None:
                    raise PermissionError("The Toolbox operation is not authorized.")
                definition = ToolDefinition(
                    name=full_name,
                    parameters_json_schema=descriptor.schema.model_json_schema(), metadata=tool.metadata,
                )
                await database.graphs.authorize_authority(
                    db, scope, operation=operation, grant_id=grant.id, tool_definition=definition,
                )
                node = await database.graphs.authorize(db, scope)
                if getattr(node, "connector_tools_default", True):
                    raise PermissionError("The active step must select Toolbox explicitly.")
                allowed = explicit_connector_selection(node, grant.id, operation, args)
                if allowed is None:
                    raise PermissionError("Select Toolbox tools explicitly for this step.")
                return allowed

        allowed = await authorize()
        credentials = json.loads(security.unseal(grant.credential))
        if descriptor.write:
            from .connector_effects import ConnectorBinding, ConnectorEffect
            from .goals import Goals
            from .input_identity import input_identity
            from .target_claims import inputs_digest

            if not ctx.run_id or not ctx.tool_call_id:
                raise ToolFailed("Toolbox execution requires an admitted invocation.")
            input_id = (ctx.metadata or {}).get("taskonaut_input_id") or input_identity(ctx)
            binding = ConnectorBinding(scope=scope, operation=operation, grant_id=grant.id,
                                       run_id=str(ctx.run_id), call_id=ctx.tool_call_id, input_id=input_id)

            async def authorize_dispatch() -> None:
                await authorize()
                await effect.check_requester()
                async with database.sessions() as db:
                    await require_connector_reservation(db, scope, grant, operation, args, input_id, ctx)
                await database.authorize_goal_tool(scope, operation, args, input_id=input_id,
                                                   grant_id=grant.id, claim=True)
                admission = Goals.uncontracted_admission(scope, operation, args, grant_id=grant.id)
                if admission is not None and admission.effect != "read":
                    effect.claim_fence = (
                        admission.claim_target or admission.target, admission.effect,
                        inputs_digest(operation, args, grant_id=grant.id),
                    )

            effect = ConnectorEffect(database, binding.effect_id(), binding, full_name, args, authorize_dispatch)
            state, retained = await effect.retained_state()
            if state != "pending" or retained.phase != "reserved":
                raise ToolFailed("This Toolbox call was already handled. It will never be resent.")
            adapter.lifecycle = effect
        try:
            result = await adapter.dispatch(credentials, request, grant.id, operation=operation)
        except ConnectorError as error:
            if adapter.lifecycle:
                await adapter.lifecycle.record_error(error)
            raise ToolFailed(str(error)) from None
        await authorize()
        if is_catalog_request(args):
            result["tools"] = [item for item in result["tools"] if item["name"] in allowed]
        return result

    tool = Tool.from_schema(
        invoke, name=operation.removeprefix("toolbox_"), description=descriptor.description,
        json_schema=descriptor.schema.model_json_schema(), takes_ctx=True,
    )
    tool.metadata = {
        "annotations": {"readOnlyHint": not descriptor.write},
        "taskonaut_connection": {
            "operation": operation, "grant_id": grant.id, "effect": descriptor.effect,
            "risk": descriptor.risk, "approval": descriptor.approval,
            "reconciliation": descriptor.reconciliation, "schema_name": descriptor.schema.__name__,
        },
    }
    return FunctionToolset([tool], id=f"connection_{grant.id}", max_retries=0)


class GitHubAllowed(BaseModel):
    kind: Literal["allowed"] = "allowed"
    requires_approval: bool


class GitHubRefused(BaseModel):
    kind: Literal["refused"] = "refused"
    message: str


class ConnectionTools(Toolset[RunScope]):
    @durable_operation("github_approval")
    async def github_approval(
        self, scope: RunScope, operation: str, target: RepositoryTarget,
        requirement: ApprovalRequirement = "connection",
    ) -> GitHubAllowed | GitHubRefused:
        from .product_github_routing import resolve_grant
        product = product_service()
        grants = tuple(item.grant for item in selected_connections(scope) if item.shared_github)
        try:
            grant = await resolve_grant(product, scope, grants, target, operation, writing=True)
        except ToolFailed as error:
            return GitHubRefused(message=str(error))
        policy = ConnectionPolicy.model_validate(grant.policy)
        return GitHubAllowed(requires_approval=policy.needs_approval(requirement))

    async def after_tool_validate(
        self, ctx: RunContext[RunScope], *, call: ToolCallPart,
        tool_def: ToolDefinition, args: dict[str, Any],
    ) -> dict[str, Any]:
        selector = (tool_def.metadata or {}).get("taskonaut_github_routing")
        if selector is None or read_only_tool(tool_def):
            return args
        if selector not in {"repository", "owner_repo"}:
            raise ToolFailed("Unknown GitHub repository selector.")
        try:
            target = repository_target(args, selector)
        except ValidationError as error:
            raise ToolFailed("Supply a valid explicit repository name or ID.") from error
        decision = await self.github_approval(
            ctx.deps, call.tool_name.removeprefix("github_"), target, approval_requirement(tool_def),
        )
        match decision:
            case GitHubRefused(message=message):
                raise ToolFailed(message)
            case GitHubAllowed(requires_approval=required):
                if required and not ctx.tool_call_approved:
                    raise ApprovalRequired
            case _:
                assert_never(decision)
        return args


def connection_tools(security: Security) -> Toolset[RunScope]:
    catalog = ConnectionCatalog()

    def scoped(ctx: RunContext[RunScope], connection: SelectedConnection) -> AbstractToolset[RunScope]:
        grant, policy = connection.grant, connection.policy
        if policy.product is not None:
            native = product_service().toolset(ctx.deps, grant)
        elif grant.kind == "toolbox":
            native = standalone_toolbox(ctx.deps, grant, security)
        else:
            credential = security.unseal(grant.credential).decode()
            if credential.strip().lower() == "oauth":
                raise ValueError("Server connections require a token; interactive OAuth is not supported here.")
            native = SERVICES[grant.kind](
                id=f"connection_{grant.id}", auth=credential, read_only=grant.read_only,
                include_instructions=False,
            ).get_toolset()

        async def prepare_approval(
            _ctx: RunContext[RunScope], definitions: list[ToolDefinition],
        ) -> list[ToolDefinition]:
            return [
                replace(tool, kind="unapproved") if policy.needs_approval(approval_requirement(tool)) else tool
                for tool in definitions
            ]

        def allowed(_ctx: RunContext[RunScope], tool: ToolDefinition) -> bool:
            # Product policy uses canonical names, not the SDK's local suffix
            # (e.g. "mcp" on two different providers).
            if policy.product is not None or grant.kind == "toolbox":
                binding = (tool.metadata or {}).get("taskonaut_connection")
                return (isinstance(binding, dict) and binding.get("grant_id") == grant.id
                        and isinstance(binding.get("operation"), str) and policy.allows(binding["operation"]))
            return policy.allows(tool.name)

        toolset = (
            native.filtered(allowed)
            .prepared(prepare_approval)
            .approval_required(lambda _ctx, tool, _args: policy.needs_approval(approval_requirement(tool)))
            .prefixed(connection.prefix)
        )
        # A token grant already has its own discovery via tools/list. A library
        # grant of the same provider still uses the deferred typed operations.
        mcp = mcp_operation(grant.kind, read_only=grant.read_only)
        if mcp and admitted_catalog_operation(connection, mcp) is not None:
            return toolset
        return toolset.defer_loading()

    def github(
        ctx: RunContext[RunScope], connections: tuple[SelectedConnection, ...], operation: str | None,
    ) -> AbstractToolset[RunScope]:
        if not connections:
            return CombinedToolset([])
        from .product_github_checkout import checkout_toolset
        from .product_github_routing import RoutedGitHubToolset

        product = product_service()
        grants = tuple(item.grant for item in connections)
        checkout_grants = [item.grant for item in connections if item.policy.allows("checkout")]
        if operation == "checkout":
            if not checkout_grants:
                return CombinedToolset([])
            return checkout_toolset(product, ctx.deps, checkout_grants).defer_loading()
        routed = RoutedGitHubToolset(product, ctx.deps, grants, operation).defer_loading()
        if operation is not None or not checkout_grants:
            return routed
        return CombinedToolset([
            routed, checkout_toolset(product, ctx.deps, checkout_grants).defer_loading(),
        ])

    def build(ctx: RunContext[RunScope], tool_name: str | None = None) -> AbstractToolset[RunScope]:
        connections = selected_connections(ctx.deps)
        repositories = tuple(item for item in connections if item.shared_github)
        if tool_name is None:
            return CombinedToolset([
                *(scoped(ctx, item) for item in connections if not item.shared_github),
                github(ctx, repositories, None),
            ])
        for connection in connections:
            if tool_name.startswith(connection.prefix + "_"):
                return scoped(ctx, connection)
        if tool_name.startswith("github_"):
            return github(ctx, repositories, tool_name.removeprefix("github_"))
        return CombinedToolset([])

    def resolve(ctx: RunContext[RunScope]) -> AbstractToolset[RunScope] | None:
        if not ctx.deps.grants:
            return None
        if (
            any(grant.kind == "github" for grant in ctx.deps.grants)
            and all(grant.policy.get("product") for grant in ctx.deps.grants)
        ):
            from .product_connections import ProductCatalogToolset

            return ProductCatalogToolset(
                catalog, ctx, lambda name: build(ctx, name), reconstruct=lambda tool: reconstruct(ctx, tool),
            )
        return CatalogToolset(
            catalog, ctx, lambda name: build(ctx, name), reconstruct=lambda tool: reconstruct(ctx, tool),
        )

    def reconstruct(ctx: RunContext[RunScope], tool: ToolDefinition) -> AbstractToolset[RunScope] | None:
        if not (tool.metadata or {}).get("taskonaut_github_provider"):
            return None
        from .product_github_routing import RoutedGitHubToolset
        grants = tuple(item.grant for item in selected_connections(ctx.deps) if item.shared_github)
        return RoutedGitHubToolset(product_service(), ctx.deps, grants, tool).defer_loading()

    # Per-run factories execute in workflow code in the durable SDK. Resolve
    # selected accounts inside its get-tools/call-tool activities instead:
    # credential decryption and canonical provider imports are not replay-safe.
    # Provider schemas, transport, calls and deferred approvals stay SDK-owned.
    return ConnectionTools(
        DynamicToolset(resolve, id="taskonaut_connections", per_run_step=True),
        id="taskonaut_connections",
    )
