"""Authenticated Settings over native records and Temporal.

Mount with ``app.include_router(routes(runtime, actor))``. The caller's actor
dependency must enforce the native session/CSRF policy, as in api.create_app.
"""

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from temporalio.service import RPCError

from .agent_graph_contracts import GraphConfiguration
from .analytics_service import processes as analytics_processes
from .analytics_service import report as analytics_report
from .api_views import LogoutResult
from .general_preferences import GeneralPreferences, general_preferences, preference_document
from .input_channels import channels as input_channel_catalog
from .local_account import change_local_account
from .models import Connection, Session, SessionFolder, Turn, User, now
from .product_auth import ProductUserDirectory, register_local, user_directory
from .product_secrets import CredentialInventory
from .pull_requests import PullRequestService
from .security import check_password, password_hash
from .settings_models import SettingAutomation, SettingAutomationRun, SettingSecret, SettingSkill
from .settings_runtime import automation_readiness, reconcile_schedule, require_standalone_schedule_activation
from .settings_views import (
    AnalyticsReport,
    AuthenticationPolicyApplied,
    PerformanceProcesses,
    SettingsAccount,
    SettingsAccountList,
    SettingsAuthentication,
    SettingsAutomation,
    SettingsAutomationCapabilities,
    SettingsAutomationList,
    SettingsAutomationLogs,
    SettingsDeleted,
    SettingsInputChannelList,
    SettingsLensStatus,
    SettingsOverview,
    SettingsSecret,
    SettingsSecretList,
    SettingsSkill,
    SettingsSkillList,
)

Scope = Literal["personal", "shared"]
LOCAL_SUBJECT_PREFIX = "local:"

CAPABILITIES = {"create": True, "update": True, "delete": True}
SKILLS_ROOT = Path(__file__).resolve().parent / "resources" / "skills"
if not SKILLS_ROOT.is_dir():
    SKILLS_ROOT = Path(__file__).resolve().parents[2] / "skills"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AuthenticationPolicyEdit(Input):
    login_policy: Literal["local", "sso", "both"]
    revision: int = Field(ge=1, strict=True)


@dataclass(frozen=True)
class _AuthenticationPolicyCommit:
    actor_id: str
    revision: int


def authentication_policy_committed(request: Request) -> bool:
    receipt = getattr(request.state, "authentication_policy_commit", None)
    actor = getattr(request.state, "settings_actor", None)
    grant = getattr(request.state, "product_identity_grant", None)
    return bool(
        request.method == "PUT" and request.url.path == "/api/settings/authentication"
        and isinstance(receipt, _AuthenticationPolicyCommit)
        and actor is not None and grant is not None
        and receipt.actor_id == actor.id == grant.user_id and receipt.revision >= 1
    )


class SkillInput(Input):
    name: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=64)
    description: str = Field(min_length=1, max_length=1024)
    content: str = Field(min_length=1, max_length=65_536)
    scope: Scope = "personal"
    enabled: bool = True


class SecretInput(Input):
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]*$", max_length=100)
    description: str = Field(default="", max_length=1000)
    value: SecretStr = Field(min_length=1, max_length=65_536)
    scope: Scope = "personal"

    @field_validator("value")
    @classmethod
    def nonblank(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip() or "\x00" in value.get_secret_value():
            raise ValueError("Enter a nonblank secret without null bytes.")
        return value


class SecretEdit(Input):
    name: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_.-]*$", max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    value: SecretStr | None = Field(default=None, min_length=1, max_length=65_536)
    scope: Scope | None = None

    @field_validator("value")
    @classmethod
    def nonblank(cls, value: SecretStr | None) -> SecretStr | None:
        return SecretInput.nonblank(value) if value is not None else None


class PasswordChange(Input):
    current_password: SecretStr = Field(min_length=1, max_length=4096)
    new_password: SecretStr = Field(min_length=12, max_length=4096)


class UserInput(Input):
    username: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.@+-]*$", max_length=200)
    display_name: str = Field(min_length=1, max_length=200)
    password: SecretStr = Field(min_length=12, max_length=4096)
    role: Literal["admin", "member"] = "member"
    enabled: bool = True


class UserEdit(Input):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    password: SecretStr | None = Field(default=None, min_length=12, max_length=4096)
    role: Literal["admin", "member"] | None = None
    enabled: bool | None = None


class AutomationInput(Input):
    name: str = Field(min_length=1, max_length=150)
    prompt: str = Field(min_length=1, max_length=100_000)
    session_id: str = Field(min_length=1, max_length=36)
    graph_configuration: GraphConfiguration
    connections: list[str] = Field(default_factory=list, max_length=30)
    interval_minutes: int = Field(ge=5, le=525_600)
    paused: bool = False


