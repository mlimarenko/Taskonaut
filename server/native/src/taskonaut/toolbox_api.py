"""Administrator-only enrollment for the named Toolbox connection."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.connection_authority import save_if_unchanged
from app.db import database
from app.mcp_tools import toolbox_operation
from app.toolbox import (
    OPERATION,
    TOOLS,
    Toolbox,
    available_profiles,
    discover,
    envelope,
    published,
    resolve,
    run_query,
    settings,
)
from app.toolbox_models import (
    RemoteSource,
    ToolboxCatalog,
    ToolboxDiscover,
    ToolboxPreview,
    ToolboxProfile,
    ToolboxPublish,
    ToolboxSettings,
    ToolboxTest,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select

from .connection_policy import ConnectionPolicy
from .models import Connection, User, new_id
from .product_connections import (
    ConnectionRoute,
    ConnectionType,
    CreateConnectionInstance,
    OrganizationConnection,
    OrganizationConnectionCheck,
    OrganizationConnectionConnected,
    OrganizationConnectionDisconnected,
    OrganizationConnectionPolicy,
    OrganizationConnectionTool,
    PolicyChange,
    RenameConnectionInstance,
)

if TYPE_CHECKING:
    from .product_connections import ProductConnections
    from .runtime import Runtime


@dataclass(frozen=True)
class Enrollment:
    generation: int
    current: ToolboxPublish | None
    guard: Callable[[], Awaitable[None]]
    save: Callable[[dict[str, Any]], Awaitable[str]]


def add_toolbox_routes(router: APIRouter, service: "ProductConnections", instance_guard: Any) -> None:
    connectors, security = service.connectors, service.security

    async def context(request: Request, instance_id: str) -> Enrollment:
        mutation = request.method != "GET"
        await database(security.require, request, mutation=mutation, admin=True)
        instance = await database(connectors.instance, instance_id)
        if instance["provider"] != "toolbox":
            raise HTTPException(422, "Select a Toolbox connection.")
        generation = instance["generation"]
        guard = instance_guard(
            request, instance_id=instance_id, provider="toolbox", generation=generation, mutation=mutation,
        )
        expected = await database(connectors.connection_revision, instance_id)
        current = None
        if expected is not None:
            current = published(await service.execution.call(
                lambda bound: bound.credentials(instance_id), authorize=guard,
            ))
        await guard()

        async def save(credentials: dict[str, Any]) -> str:
            label = await service.execution.call(
                lambda bound: bound.verify("toolbox", credentials), authorize=guard,
            )
            await service.product.identity.require_request_current(request)
            await guard()
            await database(
                save_if_unchanged, service.store, security, instance_id, credentials, label, expected,
                expected_generation=generation, read_only=published(credentials).read_only,
                audit_action="Published Toolbox tools",
            )
            return label

        return Enrollment(generation, current, guard, save)

    async def administrator(request: Request) -> None:
        await database(security.require, request, admin=True)

    editor_routes(router, context, dependencies=[Depends(administrator)])


def editor_routes(router: APIRouter, context: Callable[[Request, str], Awaitable[Enrollment]], *, dependencies=()) -> None:
    path = "/api/product/connections/{instance_id}/toolbox"

    @router.get("/api/product/toolbox/profiles", operation_id="listToolboxProfiles", dependencies=dependencies)
    async def list_profiles() -> list[ToolboxProfile]:
        return available_profiles()

    @router.get(path, operation_id="getToolboxSettings")
    async def editor(instance_id: str, request: Request) -> ToolboxSettings:
        return settings((await context(request, instance_id)).current)

    @router.post(path + "/discover", operation_id="discoverToolbox")
    async def inspect_source(instance_id: str, body: ToolboxDiscover, request: Request) -> ToolboxCatalog:
        enrollment = await context(request, instance_id)
        result = await discover(resolve(body.source, enrollment.current))
        await enrollment.guard()
        return result

    @router.post(path + "/preview", operation_id="previewToolbox")
    async def preview(instance_id: str, body: ToolboxTest, request: Request) -> ToolboxPreview:
        enrollment = await context(request, instance_id)
        source = resolve(body.source, enrollment.current)
        assert not isinstance(source, RemoteSource)
        rows = await run_query(source, body.query, body.arguments)
        await enrollment.guard()
        return ToolboxPreview(rows=rows)

    @router.post(path + "/publish", operation_id="publishToolbox")
    async def publish(
        instance_id: str, body: ToolboxPublish, request: Request,
    ) -> OrganizationConnectionConnected:
        enrollment = await context(request, instance_id)
        if enrollment.generation != body.generation:
            raise HTTPException(409, "The connection changed. Reload the editor.")
        credentials = envelope(body, resolve(body.source, enrollment.current))
        label = await enrollment.save(credentials)
        return OrganizationConnectionConnected(connected=True, label=label)


def _view(row: Connection) -> OrganizationConnection:
    policy = ConnectionPolicy.model_validate_json(row.policy)
    operation = toolbox_operation(row.read_only)
    return OrganizationConnection(
        id=row.instance_id, generation=row.revision, name=row.name, provider="toolbox",
        connected=bool(row.credential), enabled=row.enabled and not policy.excluded_tools,
        scope="organization", oauth_configured=False,
        label="MCP Toolbox", identity="MCP Toolbox", read_only=row.read_only, read_only_enforced=False,
        excluded_tools=[], checked_at=None, check_status=None, updated_at=None,
        tools=[OrganizationConnectionTool(
            name=operation, description=TOOLS[operation].description, write=TOOLS[operation].write,
            requires_approval=False, excluded=False,
        )],
    )


def standalone_routes(runtime: "Runtime", actor: Callable[[Request], Awaitable[User]]) -> APIRouter:
    """Use the native encrypted connection store when the organization store is not installed."""
    from .settings_api import admin

    async def administrator(request: Request) -> User:
        user = await actor(request)
        admin(user)
        return user

    router = APIRouter(dependencies=[Depends(administrator)], route_class=ConnectionRoute)
    sessions = runtime.database.sessions
    base = "/api/product/connections"
    path = base + "/{instance_id}"
    sources = select(Connection).where(Connection.kind == "toolbox", Connection.shared.is_(True))

    async def load(db, instance_id: str, *, expected: int | None = None) -> Connection:
        row = await db.scalar(sources.where(Connection.instance_id == instance_id).with_for_update())
        if row is None:
            raise HTTPException(404, "Data source not found.")
        if expected is not None and row.revision != expected:
            raise HTTPException(409, "The connection changed. Reload the editor.")
        return row

    async def context(request: Request, instance_id: str) -> Enrollment:
        async with sessions() as db:
            row = await load(db, instance_id)
            generation = row.revision
            current = published(json.loads(runtime.security.unseal(row.credential))) if row.credential else None

        async def guard() -> None:
            await administrator(request)
            async with sessions() as db:
                await load(db, instance_id, expected=generation)

        async def save(credentials: dict[str, Any]) -> str:
            label = await Toolbox(None).verify(credentials)
            await administrator(request)
            async with sessions.begin() as db:
                saved = await load(db, instance_id, expected=generation)
                if not saved.credential:
                    saved.enabled = True
                saved.read_only = published(credentials).read_only
                operation = toolbox_operation(saved.read_only)
                policy = ConnectionPolicy.model_validate_json(saved.policy)
                policy.allowed_tools = [operation]
                if policy.excluded_tools:
                    saved.enabled = False
                    policy.excluded_tools = []
                saved.policy = policy.model_dump_json()
                saved.credential = runtime.security.seal(credentials)
                saved.id, saved.revision = new_id(), generation + 1
            return label

        return Enrollment(generation, current, guard, save)

    editor_routes(router, context)

    @router.get("/api/product/connection-types", operation_id="listConnectionTypes")
    async def types() -> list[ConnectionType]:
        return [ConnectionType(provider="toolbox", oauth_configured=False, token=False)]

    @router.get(base, operation_id="listOrganizationConnections")
    async def accounts() -> list[OrganizationConnection]:
        async with sessions() as db:
            return [_view(row) for row in await db.scalars(sources.order_by(Connection.name))]

    @router.post(base, operation_id="createConnectionInstance")
    async def create(body: CreateConnectionInstance, user: User = Depends(administrator)) -> OrganizationConnection:
        if body.provider != "toolbox" or not body.name.strip():
            raise HTTPException(422, "Name the Toolbox connection.")
        async with sessions.begin() as db:
            row = Connection(
                name=body.name.strip(), kind="toolbox", owner_id=user.id, shared=True, read_only=True,
                enabled=False, credential="",
                policy=ConnectionPolicy(allowed_tools=[OPERATION], require_approval=False).model_dump_json(),
            )
            db.add(row)
            await db.flush()
            return _view(row)

    @router.patch(path, operation_id="renameConnectionInstance")
    async def rename(instance_id: str, body: RenameConnectionInstance) -> OrganizationConnection:
        if not body.name.strip():
            raise HTTPException(422, "Name the Toolbox connection.")
        async with sessions.begin() as db:
            row = await load(db, instance_id)
            row.name = body.name.strip()
            return _view(row)

    @router.patch(path + "/policy", operation_id="updateOrganizationConnectionPolicy")
    async def policy(instance_id: str, body: PolicyChange) -> OrganizationConnectionPolicy:
        async with sessions.begin() as db:
            row = await load(db, instance_id)
            if body.enabled and not row.credential:
                raise HTTPException(422, "Publish tools before enabling the connection.")
            current = ConnectionPolicy.model_validate_json(row.policy)
            if body.read_only != row.read_only or body.excluded_tools:
                raise HTTPException(422, "Toolbox permissions come from the published source.")
            if body.enabled != row.enabled or current.excluded_tools:
                current.excluded_tools = []
                row.policy = current.model_dump_json()
                row.enabled = body.enabled
                row.id, row.revision = new_id(), row.revision + 1
            return _view(row)

    @router.delete(path, operation_id="disconnectOrganizationConnection")
    async def disconnect(instance_id: str, expected_generation: int = Query(ge=1)) -> OrganizationConnectionDisconnected:
        async with sessions.begin() as db:
            row = await load(db, instance_id, expected=expected_generation)
            row.credential, row.enabled = "", False
            row.id, row.revision = new_id(), row.revision + 1
        return OrganizationConnectionDisconnected(connected=False)

    @router.post(path + "/check", operation_id="checkOrganizationConnection")
    async def check(instance_id: str, request: Request) -> OrganizationConnectionCheck:
        enrollment = await context(request, instance_id)
        current = enrollment.current
        if current is None:
            raise HTTPException(409, "Publish tools before testing the connection.")
        label = await Toolbox(None).verify(envelope(current, resolve(current.source)))
        await enrollment.guard()
        return OrganizationConnectionCheck(healthy=True, label=label)

    return router
