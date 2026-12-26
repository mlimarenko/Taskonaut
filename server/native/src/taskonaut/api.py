"""Taskonaut's authenticated product API around native conversations and workflows."""

import asyncio
import hashlib
import hmac
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr, TypeAdapter, field_validator
from pydantic_ai import ConversationTypeAdapter
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.run import AgentRunResultEvent
from sqlalchemy import func, select, update
from sqlalchemy.orm import load_only
from starlette.routing import Route

from . import product_mcp_tokens
from .acceptance_evidence import routes as acceptance_evidence_routes
from .agent_graph_api import routes as agent_graph_routes
from .api_views import (
    AuthConfig,
    ConnectionView,
    EffectResolveResult,
    GoalCommandResult,
    GoalStartedResult,
    HealthStatus,
    InvocableSkillPage,
    LiveEvent,
    LoginResult,
    LogoutResult,
    Me,
    MeUser,
    PendingEffect,
    PlanStep,
    QueuedTurnCancelResult,
    QueuedTurnUpdateResult,
    ReleaseUpdate,
    SessionActivity,
    SessionDeleteResult,
    SessionDetail,
    SessionFile,
    SessionListItem,
    SessionMessage,
    SessionRestoreResult,
    SessionSearchItem,
    SessionSearchPage,
    SessionStopResult,
    SessionSummary,
    SessionUpdateResult,
    SlackDeliveryRetry,
    TurnFailureDetails,
    TurnView,
    TurnWorkProgress,
    WorkActionDetail,
    WorkspaceBrandingValues,
    WorkspaceBrandingView,
)
from .branding import (
    BrandingShell,
    WorkspaceBrandingPayload,
    WorkspaceBrandingStore,
    render_workspace_document,
)
from .computer import routes as computer_routes
from .connection_policy import ConnectionPolicy
from .connector_effects import EffectReconcileResult, reconcile_effect, retired_piping_launch_unknown
from .context.repo_knowledge import (
    RepoKnowledgeProfile,
    RepoKnowledgeSource,
    RepoKnowledgeStore,
    _default_tenant_scope,
    make_repo_access_resolver,
)
from .contracts import (
    DEFERRED_RESULTS,
    TOOL_PAYLOAD,
    ApprovalReply,
    EffectResolution,
    NewMessage,
    NewSession,
    QueuedEdit,
    RunScope,
    SessionEdit,
    SessionVisibilityChange,
)
from .debug_trace import debug_trace
from .error_reporting import ApiErrorReporter
from .failed_action_attempts import failed_action_attempt
from .failure_diagnostics import failure_details
from .file_preview import routes as file_preview_routes
from .general_preferences import GeneralPreferences, general_preferences
from .history_handoff import is_turn_run
from .images import routes as image_routes
from .live_events import PUBLIC_TOPIC
from .live_stream import WorkflowEventHub, authorized_events
from .mcp_write_helpers import (
    AnswerQuestionsInput,
    StartSessionRunInput,
    StartSessionRunReceipt,
    answer_session_questions,
    start_session_run,
)
from .models import (
    Artifact,
    Connection,
    Effect,
    Event,
    Message,
    Session,
    SessionFolder,
    SessionPreference,
    SessionRead,
    Turn,
    User,
    new_id,
    now,
)
from .operator_inbox import routes as operator_inbox_routes
from .presentation import public_event, redact
from .product_identity import ProductAuthorityBusy
from .product_mcp import PersonalMcp
from .product_requester import answer_actor, can_answer
from .product_skill_catalog import MAX_SKILL_OFFSET, MAX_SKILL_QUERY
from .pull_requests import routes as pull_request_routes
from .questions import can_reply_with_text, question_answers
from .release_monitor import ReleaseMonitor
from .runner_probe import RUNNER_PROBE_PATH, runner_probe_routes
from .runtime import Runtime
from .security import check_password
from .settings import Settings, gateway_secret_values
from .settings_api import routes as settings_routes
from .sidebar import folders_for, lock_sidebar
from .sidebar import routes as sidebar_routes
from .slack import dispatcher as slack_dispatcher
from .slack import routes as slack_routes
from .structured_logging import deployment_release
from .telemetry import RequestTracing, history_phase, runtime_role
from .worker import dispatcher, reconcile_workflows
from .workflow_stop import cancel_stopped
from .workspace import routes as workspace_routes

COOKIE = "taskonaut_session"
STATIC = Path(__file__).parent / "static"
logger = logging.getLogger(__name__)


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=200)
    password: SecretStr = Field(max_length=4096)