class AutomationEdit(Input):
    paused: bool
    expected_revision: int = Field(ge=1, strict=True)
    graph_configuration: GraphConfiguration | None = None


def admin(user: User) -> None:
    if not user.enabled or user.role != "admin":
        raise HTTPException(403, "Administrator access is required.")


def scope_key(scope: Scope, user: User) -> str:
    if scope == "shared":
        admin(user)
        return "shared"
    return user.id


def accessible(model: Any, user: User):
    return or_(model.scope_key == user.id, model.scope_key == "shared")


def can_edit(row: Any, user: User) -> bool:
    return user.role == "admin" if row.scope_key == "shared" else row.owner_id == user.id


async def resource(db: Any, model: Any, identity: str, user: User) -> Any:
    await db.execute(update(model).where(
        model.id == identity, accessible(model, user),
    ).values(scope_key=model.scope_key))
    row = await db.get(model, identity)
    if row is None or (row.scope_key != "shared" and row.owner_id != user.id):
        raise HTTPException(404, "Resource not found.")
    if not can_edit(row, user):
        raise HTTPException(403, "Only administrators can change shared resources.")
    return row


async def lock_actor(db: Any, user: User) -> None:
    """Hold the current authorization through a mutation's commit."""
    identity = await db.scalar(update(User).where(
        User.id == user.id, User.enabled.is_(True), User.auth_version == user.auth_version,
    ).values(auth_version=User.auth_version).returning(User.id))
    if identity is None:
        raise HTTPException(401, "Your access changed. Sign in again.")


def secret_view(row: SettingSecret | SettingSkill, user: User) -> SettingsSecret:
    return SettingsSecret(
        id=row.id, name=row.name, description=row.description,
        scope="shared" if row.scope_key == "shared" else "personal",
        editable=can_edit(row, user), updated_at=row.updated_at,
    )


def skill_view(runtime: Any, row: SettingSkill, user: User) -> SettingsSkill:
    return SettingsSkill(
        **secret_view(row, user).model_dump(), content=runtime.security.unseal(row.content).decode(),
        enabled=row.enabled,
    )


def bundled_skills() -> list[dict[str, Any]]:
    rows = []
    for path in sorted(SKILLS_ROOT.glob("*/SKILL.md")):
        text = path.read_text()
        sections = text.split("---", 2)
        meta = yaml.safe_load(sections[1]) if len(sections) == 3 and not sections[0].strip() else {}
        meta = meta if isinstance(meta, dict) else {}
        name = str(meta.get("name") or path.parent.name)
        rows.append({
            "id": f"bundled:{name}", "name": name, "description": str(meta.get("description") or ""),
            "content": sections[2].strip() if len(sections) == 3 else text,
            "scope": "bundled", "enabled": True, "editable": False, "updated_at": None,
        })
    return rows


def user_view(row: User) -> SettingsAccount:
    return SettingsAccount(
        id=row.id, username=row.username, display_name=row.display_name, role=row.role,
        enabled=row.enabled, auth_version=row.auth_version,
    )


def automation_view(runtime: Any, row: SettingAutomation) -> SettingsAutomation:
    return SettingsAutomation(
        id=row.id, name=row.name, prompt=runtime.security.unseal(row.prompt).decode(),
        session_id=row.session_id, model=row.model, connections=json.loads(row.connections),
        interval_minutes=row.interval_minutes, paused=row.paused, state=row.state,
        updated_at=row.updated_at, editable=True,
        graph_configuration=GraphConfiguration.model_validate_json(row.graph_configuration) if row.graph_configuration else None,
        revision=row.revision,
    )


async def account_writer(runtime: Any, db: Any, caller: User) -> None:
    identity = runtime.product_identity
    if identity is not None:
        await db.execute(text(
            "SELECT pg_advisory_xact_lock(726941, CAST(CAST(:schema AS regnamespace) AS oid)::int)"
        ), {"schema": identity.schema})
        await identity.authorize_admission(db, caller.product_grant)
    await lock_actor(db, caller)


