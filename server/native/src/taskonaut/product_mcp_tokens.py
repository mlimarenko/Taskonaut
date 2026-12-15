"""Browser-managed personal credentials for the incoming MCP endpoint."""

from __future__ import annotations

import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator
from sqlalchemy import delete, select

from .api_views import ApiView
from .models import User
from .product_identity import ProductIdentityAdapter, ProductPrincipal
from .product_mcp_models import PersonalMcpToken
from .product_routes import Reader

if TYPE_CHECKING:
    from .runtime import Runtime

# Portal actions run as the actual user, so bind consent to the role at issue.
# The two authenticated prefixes are disjoint from all existing hex ids.
_MEMBER = "p"
_ADMIN = "w"
_TOKEN_ID = rf"[0-9a-f{_MEMBER}{_ADMIN}][0-9a-f]{{31}}"


def has_portal_access(token_id: str) -> bool:
    return token_id.startswith((_MEMBER, _ADMIN))


def _role_matches(token_id: str, role: str) -> bool:
    if not has_portal_access(token_id):
        return True
    return role == ("admin" if token_id.startswith(_ADMIN) else "member")


class PersonalMcpTokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80, pattern=r"^[^\p{Cc}]+$")
    portal_access: bool = Field(default=False, strict=True)
    admin_access: bool = Field(default=False, strict=True)
    lifetime_days: Literal[30, 365] = 30


class PersonalMcpTokenInfo(ApiView):
    id: str
    name: str
    created_at: datetime
    expires_at: datetime

    @computed_field
    @property
    def portal_access(self) -> bool:
        return has_portal_access(self.id)

    @computed_field
    @property
    def admin_access(self) -> bool:
        return self.id.startswith(_ADMIN)

    @field_validator("created_at", "expires_at")
    @classmethod
    def as_utc(cls, value: datetime) -> datetime:
        # SQLite drops the offset from UTC timestamps on read.
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class PersonalMcpTokenIssued(ApiView):
    credential: PersonalMcpTokenInfo
    token: str = Field(repr=False)


def _digest(runtime: Runtime, user: User, principal: ProductPrincipal | None, token: str) -> str:
    return runtime.security.mcp_digest(
        token, installation=runtime.settings.installation_id, owner=user.id, epoch=user.auth_version,
        created=principal.account_created_at if principal else "",
    )


def _browser_only(request: Request) -> None:
    if "authorization" in request.headers or ProductIdentityAdapter.delegation_header in request.headers:
        raise HTTPException(403, "Use your browser session to manage personal MCP tokens.")