class ConnectionInput(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    kind: Literal["github", "linear", "notion", "slack"]
    credential: SecretStr
    shared: bool = False
    read_only: bool = True
    enabled: bool = True
    policy: ConnectionPolicy = Field(default_factory=ConnectionPolicy)

    @field_validator("credential")
    @classmethod
    def token_only(cls, value: SecretStr) -> SecretStr:
        if value.get_secret_value().strip().lower() == "oauth":
            raise ValueError("Enter an access token; interactive OAuth is not supported on the worker.")
        return value


SESSION_MESSAGES = TypeAdapter(list[SessionMessage])
SESSION_READ_PATH = re.compile(r"/api/sessions/(?!search\Z)[^/]+\Z")


class EventStream(StreamingResponse):
    media_type = "text/event-stream"


class ReadBuildHeader:
    """Identify the serving API build on successful conversation read responses."""

    def __init__(self, app: Any, build: str):
        self.app = app
        value = build.strip()
        self.build = value if re.fullmatch(r"[\x21-\x7e]+", value) else ""

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (
            not self.build or scope.get("type") != "http" or scope.get("method") != "GET"
            or not (path == "/api/history/sessions" or SESSION_READ_PATH.fullmatch(path))
        ):
            await self.app(scope, receive, send)
            return

        async def reply(message):
            if message.get("type") == "http.response.start" and 200 <= int(message["status"]) < 300:
                message = {**message, "headers": [
                    *((name, value) for name, value in message.get("headers", [])
                      if name.lower() != b"x-taskonaut-build"),
                    (b"x-taskonaut-build", self.build.encode("ascii")),
                ]}
            await send(message)

        await self.app(scope, receive, reply)


def session_view(session: Session, folder: str = "") -> dict[str, Any]:
    from .slack_messages import plain_slack_title

    return {
        "id": session.id, "title": plain_slack_title(session.title) if session.surface == "slack" else session.title, "owner_id": session.owner_id,
        "visibility": session.visibility, "surface": session.surface,
        "model": session.model, "status": session.status,
        "active_turn": session.active_turn, "archived": session.archived, "deleted": session.deleted,
        "workspace": json.loads(session.workspace) if session.workspace else None,
        "save_warning": session.save_warning, "updated_at": session.updated_at,
        "folder": folder,
    }


def turn_evidence(turn: Turn) -> dict[str, Any]:
    return {"id": turn.id, "model": turn.model, "status": turn.status, "usage": json.loads(turn.usage)}


ACTIVE_TURN_STATUSES = frozenset({
    "starting", "running", "saving", "stopping", "waiting", "steering", "signal_sent", "accepted",
})


def _turn_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def turn_elapsed_seconds(turn: Turn, *, current: datetime | None = None) -> float | None:
    """Elapsed turn time from start to finish, or to now while the turn is active."""
    if turn.finished_at:
        end = _turn_timestamp(turn.finished_at)
    elif turn.status in ACTIVE_TURN_STATUSES:
        end = current or datetime.now(UTC)
        end = end.replace(tzinfo=UTC) if end.tzinfo is None else end.astimezone(UTC)
    else:
        return None
    start = _turn_timestamp(turn.accepted_at) or _turn_timestamp(turn.created_at)
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


def turn_view(turn: Turn) -> dict[str, Any]:
    return {
        **turn_evidence(turn), "session_id": turn.session_id, "actor_id": turn.actor_id, "mode": turn.mode,
        "parent_turn": turn.parent_turn, "enqueue_id": turn.enqueue_id,
        "connections": json.loads(turn.connections),
        "accepted_at": turn.accepted_at,
        "error": turn.error, "created_at": turn.created_at, "finished_at": turn.finished_at,
        "elapsed_seconds": turn_elapsed_seconds(turn),
    }


def connection_view(connection: Connection) -> dict[str, Any]:
    return {
        "id": connection.id, "instance_id": connection.instance_id,
        "name": connection.name, "kind": connection.kind,
        "owner_id": connection.owner_id, "shared": connection.shared,
        "read_only": connection.read_only, "enabled": connection.enabled,
        "revision": connection.revision, "policy": json.loads(connection.policy),
    }


class RepoKnowledgeUpsertRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    connection_id: str = Field(min_length=1, max_length=200)
    profile: RepoKnowledgeProfile


def create_app(runtime: Runtime | None = None, *, run_dispatcher: bool = True) -> FastAPI:
    owned = runtime is None
    runtime = runtime or Runtime(Settings())
    work_progress = runtime.work_progress
    release_monitor = ReleaseMonitor()
    role = runtime_role(runtime)
    config = runtime.product_config
    reporter = (
        ApiErrorReporter.from_settings(config.api_error_reporting)
        if role == "api" and config is not None and config.api_error_reporting is not None else None
    )

    event_hub = WorkflowEventHub()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if owned:
            await runtime.start()
        tasks = [
            asyncio.create_task(dispatcher(runtime)),
            asyncio.create_task(reconcile_workflows(runtime)),
        ] if run_dispatcher else []
        if reporter is not None:
            tasks.append(asyncio.create_task(reporter.run(), name="taskonaut-api-error-reporter"))
        if run_dispatcher and runtime.product is None and runtime.settings.slack_bot_token.get_secret_value():
            tasks.append(asyncio.create_task(slack_dispatcher(runtime)))
            tasks.append(asyncio.create_task(runtime.slack_activity.watch()))
        try:
            async with mcp.manager.run():
                yield
        finally:
            await event_hub.close()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            work_progress.clear()
            if owned:
                await runtime.close()

    app = FastAPI(title="Taskonaut", lifespan=lifespan)
    app.state.runtime = runtime
    app.add_middleware(
        RequestTracing,
        owned_tracer=runtime.database.tracer,
        role=role,
        report_internal_error=reporter.record if reporter is not None else None,
    )
    if runtime.product_slack is not None:
        app.include_router(runtime.product_slack.routes())
    else:
        app.include_router(slack_routes(runtime))
    if runtime.product_identity is not None and runtime_role(runtime) in {"coordinator", "standalone"}:
        from .product_botron_telegram import BotronTelegramSettings
        from .product_botron_telegram import routes as botron_telegram_routes

        app.include_router(botron_telegram_routes(runtime, BotronTelegramSettings()))

    @app.exception_handler(RequestValidationError)
    async def safe_validation(_request: Request, error: RequestValidationError):
        # Credentials and uploaded content must not be reflected into error
        # responses consumed by clients, proxies, or diagnostic tooling.
        return JSONResponse(status_code=422, content={"detail": [
            {key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()
        ]})

    @app.exception_handler(ProductAuthorityBusy)
    async def authority_busy(_request: Request, _error: ProductAuthorityBusy):
        return JSONResponse(
            status_code=503, content={"detail": "Account access is busy. Try again shortly."},
            headers={"Retry-After": "1", "Cache-Control": "no-store"},
        )

    async def actor(request: Request) -> User:
        with history_phase(request.scope, "actor", owned_tracer=runtime.database.tracer):
            return await authenticated_actor(request)

    async def authenticated_actor(request: Request) -> User:
        if runtime.product_identity is not None:
            principal = await runtime.product_identity.authenticate(
                request, mutation=request.method not in {"GET", "HEAD", "OPTIONS"},
            )
            user: User | None = None
            if request.method in {"GET", "HEAD", "OPTIONS"}:
                async with runtime.database.sessions() as db:
                    user = await runtime.product_identity.read_native_user(db, principal)
            if user is None:
                async with runtime.database.sessions.begin() as db:
                    user = await runtime.product_identity.project_native_user(db, principal)
            request.state.product_principal = principal
            # Share membership reads only within this authenticated HTTP request.
            # Live streams explicitly discard this snapshot before each recheck.
            cast(Any, user).slack_read_cache = {}
            await prefetch_request_audience(user, request.path_params, deleted=request.url.path.endswith("/restore"))
            return user
        token = request.cookies.get(COOKIE, "")
        identity = runtime.security.read_session(token)
        if not identity:
            raise HTTPException(401, "Sign in to continue.")
        user = await runtime.database.user(identity["user"])
        if user.auth_version != identity["version"]:
            raise HTTPException(401, "Your session expired.")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            csrf = request.headers.get("x-taskonaut-csrf", "")
            if not hmac.compare_digest(csrf, identity["csrf"]):
                raise HTTPException(403, "Refresh the page before making changes.")
        return user

    async def prefetch_request_audience(user: User, params: dict[str, Any], *, deleted: bool = False) -> None:
        """HTTP mutations must not discover provider work after taking write locks."""
        if runtime.product_slack is None:
            return
        session_id = params.get("session_id")
        if session_id is None:
            turn_id = params.get("turn_id")
            artifact_id = params.get("artifact_id")
            async with runtime.database.sessions() as db:
                if turn_id:
                    session_id = await db.scalar(select(Turn.session_id).where(Turn.id == turn_id))
                elif artifact_id:
                    session_id = await db.scalar(select(Artifact.session_id).where(Artifact.id == artifact_id))
        if session_id is not None:
            await runtime.database.prefetch_session_audiences(user, [session_id], deleted=deleted)

    app.include_router(image_routes(runtime, actor))
    app.include_router(computer_routes(runtime, actor, cookie_name=COOKIE))
    app.include_router(sidebar_routes(runtime, actor))
    app.include_router(workspace_routes(runtime, actor))
    app.include_router(file_preview_routes(runtime, actor))
    app.include_router(acceptance_evidence_routes(runtime, actor))
    app.include_router(pull_request_routes(runtime, actor))
    if runtime.product is not None:
        from .product_auth import routes as product_auth_routes
        app.include_router(product_auth_routes(runtime, actor))
        if runtime.product_config is not None and runtime.product_config.role == "worker":
            app.include_router(runner_probe_routes(
                runtime.database, runtime.settings.installation_id, runtime.product.settings.session_secret,
            ))
    if runtime.product_connections is not None:
        from .product_connections import routes as product_connection_routes
        app.include_router(product_connection_routes(runtime.product_connections))
    else:
        from .toolbox_api import standalone_routes
        app.include_router(standalone_routes(runtime, actor))
    if runtime.product_secrets is not None:
        app.include_router(runtime.product_secrets.routes())
    if runtime.product_notifications is not None:
        from .notification_routes import routes as notification_routes
        app.include_router(notification_routes(runtime, actor))
    if runtime.product_inference is not None:
        from .product_inference_routes import product_inference_routes
        app.include_router(product_inference_routes(runtime.product_inference))
    if runtime.product_skill_catalog is not None:
        from .product_skill_catalog import routes as product_skill_routes
        app.include_router(product_skill_routes(runtime.product_skill_catalog, runtime.database))
    if runtime.product_billing is not None:
        from .product_billing_routes import routes as product_billing_routes
        app.include_router(product_billing_routes(runtime.product_billing, runtime=runtime))
    if runtime.product_automations is not None:
        from .product_automations import routes as product_automation_routes
        app.include_router(product_automation_routes(runtime.product_automations))
    from .product_runs import routes as product_run_routes
    app.include_router(product_run_routes(runtime, actor))
    from .product_routes import routes as product_routes
    app.include_router(product_routes(runtime, actor))
    if runtime.product_identity is not None:
        from .product_machine_routes import routes as machine_delegation_routes
        app.include_router(machine_delegation_routes(runtime.product_identity, actor))
    app.include_router(settings_routes(runtime, actor))
    mcp = PersonalMcp(runtime, app, actor, prefetch_request_audience)
    app.include_router(product_mcp_tokens.routes(runtime, actor))
    app.router.routes.append(Route(mcp.path, mcp, include_in_schema=False))
    app.include_router(agent_graph_routes(runtime, actor))
    app.include_router(operator_inbox_routes(runtime, actor))
    from .swarm_routes import routes as swarm_routes
    app.include_router(swarm_routes(runtime, actor))
    from .rum import routes as rum_routes
    app.include_router(rum_routes(runtime.settings.public_url, enabled=runtime.settings.telemetry_enabled))

    @app.get("/api/skills", operation_id="listInvocableSkills")
    async def invocable_skills(
        shared: bool = False, offset: int = Query(0, ge=0, le=MAX_SKILL_OFFSET),
        limit: int = Query(100, ge=1, le=100), q: str = Query("", max_length=MAX_SKILL_QUERY),
        user: User = Depends(actor), session_id: str | None = None,
    ) -> InvocableSkillPage:
        if session_id is not None:
            await runtime.database.prefetch_session_audiences(user, [session_id])
            async with runtime.database.sessions() as db:
                session = await runtime.database.allowed_session(db, session_id, user)
                context = await runtime.database.execution_context(db, session)
                if context.surface != "web":
                    return InvocableSkillPage(skills=[], has_more=False, next_offset=None)
                shared = context.visibility != "private"
        return InvocableSkillPage.model_validate(
            await runtime.skill_invocations.listing(user, shared=shared, offset=offset, limit=limit, q=q)
        )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        if not hasattr(request.state, "taskonaut_received_at"):
            request.state.taskonaut_received_at = now()
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not request.url.path.startswith("/hooks/"):
            origin = request.headers.get("origin")
            expected = runtime.settings.public_url.rstrip("/") or str(request.base_url).rstrip("/")
            if origin and origin.rstrip("/") != expected:
                return Response("Origin is not allowed.", status_code=403)
        if runtime.product is not None and (
            request.url.path not in {"/health", "/healthz", RUNNER_PROBE_PATH, mcp.path}
            and not request.url.path.startswith(("/hooks/", "/broker/native/"))
        ):
            from .product_access import access_session
            try:
                access_cookie = await access_session(runtime.product, request)
            except HTTPException as error:
                return JSONResponse(
                    {"detail": error.detail}, status_code=error.status_code,
                    headers={"Cache-Control": "no-store"},
                )
            if access_cookie is not None:
                # Replay a read once with the newly issued, verified product
                # cookie. Writes need a fresh CSRF token from /api/me first.
                response = (
                    RedirectResponse(
                        request.url.path + ("?" + request.url.query if request.url.query else ""),
                        status_code=303,
                    ) if request.method in {"GET", "HEAD"} else
                    JSONResponse({"detail": "Refresh your organization sign-in."}, status_code=401)
                )
                response.raw_headers.append((b"set-cookie", access_cookie))
                response.headers["Cache-Control"] = "no-store"
                return response
        from .settings_api import authentication_policy_committed
        response = await call_next(request)
        if request.url.path == mcp.path and response.status_code < 400:
            try:
                await product_mcp_tokens.require_current(
                    runtime, request.state.mcp_reader, request.state.mcp_token_id,
                )
            except HTTPException as error:
                response = mcp.denied(error.status_code)
        elif (
            runtime.product_identity is not None
            and getattr(request.state, "product_identity_grant", None) is not None
            and response.status_code < 400
            and not getattr(request.state, "settings_self_auth_change", False)
            and not (response.status_code == 200 and authentication_policy_committed(request))
        ):
            try:
                await runtime.product_identity.require_request_current(request)
            except HTTPException as error:
                response = JSONResponse({"detail": error.detail}, status_code=error.status_code)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        origin_url = urlsplit(runtime.settings.public_url or str(request.base_url))
        stream_origin = f"{'wss' if origin_url.scheme == 'https' else 'ws'}://{origin_url.netloc}"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            f"img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self' {stream_origin}; "
            "font-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'; object-src 'none'"
        )
        # Only content-addressed build assets are public/cacheable. HTML,
        # authenticated API data, unversioned files and errors remain no-store.
        immutable = response.status_code in {200, 304} and re.fullmatch(
            r"/assets/[^/]+-[A-Za-z0-9_-]{8,}\.(?:js|css|woff2?|png|svg|jpe?g|webp|ico)", request.url.path,
        )
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "no-store"
        return response

    build = (
        runtime.product.settings.taskonaut_build_sha
        if runtime.product is not None else deployment_release()
    ).strip()
    app.add_middleware(ReadBuildHeader, build=build)

    @app.get("/health", operation_id="getHealth")
    async def health() -> HealthStatus:
        async with runtime.database.sessions() as db:
            await db.execute(select(1))
        return HealthStatus(status="ok", engine="pydantic-ai", durability="temporal")

    @app.get("/api/release", operation_id="getReleaseUpdate")
    async def release_update(_user: User = Depends(actor)) -> ReleaseUpdate:
        snapshot = await release_monitor.snapshot(runtime.settings.build_version)
        return ReleaseUpdate(
            status=snapshot.status,
            current_version=snapshot.current_version,
            latest_version=snapshot.latest_version,
            release_url=snapshot.release_url,
        )

    @app.post("/api/login", operation_id="loginWithPassword")
    async def login(body: Login, request: Request, response: Response) -> LoginResult:
        if runtime.product is not None:
            from .product_auth import password_login
            return LoginResult.model_validate(
                await password_login(runtime, body.username, body.password.get_secret_value(), request, response)
            )
        await runtime.database.limit_login(
            request.client.host if request.client else "unknown", body.username
        )
        async with runtime.database.sessions() as db:
            user = await db.scalar(select(User).where(User.username == body.username))
        valid = (
            user is not None and user.enabled
            and await asyncio.to_thread(check_password, body.password.get_secret_value(), user.password)
        )
        if not valid or user is None:
            raise HTTPException(401, "Username or password is incorrect.")
        token, csrf = runtime.security.issue_session(user.id, user.auth_version)
        response.set_cookie(
            COOKIE, token, httponly=True, samesite="strict",
            secure=runtime.settings.secure_cookies, max_age=7 * 86400,
        )
        return LoginResult(csrf=csrf)

    @app.post("/api/logout", operation_id="logout")
    async def logout(response: Response, user: User = Depends(actor)) -> LogoutResult:
        response.delete_cookie("workspace_session" if runtime.product is not None else COOKIE)
        if runtime.product is not None and runtime.product.settings.cloudflare_access_login:
            return LogoutResult(signed_out=True, logout_url="/cdn-cgi/access/logout")
        return LogoutResult(signed_out=True)

    @app.get("/api/auth/config", operation_id="getAuthConfig")
    async def auth_config() -> AuthConfig:
        product = runtime.product
        if product:
            from app.authentication import current_policy
            policy = await asyncio.to_thread(current_policy, product.store)
        else:
            policy = None
        return AuthConfig(
            mode="existing" if product is not None else "standalone",
            policy_source="product_store" if product else "fixed",
            login_policy=policy.login_policy if policy else "local",
            revision=policy.revision if policy else None,
            password_enabled=bool(
                policy is not None and policy.permits('password')
                and not product.settings.cloudflare_access_login
            ) if product is not None else True,
            oidc_enabled=bool(product and product.settings.oidc_enabled() and policy is not None and policy.permits('oidc')),
            oidc_configured=bool(product and product.settings.oidc_enabled()),
            oidc_display_name=product.settings.oidc_display_name if product else 'Organization',
            access_enabled=bool(product and product.settings.cloudflare_access_login),
            telemetry_enabled=runtime.settings.telemetry_enabled,
        )

    @app.get("/api/me", operation_id="getMe")
    async def me(request: Request, user: User = Depends(actor)) -> Me:
        principal = getattr(request.state, "product_principal", None)
        if principal is not None:
            csrf = principal.csrf_token
        else:
            identity = runtime.security.read_session(request.cookies[COOKIE])
            if identity is None:
                raise HTTPException(401, "Your session expired.")
            csrf = identity["csrf"]
        return Me(
            user=MeUser(
                id=user.id, name=user.display_name, role=user.role,
                individual=principal.individual if principal is not None else True,
            ),
            csrf=csrf,
            preferences=GeneralPreferences.model_validate(general_preferences(user.preferences)),
            product_mode="existing" if runtime.product_identity is not None else "standalone",
        )

    @app.get("/api/sessions", operation_id="listSessions")
    async def sessions(
        archived: bool = False, deleted: bool = False, user: User = Depends(actor),
    ) -> list[SessionListItem]:
        rows = await runtime.database.list_sessions(user, archived=archived, deleted=deleted)
        async with runtime.database.sessions() as db:
            ids = [row.id for row in rows]
            preferences = {
                item.session_id: item for item in await db.scalars(
                    select(SessionPreference).where(SessionPreference.user_id == user.id, SessionPreference.session_id.in_(ids))
                )
            }
            participated = set(await db.scalars(select(Turn.session_id).where(
                Turn.actor_id == user.id, Turn.session_id.in_(ids),
            ).distinct()))
            latest = dict((await db.execute(select(Message.session_id, func.max(Message.id)).where(
                Message.session_id.in_(ids),
            ).group_by(Message.session_id))).all())
            reads = {item.session_id: item for item in await db.scalars(select(SessionRead).where(
                SessionRead.user_id == user.id, SessionRead.session_id.in_(ids),
            ))}
            owners = {row.id: await runtime.database.same_person(db, user, row.owner_id) for row in rows}
        return [SessionListItem.model_validate({
            **session_view(row), "can_manage": owners[row.id],
            "pinned": preferences[row.id].pinned if row.id in preferences else False,
            "folder": preferences[row.id].folder if row.id in preferences else "",
            "participated": row.owner_id != user.id and row.id in participated,
            "unread": bool(reads[row.id].unread or latest.get(row.id, 0) > reads[row.id].message_id)
            if row.id in reads else False,
        }) for row in rows]

    @app.get("/api/sessions/search", operation_id="searchSessions")
    async def search_sessions(
        parent_id: str = Query(...),
        query: str = Query(..., max_length=200),
        limit: int = Query(50, ge=1, le=100),
        cursor: str | None = Query(None, max_length=512),
        user: User = Depends(actor),
    ) -> SessionSearchPage:
        rows, next_cursor = await runtime.database.search_sessions(
            user, parent_id=parent_id, query=query, limit=limit, cursor=cursor,
        )
        return SessionSearchPage(
            sessions=[SessionSearchItem(id=row.id, title=row.title, visibility=row.visibility) for row in rows],
            next_cursor=next_cursor,
        )

    @app.post("/api/sessions", operation_id="createSession")
    async def create_session(body: NewSession, user: User = Depends(actor)) -> SessionSummary:
        folder_name = ""
        async with runtime.database.sessions.begin() as db:
            session = await runtime.database.create_session(user, body, db=db)
            if body.folder_id is not None:
                await lock_sidebar(db, user.id)
                folder = await db.get(SessionFolder, body.folder_id)
                if folder is None or folder.user_id != user.id:
                    raise HTTPException(404, "Folder not found.")
                folder_name = folder.name
                db.add(SessionPreference(user_id=user.id, session_id=session.id, folder=folder_name))
        return SessionSummary.model_validate(session_view(session, folder_name))

    @app.get("/api/sessions/{session_id}", operation_id="getSession")
    async def session(
        session_id: str, request: Request, response: Response, resolve: bool = False, include_activity: bool = True,
        include_messages: bool = False,
        user: User = Depends(actor),
    ) -> SessionDetail:
        reference = None
        if resolve and runtime.product_identity is not None:
            from .product_routes import ProductReadService, Reader
            # actor has just verified the product principal. The read adapter
            # still fences source/native ACLs and canonical continuation aliases.
            reference = (await ProductReadService(runtime).detail(
                Reader(user, request.state.product_principal), session_id, "native",
            ))["session"]
        await runtime.database.prefetch_session_audiences(user, [session_id])
        async with runtime.database.sessions() as db:
            row = await runtime.database.allowed_session(db, session_id, user, metadata_only=True)
            # Only a waiting conversation needs its private checkpoint to render
            # pending questions. Ordinary reads must not transfer megabytes of it.
            if row.status == "waiting":
                # Keep the state and active turn aligned with this checkpoint if
                # execution advanced while the source audience was checked.
                await db.refresh(row, ["status", "active_turn", "conversation"])
        turn_columns = load_only(
            Turn.id, Turn.session_id, Turn.actor_id, Turn.model, Turn.status, Turn.mode,
            Turn.parent_turn, Turn.enqueue_id, Turn.connections, Turn.accepted_at, Turn.usage,
            Turn.error, Turn.created_at, Turn.finished_at, raiseload=True,
        )
        async with runtime.database.sessions() as db:
            turns = list((await db.scalars(select(Turn).where(
                Turn.session_id == session_id
            ).options(turn_columns).order_by(Turn.created_at.desc(), Turn.id.desc()).limit(100))).all())
            if row.active_turn and not any(turn.id == row.active_turn for turn in turns):
                active_turn = await db.get(Turn, row.active_turn, options=[turn_columns])
                if active_turn is not None:
                    turns.append(active_turn)
            guidance = dict((await db.execute(select(Event.turn_id, Event.created_at).where(
                Event.turn_id.in_([turn.id for turn in turns]), Event.kind == "steering_admitted",
            ).order_by(Event.id))).all())
            # Resolve each relationship once for this projection/transaction.
            # A linked Slack author may own many turns; repeating its admission
            # and identity reads per turn adds hundreds of database round trips.
            owners = {owner: await runtime.database.same_person(db, user, owner)
                      for owner in {row.owner_id, *(turn.actor_id for turn in turns)}}
            from .session_visibility import can_change, pending_visibility
            result: dict[str, Any] = {
                "session": {
                    **session_view(row), "can_manage": owners[row.owner_id],
                    "can_change_visibility": await can_change(db, row, user),
                    "pending_visibility": await pending_visibility(db, row.id),
                }, "turns": [
                    {**turn_view(turn), "guidance_at": guidance.get(turn.id),
                     "is_self": owners[turn.actor_id]} for turn in turns
                ],
            }
            from .agent_graph_delivery_result import terminal_delivery_results
            result["terminal_deliveries"] = await terminal_delivery_results(db, runtime.database, user, row)
            if include_messages:
                from .models import MessageSource
                version = (await db.execute(select(
                    func.coalesce(func.max(Message.id), 0), func.count(MessageSource.message_identity),
                    func.coalesce(func.sum(MessageSource.revision), 0),
                ).outerjoin(MessageSource, MessageSource.message_identity == Message.identity).where(
                    Message.session_id == session_id,
                ))).one()
                authors = (await db.execute(select(User.id, User.display_name, User.auth_version).join(
                    Message, Message.author_id == User.id,
                ).where(Message.session_id == session_id).distinct().order_by(User.id))).all()
                identities = [(author.id, author.display_name, author.auth_version,
                               await runtime.database.same_person(db, user, author.id)) for author in authors]
                identity_version = hashlib.sha256(json.dumps(identities).encode()).hexdigest()
                result["transcript_version"] = ":".join(str(part) for part in (*version, identity_version))
            if row.surface == "slack":
                from .slack_delivery_status import status as delivery_status
                result["slack_delivery"] = await delivery_status(runtime.database, db, session_id)
            swarm_member = await runtime.database.swarms.member(db, session_id)
            from .goal_models import Goal
            goal = await db.get(Goal, session_id)
            result["goal"] = runtime.database.goals.view(goal)
            if goal is not None and result["goal"] is not None:
                result["goal"]["elapsed_seconds"] = await runtime.database.goals.elapsed_seconds(db, goal)
                from .progress import progress_secrets
                # Only a visible goal needs admitted credentials for redaction.
                # Keep this private read out of ordinary/cleared-goal chat metadata.
                redaction_turns = await db.scalars(select(Turn).where(
                    Turn.id.in_([turn.id for turn in turns]),
                ).options(load_only(Turn.id, Turn.preparation, raiseload=True)))
                result["goal"] = redact(result["goal"], [*progress_secrets(runtime, source) for source in redaction_turns])
            if swarm_member is not None:
                result["session"]["swarm_id"] = swarm_member.mission_id
            from .delegation_models import DelegatedSession
            delegation = await db.get(DelegatedSession, session_id)
            if delegation is not None:
                try:
                    await runtime.database.allowed_session(db, delegation.parent_session_id, user, metadata_only=True)
                except HTTPException as error:
                    if error.status_code != 404:
                        raise
                else:
                    result["session"]["parent_session_id"] = delegation.parent_session_id
                    from .history_handoff import turn_events
                    from .work_progress import parse_visit_run_id, resolve_visit_provenance
                    parent_events = await turn_events(runtime, delegation.parent_turn_id)
                    spawning = next(
                        (event for event in parent_events if event.tool_call_id == delegation.tool_call_id),
                        None,
                    )
                    visit_ref = parse_visit_run_id(spawning.run_id if spawning else None)
                    if visit_ref is not None:
                        resolved = await resolve_visit_provenance(db, {visit_ref})
                        provenance = resolved.get(visit_ref)
                        if provenance is not None:
                            result["session"]["parent_turn_id"] = provenance["source_turn_id"]
                            result["session"]["parent_step_ordinal"] = provenance["source_step_ordinal"]
                            result["session"]["parent_node_id"] = provenance["source_node_id"]
                            result["session"]["parent_node_name"] = provenance["source_node_name"]
            if reference is not None:
                result["reference"] = reference
            preference = await db.get(SessionPreference, (user.id, session_id))
            result["session"]["pinned"] = bool(preference and preference.pinned)
            result["session"]["folder"] = preference.folder if preference else ""
            read = await db.get(SessionRead, (user.id, session_id))
            result["session"]["unread"] = bool(read and read.unread)
            active_turn = next((turn for turn in turns if turn.id == row.active_turn), None)
            unsettled = list((await db.scalars(select(Effect).where(
                Effect.session_id == session_id, Effect.state == "pending",
                ~failed_action_attempt(),
            ))).all())
            result["has_unsettled_effects"] = bool(unsettled)
            result["effects"] = [{
                "id": effect.id, "turn_id": effect.turn_id, "tool_name": effect.tool_name,
                "arguments": json.loads(runtime.security.unseal(effect.arguments)),
            } for effect in unsettled if await runtime.database.same_person(db, user, effect.actor_id)]
        if row.status == "waiting" and row.conversation and active_turn is not None:
            # Requester-link checks take their own transaction. Do not hold a
            # native connection while awaiting them (including one-slot pools).
            result["can_answer"] = await can_answer(runtime, user, active_turn)
            if result["can_answer"]:
                conversation = ConversationTypeAdapter.validate_json(runtime.security.unseal(row.conversation))
                result["pending"] = TOOL_PAYLOAD.dump_python(conversation.deferred_tool_requests, mode="json")
                result["can_reply_with_text"] = can_reply_with_text(conversation.deferred_tool_requests)
                async with runtime.database.sessions() as db:
                    deadline = await db.scalar(select(Event).where(
                        Event.identity == f"optional-question:{active_turn.id}",
                    ))
                if deadline is not None:
                    result["question_deadline"] = json.loads(runtime.security.unseal(deadline.content))["deadline"]
            elif runtime.product_secrets is not None and user.role == "admin":
                # Organization access assistance does not confer permission to
                # answer another requester's questions or approve their tools.
                requests = await runtime.product_secrets.execution.pending(request.state.product_principal, session_id)
                result["credential_requests"] = [
                    {"request_id": item["request_id"]} for item in requests["requests"]
                ]
        if include_messages:
            result["messages"] = await runtime.database.messages(user, session_id)
            mention_names = [(message['id'], message.get('slack_mentions', {})) for message in result['messages']]
            result['transcript_version'] += ':' + hashlib.sha256(
                json.dumps(mention_names, sort_keys=True).encode(),
            ).hexdigest()
        if include_activity:
            result["activity"] = await read_session_activity(session_id, request, response, user)
        if row.visibility == "shared" and row.owner_id != user.id:
            await runtime.database.session(user, session_id, metadata_only=True)
        return SessionDetail.model_validate(result)

    @app.get("/api/sessions/{session_id}/progress/{turn_id}", operation_id="getTurnProgress")
    async def progress(
        session_id: str, turn_id: str, request: Request,
        include_activity: bool = False, user: User = Depends(actor),
    ) -> TurnWorkProgress:
        from .progress import turn_progress

        await runtime.database.session(user, session_id)
        async with runtime.database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None or turn.session_id != session_id:
                raise HTTPException(404, "Turn not found.")
        result = (
            await work_progress.read(turn, reader=user) if include_activity
            else {"messages": await turn_progress(runtime, turn)}
        )
        fresh = await runtime.database.user(user.id)
        if fresh.auth_version != user.auth_version:
            raise HTTPException(401, "Your session expired.")
        if runtime.product_identity is not None:
            await runtime.product_identity.require_request_current(request)
        await runtime.database.session(user, session_id)
        return TurnWorkProgress.model_validate(result)

    @app.get("/api/sessions/{session_id}/progress/{turn_id}/actions/{action_id}", operation_id="getTurnAction")
    async def action_detail(
        session_id: str, turn_id: str, action_id: str, request: Request, response: Response,
        agent_id: str | None = None, user: User = Depends(actor),
        input_offset: int = Query(0, ge=0), output_offset: int = Query(0, ge=0),
        limit: int = Query(100_000, ge=1, le=100_000),
        revision: str | None = Query(None, pattern="^[a-f0-9]{64}$"),
        capture_id: str | None = Query(None, pattern="^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$"),
    ) -> WorkActionDetail:
        await runtime.database.session(user, session_id)
        async with runtime.database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None or turn.session_id != session_id:
                raise HTTPException(404, "Turn not found.")
        result, source_session = await work_progress.action(
            turn, action_id, agent_id, input_offset, output_offset, limit, revision,
            reader=user, capture_id=capture_id,
        )
        fresh = await runtime.database.user(user.id)
        if fresh.auth_version != user.auth_version:
            raise HTTPException(401, "Your session expired.")
        if runtime.product_identity is not None:
            await runtime.product_identity.require_request_current(request)
        await runtime.database.session(user, session_id)
        if source_session != session_id:
            # action() resolves only generated turns in this parent's assignment,
            # not later private follow-ups in the delegated conversation.
            async with runtime.database.sessions() as db:
                source = await db.get(Session, source_session)
                if source is None or source.deleted:
                    raise HTTPException(404, "Action not found.")
        response.headers["Cache-Control"] = "no-store"
        return WorkActionDetail.model_validate(result)

    @app.get("/api/sessions/{session_id}/turns/{turn_id}/failure", operation_id="getTurnFailureDetails")
    async def turn_failure_details(
        session_id: str, turn_id: str, request: Request, response: Response, user: User = Depends(actor),
    ) -> TurnFailureDetails:
        await runtime.database.session(user, session_id)
        async with runtime.database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None or turn.session_id != session_id or not turn.error:
                raise HTTPException(404, "Failure not found.")
            if not await runtime.database.same_person(db, user, turn.actor_id):
                raise HTTPException(403, "Failure details are visible only to the requester.")
        details = await failure_details(runtime, turn)
        fresh = await runtime.database.user(user.id)
        if fresh.auth_version != user.auth_version:
            raise HTTPException(401, "Your session expired.")
        if runtime.product_identity is not None:
            await runtime.product_identity.require_request_current(request)
        await runtime.database.session(user, session_id)
        response.headers["Cache-Control"] = "no-store"
        return TurnFailureDetails.model_validate(details)

    async def read_session_activity(
        session_id: str, request: Request, response: Response, user: User,
    ) -> SessionActivity:
        from .progress import turn_activity

        current = await runtime.database.session(user, session_id, metadata_only=True)
        async with runtime.database.sessions() as db:
            query = select(Turn).where(Turn.session_id == session_id).options(
                load_only(Turn.id, Turn.model, Turn.status, Turn.usage, Turn.preparation, raiseload=True),
            )
            # A queued message can be newer than the turn producing the live stream.
            if current.active_turn:
                query = query.where(Turn.id == current.active_turn)
            else:
                query = query.order_by(Turn.created_at.desc(), Turn.id.desc())
            turn = await db.scalar(query.limit(1))
        result = await turn_activity(runtime, turn) if turn is not None and turn.status != "running" else []
        fresh = await runtime.database.user(user.id)
        if fresh.auth_version != user.auth_version:
            raise HTTPException(401, "Your session expired.")
        if runtime.product_identity is not None:
            await runtime.product_identity.require_request_current(request)
        await runtime.database.session(user, session_id, metadata_only=True)
        response.headers["Cache-Control"] = "no-store"
        return SessionActivity.model_validate({
            "session_id": session_id, "turn": turn_evidence(turn) if turn else None, "events": result,
        })

    @app.get("/api/sessions/{session_id}/activity", operation_id="getSessionActivity")
    async def session_activity(
        session_id: str, request: Request, response: Response, user: User = Depends(actor),
    ) -> SessionActivity:
        return await read_session_activity(session_id, request, response, user)

    @app.get("/api/sessions/{session_id}/debug-trace")
    async def session_debug_trace(session_id: str, user: User = Depends(actor)):
        return JSONResponse(
            content=await debug_trace(runtime, user, session_id),
            headers={
                "Content-Disposition": f'attachment; filename="taskonaut-trace-{session_id}.json"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/sessions/{session_id}/messages/{message_id}/source")
    async def message_source(session_id: str, message_id: int, user: User = Depends(actor)):
        from .slack_permalink import permalink
        return RedirectResponse(await permalink(runtime, user, session_id, message_id),
                                status_code=302, headers={"Cache-Control": "no-store"})

    @app.post("/api/sessions/{session_id}/slack-delivery/retry", operation_id="retrySlackDelivery")
    async def retry_slack_delivery(session_id: str, user: User = Depends(actor)) -> SlackDeliveryRetry:
        from .slack_delivery_status import retry
        return SlackDeliveryRetry.model_validate(await retry(runtime, user, session_id))

    @app.put("/api/sessions/{session_id}/visibility", operation_id="changeSessionVisibility")
    async def change_visibility(
        session_id: str, body: SessionVisibilityChange, user: User = Depends(actor),
    ) -> SessionUpdateResult:
        from .session_visibility import change
        await change(runtime.database, user, session_id, body)
        return SessionUpdateResult(updated=True)

    @app.patch("/api/sessions/{session_id}", operation_id="updateSession")
    async def edit_session(session_id: str, body: SessionEdit, user: User = Depends(actor)) -> SessionUpdateResult:
        async with runtime.database.sessions.begin() as db:
            if body.archived is True:
                # Keep the same source/user/session lock order as goal admission.
                # Archive and goal suspension commit together before dispatch can claim work.
                await runtime.database.goals.lock(db, user, session_id)
            await lock_sidebar(db, user.id)
            row = await runtime.database.allowed_session(db, session_id, user)
            if body.title is not None or body.archived is not None:
                if not await runtime.database.same_person(db, user, row.owner_id):
                    raise HTTPException(403, "Only the owner can change this conversation.")
                if body.title is not None:
                    row.title = body.title
                if body.archived is not None:
                    row.archived = body.archived
                    if body.archived:
                        from .goal_models import Goal
                        goal = await db.get(Goal, session_id)
                        if goal is not None and goal.status == "active":
                            await runtime.database.goals.pause_continuation(
                                db, goal, "The conversation was archived. Unarchive it before resuming the goal.",
                            )
                row.updated_at = now()
            if body.pinned is not None or body.folder is not None:
                pref = await db.get(SessionPreference, (user.id, session_id))
                if pref is None:
                    pref = SessionPreference(user_id=user.id, session_id=session_id)
                    db.add(pref)
                if body.pinned is not None:
                    pref.pinned = body.pinned
                if body.folder is not None:
                    if body.folder and not any(item.name == body.folder for item in await folders_for(db, user.id)):
                        raise HTTPException(404, "Folder not found.")
                    pref.folder = body.folder
            if body.unread is not None:
                read = await db.get(SessionRead, (user.id, session_id))
                if read is None:
                    read = SessionRead(user_id=user.id, session_id=session_id, message_id=0)
                    db.add(read)
                read.unread = body.unread
                if not body.unread:
                    read.message_id = await db.scalar(select(func.max(Message.id)).where(Message.session_id == session_id)) or 0
        return SessionUpdateResult(updated=True)

    @app.delete("/api/sessions/{session_id}", operation_id="deleteSession")
    async def delete_session(session_id: str, user: User = Depends(actor)) -> SessionDeleteResult:
        await runtime.database.delete_session(user, session_id)
        return SessionDeleteResult(deleted=True)

    @app.post("/api/sessions/{session_id}/restore", operation_id="restoreSession")
    async def restore_session(session_id: str, user: User = Depends(actor)) -> SessionRestoreResult:
        await runtime.database.restore_session(user, session_id)
        return SessionRestoreResult(restored=True)

    @app.get("/api/sessions/{session_id}/messages", operation_id="listSessionMessages")
    async def messages(session_id: str, after: int = 0, user: User = Depends(actor)) -> list[SessionMessage]:
        return SESSION_MESSAGES.validate_python(await runtime.database.messages(user, session_id, after=after))

    async def cancel_stopped_workflow(workflow_id: str) -> None:
        # Stop intent has committed. The dispatcher keeps ownership until
        # cancellation/terminal state is acknowledged, including lost RPCs.
        await cancel_stopped(runtime, workflow_id)

    def reviewed_message(body: NewMessage) -> NewMessage:
        from .skill_invocations import has_invocations

        if (body.delivery_intent is None or body.reply_to is not None or body.engineering_contract is not None
                or not body.prompt.strip() or has_invocations(body.prompt) or body.prompt.lstrip().startswith("/")
                or (body.parameters or {}).get("reviewed_delivery") is not True):
            raise HTTPException(422, "Use a plain objective for reviewed delivery.")
        return body.model_copy(update={"prompt": f"/goal --budget none {body.prompt}"})

    @app.post("/api/sessions/{session_id}/delivery-receipt", operation_id="checkDeliveryReceipt")
    async def delivery_receipt(session_id: str, body: NewMessage, user: User = Depends(actor)) -> bool:
        return await runtime.database.goals.confirmed_delivery(user, session_id, reviewed_message(body))

    @app.post("/api/sessions/{session_id}/messages", status_code=202, operation_id="createSessionMessage")
    async def send(
        session_id: str, body: NewMessage, request: Request, user: User = Depends(actor),
    ) -> GoalStartedResult | TurnView | GoalCommandResult:
        from .goals import is_goal_command
        from .skill_invocations import has_invocations
        if body.delivery_intent is not None:
            body = reviewed_message(body)
        if body.reply_to is None and is_goal_command(body.prompt):
            result = await runtime.database.goals.command(user, session_id, body, chat_launch=True)
            async with runtime.database.sessions() as db:
                stopped_workflow = await db.scalar(select(Turn.workflow_id).join(
                    Session, Session.active_turn == Turn.id,
                ).where(Session.id == session_id, Turn.status == "stopped"))
            if stopped_workflow:
                await cancel_stopped_workflow(stopped_workflow)
            if result.get("goal") is not None:
                from .progress import progress_secrets
                async with runtime.database.sessions() as db:
                    sources = list(await db.scalars(select(Turn).where(Turn.session_id == session_id)))
                result["goal"] = redact(result["goal"], [*progress_secrets(runtime, source) for source in sources])
            return (GoalStartedResult if "id" in result else GoalCommandResult).model_validate(result)
        if body.reply_to is not None:
            async with runtime.database.sessions() as db:
                await runtime.database.allowed_session(db, session_id, user)
                pending = await db.get(Turn, body.reply_to)
                if pending is None or pending.session_id != session_id:
                    raise HTTPException(409, "That question is no longer available.")
            user = await answer_actor(runtime, user, pending)
        elif has_invocations(body.prompt):
            async with runtime.database.sessions() as db:
                session = await runtime.database.allowed_session(db, session_id, user)
            body = body.model_copy(update={"prompt": await runtime.skill_invocations.normalize(body.prompt, user, session)})
        return TurnView.model_validate(turn_view(await runtime.database.submit(
            user, session_id, body, received_at=request.state.taskonaut_received_at, chat_launch=True,
        )))

    @app.patch("/api/turns/{turn_id}", operation_id="updateQueuedTurn")
    async def edit_queued(turn_id: str, body: QueuedEdit, user: User = Depends(actor)) -> QueuedTurnUpdateResult:
        async with runtime.database.sessions.begin() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None or not await runtime.database.same_person(db, user, turn.actor_id):
                raise HTTPException(404, "Message not found.")
            session = await runtime.database.allowed_session(db, turn.session_id, user)
            # Slack updates and dispatch use the same session lock.
            await db.execute(update(Session).where(Session.id == turn.session_id).values(revision=Session.revision + 1))
            await db.refresh(turn)
            await runtime.database.swarms.editable_input(db, turn)
            prompt = await runtime.skill_invocations.normalize(body.prompt, user, session)
            from .message_sources import MessageSources
            from .models import MessageSource
            message = await db.scalar(select(Message).where(Message.identity == f"user:{turn.id}"))
            execution_prompt = prompt
            if message is None:
                raise HTTPException(409, "The original input is unavailable. Send a correction instead.")
            sources = await MessageSources.load(db, [message])
            source = sources.saved.get(message.identity)
            original, provenance = sources.project(runtime.database, message)
            if provenance and provenance.get("legacy_review_required"):
                raise HTTPException(409, "Review this older message in Slack and send a correction instead.")
            if original != body.expected_prompt:
                raise HTTPException(409, "The message changed. Review it before saving again.")
            if source is None:
                provenance = provenance or {"kind": "web"}
                source = MessageSource(message_identity=message.identity, kind=provenance.get("kind", "web"), revision=0)
                db.add(source)
            frozen = runtime.security.unseal(turn.prompt).decode()
            if not frozen.startswith(original):
                raise HTTPException(409, "The original input is unavailable. Send a correction instead.")
            execution_prompt += frozen[len(original):]
            if provenance is None:
                raise HTTPException(409, "The original input is unavailable. Send a correction instead.")
            provenance["edited_in"] = "web"
            source.data = runtime.security.seal(provenance)
            source.revision += 1
            source.mirror = True
            changed = await db.scalar(update(Turn).where(
                Turn.id == turn.id, Turn.status == "queued"
            ).values(prompt=runtime.security.seal(execution_prompt)).returning(Turn.id))
            if changed is None:
                raise HTTPException(409, "The message was already admitted. Send a correction instead.")
            await db.execute(update(Message).where(
                Message.turn_id == turn.id, Message.role == "user"
            ).values(content=runtime.security.seal(prompt)))
        return QueuedTurnUpdateResult(updated=True)

    @app.post("/api/turns/{turn_id}/steer", status_code=202, operation_id="steerQueuedTurn")
    async def steer_queued(turn_id: str, user: User = Depends(actor)) -> TurnView:
        async with runtime.database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None or not await runtime.database.same_person(db, user, turn.actor_id):
                raise HTTPException(404, "Message not found.")
        original = await answer_actor(runtime, user, turn)
        return TurnView.model_validate(turn_view(await runtime.database.steer_queued(original, turn_id)))

    @app.delete("/api/turns/{turn_id}", operation_id="cancelQueuedTurn")
    async def cancel_queued(turn_id: str, user: User = Depends(actor)) -> QueuedTurnCancelResult:
        async with runtime.database.sessions.begin() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None or not await runtime.database.same_person(db, user, turn.actor_id):
                raise HTTPException(404, "Message not found.")
            await runtime.database.allowed_session(db, turn.session_id, user)
            await runtime.database.swarms.editable_input(db, turn)
            changed = await db.scalar(update(Turn).where(
                Turn.id == turn.id, Turn.status == "queued"
            ).values(status="stopped", finished_at=now()).returning(Turn.id))
            if changed is None:
                raise HTTPException(409, "The message was already admitted. Stop the active turn instead.")
            await runtime.database.graphs.settle_cancelled_queued(db, [changed])
        return QueuedTurnCancelResult(cancelled=True)

    @app.post("/api/sessions/{session_id}/stop", status_code=202, operation_id="stopSession")
    async def stop(session_id: str, user: User = Depends(actor)) -> SessionStopResult:
        workflow_id = await runtime.database.stop(user, session_id)
        if workflow_id:
            await cancel_stopped_workflow(workflow_id)
        return SessionStopResult(status="stopping")

    @app.post("/api/sessions/{session_id}/answers", status_code=202, operation_id="createSessionAnswer")
    async def answer(
        session_id: str, body: ApprovalReply, request: Request, user: User = Depends(actor),
    ) -> TurnView:
        async with runtime.database.sessions() as db:
            await runtime.database.allowed_session(db, session_id, user)
            turn = await db.get(Turn, body.turn_id)
            if not turn or turn.session_id != session_id or not turn.conversation:
                raise HTTPException(409, "This conversation is not waiting for an answer.")
            conversation = ConversationTypeAdapter.validate_json(runtime.security.unseal(turn.conversation))
            pending = conversation.deferred_tool_requests
            if pending is None:
                raise HTTPException(409, "There are no pending requests.")
        resumed_actor = await answer_actor(runtime, user, turn)
        async with runtime.database.sessions() as db:
            calls, approvals = {}, {}
            if runtime.product_secrets is not None:
                from .product_slack_controls import stored_replies
                calls, approvals = await stored_replies(runtime, db, turn)
                calls.update(await runtime.product_secrets.execution.resolved_calls(db, turn, resumed_actor))
            questions = {call.tool_call_id: call for call in pending.calls}
            if body.browser_logins:
                from .browser_login import TOOL_NAME, login_result
                for identity, outcome in body.browser_logins.items():
                    call = questions.get(identity)
                    if call is None or call.tool_name != TOOL_NAME:
                        raise HTTPException(422, "Unknown browser sign-in request.")
                    calls[identity] = await login_result(
                        db, session_id, (pending.metadata or {}).get(identity) or {}, outcome,
                    )
            calls.update(question_answers(questions, body.answers))
            try:
                results = pending.build_results(approvals={**approvals, **body.approvals}, calls=calls)
                if pending.remaining(results) is not None:
                    raise ValueError("Deferred requests are incomplete.")
            except (ValueError, KeyError) as error:
                raise HTTPException(422, "Complete every current question, approval, and secure access request.") from error
        resumed = await runtime.database.resume(
            resumed_actor, session_id, turn.id, body.request_key,
            DEFERRED_RESULTS.dump_python(results, mode="json"),
            received_at=request.state.taskonaut_received_at,
        )
        return TurnView.model_validate(turn_view(resumed))

    async def _repo_knowledge_scope(
        user: User, session_id: str, connection_id: str,
    ) -> tuple[RunScope, RepoKnowledgeStore, RepoKnowledgeSource]:
        if runtime.product_connections is None:
            raise HTTPException(403, "Repository knowledge requires configured product connections.")
        async with runtime.database.sessions() as db:
            session = await runtime.database.allowed_session(db, session_id, user)
            execution_context = await runtime.database.execution_context(db, session)
            grants = await runtime.database.resolve_grants(
                db,
                user.id,
                [connection_id],
                shared_session=execution_context.visibility == "shared",
                surface=execution_context.surface,
            )
        scope = RunScope(
            session_id=session_id,
            turn_id="repo-knowledge",
            actor_id=user.id,
            model=runtime.settings.default_model,
            visibility=execution_context.visibility,
            surface=execution_context.surface,
            execution_context=execution_context,
            grants=tuple(grants),
        )
        store = RepoKnowledgeStore(runtime.objects, database=runtime.database)
        resolver = make_repo_access_resolver(runtime.product_connections)
        source = RepoKnowledgeSource(store, resolver)
        return scope, store, source

    @app.post(
        "/api/sessions/{session_id}/questions/answers",
        status_code=202,
        operation_id="answerSessionQuestions",
    )
    async def answer_questions_route(
        session_id: str, body: AnswerQuestionsInput, request: Request, user: User = Depends(actor),
    ) -> TurnView:
        resumed = await answer_session_questions(
            runtime, user, session_id, body, received_at=request.state.taskonaut_received_at,
        )
        return TurnView.model_validate(turn_view(resumed))

    @app.post("/api/sessions/start-run", status_code=202, operation_id="startSessionRun")
    async def start_session_run_route(
        body: StartSessionRunInput, user: User = Depends(actor),
    ) -> StartSessionRunReceipt:
        return await start_session_run(runtime, user, body)

    @app.get("/api/product/repo-knowledge", operation_id="getRepoKnowledge")
    async def get_repo_knowledge(
        session_id: str = Query(min_length=1, max_length=200),
        connection_id: str = Query(min_length=1, max_length=200),
        repo_key: str = Query(min_length=1, max_length=300),
        user: User = Depends(actor),
    ) -> RepoKnowledgeProfile | None:
        scope, _store, source = await _repo_knowledge_scope(user, session_id, connection_id)
        try:
            return await source.read_for_actor(scope, repo_key)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error

    @app.put("/api/product/repo-knowledge", operation_id="upsertRepoKnowledge")
    async def upsert_repo_knowledge(
        body: RepoKnowledgeUpsertRequest, user: User = Depends(actor),
    ) -> RepoKnowledgeProfile:
        scope, store, source = await _repo_knowledge_scope(user, body.session_id, body.connection_id)
        authorized = await source._authorized_repos(scope)
        if body.profile.repo_key not in authorized:
            raise HTTPException(403, "Repository knowledge access denied: grant missing or revoked.")
        tenant_scope = _default_tenant_scope(scope)
        await store.save(tenant_scope, body.profile)
        return body.profile

    @app.get(
        "/api/sessions/{session_id}/events", operation_id="streamSessionEvents", response_class=EventStream,
        responses={200: {"model": LiveEvent, "description": "Server-sent events; each data frame is one LiveEvent."}},
    )
    async def events(
        request: Request, session_id: str, turn_id: str, offset: int = 0,
        user: User = Depends(actor),
    ):
        await runtime.database.session(user, session_id)
        async with runtime.database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None or turn.session_id != session_id:
                raise HTTPException(404, "Turn not found.")
        client = await runtime.connect()
        try:
            cursor = max(offset, int(request.headers.get("last-event-id", "-1")) + 1, 0)
        except ValueError:
            raise HTTPException(422, "Invalid event cursor.") from None
        secret_values = list(gateway_secret_values(runtime.settings))
        if turn.preparation:
            preparation = json.loads(runtime.security.unseal(turn.preparation))
            for grant in preparation["scope"]["grants"]:
                if grant.get("credential") and not grant.get("policy", {}).get("product"):
                    secret_values.append(runtime.security.unseal(grant["credential"]).decode())

        async def stream():
            yield "event: connected\ndata: {}\n\n"
            try:
                handle = client.get_workflow_handle(turn.workflow_id)
                async for entry in event_hub.subscribe(
                    (turn.workflow_id, PUBLIC_TOPIC),
                    cursor,
                    lambda start: runtime.durability.stream_agent_events(
                        client, handle, from_offset=start, topic=PUBLIC_TOPIC,
                    ),
                    is_finished=lambda event: (
                        isinstance(event, AgentRunResultEvent) and is_turn_run(event.result.run_id, turn.id)
                    ),
                    transform=public_event,
                ):
                    if await request.is_disconnected():
                        return
                    if entry == "refresh":
                        yield 'event: refresh\ndata: {}\n\n'
                        break
                    event_offset, item = entry
                    yield f"id: {event_offset}\ndata: " + json.dumps(
                        redact(item, secret_values), ensure_ascii=False, default=str
                    ) + "\n\n"
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("The live stream ended; the client can refresh saved state.", exc_info=True)
                # A completed workflow no longer serves Workflow Streams. Saved app state wins.
                yield 'event: refresh\ndata: {}\n\n'
            yield 'event: finished\ndata: {}\n\n'

        async def authorize_viewer():
            from .stream_authority import authorize_stream_viewer
            await authorize_stream_viewer(
                runtime.database, runtime.product_identity, request, user, session_id,
            )

        return StreamingResponse(
            authorized_events(
                stream(), authorize_viewer, request.is_disconnected,
                reconnect=getattr(request.state, "taskonaut_reconnect", None),
            ),
            media_type="text/event-stream",
        )

    @app.get("/api/connections", operation_id="listConnections")
    async def connections(
        user: User = Depends(actor), session_id: str | None = None, shared: bool = False,
        read_only: bool = False, agent_catalog: bool = False,
    ) -> list[ConnectionView]:
        surface = "web"
        if agent_catalog:
            from .settings_api import admin

            admin(user)
            if session_id is not None or not shared or read_only:
                raise HTTPException(422, "Agent authoring requires the shared connection catalog.")
        if session_id is not None:
            await runtime.database.prefetch_session_audiences(user, [session_id])
            async with runtime.database.sessions() as db:
                session = await runtime.database.allowed_session(db, session_id, user)
                context = await runtime.database.execution_context(db, session)
                shared, surface = context.visibility == "shared", context.surface
        if runtime.product_connections is not None:
            return [ConnectionView.model_validate(item) for item in await runtime.product_connections.catalog(
                user.id, shared_session=shared, surface=surface, read_only=read_only, agent_catalog=agent_catalog,
            )]
        async with runtime.database.sessions() as db:
            rows = await db.scalars(select(Connection).where(
                (Connection.owner_id == user.id) | Connection.shared.is_(True)
            ))
            return [ConnectionView.model_validate(connection_view(row)) for row in rows
                    if (not shared or row.shared) and (not read_only or row.read_only)]

    @app.post("/api/connections", operation_id="createConnection")
    async def create_connection(body: ConnectionInput, user: User = Depends(actor)) -> ConnectionView:
        if runtime.product_connections is not None:
            raise HTTPException(409, "Manage the existing product accounts in Connections.")
        if body.shared and user.role != "admin":
            raise HTTPException(403, "Only administrators can publish a shared connection.")
        if not body.credential.get_secret_value():
            raise HTTPException(422, "Provide a credential.")
        async with runtime.database.sessions.begin() as db:
            row = Connection(
                id=new_id(), owner_id=user.id, kind=body.kind, name=body.name,
                credential=runtime.security.seal(body.credential.get_secret_value()),
                shared=body.shared, read_only=body.read_only, enabled=body.enabled,
                policy=body.policy.model_dump_json(),
            )
            db.add(row)
        return ConnectionView.model_validate(connection_view(row))

    @app.put("/api/connections/{connection_id}", operation_id="updateConnection")
    async def edit_connection(
        connection_id: str, body: ConnectionInput, user: User = Depends(actor),
    ) -> ConnectionView:
        if runtime.product_connections is not None:
            raise HTTPException(409, "Manage the existing product accounts in Connections.")
        async with runtime.database.sessions.begin() as db:
            # Standalone management addresses the stable instance, never the
            # rotating execution grant, and fences the row it is about to change.
            row = await db.scalar(select(Connection).where(
                Connection.instance_id == connection_id,
            ).with_for_update())
            if row is None or row.owner_id != user.id:
                raise HTTPException(404, "Connection not found.")
            if body.kind != row.kind:
                raise HTTPException(422, "Create a new connection to change its service.")
            if (row.shared or body.shared) and user.role != "admin":
                raise HTTPException(403, "Only administrators can change a shared connection.")
            credential = body.credential.get_secret_value()
            policy_changed = ConnectionPolicy.model_validate_json(row.policy) != body.policy
            if (credential or policy_changed
                    or (row.enabled, row.shared, row.read_only) != (body.enabled, body.shared, body.read_only)):
                # Replacing authority retires the admitted execution grant in the
                # same write: the instance stays addressable, the old id does not.
                row.id, row.revision = new_id(), row.revision + 1
            row.name, row.enabled = body.name, body.enabled
            row.shared, row.read_only = body.shared, body.read_only
            if credential:
                row.credential = runtime.security.seal(credential)
            if policy_changed:
                row.policy = body.policy.model_dump_json()
        return ConnectionView.model_validate(connection_view(row))

    @app.get("/api/sessions/{session_id}/files", operation_id="listSessionFiles")
    async def files(session_id: str, user: User = Depends(actor)) -> list[SessionFile]:
        from .artifacts import SOURCE_CAPTURE_PREFIX
        async with runtime.database.sessions() as db:
            await runtime.database.allowed_session(db, session_id, user)
            rows = await db.scalars(select(Artifact).where(
                Artifact.session_id == session_id, ~Artifact.name.startswith(SOURCE_CAPTURE_PREFIX),
            ))
            return [SessionFile(
                id=row.id, name=row.name, media_type=row.media_type,
                size=row.size, created_at=row.created_at,
            ) for row in rows]

    @app.get("/api/sessions/{session_id}/plan", operation_id="getSessionPlan")
    async def plan(session_id: str, user: User = Depends(actor)) -> list[PlanStep]:
        await runtime.database.session(user, session_id)
        return [
            PlanStep.model_validate(item.model_dump(mode="json"))
            for item in await runtime.stores.plan(session_id).get_items()
        ]

    @app.get("/api/sessions/{session_id}/effects", operation_id="listSessionEffects")
    async def effects(session_id: str, user: User = Depends(actor)) -> list[PendingEffect]:
        async with runtime.database.sessions() as db:
            await runtime.database.allowed_session(db, session_id, user)
            rows = await db.scalars(select(Effect).where(
                Effect.session_id == session_id,
                Effect.state == "pending",
                ~failed_action_attempt(),
            ).order_by(Effect.created_at))
            return [PendingEffect(
                id=row.id, turn_id=row.turn_id, tool_name=row.tool_name,
                arguments=json.loads(runtime.security.unseal(row.arguments)),
                created_at=row.created_at,
            ) for row in rows if await runtime.database.same_person(db, user, row.actor_id)]

    @app.post("/api/effects/{effect_id}/reconcile", operation_id="reconcileEffect")
    async def reconcile_connector_effect(effect_id: str, user: User = Depends(actor)) -> EffectReconcileResult:
        if runtime.product_connections is None:
            raise HTTPException(503, "Canonical product connections are unavailable.")
        try:
            return await reconcile_effect(runtime.database, runtime.product_connections, user, effect_id)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ToolFailed as error:
            raise HTTPException(409, str(error)) from error

    @app.post("/api/effects/{effect_id}/resolve", operation_id="resolveEffect")
    async def resolve_effect(
        effect_id: str, body: EffectResolution, user: User = Depends(actor),
    ) -> EffectResolveResult:
        async with runtime.database.sessions() as db:
            session_id = await db.scalar(select(Effect.session_id).where(Effect.id == effect_id))
        if session_id is not None:
            await runtime.database.prefetch_session_audiences(user, [session_id])
        async with runtime.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            if row is None or not await runtime.database.same_person(db, user, row.actor_id):
                raise HTTPException(404, "Action not found.")
            session = await runtime.database.allowed_session(db, row.session_id, user)
            if session.active_turn:
                raise HTTPException(409, "Stop or finish the active task before reconciling its actions.")
            if row.state != "pending":
                raise HTTPException(409, "This action already has a recorded outcome.")
            resolution = json.loads(runtime.security.unseal(row.resolution)) if row.resolution else {}
            if not isinstance(resolution, dict):
                raise HTTPException(409, "The retained action evidence is invalid.")
            if retired_piping_launch_unknown(resolution):
                raise HTTPException(
                    409,
                    "A retired Piping launch requires provider evidence. Do not clear an unknown launch by hand.",
                )
            resolution.setdefault("manual", []).append({
                "reviewer": user.id, "outcome": body.outcome, "evidence": body.evidence, "recorded_at": now(),
            })
            matched = await db.scalar(update(Effect).where(
                Effect.id == row.id, Effect.state == "pending", Effect.resolution == row.resolution,
            ).values(state=f"reviewed_{body.outcome}", resolution=runtime.security.seal(resolution),
                     settled_at=now()).returning(Effect.id))
            if matched is None:
                raise HTTPException(409, "The action evidence changed concurrently. Review its retained evidence again.")
            db.add(Message(
                session_id=row.session_id, turn_id=row.turn_id, author_id=user.id,
                role="user", identity=f"effect-resolution:{row.id}",
                content=runtime.security.seal(
                    f"Action reconciliation by the requester: {row.tool_name} was "
                    f"{body.outcome.replace('_', ' ')}. Evidence: {body.evidence}"
                ),
            ))
            # Rebuild from the public conversation so the next run sees this evidence.
            session.last_grants = None
        return EffectResolveResult(recorded=True)

    @app.get("/api/files/{artifact_id}")
    async def download(artifact_id: str, request: Request, user: User = Depends(actor)):
        materialized = await runtime.artifact_materialization.materialize(user, artifact_id)
        row, content = materialized.artifact, materialized.content
        if runtime.product_identity is not None:
            await runtime.product_identity.require_request_current(request)
        return Response(
            content, media_type="application/octet-stream",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(Path(row.name).name)}", "Cache-Control": "no-store"},
        )

    if STATIC.is_dir():
        app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

    # A configured installation renders the white-label document once from the
    # shipped bundle; runtime admin updates persist in shared encrypted storage.
    branding_store = WorkspaceBrandingStore(runtime.objects, runtime.settings.branding)
    shell = BrandingShell(runtime.settings.branding) if runtime.settings.branding else None
    if shell is not None and (STATIC / "index.html").is_file():
        shell.html(STATIC / "index.html")

    def branding_response(payload: WorkspaceBrandingPayload, customized: bool) -> WorkspaceBrandingView:
        defaults = branding_store.defaults()
        return WorkspaceBrandingView(
            name=payload.name,
            monogram=payload.monogram,
            accent=payload.accent,
            logo_data_url=payload.logo_data_url,
            favicon_data_url=payload.favicon_data_url,
            customized=customized,
            defaults=WorkspaceBrandingValues(
                name=defaults.name,
                monogram=defaults.monogram,
                accent=defaults.accent,
                logo_data_url=defaults.logo_data_url,
                favicon_data_url=defaults.favicon_data_url,
            ),
        )

    @app.get("/api/branding", operation_id="getBranding")
    async def get_branding() -> WorkspaceBrandingView:
        payload, customized = await branding_store.current()
        return branding_response(payload, customized)

    @app.put("/api/settings/branding", operation_id="updateSettingsBranding")
    async def update_settings_branding(
        body: WorkspaceBrandingPayload, user: User = Depends(actor),
    ) -> WorkspaceBrandingView:
        if user.role != "admin":
            raise HTTPException(403, "Only administrators can change workspace branding.")
        payload, customized = await branding_store.save(body)
        return branding_response(payload, customized)

    @app.delete("/api/settings/branding", operation_id="resetSettingsBranding")
    async def reset_settings_branding(user: User = Depends(actor)) -> WorkspaceBrandingView:
        if user.role != "admin":
            raise HTTPException(403, "Only administrators can reset workspace branding.")
        payload, customized = await branding_store.reset()
        return branding_response(payload, customized)

    @app.get("/{path:path}")
    async def frontend(path: str):
        if path == "api" or path.startswith("api/"):
            raise HTTPException(404, "Not Found")
        index = STATIC / "index.html"
        if not index.is_file():
            raise HTTPException(503, "Build the web application with npm run build in native/web.")
        payload, customized = await branding_store.current()
        if customized:
            return HTMLResponse(
                render_workspace_document(index.read_text(encoding="utf-8"), payload),
                headers={"Cache-Control": "no-store"},
            )
        if shell is None:
            return FileResponse(index)
        return HTMLResponse(shell.html(index))

    return app