async def change_user(runtime: Any, caller: User, identity: str, changes: UserEdit) -> SettingsAccount:
    admin(caller)
    if runtime.product is not None and not identity.startswith(LOCAL_SUBJECT_PREFIX):
        raise HTTPException(409, "Manage external accounts through organization sign-in.")
    values = changes.model_dump(exclude_none=True)
    async with runtime.database.sessions.begin() as db:
        # A database write lock, not a process-local lock: concurrent admin
        # demotions cannot both observe the other as the last administrator.
        if runtime.product is not None:
            await account_writer(runtime, db, caller)
        else:
            await db.execute(update(User).where(User.role == "admin").values(auth_version=User.auth_version))
        fresh = await db.get(User, caller.id)
        if fresh is None or not fresh.enabled or fresh.role != "admin" or fresh.auth_version != caller.auth_version:
            raise HTTPException(403, "Administrator access changed.")
        row = await db.get(User, identity)
        if row is None:
            raise HTTPException(404, "User not found.")
        if row.role == "admin" and row.enabled and (
            values.get("role", row.role) != "admin" or not values.get("enabled", row.enabled)
        ):
            admins = select(func.count()).select_from(User).where(User.role == "admin", User.enabled.is_(True))
            if runtime.product is not None:
                admins = admins.where(User.id.startswith(LOCAL_SUBJECT_PREFIX))
            count = await db.scalar(admins)
            if count == 1:
                raise HTTPException(409, "Keep at least one enabled administrator.")
        if values:
            await change_local_account(runtime.database, db, row, values)
        return user_view(row)


async def analytics(
    runtime: Any, user: User, start: str | None, end: str | None, model: str | None,
    status: str | None, user_id: str | None, limit: int, offset: int, format: str,
    *, preset: str = "7d", export: str = "turns", service: PullRequestService | None = None,
    unified_billing: bool = False,
) -> Any:
    return await analytics_report(
        runtime, user, start, end, model, status, user_id, limit, offset, format,
        preset=preset, export=export, service=service,
        billing=getattr(runtime, "product_billing", None) if unified_billing else None,
    )


