"""Bind selected accounts to Harness's native service capabilities."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, assert_never

from app.connectors import CONTEXT_OPERATIONS, SCOPED_ADAPTERS
from pydantic import BaseModel, ValidationError
from pydantic_ai import RunContext
from pydantic_ai.capabilities import Toolset, durable_operation
from pydantic_ai.exceptions import ApprovalRequired, ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, DynamicToolset
from pydantic_ai_harness.github import GitHub
from pydantic_ai_harness.linear import Linear
from pydantic_ai_harness.notion import Notion
from pydantic_ai_harness.slack import Slack

from .connection_catalog import CatalogToolset, ConnectionCatalog
from .connection_policy import ApprovalRequirement, ConnectionPolicy, approval_requirement, read_only_tool
from .contracts import Grant, RunScope
from .github_workflow_types import RepositoryTarget, repository_target
from .security import Security

if TYPE_CHECKING:
    from app.capabilities import CapabilityDescriptor

    from .product_connections import ProductConnections

SERVICES: dict[
    str, type[GitHub[RunScope] | Linear[RunScope] | Notion[RunScope] | Slack[RunScope]]
] = {
    "github": GitHub, "linear": Linear, "notion": Notion, "slack": Slack,
}
PRODUCT_ONLY_SERVICES = frozenset(SCOPED_ADAPTERS)

# ``piping`` owns one MCP conversation and stays directly callable. Every other
# selected connection reveals its operations only through ``search_tools``.
DIRECT_CONNECTION_KIND = "piping"


def connection_is_deferred(kind: str) -> bool:
    """One owner for whether a selected connection's tools need discovery."""
    return kind != DIRECT_CONNECTION_KIND


def mount_connection_toolset(toolset: AbstractToolset[RunScope], kind: str) -> AbstractToolset[RunScope]:
    """Mount one selected connection where its runtime actually exposes it."""
    return toolset.defer_loading() if connection_is_deferred(kind) else toolset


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
        item.grant.kind not in SERVICES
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


def admitted_catalog_operation(
    connection: SelectedConnection, operation: str, *, reads_only: bool = False,
) -> CapabilityDescriptor | None:
    """Return the descriptor when this selected account may expose the operation."""
    from app.capabilities import descriptor_for

    from .remediation_admission import requires_host_only

    if operation in CONTEXT_OPERATIONS or requires_host_only(operation):
        # Host-only operations do not belong to an agent node's executable catalog.
        return None
    descriptor = descriptor_for(operation)
    if descriptor is None or descriptor.operation != operation:
        return None
    if not connection.policy.permits_connector(descriptor, kind=connection.grant.kind,
                                              read_only=reads_only or connection.grant.read_only):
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

        toolset = (
            native.filtered(lambda _ctx, tool: policy.allows(tool.name))
            .prepared(prepare_approval)
            .approval_required(lambda _ctx, tool, _args: policy.needs_approval(approval_requirement(tool)))
            .prefixed(connection.prefix)
        )
        # The MCP tool owns a multi-request JSON-RPC conversation; the deferred
        # search wrapper is unnecessary and obscures its single logical call.
        return mount_connection_toolset(toolset, connection.grant.kind)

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
            return mount_connection_toolset(checkout_toolset(product, ctx.deps, checkout_grants), "github")
        routed = mount_connection_toolset(RoutedGitHubToolset(product, ctx.deps, grants, operation), "github")
        if operation is not None or not checkout_grants:
            return routed
        return CombinedToolset([
            routed, mount_connection_toolset(checkout_toolset(product, ctx.deps, checkout_grants), "github"),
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
        return mount_connection_toolset(RoutedGitHubToolset(product_service(), ctx.deps, grants, tool), "github")

    # Per-run factories execute in workflow code in the durable SDK. Resolve
    # selected accounts inside its get-tools/call-tool activities instead:
    # credential decryption and canonical provider imports are not replay-safe.
    # Provider schemas, transport, calls and deferred approvals stay SDK-owned.
    return ConnectionTools(
        DynamicToolset(resolve, id="taskonaut_connections", per_run_step=True),
        id="taskonaut_connections",
    )