def routes(runtime: Runtime, actor) -> APIRouter:
    router = APIRouter(prefix="/api/settings/mcp-tokens", dependencies=[Depends(_browser_only)])

    async def owner(request: Request, user: User = Depends(actor)) -> User:
        if runtime.product_identity is not None:
            principal = getattr(request.state, "product_principal", None)
            if not principal or not principal.individual or principal.id != user.id:
                raise HTTPException(403, "Sign in with an individual account.")
        return user

    @router.get("", operation_id="listPersonalMcpTokens")
    async def listing(user: User = Depends(owner)) -> list[PersonalMcpTokenInfo]:
        async with runtime.database.sessions() as db:
            rows = await db.execute(select(
                PersonalMcpToken.id, PersonalMcpToken.name, PersonalMcpToken.created_at, PersonalMcpToken.expires_at,
            ).where(PersonalMcpToken.user_id == user.id).order_by(PersonalMcpToken.created_at.desc()))
            return [PersonalMcpTokenInfo.model_validate(row) for row in rows.mappings()]

    @router.post("", operation_id="issuePersonalMcpToken", status_code=201)
    async def issue(
        body: PersonalMcpTokenCreate, request: Request, user: User = Depends(owner),
    ) -> PersonalMcpTokenIssued:
        principal: ProductPrincipal | None = getattr(request.state, "product_principal", None)
        if body.admin_access and not body.portal_access:
            raise HTTPException(422, "Administrator actions require portal access.")
        issued = datetime.now(UTC)
        token_id = secrets.token_hex(16)
        if body.portal_access:
            token_id = (_ADMIN if body.admin_access else _MEMBER) + token_id[1:]
        info = PersonalMcpTokenInfo(id=token_id, name=body.name, created_at=issued,
                                    expires_at=issued + timedelta(days=body.lifetime_days))
        token = f"tnmcp_{info.id}.{secrets.token_urlsafe(32)}"
        async with runtime.database.sessions.begin() as db:
            if runtime.product_identity is not None and principal is not None:
                principal = await runtime.product_identity.authorize_admission(db, principal.grant)
            current = await db.get(User, user.id, with_for_update=True)
            if current is None or not current.enabled or current.auth_version != user.auth_version:
                raise HTTPException(401, "Your session expired.")
            role = (principal or current).role
            if body.lifetime_days == 365 and role != "admin":
                raise HTTPException(403, "Only administrators can issue a 365-day token.")
            if not _role_matches(token_id, role):
                raise HTTPException(403, "Confirm portal access for your current role.")
            db.add(PersonalMcpToken(**info.model_dump(exclude_computed_fields=True), user_id=user.id,
                                    digest=_digest(runtime, user, principal, token)))
        return PersonalMcpTokenIssued(credential=info, token=token)

    @router.delete("/{token_id}", operation_id="revokePersonalMcpToken", status_code=204)
    async def revoke(
        token_id: Annotated[str, Path(pattern=rf"^{_TOKEN_ID}$")], user: User = Depends(owner),
    ) -> Response:
        async with runtime.database.sessions.begin() as db:
            removed = await db.scalar(delete(PersonalMcpToken).where(
                PersonalMcpToken.id == token_id, PersonalMcpToken.user_id == user.id,
            ).returning(PersonalMcpToken.id))
            if not removed:
                raise HTTPException(404, "Personal MCP token not found.")
        return Response(status_code=204)

    return router


async def authenticate(runtime: Runtime, request: Request) -> tuple[Reader, str]:
    """Resolve the token's current owner, never a browser or delegated machine principal."""
    headers = request.headers.getlist("authorization")
    header = headers[0] if len(headers) == 1 else ""
    match = re.fullmatch(rf"(?i:Bearer) (tnmcp_({_TOKEN_ID})\.[A-Za-z0-9_-]{{43}})", header)
    refused = HTTPException(401, "An active personal MCP token is required.")
    if not match or ProductIdentityAdapter.delegation_header in request.headers or request.query_params:
        raise refused
    async with runtime.database.sessions() as db:
        row = await db.scalar(select(PersonalMcpToken).where(
            PersonalMcpToken.id == match[2], PersonalMcpToken.expires_at > datetime.now(UTC),
        ))
        if row is None:
            raise refused

    identity = runtime.product_identity
    principal = None
    if identity is not None:
        assertion = await identity.access_identity(request)
        principal = await identity.current(row.user_id)
        if not principal.individual:
            raise refused
        if identity.settings.cloudflare_access_login and (
            not assertion or (await identity.external_principal(assertion)).id != principal.id
        ):
            raise refused
        async with runtime.database.sessions() as db:
            user = await identity.read_native_user(db, principal)
    else:
        user = await runtime.database.user(row.user_id)
    if user is None or not _role_matches(row.id, user.role) or not hmac.compare_digest(
        row.digest, _digest(runtime, user, principal, match[1]),
    ):
        raise refused
    return Reader(user, principal), row.id


async def require_current(runtime: Runtime, reader: Reader, token_id: str) -> None:
    if runtime.product_identity is not None:
        if reader.principal is None:
            raise HTTPException(401)
        await runtime.product_identity.require_current(reader.principal.grant)
    else:
        current = await runtime.database.user(reader.user.id)
        if (current.auth_version, current.role) != (reader.user.auth_version, reader.user.role):
            raise HTTPException(401)
    async with runtime.database.sessions() as db:
        active = await db.scalar(select(PersonalMcpToken.id).where(
            PersonalMcpToken.id == token_id, PersonalMcpToken.user_id == reader.user.id,
            PersonalMcpToken.expires_at > datetime.now(UTC),
        ))
        if not active:
            raise HTTPException(401)