class SettingsRoute(APIRoute):
    """Validation responses must not echo submitted passwords or secret values."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_validation(request):
            try:
                return await handler(request)
            except RequestValidationError as error:
                return JSONResponse(status_code=422, content={"detail": [
                    {key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()
                ]})
        return safe_validation


def routes(runtime: Any, actor: Any) -> APIRouter:
    original_actor = actor
    analytics_pr_service = PullRequestService(runtime)

    async def checked_actor(request: Request, user: User = Depends(original_actor)):
        request.state.settings_actor = user
        return user


    class RuntimeSettingsRoute(SettingsRoute):
        def get_route_handler(self):
            handler = super().get_route_handler()

            async def checked(request):
                response = await handler(request)
                user = getattr(request.state, "settings_actor", None)
                if (user is not None and not getattr(request.state, "settings_self_auth_change", False)
                        and not (response.status_code == 200 and authentication_policy_committed(request))):
                    fresh = await runtime.database.user(user.id)
                    if fresh.auth_version != user.auth_version:
                        raise HTTPException(401, "Your access changed. Sign in again.")
                    if getattr(request.state, "settings_admin_read", False) and runtime.product_identity is None:
                        admin(fresh)
                return response
            return checked

    router = APIRouter(prefix="/api/settings", tags=["settings"], route_class=RuntimeSettingsRoute)

    @router.get("/authentication", operation_id="getSettingsAuthentication")
    async def authentication(request: Request, user: User = Depends(checked_actor)) -> SettingsAuthentication:
        request.state.settings_admin_read = True
        admin(user)
        product = runtime.product
        if product is None:
            async with runtime.database.sessions() as db:
                count = await db.scalar(select(func.count()).select_from(User).where(
                    User.role == "admin", User.enabled.is_(True), User.password != "",
                ))
            return SettingsAuthentication(
                policy_source="fixed", login_policy="local", revision=None, mutable=False,
                supported_modes=["local"],
                local_admin_ready=bool(count), sso_ready=False,
                sso_display_name="Organization", access_enabled=False,
            )

        policy, local_ready, sso_ready = await product.identity.authentication_state(request)
        return authentication_view(product.settings, policy, local_ready, sso_ready)

    def authentication_view(settings, policy, local_ready, sso_ready) -> SettingsAuthentication:
        from app.authentication import supported_modes

        return SettingsAuthentication(
            policy_source="product_store", login_policy=policy.login_policy, revision=policy.revision,
            mutable=not settings.cloudflare_access_login,
            supported_modes=supported_modes(settings, local_ready, sso_ready),
            local_admin_ready=local_ready, sso_ready=sso_ready, sso_display_name=settings.oidc_display_name,
            access_enabled=settings.cloudflare_access_login,
        )

    @router.put("/authentication", operation_id="updateSettingsAuthentication")
    async def apply_authentication(
        body: AuthenticationPolicyEdit, request: Request, response: Response, user: User = Depends(checked_actor),
    ) -> AuthenticationPolicyApplied:
        admin(user)
        product = runtime.product
        if product is None or product.settings.cloudflare_access_login:
            raise HTTPException(422, "Sign-in policy cannot be changed in this installation.")
        policy, local_ready, sso_ready, reauthenticate = await product.identity.apply_authentication_policy(
            request, body.login_policy, body.revision,
        )
        result = AuthenticationPolicyApplied(
            **authentication_view(product.settings, policy, local_ready, sso_ready).model_dump(),
            reauthentication_required=reauthenticate,
        )
        if policy.revision != body.revision:
            # This receipt is created only after the domain transaction commits.
            # Revalidating the old grant would misreport a committed change as 401.
            request.state.authentication_policy_commit = _AuthenticationPolicyCommit(user.id, policy.revision)
        if reauthenticate:
            response.delete_cookie("workspace_session")
        return result

    @router.get("/lens", operation_id="getSettingsLensStatus")
    async def lens_status(request: Request, user: User = Depends(checked_actor)) -> SettingsLensStatus:
        request.state.settings_admin_read = True
        admin(user)
        fresh = await runtime.database.user(user.id)
        if fresh.auth_version != user.auth_version:
            raise HTTPException(401, "Your access changed. Sign in again.")
        # Product roles belong to the authenticated principal, not this native
        # profile cache. The app middleware rechecks its grant after all awaits.
        if runtime.product_identity is None:
            admin(fresh)
        return runtime.lens.status()

    @router.get("/general", operation_id="getSettingsGeneral")
    async def general(user: User = Depends(checked_actor)) -> GeneralPreferences:
        return GeneralPreferences.model_validate(general_preferences(user.preferences))

    @router.patch("/general", operation_id="updateSettingsGeneral")
    async def update_general(body: GeneralPreferences, user: User = Depends(checked_actor)) -> GeneralPreferences:
        async with runtime.database.sessions.begin() as db:
            await lock_actor(db, user)
            row = await db.get(User, user.id)
            document = preference_document(row.preferences)
            current = document.get("general", {})
            changes = body.model_dump(mode="json", exclude_unset=True)
            if body.connection_ids is not None:
                saved = set(general_preferences(row.preferences)["connection_ids"] or [])
                requested = list(dict.fromkeys(body.connection_ids))
                additions = [key for key in requested if key not in saved]
                if additions:
                    await runtime.database.resolve_grants(db, user.id, additions)
                changes["connection_ids"] = requested
            if "folder_deliveries" in body.model_fields_set:
                folders = [item.folder_id for item in body.folder_deliveries]
                if folders:
                    owned = set(await db.scalars(select(SessionFolder.id).where(
                        SessionFolder.user_id == user.id, SessionFolder.id.in_(folders),
                    )))
                    if owned != set(folders):
                        raise HTTPException(422, "Folder deliveries must reference your own folders.")
                    if any(item.terms.expired(datetime.now(UTC)) for item in body.folder_deliveries):
                        raise HTTPException(422, "Folder delivery deadlines must be in the future.")
            document["general"] = {
                **(current if isinstance(current, dict) else {}),
                **changes,
            }
            row.preferences = json.dumps(document)
            return GeneralPreferences.model_validate(general_preferences(row.preferences))

    @router.get("/input-channels", operation_id="listSettingsInputChannels")
    async def input_channels(user: User = Depends(checked_actor)) -> SettingsInputChannelList:
        """Where this installation accepts a chat message; not a sender's access.

        A configured channel reports installation settings only. Accounts,
        scopes, network reachability and per-person permissions stay outside it.
        """
        return SettingsInputChannelList(await input_channel_catalog(runtime))

    def capabilities(user: User) -> dict[str, Any]:
        return {
            "skills": {**CAPABILITIES, "shared": user.role == "admin"},
            "secrets": {**CAPABILITIES, "shared": user.role == "admin", "agent_access": False},
            "automations": {**CAPABILITIES, "run": False, "execution_backend": "temporal"},
            "users": user.role == "admin", "performance": user.role == "admin", "usage": user.role == "admin",
        }

    @router.get("/overview", operation_id="getSettingsOverview")
    async def overview(user: User = Depends(checked_actor)) -> SettingsOverview:
        async with runtime.database.sessions() as db:
            counts = {
                "skills": len(bundled_skills()) + (await db.scalar(select(func.count()).select_from(
                    SettingSkill
                ).where(accessible(SettingSkill, user))) or 0),
                "secrets": await db.scalar(select(func.count()).select_from(SettingSecret).where(
                    accessible(SettingSecret, user),
                )),
                "automations": await db.scalar(select(func.count()).select_from(SettingAutomation).where(
                    SettingAutomation.owner_id == user.id, SettingAutomation.state != "deleted",
                )),
                "connections": await db.scalar(select(func.count()).select_from(Connection).where(
                    or_(Connection.owner_id == user.id, Connection.shared.is_(True)),
                )),
            }
            if user.role == "admin":
                counts["users"] = await db.scalar(select(func.count()).select_from(User))
        available = capabilities(user)
        available["automations"] = await automation_readiness(runtime)
        return SettingsOverview.model_validate({
            "user": {"id": user.id, "name": user.display_name, "role": user.role},
            "counts": counts, "capabilities": available,
            "engine": {"agent": "pydantic-ai", "harness": "pydantic-ai-harness",
                       "durability": "temporal", "sandbox": "modal"},
        })

    async def standalone_skill_actor(user: User = Depends(checked_actor)) -> User:
        if getattr(runtime, "product_skill_catalog", None) is not None:
            raise HTTPException(404, "Use the product skill library.")
        return user

    @router.get("/skills", operation_id="listSettingsSkills")
    async def skills(user: User = Depends(standalone_skill_actor)) -> SettingsSkillList:
        async with runtime.database.sessions() as db:
            rows = await db.scalars(select(SettingSkill).where(accessible(SettingSkill, user)).order_by(
                SettingSkill.name,
            ))
            return SettingsSkillList.model_validate({
                "skills": [*bundled_skills(), *(skill_view(runtime, row, user) for row in rows)],
                "capabilities": capabilities(user)["skills"],
            })

    @router.post("/skills", status_code=201, operation_id="createSettingsSkill")
    async def create_skill(body: SkillInput, user: User = Depends(standalone_skill_actor)) -> SettingsSkill:
        key = scope_key(body.scope, user)
        try:
            async with runtime.database.sessions.begin() as db:
                await lock_actor(db, user)
                row = SettingSkill(
                    owner_id=user.id, scope_key=key, name=body.name, description=body.description,
                    content=runtime.security.seal(body.content), enabled=body.enabled,
                )
                db.add(row)
                await db.flush()
                result = skill_view(runtime, row, user)
            return result
        except IntegrityError:
            raise HTTPException(409, "A skill with this name already exists in that scope.") from None

    @router.patch("/skills/{identity}", operation_id="updateSettingsSkill")
    async def edit_skill(identity: str, body: SkillInput, user: User = Depends(standalone_skill_actor)) -> SettingsSkill:
        key = scope_key(body.scope, user)
        try:
            async with runtime.database.sessions.begin() as db:
                await lock_actor(db, user)
                row = await resource(db, SettingSkill, identity, user)
                row.name, row.description, row.content = body.name, body.description, runtime.security.seal(body.content)
                row.scope_key, row.enabled, row.updated_at = key, body.enabled, now()
                # Moving a shared record to personal explicitly transfers its ownership.
                row.owner_id = user.id
                await db.flush()
                return skill_view(runtime, row, user)
        except IntegrityError:
            raise HTTPException(409, "A skill with this name already exists in that scope.") from None

    @router.delete("/skills/{identity}", operation_id="deleteSettingsSkill")
    async def delete_skill(identity: str, user: User = Depends(standalone_skill_actor)) -> SettingsDeleted:
        async with runtime.database.sessions.begin() as db:
            await lock_actor(db, user)
            await db.delete(await resource(db, SettingSkill, identity, user))
        return SettingsDeleted(deleted=True)

    # Product mode answers these settings routes from the product services, so
    # each path has one handler and one documented contract for both modes.
    @router.get("/secrets", operation_id="listSettingsSecrets")
    async def secrets(
        request: Request, run_id: str = Query("", description="Product mode only."), user: User = Depends(checked_actor),
    ) -> SettingsSecretList | CredentialInventory:
        if runtime.product_secrets is not None:
            return await runtime.product_secrets.settings_inventory(request, run_id)
        async with runtime.database.sessions() as db:
            rows = await db.scalars(select(SettingSecret).where(accessible(SettingSecret, user)).order_by(
                SettingSecret.name,
            ))
            return SettingsSecretList.model_validate({
                "secrets": [secret_view(row, user) for row in rows],
                "capabilities": capabilities(user)["secrets"],
                "reason": "",
            })

    @router.post("/secrets", status_code=201, operation_id="createSettingsSecret")
    async def create_secret(body: SecretInput, request: Request, user: User = Depends(checked_actor)) -> SettingsSecret:
        if runtime.product_secrets is not None:
            await runtime.product_secrets.reject_settings_mutation(request)
        key = scope_key(body.scope, user)
        try:
            async with runtime.database.sessions.begin() as db:
                await lock_actor(db, user)
                row = SettingSecret(owner_id=user.id, scope_key=key, name=body.name,
                                    description=body.description, value=runtime.security.seal(body.value.get_secret_value()))
                db.add(row)
                await db.flush()
                return secret_view(row, user)
        except IntegrityError:
            raise HTTPException(409, "A secret with this name already exists in that scope.") from None

    @router.patch("/secrets/{identity}", operation_id="updateSettingsSecret")
    async def edit_secret(identity: str, body: SecretEdit, request: Request, user: User = Depends(checked_actor)) -> SettingsSecret:
        if runtime.product_secrets is not None:
            await runtime.product_secrets.reject_settings_mutation(request)
        key = scope_key(body.scope, user) if body.scope is not None else None
        try:
            async with runtime.database.sessions.begin() as db:
                await lock_actor(db, user)
                row = await resource(db, SettingSecret, identity, user)
                if body.name is not None:
                    row.name = body.name
                if body.description is not None:
                    row.description = body.description
                if body.value is not None:
                    row.value = runtime.security.seal(body.value.get_secret_value())
                if key is not None:
                    row.scope_key, row.owner_id = key, user.id
                row.updated_at = now()
                await db.flush()
                return secret_view(row, user)
        except IntegrityError:
            raise HTTPException(409, "A secret with this name already exists in that scope.") from None

    @router.delete("/secrets/{identity}", operation_id="deleteSettingsSecret")
    async def delete_secret(identity: str, request: Request, user: User = Depends(checked_actor)) -> SettingsDeleted:
        if runtime.product_secrets is not None:
            await runtime.product_secrets.reject_settings_mutation(request)
        async with runtime.database.sessions.begin() as db:
            await lock_actor(db, user)
            await db.delete(await resource(db, SettingSecret, identity, user))
        return SettingsDeleted(deleted=True)

    @router.post("/password", operation_id="changeMyPassword")
    async def change_password(
        body: PasswordChange, request: Request, response: Response, user: User = Depends(checked_actor),
    ) -> LogoutResult:
        if runtime.product is not None and not user.id.startswith(LOCAL_SUBJECT_PREFIX):
            raise HTTPException(403, "Change your password at your identity provider.")
        await runtime.database.limit_login(request.client.host if request.client else "unknown", user.id)
        async with runtime.database.sessions.begin() as db:
            await account_writer(runtime, db, user)
            row = await db.get(User, user.id)
            if not row or not await asyncio.to_thread(check_password, body.current_password.get_secret_value(), row.password):
                raise HTTPException(403, "Current password is incorrect.")
            if body.current_password == body.new_password:
                raise HTTPException(422, "Choose a different password.")
            await change_local_account(runtime.database, db, row, {"password": body.new_password})
        request.state.settings_self_auth_change = True
        response.delete_cookie("workspace_session" if runtime.product is not None else "taskonaut_session")
        return LogoutResult(signed_out=True)

    @router.get("/users", operation_id="listSettingsUsers")
    async def users(user: User = Depends(checked_actor)) -> SettingsAccountList | ProductUserDirectory:
        if runtime.product is not None:
            if user.role != "admin":
                raise HTTPException(403, "An organization administrator must perform this action.")
            return await user_directory(runtime)
        admin(user)
        async with runtime.database.sessions() as db:
            rows = await db.scalars(select(User).order_by(User.username))
            return SettingsAccountList.model_validate({
                "users": [user_view(row) for row in rows], "capabilities": CAPABILITIES,
            })

    @router.post("/users", status_code=201, operation_id="createSettingsUser")
    async def create_user(body: UserInput, user: User = Depends(checked_actor)) -> SettingsAccount:
        admin(user)
        encoded = await asyncio.to_thread(password_hash, body.password.get_secret_value())
        try:
            async with runtime.database.sessions.begin() as db:
                await account_writer(runtime, db, user)
                row = User(username=body.username, display_name=body.display_name, password=encoded,
                           role=body.role, enabled=body.enabled)
                if runtime.product is not None:
                    await register_local(db, runtime.product.identity.schema, row)
                else:
                    db.add(row)
                    await db.flush()
                return user_view(row)
        except IntegrityError:
            raise HTTPException(409, "That username already exists.") from None

    @router.patch("/users/{identity}", operation_id="updateSettingsUser")
    async def edit_user(identity: str, body: UserEdit, request: Request, user: User = Depends(checked_actor)) -> SettingsAccount:
        result = await change_user(runtime, user, identity, body)
        # A self-edit intentionally revokes this cookie. Its authorized result
        # contains only user metadata and no post-commit external read.
        request.state.settings_self_auth_change = identity == user.id and result.auth_version != user.auth_version
        return result

    @router.delete("/users/{identity}", operation_id="deleteSettingsUser")
    async def delete_user(identity: str, request: Request, user: User = Depends(checked_actor)) -> SettingsAccount:
        # Preserve FK-backed audit history while revoking every existing session.
        result = await change_user(runtime, user, identity, UserEdit(enabled=False))
        request.state.settings_self_auth_change = identity == user.id
        return result

    async def own_automation(db: Any, identity: str, user: User) -> SettingAutomation:
        row = await db.get(SettingAutomation, identity)
        if row is None or row.owner_id != user.id:
            raise HTTPException(404, "Automation not found.")
        return row

    async def sync_automation(identity: str) -> None:
        try:
            await asyncio.wait_for(reconcile_schedule(runtime, identity), timeout=10)
        except HTTPException:
            raise
        except (RPCError, TimeoutError, RuntimeError, OSError):
            raise HTTPException(503, "Temporal did not confirm this change. Saved intent is pending; retry.") from None

    @router.get("/automations", operation_id="listSettingsAutomations")
    async def automations(user: User = Depends(checked_actor)) -> SettingsAutomationList:
        available = await automation_readiness(runtime)
        async with runtime.database.sessions() as db:
            rows = await db.scalars(select(SettingAutomation).where(
                SettingAutomation.owner_id == user.id, SettingAutomation.state != "deleted",
            ).order_by(SettingAutomation.created_at.desc()))
            return SettingsAutomationList(
                automations=[automation_view(runtime, row) for row in rows],
                capabilities=SettingsAutomationCapabilities.model_validate(available), reason=available["reason"],
            )

    @router.post("/automations", status_code=201, operation_id="createSettingsAutomation")
    async def create_automation(body: AutomationInput, user: User = Depends(checked_actor)) -> SettingsAutomation:
        available = await automation_readiness(runtime)
        if not available["create"]:
            raise HTTPException(503, available["reason"])
        await runtime.database.prefetch_session_audiences(user, [body.session_id])
        async with runtime.database.sessions.begin() as db:
            await lock_actor(db, user)
            await db.scalar(select(Session.id).where(Session.id == body.session_id).with_for_update())
            session = await runtime.database.allowed_session(db, body.session_id, user)
            if session.owner_id != user.id or session.visibility != "private" or session.surface != "web":
                raise HTTPException(403, "Choose your own private web conversation for an automation.")
            if session.archived:
                raise HTTPException(409, "Choose an active private web conversation for an automation.")
            context = await runtime.database.execution_context(db, session)
            grants = await runtime.database.resolve_grants(
                db, user.id, body.connections, shared_session=context.visibility == "shared", surface=context.surface,
            )
            config = body.graph_configuration
            _, manifest, _entry = await runtime.database.graphs.resolve(
                db, user, session.id, config.graph, config.selection, entry_source="schedule",
                verify_trigger_inputs=not body.paused, selection_source="new",
            )
            model = manifest.record_model(runtime.settings.default_model)
            row = SettingAutomation(
                owner_id=user.id, owner_auth_version=user.auth_version, session_id=session.id,
                name=body.name, prompt=runtime.security.seal(body.prompt), model=model,
                connections=json.dumps([grant.id for grant in grants]), interval_minutes=body.interval_minutes, paused=body.paused,
                graph_configuration=config.model_dump_json(),
            )
            db.add(row)
            await db.flush()
            identity = row.id
        await sync_automation(identity)
        async with runtime.database.sessions() as db:
            return automation_view(runtime, await own_automation(db, identity, user))

    @router.patch("/automations/{identity}", operation_id="updateSettingsAutomation")
    async def edit_automation(identity: str, body: AutomationEdit, user: User = Depends(checked_actor)) -> SettingsAutomation:
        if not body.paused:
            require_standalone_schedule_activation(runtime)
        async with runtime.database.sessions.begin() as db:
            await lock_actor(db, user)
            await db.execute(update(SettingAutomation).where(
                SettingAutomation.id == identity, SettingAutomation.owner_id == user.id,
            ).values(revision=SettingAutomation.revision))
            row = await own_automation(db, identity, user)
            if row.state == "deleted":
                raise HTTPException(404, "Automation was deleted.")
            if row.revision != body.expected_revision:
                raise HTTPException(409, "The automation changed; reload before updating.")
            saved = (
                GraphConfiguration.model_validate_json(row.graph_configuration)
                if row.graph_configuration else None
            )
            config = body.graph_configuration or saved
            if config is None and not body.paused:
                raise HTTPException(409, "This historical schedule requires an explicit published graph configuration before enabling.")
            if config is not None:
                selection_source = (
                    "retained" if body.graph_configuration is None or body.graph_configuration == saved else "new"
                )
                _, manifest, _entry = await runtime.database.graphs.resolve(
                    db, user, row.session_id, config.graph, config.selection, entry_source="schedule",
                    verify_trigger_inputs=not body.paused, selection_source=selection_source,
                )
                row.model = manifest.record_model(runtime.settings.default_model)
                row.graph_configuration = config.model_dump_json()
            row.paused, row.state, row.updated_at = body.paused, "pending", now()
            row.revision += 1
            # Explicit re-enable is a fresh grant following account revocation.
            row.owner_auth_version = user.auth_version
        await sync_automation(identity)
        async with runtime.database.sessions() as db:
            return automation_view(runtime, await own_automation(db, identity, user))

    @router.delete("/automations/{identity}", operation_id="deleteSettingsAutomation")
    async def delete_automation(identity: str, user: User = Depends(checked_actor)) -> SettingsDeleted:
        async with runtime.database.sessions.begin() as db:
            await lock_actor(db, user)
            await db.execute(update(SettingAutomation).where(
                SettingAutomation.id == identity, SettingAutomation.owner_id == user.id,
            ).values(revision=SettingAutomation.revision))
            row = await own_automation(db, identity, user)
            row.paused, row.state, row.updated_at = True, "deleted", now()
            row.revision += 1
        await sync_automation(identity)
        return SettingsDeleted(deleted=True)

    @router.get("/automations/{identity}/logs", operation_id="listSettingsAutomationLogs")
    async def automation_logs(identity: str, user: User = Depends(checked_actor)) -> SettingsAutomationLogs:
        async with runtime.database.sessions() as db:
            await own_automation(db, identity, user)
            rows = (await db.execute(select(SettingAutomationRun, Turn.status).outerjoin(
                Turn, Turn.id == SettingAutomationRun.turn_id,
            ).where(SettingAutomationRun.automation_id == identity).order_by(
                SettingAutomationRun.created_at.desc(),
            ).limit(100))).all()
            return SettingsAutomationLogs.model_validate({"logs": [
                {"id": row.id, "turn_id": row.turn_id, "status": status or row.status, "created_at": row.created_at}
                for row, status in rows
            ]})

    # format=csv returns a text/csv download (a Response, which bypasses the model).
    csv_download: dict[int | str, dict[str, Any]] = {200: {"content": {"text/csv": {}}}}

    @router.get(
        "/performance/processes", operation_id="getSettingsPerformanceProcesses",
        response_model=PerformanceProcesses,
    )
    async def performance_processes(
        start: str | None = None, end: str | None = None,
        model: str | None = Query(default=None, max_length=200),
        status: str | None = Query(default=None, max_length=30),
        user_id: str | None = Query(default=None, max_length=512),
        limit: int = Query(default=20, ge=1, le=50), offset: int = Query(default=0, ge=0),
        preset: Literal["24h", "7d", "30d", "custom"] = "7d",
        user: User = Depends(checked_actor),
    ) -> PerformanceProcesses:
        return await analytics_processes(
            runtime, user, start, end, model, status, user_id, limit, offset, preset=preset,
        )

    @router.get(
        "/usage", operation_id="getSettingsUsage", response_model=AnalyticsReport,
        responses=csv_download,
    )
    @router.get(
        "/performance", operation_id="getSettingsPerformance", response_model=AnalyticsReport,
        responses=csv_download,
    )
    async def report(
        request: Request,
        start: str | None = None, end: str | None = None,
        model: str | None = Query(default=None, max_length=200),
        status: str | None = Query(default=None, max_length=30),
        user_id: str | None = Query(default=None, max_length=512),
        limit: int = Query(default=100, ge=1, le=1000), offset: int = Query(default=0, ge=0),
        format: Literal["json", "csv"] = "json",
        preset: Literal["24h", "7d", "30d", "custom"] = "7d",
        export: Literal["turns", "users", "daily", "models"] = "turns", user: User = Depends(checked_actor),
    ):
        return await analytics(
            runtime, user, start, end, model, status, user_id, limit, offset, format,
            preset=preset, export=export, service=analytics_pr_service,
            unified_billing=request.url.path == "/api/settings/usage",
        )

    return router
