"""Product sign-in and canonical user roles around the new execution core."""

import asyncio
import secrets
from typing import TYPE_CHECKING, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .models import User, new_id, now
from .security import check_password, password_hash, valid_initial_administrator
from .settings_views import SettingsAccount

if TYPE_CHECKING:
    from .runtime import Runtime


LOCAL_USER_PREFIX = "local:"

class RoleEdit(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    role: Literal["admin", "member"]
    revision: int = Field(ge=0)


_OUTPUT = ConfigDict(json_schema_serialization_defaults_required=True)


class ProductUserRoleResult(BaseModel):
    model_config = _OUTPUT
    email: str
    role: Literal["admin", "member"]
    revision: int


class ProductDirectoryUser(BaseModel):
    model_config = _OUTPUT
    id: str
    username: str
    display_name: str
    enabled: bool
    email: str
    name: str | None
    has_signed_in: bool
    last_seen: str | None
    role: str
    revision: int


class ProductRoleActivity(BaseModel):
    model_config = _OUTPUT
    email: str
    previous_role: str
    role: str
    actor: str
    created_at: str


class ProductDirectoryCapabilities(BaseModel):
    model_config = _OUTPUT
    read: bool
    create: bool
    update: bool
    delete: bool
    roles: bool


class ProductUserDirectory(BaseModel):
    model_config = _OUTPUT
    users: list[ProductDirectoryUser]
    local_users: list[SettingsAccount]
    activity: list[ProductRoleActivity]
    domains: list[str]
    source: Literal["product"]
    capabilities: ProductDirectoryCapabilities
    note: str


async def user_directory(runtime: Runtime) -> ProductUserDirectory:
    """GET /api/settings/users in product mode; settings_api owns the route."""
    product = runtime.product
    assert product is not None
    directory = await asyncio.to_thread(product.roles.directory)
    async with runtime.database.sessions() as db:
        accounts = await db.scalars(select(User).where(User.id.startswith(LOCAL_USER_PREFIX)).order_by(User.username))
        local_users = [SettingsAccount.model_validate(row, from_attributes=True) for row in accounts]
    return ProductUserDirectory.model_validate({
        **directory,
        "local_users": local_users,
        "users": [{
            **row, "id": row["email"], "username": row["email"],
            "display_name": row["name"] or row["email"], "enabled": True,
        } for row in directory["users"]],
        "source": "product", "capabilities": {
            "read": True, "create": True, "update": True, "delete": True, "roles": True,
        },
        "note": "Organization sign-in manages external accounts.",
    })


async def register_local(db: AsyncSession, schema: str, row: User) -> None:
    from app.database import identifier

    row.id = LOCAL_USER_PREFIX + new_id()
    await db.execute(text(
        f"INSERT INTO {identifier(schema)}.users(id,kind,email,name,created_at,updated_at) "
        "VALUES(:id,'local','',:name,:stamp,:stamp)"
    ), {"id": row.id, "name": row.display_name, "stamp": now()})
    db.add(row)
    await db.flush()


async def seed_local_admin(db: AsyncSession, schema: str, login: str, password: str) -> str:
    from app.database import identifier

    if not valid_initial_administrator(login, password):
        raise ValueError("Provide a valid administrator login and a password of 16–4096 characters.")
    await db.execute(text("SELECT pg_advisory_xact_lock(726941, CAST(CAST(:schema AS regnamespace) AS oid)::int)"),
                     {"schema": schema})
    existing = await db.scalar(select(User).where(User.username == login))
    if existing is not None:
        if existing.id.startswith(LOCAL_USER_PREFIX) and existing.enabled and existing.role == "admin":
            return existing.id
        raise ValueError("The administrator login is already in use.")
    if await db.scalar(text(f"SELECT 1 FROM {identifier(schema)}.users WHERE kind='local' LIMIT 1")):
        raise ValueError("Local accounts already exist. Bootstrap cannot add an administrator.")
    row = User(username=login, display_name=login, role="admin",
               password=await asyncio.to_thread(password_hash, password))
    await register_local(db, schema, row)
    return row.id


async def _verified_account(runtime: Runtime, login: str, password: str) -> User:
    async with runtime.database.sessions() as db:
        row = await db.scalar(select(User).where(User.username == login, User.id.startswith(LOCAL_USER_PREFIX)))
    # Keep the password hash cost for an unknown login.
    valid = await asyncio.to_thread(check_password, password, row.password if row else "scrypt:" + "00" * 16 + ":")
    if not valid or row is None or not row.enabled:
        raise HTTPException(401, "Username or password is incorrect.")
    principal = await runtime.product.identity.current(row.id)
    if principal.kind != "local" or principal.native_auth_version != row.auth_version or principal.role != row.role:
        raise HTTPException(401, "Your access changed. Sign in again.")
    return row


async def authenticate_local(runtime: Runtime, login: str, password: str, *, admin_only: bool = False) -> str:
    row = await _verified_account(runtime, login, password)
    if admin_only and row.role != "admin":
        raise HTTPException(403, "An administrator account is required.")
    return row.id


async def password_login(runtime: Runtime, login: str, password: str, request: Request, response: Response):
    product = runtime.product
    assert product is not None
    security = product.security
    security.check_origin(request)
    await runtime.database.limit_login(security.client_key(request), "product-password")
    row = await _verified_account(runtime, login, password)
    sid = secrets.token_urlsafe(32)
    security.set_session_cookie(response, {"sid": sid, "method": "password", "user_id": row.id,
                                           "role": row.role, "auth_version": row.auth_version})
    return {"csrf": security.csrf(sid), "authenticated": True, "role": row.role}


def routes(runtime: Runtime, actor) -> APIRouter:
    product = runtime.product
    assert product is not None
    router = APIRouter()
    router.include_router(product.oidc.routes())

    @router.put("/api/settings/users/role", operation_id="updateProductUserRole")
    async def role(body: RoleEdit, request: Request, user: User = Depends(actor)) -> ProductUserRoleResult:
        if user.role != "admin":
            raise HTTPException(403, "An organization administrator must perform this action.")
        from app.user_roles import RoleChange
        # Reuse the product's optimistic revision, last-admin protection, audit,
        # and writer lock. The handler rechecks the actor inside that transaction.
        info = product.security.session_info(request)
        result = await asyncio.to_thread(
            product.roles.change, RoleChange(**body.model_dump()), info,
        )
        return ProductUserRoleResult.model_validate(result)

    return router
