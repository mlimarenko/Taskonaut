"""Async application persistence; no model/tool loop or competing run recovery."""

import asyncio
import hashlib
import json
import re
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic_ai import Conversation, ConversationTypeAdapter
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from sqlalchemy import and_, delete, event, func, inspect, or_, select, text, update
from sqlalchemy import insert as sql_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer, load_only
from sqlalchemy.sql import ColumnElement

from .acceptance_review import (
    ACCEPTANCE_REVIEW_SELECTION_KIND,
    AcceptanceReviewSelection,
    authorize_acceptance_review_selection,
    selection_event_identity,
)
from .answer_settlement import AnswerSettlement
from .contracts import (
    PREPARED_TURN,
    WORKSPACE_REF,
    ExecutionContext,
    Grant,
    GuidanceChanged,
    InputImage,
    NewMessage,
    NewSession,
    PreparedTurn,
    RunScope,
    SteeringInput,
)
from .delegation_authority import DelegatedAuthority, saved_authority, session_context
from .delegation_models import DelegatedSession, DelegatedTurn
from .dispatch_wakeups import notify_dispatch
from .failed_action_attempts import settle_failed_action_attempts
from .goal_models import Goal
from .goals import Goals
from .goals import dispatchable as goal_dispatchable
from .model_catalog import ModelSelection
from .models import (
    STOPPABLE_TURN_STATES,
    Base,
    ComputerOperation,
    Connection,
    Effect,
    Event,
    LoginAttempt,
    Message,
    ProductTurnAuthority,
    Session,
    SessionFolder,
    SessionPreference,
    Turn,
    TurnImage,
    Upload,
    User,
    new_id,
    now,
)
from .postgres import create_engine
from .product_automation_models import ProductAutomationTurn
from .product_identity import ProductGrant, ProductIdentityAdapter
from .product_machine import MachineOutputDenied, live_sessions
from .security import Security, password_hash, valid_initial_administrator
from .settings import Settings
from .swarm_models import SwarmMember
from .swarm_service import SwarmService, dispatchable
from .target_claims import TargetClaims

if TYPE_CHECKING:
    from .agent_graph_contracts import GraphAuthorityPolicy, GraphNode, LaunchParameters
    from .artifact_materialization import ArtifactMaterialization
    from .connections import GraphConnectorCall
    from .product_connections import ProductConnections
    from .product_drain import ProductDrainService
    from .product_inference import ProductInferenceService


BEGIN_IMMEDIATE = "BEGIN IMMEDIATE"

def grant_fingerprint(grants: list[Grant]) -> str:
    return hashlib.sha256(json.dumps(
        sorted((grant.id, grant.revision) for grant in grants)
    ).encode()).hexdigest()


# Read projections and authorization do not need the agent's private checkpoint.
# Fail explicitly if a caller accidentally tries to use an omitted field.
SESSION_METADATA = (defer(Session.conversation, raiseload=True), defer(Session.snapshot, raiseload=True))


async def actor_fence(
    db: AsyncSession, user_id: str, *, auth_version: int, role: str | None = None,
) -> bool:
    """Fence admission or mutation against a concurrent authority write.

    PostgreSQL FOR SHARE conflicts with the UPDATE lock taken by role, enabled
    and auth_version changes, so a revocation cannot commit before the caller's
    transaction. Peers that only fence the same account share the lock. SQLite
    ignores row locks, so BEGIN IMMEDIATE holds its single writer lock until
    commit. Callers must not update the user row after taking this shared fence.
    """
    query = select(User.id).where(
        User.id == user_id, User.enabled.is_(True), User.auth_version == auth_version,
    )
    if role is not None:
        query = query.where(User.role == role)
    if db.get_bind().dialect.name == "sqlite":
        connection = await db.connection()
        raw = await connection.get_raw_connection()
        if not raw.driver_connection.in_transaction:
            await connection.exec_driver_sql(BEGIN_IMMEDIATE)
        return await db.scalar(query) is not None
    return await db.scalar(query.with_for_update(read=True)) is not None


def conversation_entry(*, direct_read: bool = False) -> ColumnElement[bool]:
    """Keep delivery and review reachable by direct links, but out of conversation lists."""
    from .acceptance_models import AcceptanceDispatch
    from .agent_graph_delivery_return import CHILD as DELIVERY_CHILD
    from .agent_graph_evidence_session import EVENT_KIND as EVIDENCE_VISIT

    # An isolated evidence visit has no chat transcript, even for its owner.
    kinds = (EVIDENCE_VISIT,) if direct_read else (EVIDENCE_VISIT, DELIVERY_CHILD)
    conversation = ~select(Event.id).where(Event.session_id == Session.id, Event.kind.in_(kinds)).exists()
    if direct_read:
        return conversation
    review = select(AcceptanceDispatch.submission_id).where(AcceptanceDispatch.reviewer_session_id == Session.id)
    return and_(conversation, ~review.exists())


def _session_list_query(actor: User, *, archived: bool = False, deleted: bool = False):
    query = select(Session).where(
        Session.deleted.is_(deleted),
        conversation_entry(),
        or_(Session.owner_id == actor.id, Session.visibility == "shared"),
    )
    if not deleted:
        query = query.where(
            Session.archived.is_(archived),
            ~select(SwarmMember.session_id).where(
                SwarmMember.session_id == Session.id, SwarmMember.position > 0,
            ).exists(),
        )
    return query


@dataclass(frozen=True)
class CancelledRun:
    """Turns stopped by one run-scoped cancel and the workflows to fence."""

    turn_ids: tuple[str, ...]
    workflow_ids: tuple[str, ...]


def activity_workflow_id() -> str | None:
    """The current Temporal activity's workflow, or None outside an activity."""
    from temporalio import activity

    try:
        return activity.info().workflow_id
    except RuntimeError:
        return None


class Database:
    def __init__(self, settings: Settings, security: Security):
        self.settings = settings
        from .telemetry import tracer
        self.tracer = tracer()
        self.security = security
        self.performance_tasks: set[asyncio.Task[None]] = set()
        from .performance import DispatchRecorder
        self.dispatch_timings = DispatchRecorder(self)
        self.product_identity: ProductIdentityAdapter | None = None
        self.artifact_materialization: ArtifactMaterialization | None = None
        self.slack_access: Any = None
        self.slack_prefetch: Any = None
        self.slack_mentions: Any = None
        self.product_connections: ProductConnections | None = None
        self.product_drain: ProductDrainService | None = None
        self.product_inference: ProductInferenceService | None = None
        self.product_mode = getattr(settings, "product_mode", "standalone")
        self.execution_schema = getattr(settings, "database_schema", None)
        self.native_schema_mode = getattr(settings, "native_schema_mode", "auto")
        if self.execution_schema and not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", self.execution_schema):
            raise ValueError("Invalid native database schema.")
        if self.native_schema_mode not in {"auto", "bootstrap", "verify"}:
            raise ValueError("Unsupported native schema mode.")
        if self.product_mode == "existing" and (
            not settings.postgres_url or not self.execution_schema or self.native_schema_mode != "verify"
        ):
            raise ValueError("Existing-product mode requires PostgreSQL, an explicit native schema and verify mode.")
        connect_args = {}
        if self.execution_schema:
            if not settings.postgres_url:
                raise ValueError("Native database schemas require PostgreSQL.")
            connect_args = {"server_settings": {"search_path": f'"{self.execution_schema}",pg_catalog'}}
        self.engine = create_engine(
            settings.sqlalchemy_url, pool_pre_ping=True, connect_args=connect_args,
            **({"pool_size": settings.database_pool_size, "max_overflow": 0, "pool_timeout": 10}
               if settings.postgres_url else {}),
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.answers = AnswerSettlement(self)
        self.swarms = SwarmService(self)
        self.goals = Goals(self)
        self.target_claims = TargetClaims(self)
        from .acceptance_service import AcceptanceService
        self.acceptance = AcceptanceService(self)
        from .agent_graph_service import AgentGraphs
        self.graphs = AgentGraphs(self)
        if settings.sqlalchemy_url.startswith("sqlite"):
            @event.listens_for(self.engine.sync_engine, "connect")
            def configure_sqlite(connection, _record):
                # SQLite's built-in lower() only handles ASCII.
                connection.create_function("unicode_lower", 1, str.lower, deterministic=True)
                cursor = connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.close()

    async def start(self) -> None:
        if self.product_authority_enabled and (
            not self.settings.postgres_url or not self.execution_schema or self.native_schema_mode != "verify"
        ):
            raise RuntimeError("Product authority requires explicit PostgreSQL schema verification, not bootstrap.")
        if self.native_schema_mode == "verify" or self.product_mode == "existing":
            from .product_schema import verify_product_schema
            if self.product_mode == "existing" and self.product_identity is None:
                raise RuntimeError("Configure canonical product identity before starting the native database.")
            await verify_product_schema(self.engine, schema=self.execution_schema or "")
            return  # No create_all, local state directory, folder backfill or admin bootstrap.
        self.settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Standalone startup, explicit migration and verification share one ORM
        # inventory without constructing any model or provider clients.
        from .product_schema import register_application_models
        register_application_models()
        async with self.engine.begin() as conn:
            if self.settings.postgres_url:
                if self.execution_schema and not await conn.scalar(text(
                    "SELECT 1 FROM pg_namespace WHERE nspname=:schema"
                ), {"schema": self.execution_schema}):
                    raise RuntimeError("The explicit native schema is missing; provision it first.")
                await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('taskonaut-native-schema-v1'))"))
            else:
                await conn.exec_driver_sql(BEGIN_IMMEDIATE)
            from .product_schema import reject_unmigrated_product_relations
            await conn.run_sync(lambda connection: reject_unmigrated_product_relations(
                connection, self.execution_schema or inspect(connection).default_schema_name or "main",
            ))
            bootstrap = self.native_schema_mode == "bootstrap" or not await conn.run_sync(
                lambda connection: inspect(connection).has_table("taskonaut_users", schema=self.execution_schema)
            )
            await conn.run_sync(Base.metadata.create_all)
            # Adopt folder names saved by the original native API. This is
            # additive and runs under the schema lock on both supported DBs.
            existing = select(SessionFolder.id).where(
                SessionFolder.user_id == SessionPreference.user_id,
                SessionFolder.name == SessionPreference.folder,
            ).exists()
            legacy = (await conn.execute(select(
                SessionPreference.user_id, SessionPreference.folder,
            ).where(SessionPreference.folder != "", ~existing).distinct())).all()
            for user_id, name in legacy:
                await conn.execute(sql_insert(SessionFolder).values(id=new_id(), user_id=user_id, name=name))
            login = self.settings.admin_login
            password = self.settings.admin_password.get_secret_value()
            if bootstrap and (login or password) and await conn.scalar(select(User.id).limit(1)) is None:
                if not valid_initial_administrator(login, password):
                    raise ValueError("Provide a valid administrator login and a password of 16–4096 characters.")
                await conn.execute(sql_insert(User).values(
                    username=login, display_name="Administrator", role="admin",
                    password=await asyncio.to_thread(password_hash, password),
                ))

    async def close(self) -> None:
        if self.performance_tasks:
            await asyncio.gather(*self.performance_tasks, return_exceptions=True)
        await self.engine.dispose()

    @property
    def product_authority_enabled(self) -> bool:
        return self.product_mode == "existing" or self.product_identity is not None

    def _identity(self) -> ProductIdentityAdapter:
        if self.product_identity is None:
            raise HTTPException(503, "Canonical product authority is not configured.")
        return self.product_identity

    async def _actor_product_grant(self, db: AsyncSession, actor: User) -> ProductGrant | None:
        if not self.product_authority_enabled:
            return None
        grant = getattr(actor, "product_grant", None)
        if not isinstance(grant, ProductGrant) or grant.user_id != actor.id:
            raise HTTPException(401, "Fresh product authorization is required for this request.")
        await self._identity().authorize_admission(db, grant)
        return grant

    async def _saved_product_grant(self, db: AsyncSession, turn: Turn) -> ProductGrant | None:
        if not self.product_authority_enabled:
            return None
        binding = await db.get(ProductTurnAuthority, turn.id)
        if binding is None or binding.actor_id != turn.actor_id:
            raise PermissionError("This task has no admitted product authority; submit a new authorized request.")
        return ProductGrant(binding.actor_id, binding.authority_version)

    async def _check_product_turn(
        self, db: AsyncSession, turn: Turn, expected: ProductGrant | None,
    ) -> ProductGrant | None:
        grant = await self._check_product_turn_binding(db, turn, expected)
        if self.product_authority_enabled:
            binding = await db.get(ProductTurnAuthority, turn.id)
            if binding is not None:
                from .product_machine import require as require_admitted

                await require_admitted(db, binding, operation="resume")
            # One native connection/transaction avoids recursive pool checkouts.
            await self._identity().authorize_admission(db, grant)
        return grant

    async def _check_product_turn_binding(
        self, db: AsyncSession, turn: Turn, expected: ProductGrant | None,
    ) -> ProductGrant | None:
        """Check immutable provenance; callers must separately check live authority."""
        try:
            grant = await self._saved_product_grant(db, turn)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        if self.product_authority_enabled and expected != grant:
            raise HTTPException(403, "The task's original product authority cannot be replaced.")
        return grant

    @staticmethod
    async def _bind_product_grant(
        db: AsyncSession, turn: Turn, grant: ProductGrant | None,
        principal: Any | None = None, requested_deadline: str | None = None,
        workflow_id: str = "conversation", revision: int = 0,
        inherited: ProductTurnAuthority | None = None,
    ) -> None:
        if grant is not None:
            if grant.user_id != turn.actor_id:
                raise PermissionError("Product authority belongs to a different requester.")
            deadline = delegation = epoch = None
            if inherited is not None:
                # A resumed turn reuses the original root authority. Never
                # recompute from a new token: no extension, rebinding or revival.
                deadline, delegation, epoch = (
                    inherited.deadline, inherited.delegation_id, inherited.delegation_epoch,
                )
            elif principal is not None and getattr(principal, "machine", False):
                from datetime import datetime

                from .product_machine import admit

                frozen = await admit(
                    db, principal, actor_id=grant.user_id, session_id=turn.session_id,
                    workflow_id=workflow_id, revision=revision,
                    requested_deadline=datetime.fromisoformat(requested_deadline) if requested_deadline else None,
                    delegation_id=getattr(principal, "delegation_id", None),
                )
                deadline, delegation, epoch = (
                    frozen.deadline, frozen.delegation_id, frozen.delegation_epoch,
                )
            db.add(ProductTurnAuthority(
                turn_id=turn.id, actor_id=grant.user_id, authority_version=grant.authority_version,
                deadline=deadline, delegation_id=delegation, delegation_epoch=epoch,
            ))

    async def inherit_product_authority(
        self, db: AsyncSession, source_turn: Turn, target_turn: Turn,
    ) -> None:
        """Reuse the saved product authority of one order for its host continuation.

        The continuation never mints a new token or widens the order. It inherits
        the original actor, authority version and delegation pins through the same
        binding owner used by resumed turns.
        """
        if not self.product_authority_enabled:
            return
        inherited = await db.get(ProductTurnAuthority, source_turn.id)
        if inherited is None:
            raise PermissionError("The source order has no admitted product authority.")
        if inherited.actor_id != target_turn.actor_id:
            raise PermissionError("Product authority belongs to a different requester.")
        if await db.get(ProductTurnAuthority, target_turn.id) is not None:
            return
        await self._bind_product_grant(
            db, target_turn, ProductGrant(inherited.actor_id, inherited.authority_version),
            inherited=inherited,
        )

    async def user(self, user_id: str) -> User:
        async with self.sessions() as db:
            user = await db.get(User, user_id)
            if user is None or not user.enabled:
                raise HTTPException(401, "Sign in to continue.")
            return user

    async def limit_login(self, network: str, username: str) -> None:
        window = int(time.time()) // 60
        insert = postgres_insert if self.settings.postgres_url else sqlite_insert
        limited = False
        async with self.sessions.begin() as db:
            await db.execute(delete(LoginAttempt).where(LoginAttempt.window < window - 1))
            for label, limit in (
                (f"login:{network}:{username.casefold()}", 10), ("all-logins", 200),
            ):
                key = f"{window}:{self.security.object_id(label.encode())}"
                value = await db.scalar(insert(LoginAttempt).values(
                    id=key, window=window, count=1,
                ).on_conflict_do_update(
                    index_elements=["id"], set_={"count": LoginAttempt.count + 1},
                    where=LoginAttempt.count < limit,
                ).returning(LoginAttempt.count))
                limited |= value is None
        if limited:
            raise HTTPException(429, "Too many sign-in attempts. Wait one minute.")

    async def machine_readable(self, db: AsyncSession, actor: User, session_ids: list[str]) -> set[str]:
        """Authorize machine-owned output by the admission, not a fresh token."""
        principal = getattr(actor, "product_principal", None)
        if principal is None or not getattr(principal, "machine", False) or not session_ids:
            return set(session_ids)
        return await live_sessions(db, actor.id, session_ids)

    async def allowed_session(
        self, db: AsyncSession, session_id: str, actor: User, *, metadata_only: bool = False,
    ) -> Session:
        """Authorize a fresh reader or input, including its current source audience."""
        session = await self.execution_session(db, session_id, actor, metadata_only=metadata_only)
        if metadata_only and session_id not in await self.machine_readable(db, actor, [session_id]):
            raise MachineOutputDenied()
        await self.check_source_audience(db, session, actor, metadata_only=metadata_only)
        member = await db.get(SwarmMember, session_id)
        if member is not None and member.mission_id != session_id:
            root = await db.get(Session, member.mission_id, options=SESSION_METADATA if metadata_only else ())
            assert root is not None  # Checked by execution_session.
            await self.check_source_audience(db, root, actor, metadata_only=metadata_only)
        return session

    async def prefetch_session_audiences(
        self, actor: User, session_ids: list[str], *, deleted: bool = False,
    ) -> None:
        """Call before entering a read/admission transaction; final checks remain inside it."""
        prefetch = getattr(self, "slack_prefetch", None)
        if self.product_authority_enabled and prefetch is not None and session_ids:
            await prefetch(actor, session_ids, deleted=deleted)

    async def execution_session(
        self, db: AsyncSession, session_id: str, actor: User, *, metadata_only: bool = False,
    ) -> Session:
        """Local session checks for work whose saved turn authority is revalidated by the caller.

        Provider audience lookups belong at read/admission boundaries, not inside
        every worker/tool authorization. The original product grant and selected
        connection checks still fence execution, including Slack disconnection.
        """
        member = await db.get(SwarmMember, session_id)
        return await self._execution_session(db, session_id, actor, member, metadata_only=metadata_only)

    async def _execution_session(
        self, db: AsyncSession, session_id: str, actor: User, member: SwarmMember | None, *,
        metadata_only: bool = False,
    ) -> Session:
        session = await db.get(Session, session_id, options=SESSION_METADATA if metadata_only else ())
        if session is None or session.deleted:
            raise HTTPException(404, "Conversation not found.")
        if session.visibility == "private" and session.owner_id != actor.id:
            link = await db.get(DelegatedSession, session.id)
            if link is None or not await self.same_person(db, actor, session.owner_id):
                raise HTTPException(404, "Conversation not found.")
        if member is not None and member.mission_id != session_id:
            root = await db.get(Session, member.mission_id, options=SESSION_METADATA if metadata_only else ())
            if root is None or root.deleted or (root.visibility == "private" and root.owner_id != actor.id):
                raise HTTPException(404, "Conversation not found.")
        return session

    async def check_source_audience(
        self, db: AsyncSession, session: Session, actor: User, *, metadata_only: bool = False,
    ) -> None:
        delegated = await db.get(DelegatedSession, session.id)
        member = await db.get(SwarmMember, session.id) if session.surface == "slack" else None
        parent_id = delegated.parent_session_id if delegated else member.mission_id if member else None
        if parent_id and parent_id != session.id:
            parent = await db.get(Session, parent_id, options=SESSION_METADATA if metadata_only else ())
            if parent is None:
                raise HTTPException(404, "Conversation not found.")
            # Inherit provider audience, not the parent's navigation state. An
            # archived/deleted web parent must not hide its owner's private child.
            await self.check_source_audience(db, parent, actor, metadata_only=metadata_only)
            return
        if (session.surface == "slack" and self.product_authority_enabled
                and (self.slack_access is None or not await self.slack_access(db, session, actor))):
            raise HTTPException(404, "Conversation unavailable. Verify your linked Slack account and channel access.")

    @asynccontextmanager
    async def _admission_session(self, db: AsyncSession | None) -> AsyncGenerator[AsyncSession]:
        if db is not None:
            if not db.in_transaction() or db.get_bind().engine is not self.engine.sync_engine:
                raise ValueError("Admission requires a transaction on this native database.")
            yield db  # The caller owns the entire receipt/admission transaction.
            await notify_dispatch(db, self.settings)
        else:
            async with self.sessions.begin() as transaction:
                yield transaction
                await notify_dispatch(transaction, self.settings)

    async def create_session(
        self, actor: User, body: NewSession, *, db: AsyncSession | None = None,
    ) -> Session:
        # A new conversation contains no inference request. Its first admitted
        # graph sets Session.model; callers pinning a model must still qualify.
        model = body.model or ""
        if body.model is not None:
            try:
                self.settings.authorize_model(model, actor.role).require_selectable()
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            except PermissionError as error:
                raise HTTPException(403, str(error)) from error
        async with self._admission_session(db) as transaction:
            await self.authorize_new_session(transaction, actor, body.visibility)
            session = Session(
                id=new_id(), owner_id=actor.id, title=body.title,
                visibility=body.visibility, model=model,
            )
            transaction.add(session)
        return session

    async def authorize_new_session(self, db: AsyncSession, actor: User, visibility: str) -> None:
        grant = await self._actor_product_grant(db, actor)
        if grant is not None:
            principal = await self._identity().authorize_admission(db, grant)
            if visibility == "private" and not principal.individual and not principal.machine:
                raise HTTPException(403, "Private sessions require individual Google or Cloudflare sign-in.")

    async def list_sessions(self, actor: User, *, archived: bool = False, deleted: bool = False) -> list[Session]:
        async with self.sessions() as db:
            query = _session_list_query(actor, archived=archived, deleted=deleted).order_by(
                Session.updated_at.desc(),
            ).limit(100)
            ids = list(await db.scalars(query.with_only_columns(Session.id)))
            readable = await self.machine_readable(db, actor, ids)
            ids = [session_id for session_id in ids if session_id in readable]
        await self.prefetch_session_audiences(actor, ids, deleted=deleted)
        async with self.sessions() as db:
            visible = []
            # Revalidate planned rows without admitting newly ranked audiences
            # that were never prepared while this request awaited the provider.
            for session in await db.scalars(query.where(Session.id.in_(ids))):
                try:
                    if deleted:
                        if not await self.same_person(db, actor, session.owner_id):
                            continue
                        await self.check_source_audience(db, session, actor)
                    else:
                        await self.allowed_session(db, session.id, actor)
                except HTTPException as error:
                    if error.status_code != 404:
                        raise
                else:
                    visible.append(session)
            return visible

    async def search_sessions(
        self, actor: User, *, parent_id: str, query: str, limit: int, cursor: str | None = None,
    ) -> tuple[list[Session], str | None]:
        """Search one bounded candidate page, then revalidate its prepared audience."""
        q = _session_list_query(actor).where(Session.id != parent_id).order_by(
            Session.updated_at.desc(), Session.id.desc(),
        )
        if query:
            lower = func.unicode_lower if self.engine.dialect.name == "sqlite" else func.lower
            q = q.where(lower(Session.title).contains(query.lower(), autoescape=True))
        scope = hashlib.sha256(json.dumps([actor.id, parent_id, query]).encode()).hexdigest()
        if cursor is not None:
            try:
                position = json.loads(self.security.unseal(cursor))
                if not isinstance(position, dict) or position.get("session_search") != scope:
                    raise ValueError
                updated, last_id = position["updated"], position["id"]
            except (InvalidToken, ValueError, KeyError):
                raise HTTPException(422, "Invalid search cursor. Restart the search.") from None
            q = q.where(or_(Session.updated_at < updated, and_(Session.updated_at == updated, Session.id < last_id)))
        async with self.sessions() as db:
            planned = list((await db.execute(
                q.with_only_columns(Session.id, Session.updated_at).limit(limit + 1)
            )).all())
        candidates = planned[:limit]
        ids = [row.id for row in candidates]
        await self.prefetch_session_audiences(actor, ids, deleted=False)
        async with self.sessions() as db:
            readable = await self.machine_readable(db, actor, ids)
            visible = []
            rows = await db.scalars(q.where(Session.id.in_(ids)).options(*SESSION_METADATA))
            for session in rows:
                if session.id not in readable:
                    continue
                try:
                    await self.allowed_session(db, session.id, actor)
                except HTTPException as error:
                    if error.status_code != 404:
                        raise
                else:
                    visible.append(session)
            # The last planned row can be hidden by the audience check. Never expose its ID.
            next_cursor = None
            if len(planned) > limit:
                last = candidates[-1]
                next_cursor = self.security.seal({"session_search": scope, "updated": last.updated_at, "id": last.id})
            return visible, next_cursor

    async def session(self, actor: User, session_id: str, *, metadata_only: bool = False) -> Session:
        await self.prefetch_session_audiences(actor, [session_id])
        async with self.sessions() as db:
            session = await self.allowed_session(db, session_id, actor, metadata_only=metadata_only)
            if session_id not in await self.machine_readable(db, actor, [session_id]):
                raise MachineOutputDenied()
            return session

    async def messages(self, actor: User, session_id: str, *, after: int = 0) -> list[dict[str, Any]]:
        from .message_sources import message_attachments, public_messages, source_view

        await self.prefetch_session_audiences(actor, [session_id])
        async with self.sessions() as db:
            session = await self.allowed_session(db, session_id, actor, metadata_only=True)
            if session_id not in await self.machine_readable(db, actor, [session_id]):
                raise MachineOutputDenied()
            rows = (await db.scalars(select(Message).where(
                Message.session_id == session_id, Message.id > after
            ).order_by(Message.id).limit(200))).all()
            author_ids = {row.author_id for row in rows if row.author_id}
            authors = {user.id: user for user in await db.scalars(
                select(User).options(load_only(User.display_name, User.enabled, raiseload=True))
                .where(User.id.in_(author_ids))
            )} if author_ids else {}
            identities = {key: await self.same_person(db, actor, key) for key in authors}
            projected = await public_messages(self, db, rows)
            attachments = await message_attachments(db, session_id, rows, projected)
            goal_turn = await db.scalar(select(Goal.source_turn_id).where(
                Goal.session_id == session_id,
            )) if any(row.role == "user" for row in rows) else None
            result = []
            for row in rows:
                content, source = projected[row.id]
                author = authors.get(row.author_id or "")
                result.append({
                    "id": row.id, "turn_id": row.turn_id, "role": row.role,
                    "author_id": row.author_id, "author_name": author.display_name if author else None,
                    "is_self": identities.get(row.author_id or "", False), "content": content,
                    "sent_as_goal": row.role == "user" and bool(
                        (source or {}).get("sent_as_goal") or row.turn_id == goal_turn
                    ),
                    "created_at": row.created_at, **source_view(source, session_id=session_id, message_id=row.id),
                    **({"source": "delegation"} if row.identity.startswith("delegation:") else {}),
                    "attachments": attachments.get(row.id, []),
                })
        # Release the transcript connection before consulting the product
        # cache/provider, then recheck access after the asynchronous lookup.
        refreshed = self.slack_mentions is not None and await self.slack_mentions(
            result, {key: value[1] for key, value in projected.items()},
        )
        if refreshed or (session.visibility == "shared" and session.owner_id != actor.id):
            await self.session(actor, session_id, metadata_only=True)
        return result

    async def same_person(self, db: AsyncSession, actor: User, author_id: str | None) -> bool:
        """Presentation/capability relationship, never a replacement execution grant."""
        if actor.id == author_id:
            return True
        if not author_id or self.product_identity is None:
            return False
        if not author_id.startswith("slack:") and not actor.id.startswith("slack:"):
            return False
        if not db.in_transaction():
            await db.begin()
        await self._actor_product_grant(db, actor)
        other = await db.get(User, author_id)
        if other is None or not other.enabled:
            return False
        if author_id.startswith("slack:"):
            return await self.product_identity.verified_individual_owner(db, author_id) == actor.id
        if actor.id.startswith("slack:"):
            return await self.product_identity.verified_individual_owner(db, actor.id) == author_id
        return False

    async def submit(
        self, actor: User, session_id: str, body: NewMessage, *, db: AsyncSession | None = None,
        swarm_generated: bool = False,
        automation_generated: bool = False,
        delegated_authority: DelegatedAuthority | None = None,
        received_at: str | None = None,
        acceptance_submission_id: str | None = None,
        entry_source: str = "chat",
        entry_connections: tuple[str, ...] = (),
        entry_schedule: Any = None,
        entry_event: Any = None,
        chat_launch: bool = False,
        trusted_graph: bool = False,
        selection_is_retained: bool = False,
        review_completion_root: bool = False,
        require_entry_connection: bool = False,
        review_repair: bool = False,
    ) -> Turn:
        from .integrations.youtrack_settlement_trigger import HOST_ENTRY_SOURCES

        if review_completion_root and (db is None or not chat_launch or trusted_graph or selection_is_retained):
            raise PermissionError("Deployment review requires the owner's new web goal transaction.")
        if entry_source in HOST_ENTRY_SOURCES and (
            db is None or not require_entry_connection or not selection_is_retained
        ):
            label = "Settlement" if entry_source == "settlement" else "Review release"
            raise PermissionError(f"{label} admission requires a host transaction.")
        admitted_at = now()
        body.validate_event(actor.id)
        if body.engineering_contract is not None:
            raise HTTPException(422, "Engineering contract terms require a goal set/edit command.")
        fingerprint = body.request_fingerprint(
            entry_source=entry_source, entry_connections=entry_connections,
            entry_schedule=entry_schedule, entry_event=entry_event,
        )
        if db is not None:
            # Do not recover a conflicting receipt in an independent transaction.
            # The caller must roll back/retry its complete occurrence admission.
            return await self._submit(
                actor, session_id, body, fingerprint, db=db, swarm_generated=swarm_generated,
                automation_generated=automation_generated,
                delegated_authority=delegated_authority,
                acceptance_submission_id=acceptance_submission_id,
                received_at=received_at, admitted_at=admitted_at,
                entry_source=entry_source, entry_connections=entry_connections,
                entry_schedule=entry_schedule, entry_event=entry_event,
                chat_launch=chat_launch,
                trusted_graph=trusted_graph,
                selection_is_retained=selection_is_retained,
                review_completion_root=review_completion_root,
                require_entry_connection=require_entry_connection,
                review_repair=review_repair,
            )
        if (swarm_generated or automation_generated or delegated_authority is not None
                or acceptance_submission_id is not None or trusted_graph or selection_is_retained):
            raise ValueError("Generated input requires its admission transaction.")
        try:
            return await self._submit(
                actor, session_id, body, fingerprint, received_at=received_at, admitted_at=admitted_at,
                entry_source=entry_source, entry_connections=entry_connections,
                entry_schedule=entry_schedule, entry_event=entry_event,
                chat_launch=chat_launch,
                require_entry_connection=require_entry_connection,
                review_repair=review_repair,
            )
        except IntegrityError:
            # Two requests can race the first lookup. The database's unique identity decides.
            async with self.sessions() as lookup:
                await self.allowed_session(lookup, session_id, actor)
                existing = await lookup.scalar(select(Turn).where(
                    Turn.session_id == session_id, Turn.actor_id == actor.id,
                    Turn.request_key == body.request_key,
                ))
                if existing and existing.request_fingerprint == fingerprint:
                    provenance = await lookup.get(ProductAutomationTurn, existing.id)
                    if provenance is None or provenance.origin_turn_id != existing.id:
                        return existing
            raise HTTPException(409, "A conflicting request was submitted.") from None

    async def _submit(
        self, actor: User, session_id: str, body: NewMessage, fingerprint: str,
        *, db: AsyncSession | None = None, received_at: str | None = None,
        swarm_generated: bool = False, admitted_at: str | None = None,
        automation_generated: bool = False,
        delegated_authority: DelegatedAuthority | None = None,
        acceptance_submission_id: str | None = None,
        entry_source: str = "chat",
        entry_connections: tuple[str, ...] = (),
        entry_schedule: Any = None,
        entry_event: Any = None,
        chat_launch: bool = False,
        trusted_graph: bool = False,
        selection_is_retained: bool = False,
        review_completion_root: bool = False,
        require_entry_connection: bool = False,
        review_repair: bool = False,
    ) -> Turn:
        from .integrations.youtrack_settlement_trigger import HOST_ENTRY_SOURCES

        if db is None and not swarm_generated and not automation_generated and delegated_authority is None:
            await self.prefetch_session_audiences(actor, [session_id])
        async with self._admission_session(db) as transaction:
            product_grant = await self._actor_product_grant(transaction, actor)
            # Account changes and admission must serialize across API/worker
            # processes. An authorization check before this transaction can
            # become stale while a scheduled or interactive request waits.
            if not await actor_fence(transaction, actor.id, auth_version=actor.auth_version):
                raise HTTPException(401, "Your access changed. Sign in again.")
            web_input = (chat_launch and entry_source == "chat" and not swarm_generated and not automation_generated
                         and delegated_authority is None and acceptance_submission_id is None and body._event is None)
            mission = await self.swarms.admit(transaction, actor, session_id, body, generated=swarm_generated, chat_launch=web_input)
            session = await (self.execution_session if swarm_generated or delegated_authority is not None
                             else self.allowed_session)(transaction, session_id, actor)
            locked = await transaction.scalar(update(Session).where(
                Session.id == session_id, Session.deleted.is_(False),
            ).values(revision=Session.revision + 1).returning(Session.id))
            if locked is None:
                raise HTTPException(404, "Conversation not found.")
            await transaction.refresh(session)
            if session.visibility == "private" and session.owner_id != actor.id:
                await self.execution_session(transaction, session_id, actor)
            if body.expected_visibility is not None and body.expected_visibility != session.visibility:
                raise HTTPException(409, "Conversation access changed. Review the audience before sending.")
            if await self.acceptance.reviewer(transaction, session_id) is not None:
                raise HTTPException(403, "An assigned acceptance review cannot admit follow-ups or new authority.")
            from .agent_graph_evidence_session import EVENT_KIND as EVIDENCE_SESSION_EVENT

            if await transaction.scalar(select(Event.id).where(
                Event.session_id == session_id, Event.kind == EVIDENCE_SESSION_EVENT,
            ).limit(1)) is not None:
                raise HTTPException(403, "An isolated graph visit cannot admit follow-ups or new authority.")
            await settle_failed_action_attempts(transaction, session_id)
            existing = await transaction.scalar(select(Turn).where(
                Turn.session_id == session_id, Turn.actor_id == actor.id,
                Turn.request_key == body.request_key,
            ))
            if existing:
                provenance = await transaction.get(ProductAutomationTurn, existing.id)
                generated_origin = bool(provenance and provenance.origin_turn_id == existing.id)
                if existing.request_fingerprint != fingerprint or generated_origin != automation_generated:
                    raise HTTPException(409, "This request identity already belongs to another message.")
                if self.product_authority_enabled:
                    await self._check_product_turn(transaction, existing, product_grant)
                return existing
            from .agent_graph_contracts import (
                GraphParameterRefusal,
                parameters_for_entry,
                resolve_launch_parameters,
            )
            from .agent_graph_instance import LaunchInputs, admitted_parameters, chat_instance, record_inputs

            web_input = web_input and session.surface == "web"
            dialog = web_input and mission is None
            if web_input and body.reply_to is not None:
                from .questions import can_reply_with_text, pending_questions, text_results

                previous = await transaction.get(Turn, body.reply_to)
                if (previous is None or previous.session_id != session_id or previous.id != session.active_turn
                        or previous.actor_id != actor.id or previous.status != "waiting"):
                    raise HTTPException(409, "That question is no longer waiting.")
                if (body.graph is not None or body.selection is not None or body.parameters is not None
                        or body.youtrack_issue is not None or body.attachments
                        or body.connections and set(body.connections) != set(json.loads(previous.connections))):
                    raise HTTPException(409, "An answer cannot change the pending process or its connections.")
                pending = pending_questions(self, previous)
                if pending is None or not can_reply_with_text(pending):
                    raise HTTPException(409, "Answer the pending requests in their form.")
                # Resume checks the original grant revisions and wait binding. A
                # reply must not acquire the new-chat defaults or open another run.
                return await self._resume(
                    actor, session_id, previous.id, body.request_key, text_results(pending, body.prompt), fingerprint,
                    received_at=received_at, admitted_at=admitted_at, transaction=transaction, reply=body,
                )
            from .session_visibility import require_new_turn_access
            await require_new_turn_access(transaction, session)
            instance = await chat_instance(self, transaction, session_id) if web_input else None
            if review_completion_root:
                from .agent_graph_instance import review_instance

                instance = await review_instance(self, transaction, instance, body)
            requested_graph, requested_model = body.graph, body.selection
            issue = body.youtrack_issue
            if instance is not None:
                instance.check_request(body)
                requested_graph, requested_model = instance.graph, instance.selection
                issue = instance.inputs.youtrack_issue
            if body.reply_to and body.parameters is not None:
                raise HTTPException(409, "An answer cannot change the pending process.")
            if issue != body.youtrack_issue:
                body = body.model_copy(update={"youtrack_issue": issue})
            pending_pin = None
            if acceptance_submission_id is not None:
                from .acceptance_models import AcceptanceDispatch
                submission, _ = await self.acceptance.load(transaction, acceptance_submission_id)
                parent = await transaction.get(Turn, submission.turn_id)
                dispatch = await transaction.get(AcceptanceDispatch, submission.id)
                if (delegated_authority is None or parent is None or parent.actor_id != actor.id
                    or dispatch is None or dispatch.reviewer_turn_id is not None
                    or dispatch.state not in {"pending", "dispatched"} or body.graph is not None or body.selection is not None):
                    raise PermissionError("Only the host's pinned acceptance dispatcher may admit a system reviewer.")
                revision = manifest = None
                entry_node_id = None
                model = session.model  # Host-owned reviewer session, not a task model selector.
            else:
                if body.model is not None:
                    raise HTTPException(422, "Use selection (model and optional effort) with a published graph, not model-only admission.")
                from .agent_graph_contracts import AgentGraphDefinition, GraphReference
                from .agent_graph_models import AgentGraphAdmission
                pending_pin = await transaction.get(AgentGraphAdmission, body.reply_to) if (
                    body.reply_to == session.active_turn and body.reply_to is not None
                    and body.graph is None and body.selection is None
                ) else None
                if pending_pin is not None:
                    revision = await self.graphs.retained(transaction, GraphReference(
                        id=pending_pin.graph_id, revision=pending_pin.revision,
                    ))
                    manifest = AgentGraphDefinition.model_validate_json(pending_pin.manifest)
                    self.graphs.validate_pinned(manifest, actor)
                    entry_node_id = manifest.entry_node_id
                else:
                    # A retained launch already owns its model, including no override.
                    session_hint = None if instance is not None or swarm_generated else session_id
                    retained_selection = (
                        selection_is_retained or (instance is not None and not review_completion_root) or swarm_generated
                        or automation_generated or delegated_authority is not None
                    )
                    revision, manifest, entry_node_id = await self.graphs.resolve(
                        transaction, actor, session_hint, requested_graph, requested_model,
                        entry_source=entry_source, entry_connections=entry_connections,
                        entry_schedule=entry_schedule, entry_event=entry_event,
                        trusted=trusted_graph,
                        selection_source="retained" if retained_selection else "chat",
                    )
                    if trusted_graph and body.request_key.startswith("terminal-delivery:") and manifest.executor is not None:
                        root_id = body.request_key.removeprefix("terminal-delivery:")
                        root, parent_admission, parent_manifest, _ = await self.graphs.read_terminal_delivery_pin(
                            transaction, root_id,
                        )
                        if (
                            root.actor_id != actor.id or parent_admission.graph_id != revision.graph_id
                            or parent_admission.revision != revision.revision
                            or parent_admission.revision_digest != revision.digest
                            or parent_manifest.executor != manifest.executor
                        ):
                            raise PermissionError("The delivery executor does not match the pinned parent.")
                        manifest = self.graphs.terminal_executor_projection(manifest)
                        self.graphs.validate_pinned(manifest, actor)
                        entry_node_id = manifest.entry_node_id
                model = manifest.record_model(self.settings.default_model, entry_node_id)
                member = await transaction.get(SwarmMember, session_id) if mission is not None else None
                if member is not None and model != member.model:
                    raise HTTPException(409, "The graph entry must retain this swarm member's admitted model.")
            try:
                self.settings.authorize_model(model, actor.role)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            except PermissionError as error:
                raise HTTPException(403, str(error)) from error
            context = delegated_authority.context if delegated_authority else await self.execution_context(transaction, session)
            if automation_generated:
                context = ExecutionContext("shared", "automation")
            if context.surface == "slack" and body.connections and self.product_connections is None:
                raise HTTPException(
                    403, "Use a private web conversation for connected accounts. "
                    "Slack account export policies are not configured."
                )
            if body.reply_to and pending_pin is not None:
                pending_turn = await transaction.get(Turn, body.reply_to)
                original_ids = json.loads(pending_turn.connections)
                if body.connections and set(body.connections) != set(original_ids):
                    raise HTTPException(409, "An answer cannot change the pending connections.")
                grants = await self.resolve_grants(
                    transaction, actor.id, original_ids, shared_session=context.visibility == "shared", surface=context.surface,
                )
            elif dialog:
                from .agent_graph_connections import resolve_process_connections

                initial_ids = instance.connection_ids if instance else body.connections if selection_is_retained else None
                grants = await resolve_process_connections(
                    self, transaction, actor, revision, manifest, context,
                    initial_ids=initial_ids, youtrack_issue=issue,
                )
                if (body.connections or selection_is_retained) and set(body.connections) != {grant.id for grant in grants}:
                    raise HTTPException(422, "Chat connections are determined by the selected process.")
            else:
                grants = await self.resolve_grants(
                    transaction, actor.id, list(instance.connection_ids) if instance else body.connections,
                    shared_session=context.visibility == "shared",
                    surface=context.surface,
                )
            try:
                if pending_pin is not None:
                    parameters = await admitted_parameters(self, transaction, pending_pin.root_turn_id)
                elif instance is not None:
                    parameters = instance.inputs.parameters
                    if review_completion_root:
                        parameters = resolve_launch_parameters(manifest, parameters)
                elif manifest is not None:
                    external = entry_source != "chat" or automation_generated
                    declarations = parameters_for_entry(manifest, entry_node_id) if external else manifest
                    folder = None
                    if (dialog and session.visibility == "private" and session.owner_id == actor.id
                            and any(p.folder_defaults for p in declarations.parameters)):
                        folder = await transaction.scalar(select(SessionPreference.folder).where(
                            SessionPreference.user_id == actor.id, SessionPreference.session_id == session_id,
                        ))
                    parameters = resolve_launch_parameters(declarations, body.parameters, folder=folder)
                else:
                    parameters = {}
            except GraphParameterRefusal as error:
                raise HTTPException(422, str(error)) from None
            if manifest is not None and (manifest.require_youtrack_issue or body.youtrack_issue is not None):
                from .integrations.youtrack_issue_scope import compatible_issue_node

                if body.youtrack_issue is None and any(grant.kind == "youtrack" for grant in grants):
                    raise HTTPException(422, "Select a YouTrack issue before using the YouTrack connection.")
                if any(not compatible_issue_node(node, body.youtrack_issue) for node in manifest.nodes):
                    raise HTTPException(422, "This graph uses nodes incompatible with issue-scoped runs.")
            if body.youtrack_issue is not None:
                from .goal_models import Goal
                from .integrations.youtrack_issue_scope import check_issue_grant

                if (manifest is None or self.product_connections is None
                        or mission is not None or swarm_generated or automation_generated or delegated_authority is not None
                        or body.reply_to is not None or len(grants) != 1):
                    raise HTTPException(422, "An issue-scoped run requires one selected YouTrack grant and a new graph run.")
                try:
                    check_issue_grant(body.youtrack_issue, grants[0])
                except (PermissionError, ValueError) as error:
                    raise HTTPException(403, str(error)) from error
                goal = await transaction.get(Goal, session_id)
                if goal is not None and goal.status == "active":
                    raise HTTPException(409, "Pause the active goal before starting an issue-scoped run.")
            if delegated_authority is not None and grants != delegated_authority.grants:
                raise PermissionError("Connection access changed before delegation.")
            selected_ids = [grant.id for grant in grants]
            active = await transaction.get(Turn, session.active_turn) if session.active_turn else None
            if body.reply_to is not None and (
                active is None or active.id != body.reply_to or active.status != "waiting"
            ):
                raise HTTPException(409, "That question is no longer waiting. Review the current conversation.")
            if active and active.status == "waiting" and (body.reply_to or body.mode == "asap"):
                if body.youtrack_issue is not None or await self.graphs._has_issue_scope(transaction, active.id):
                    raise HTTPException(
                        409, "Answer the pending question in its form, or queue a separate new run.",
                    )
                from .questions import can_reply_with_text, pending_questions, text_results
                pending = pending_questions(self, active)
                eligible = (
                    not swarm_generated and not automation_generated and active.actor_id == actor.id
                    and active.model == model and not body.attachments
                    and revision is not None and manifest is not None
                    and await self.graphs.matches_request(transaction, active.id, revision, manifest, parameters)
                    and set(json.loads(active.connections)) == set(selected_ids)
                    and can_reply_with_text(pending)
                )
                if body.reply_to and not eligible:
                    raise HTTPException(409, "Use the question form with the original model and account context.")
                if eligible and pending is not None:
                    return await self._resume(
                        actor, session_id, active.id, body.request_key,
                        text_results(pending, body.prompt), fingerprint,
                        received_at=received_at, admitted_at=admitted_at, transaction=transaction, reply=body,
                    )
            if self.product_mode == "existing" and not (
                self.settings.inference_budget or self.settings.inference_acceptance
            ):
                raise HTTPException(
                    409, "Model execution is disabled until the operator configures a finite "
                    "inference budget or acceptance policy.",
                )
            turn_id = new_id()
            turn = Turn(
                id=turn_id, session_id=session_id, actor_id=actor.id,
                request_key=body.request_key, request_fingerprint=fingerprint,
                prompt=self.security.seal(body.prompt),
                model=model, mode=body.mode, connections=json.dumps(selected_ids),
                workflow_id=f"taskonaut-turn-{turn_id}",
            )
            transaction.add(turn)
            await transaction.flush()
            capability = None
            if revision is not None and manifest is not None:
                # Even immediate input may be definitely unconsumed when its
                # parent finishes. Retain its own immutable root before enqueue.
                capability = await self.graphs.admit(
                    transaction, turn, revision, manifest, grants=grants, context=context,
                    entry_node_id=entry_node_id,
                    trusted=trusted_graph,
                    require_entry_connection=require_entry_connection,
                    host_entry_source=entry_source if entry_source in HOST_ENTRY_SOURCES else None,
                    web_launch=(dialog and body.reply_to is None and (
                        getattr(actor, "product_principal", None) is None
                        or actor.product_principal.individual
                    )),
                )
                if dialog and instance is None:
                    from .agent_graph_contracts import GraphReference

                    reference = GraphReference(id=revision.graph_id, revision=revision.revision)
                    prior, prior_model, _ = await self.graphs.stored_entry(transaction, session_id)
                    model_override = body.selection or (prior_model if prior == reference and manifest.allow_entry_override else None)
                    await self.graphs.persist_selection(
                        transaction, session_id, reference, model_override, retained=selection_is_retained,
                    )
                if (dialog and instance is None) or manifest.parameters or issue is not None:
                    record_inputs(
                        self, transaction, turn, LaunchInputs(parameters=parameters, youtrack_issue=issue),
                        start_instance=dialog and instance is None,
                    )
            if body.mode == "asap" and session.active_turn and not automation_generated:
                active = await transaction.get(Turn, session.active_turn)
                same_authority = True
                if active and self.product_authority_enabled:
                    binding = await transaction.get(ProductTurnAuthority, active.id)
                    same_authority = bool(
                        binding and product_grant and binding.actor_id == product_grant.user_id
                        and binding.authority_version == product_grant.authority_version
                    )
                if (
                    active and active.status == "running" and active.actor_id == actor.id
                    and active.model == model and body.youtrack_issue is None
                    and set(json.loads(active.connections)) == set(selected_ids)
                    and same_authority
                    and await self.graphs.compatible_steering(transaction, active.id, turn.id)
                    and (self.product_drain is None or await self.product_drain.admit(transaction))
                ):
                    turn.parent_turn = active.id
                    turn.status = "steering"
            if automation_generated:
                transaction.add(ProductAutomationTurn(turn_id=turn.id, origin_turn_id=turn.id))
            if turn.status == "steering":
                await self._record_guidance(transaction, turn, session.revision)
            from .performance import admission
            admission(
                transaction, turn, received_at or admitted_at or turn.created_at,
                source="http" if received_at else "admission", surface=session.surface,
            )
            workflow_id, workflow_revision, graph_deadline = "conversation", 0, None
            if revision is not None and manifest is not None:
                from .agent_graph_models import AgentGraphAdmission

                workflow_id, workflow_revision = revision.graph_id, revision.revision
                admitted_graph = await transaction.get(AgentGraphAdmission, turn.id)
                graph_deadline = admitted_graph.deadline if admitted_graph is not None else None
            inherited = None
            if delegated_authority is not None and delegated_authority.parent_turn_id:
                inherited = await transaction.get(
                    ProductTurnAuthority, delegated_authority.parent_turn_id,
                )
            await self._bind_product_grant(
                transaction, turn, product_grant, getattr(actor, "product_principal", None),
                graph_deadline, workflow_id, workflow_revision, inherited=inherited,
            )
            await self.swarms.bind(transaction, mission, turn, generated=swarm_generated)
            if not automation_generated:
                await self.goals.bind(transaction, turn)
            if revision is not None and manifest is not None:
                from .agent_graph_contracts import (
                    GraphAuthorityPolicy,
                )
                from .agent_graph_models import AgentGraphAdmission

                await transaction.flush()
                graph_binding, _ = await self.graphs.binding(transaction, turn.id)
                root_scope = RunScope(
                    session.id, turn.id, actor.id, model, grants, session.visibility,
                    "automation" if context.surface == "automation" else session.surface,
                    product_grant=product_grant, execution_context=context, graph=graph_binding,
                )
                admission_row = await transaction.get(AgentGraphAdmission, turn.id)
                assert admission_row is not None
                models, tools = await self.graphs.authority_footprint(
                    transaction, admission_row, capability=capability,
                )
                if capability is not None:
                    blocked = set(capability.blocked_operations)
                    tools = {tool for tool in tools if tool not in blocked}
                if body.youtrack_issue is not None or manifest.require_youtrack_issue:
                    from .integrations.youtrack_issue_scope import issue_graph_operations

                    tools = issue_graph_operations(tools, grants, body.youtrack_issue)
                from .integrations.delivery_review_return import repair_tools

                if review_repair:
                    tools = repair_tools(tools)
                policy = GraphAuthorityPolicy(
                    models=tuple(sorted(models)),
                    tools=tuple(sorted(tools)), capability_pins=self.graphs.capability_pins(tuple(sorted(tools))),
                    grants=tuple(sorted(grant.id for grant in grants)),
                    youtrack_issue=body.youtrack_issue,
                    deadline=datetime.fromisoformat(admission_row.deadline),
                    visits=manifest.limits.visits, transitions=manifest.limits.transitions,
                    model_steps=manifest.limits.model_steps, inference_requests=manifest.limits.inference_requests,
                    tool_calls=manifest.limits.tool_calls,
                    output_bytes=manifest.limits.retained_output_bytes(),
                )
                await self.graphs.admit_root_authority(transaction, admission_row, root_scope, policy)
            for position, image_id in enumerate(body.attachments):
                # Reserve the upload's destination atomically before publishing
                # it into a conversation, including concurrent first attachment.
                image = await transaction.scalar(update(Upload).where(
                    Upload.id == image_id, Upload.owner_id == actor.id,
                    or_(Upload.session_id.is_(None), Upload.session_id == session_id),
                ).values(session_id=session_id).returning(Upload.id))
                if image is None:
                    raise HTTPException(404, "A file is unavailable in this conversation.")
                transaction.add(TurnImage(turn_id=turn.id, upload_id=image_id, position=position))
            if entry_source not in HOST_ENTRY_SOURCES:
                transaction.add(Message(
                    session_id=session_id, turn_id=turn_id, author_id=None if swarm_generated or automation_generated else actor.id,
                    role="system" if swarm_generated or automation_generated else "user", content=self.security.seal(body.authored_text),
                    identity=f"{'automation' if automation_generated else 'swarm' if swarm_generated else 'user'}:{turn_id}",
                ))
                from .message_sources import record_source
                if not automation_generated:
                    await record_source(self, transaction, f"{'swarm' if swarm_generated else 'user'}:{turn_id}", body)
                if session.title == "New conversation":
                    from .skill_mentions import display_text
                    authored = display_text(body.authored_text).strip()
                    session.title = authored.splitlines()[0][:100] if authored else "Attachment conversation"
                session.model = model
            session.updated_at = now()
        return turn

    async def admit_automation(
        self, db: AsyncSession, *, grant: ProductGrant, title: str, prompt: str,
        graph, selection: ModelSelection | None, request_key: str, connections: list[str] | None = None,
        session_id: str | None = None, entry_source: str = "chat",
        entry_connections: tuple[str, ...] = (), entry_schedule: Any = None,
        entry_event: Any = None, parameters: LaunchParameters | None = None,
    ) -> tuple[Session, Turn]:
        """Admit using the original owner grant in the caller's occurrence transaction.

        The service first fences the canonical source with its exclusive writer
        lock and checks source revision, generation and unique occurrence receipt.
        Enable/migrate must already have projected the native owner. This method
        neither reads a fresh grant nor commits or dispatches the new turn.
        """
        async with self._admission_session(db):
            if not self.product_authority_enabled:
                raise HTTPException(503, "Product automation authority is not configured.")
            identity = self._identity()
            if db.get_bind().dialect.name != "postgresql":
                raise HTTPException(503, "Product automation admission requires PostgreSQL.")
            fenced = await db.scalar(text(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
                "AND pid=pg_backend_pid() AND classid=726941 "
                "AND objid=CAST(CAST(:schema AS regnamespace) AS oid) AND objsubid=2 "
                "AND mode='ExclusiveLock' AND granted)"
            ), {"schema": identity.schema})
            if not fenced:
                raise ValueError("Automation admission requires the canonical product writer lock first.")
            await identity.authorize_admission(db, grant)
            actor = await db.get(User, grant.user_id)
            if actor is None:
                raise HTTPException(401, "The automation owner must be enrolled before enabling it.")
            cast(Any, actor).product_grant = grant
            if graph is None:
                raise HTTPException(409, "The saved schedule has no published graph; explicitly update its configuration.")
            await self.graphs.resolve(
                db, actor, session_id or "", graph, selection,
                entry_source=entry_source, entry_connections=entry_connections,
                entry_schedule=entry_schedule, entry_event=entry_event, selection_source="retained",
            )
            if session_id:
                session = await self.automation_session(db, actor.id, session_id)
            else:
                session = await self.create_session(actor, NewSession(
                    title=title, visibility="shared",
                ), db=db)
                session.surface = "automation"
            turn = await self.submit(actor, session.id, NewMessage(
                prompt=prompt, graph=graph, selection=selection, parameters=parameters,
                request_key=request_key, connections=connections or [],
            ), db=db, automation_generated=True,
                entry_source=entry_source, entry_connections=entry_connections,
                entry_schedule=entry_schedule, entry_event=entry_event)
            await db.flush()
            return session, turn

    async def automation_session(self, db: AsyncSession, owner_id: str, session_id: str) -> Session:
        session = await db.scalar(select(Session).where(Session.id == session_id).with_for_update())
        if (
            session is None or session.deleted or session.archived or session.owner_id != owner_id
            or session.visibility != "shared" or session.surface != "web"
            or await db.get(DelegatedSession, session_id) is not None
            or await db.get(SwarmMember, session_id) is not None
        ):
            raise HTTPException(409, "Choose an active shared chat you own. Private, Slack and delegated chats cannot receive scheduled runs.")
        return session

    async def resolve_grants(
        self, db: AsyncSession, actor_id: str, ids: list[str], *, shared_session: bool = False,
        surface: str = "web",
    ) -> list[Grant]:
        if self.product_connections is not None:
            return await self.product_connections.resolve_grants(
                actor_id, ids, shared_session=shared_session, surface=surface, db=db,
            )
        if self.product_authority_enabled and ids:
            raise HTTPException(503, "Canonical product connections are not configured.")
        grants: list[Grant] = []
        for connection_id in dict.fromkeys(ids):
            row = await db.get(Connection, connection_id, populate_existing=True)
            if row is None or not row.enabled or (not row.shared and row.owner_id != actor_id):
                raise HTTPException(403, "A selected connection is no longer available.")
            if shared_session and not row.shared:
                raise HTTPException(403, "Use a private conversation for a personal connection.")
            grants.append(Grant(
                id=row.id, kind=row.kind, revision=row.revision,
                credential=row.credential, read_only=row.read_only, policy=json.loads(row.policy),
            ))
        return grants

    async def execution_context(self, db: AsyncSession, session: Session, *, turn_id: str | None = None) -> ExecutionContext:
        if turn_id and await db.get(ProductAutomationTurn, turn_id) is not None:
            turn = await db.get(Turn, turn_id)
            if (
                session.deleted or session.archived or session.visibility != "shared"
                or turn is None or session.owner_id != turn.actor_id
                or session.surface not in {"web", "automation"}
            ):
                raise PermissionError("Scheduled work requires its original shared chat.")
            return ExecutionContext("shared", "automation")
        return await session_context(self, db, session)

    async def scope_grants(self, db: AsyncSession, scope: RunScope, session: Session) -> list[Grant]:
        """Resolve under persisted execution policy, never private-child presentation."""
        context = await self.execution_context(db, session, turn_id=scope.turn_id)
        if scope.execution_context is not None and scope.execution_context != context:
            raise PermissionError("This execution's original policy context changed.")
        if context != ExecutionContext(session.visibility, session.surface):
            # Older activity payloads lack this field. Recover their immutable
            # context before capability catalogs or credentials release content.
            scope.execution_context = context
        return await self.resolve_grants(
            db, scope.actor_id, [grant.id for grant in scope.grants],
            shared_session=context.visibility == "shared", surface=context.surface,
        )

    async def claim_next(self) -> Turn | None:
        claimed = await self.claim_batch(1)
        return claimed[0] if claimed else None

    async def claim_batch(self, limit: int) -> list[Turn]:
        """Reserve at most one turn per session; RPCs happen after this commit."""
        if limit < 1:
            raise ValueError("Dispatch batch size must be positive.")
        claimed_turns: list[Turn] = []
        claimed_sessions: set[str] = set()
        async with self.sessions.begin() as db:
            if self.product_drain is not None and not await self.product_drain.admit(db):
                return []
            while len(claimed_turns) < limit:
                before = len(claimed_turns)
                candidates = (await db.scalars(select(Turn).join(
                    Session, Session.id == Turn.session_id
                ).where(
                    Turn.status == "queued",
                    or_(Session.active_turn.is_(None), Session.active_turn == Turn.id),
                    Session.deleted.is_(False),
                    dispatchable(),
                    goal_dispatchable(),
                ).order_by(Turn.created_at, Turn.id).limit(limit - len(claimed_turns))
                  .with_for_update(of=Session, skip_locked=True))).all()
                if not candidates:
                    break
                for turn in candidates:
                    if turn.session_id in claimed_sessions:
                        continue
                    claimed = await db.scalar(update(Session).where(
                        Session.id == turn.session_id,
                        or_(Session.active_turn.is_(None), Session.active_turn == turn.id),
                        Session.deleted.is_(False),
                    ).values(revision=Session.revision + 1).returning(Session.id))
                    if claimed is None:
                        continue
                    admitted = await db.scalar(update(Turn).where(
                        Turn.id == turn.id, Turn.status == "queued", goal_dispatchable(),
                    ).values(status="starting").returning(Turn.id))
                    if admitted is not None:
                        await db.execute(update(Session).where(Session.id == turn.session_id).values(
                            active_turn=turn.id, status="queued", updated_at=now(),
                        ))
                        turn.status = "starting"
                        claimed_turns.append(turn)
                        claimed_sessions.add(turn.session_id)
                if len(claimed_turns) == before:
                    break
        return claimed_turns

    async def steer_queued(self, actor: User, turn_id: str) -> Turn:
        """Promote saved input into the SDK's existing durable enqueue path."""
        async with self.sessions() as lookup:
            session_id = await lookup.scalar(select(Turn.session_id).where(Turn.id == turn_id))
        if session_id is not None:
            await self.prefetch_session_audiences(actor, [session_id])
        async with self._admission_session(None) as db:
            actor_grant = await self._actor_product_grant(db, actor)
            turn = await db.get(Turn, turn_id)
            if turn is None or turn.actor_id != actor.id:
                raise HTTPException(404, "Message not found.")
            await self._check_product_turn(db, turn, actor_grant)
            await db.execute(update(Session).where(
                Session.id == turn.session_id,
            ).values(revision=Session.revision + 1))
            session = await self.allowed_session(db, turn.session_id, actor)
            await self.swarms.authorize(db, turn)
            await db.refresh(turn)
            if turn.status in {"steering", "signal_sent", "accepted"}:
                return turn
            if turn.status != "queued":
                raise HTTPException(409, "This message has already started.")
            turn.mode = "asap"
            if self.product_drain is not None and not await self.product_drain.admit(db):
                return turn
            active = await db.get(Turn, session.active_turn) if session.active_turn else None
            if active:
                await self._check_product_turn(db, active, actor_grant)
                if (
                    active.status != "running" or active.actor_id != actor.id
                    or active.model != turn.model
                    or set(json.loads(active.connections)) != set(json.loads(turn.connections))
                    or not await self.graphs.compatible_steering(db, active.id, turn.id)
                ):
                    raise HTTPException(409, "This message needs its own run. It will start after the active task.")
                turn.parent_turn = active.id
                turn.status = "steering"
                await self._record_guidance(db, turn, session.revision)
            return turn

    async def _record_guidance(self, db: AsyncSession, turn: Turn, revision: int) -> None:
        # Event IDs order admissions while holding the session fence, including
        # "Send now" for an older queued message. Message creation time cannot
        # order those corrections. A repeated promotion can have a new receipt.
        db.add(Event(
            session_id=turn.session_id, turn_id=turn.id, kind="steering_admitted",
            identity=f"guidance:{turn.id}:{revision}",
            content=self.security.seal({"parent_turn": turn.parent_turn}),
        ))
        await self.goals.invalidate_for_guidance(db, turn)

    async def dispatch_boundary(self) -> tuple[str, str] | None:
        async with self.sessions() as db:
            row = (await db.execute(select(Turn.created_at, Turn.id).where(
                Turn.status.in_(["queued", "starting"]),
            ).order_by(Turn.created_at.desc(), Turn.id.desc()).limit(1))).first()
            return (row[0], row[1]) if row is not None else None

    async def starting_turns(
        self, *, limit: int = 100, after: tuple[str, str] | None = None,
        through: tuple[str, str] | None = None,
    ) -> list[Turn]:
        async with self.sessions() as db:
            query = select(Turn).where(Turn.status == "starting")
            if after is not None:
                stamp, identity = after
                query = query.where(or_(
                    Turn.created_at > stamp, and_(Turn.created_at == stamp, Turn.id > identity),
                ))
            if through is not None:
                stamp, identity = through
                query = query.where(or_(
                    Turn.created_at < stamp, and_(Turn.created_at == stamp, Turn.id <= identity),
                ))
            return list((await db.scalars(query.order_by(Turn.created_at, Turn.id).limit(limit))).all())

    async def unsettled_turns(self) -> list[Turn]:
        async with self.sessions() as db:
            return list((await db.scalars(select(Turn).where(
                Turn.status.in_(["starting", "running", "saving"])
            ).order_by(Turn.created_at).limit(100))).all())

    async def prepare(
        self, turn_id: str, *, picked_up_at: str | None = None, invocation_id: str | None = None,
        root_visit: int | None = None, parent_workflow_id: str | None = None,
        check_caller: bool = False,
    ) -> PreparedTurn:
        from .agent_graph_contracts import AgentNode

        if invocation_id is not None and root_visit is not None:
            raise PermissionError("A child invocation cannot prepare a root graph visit.")
        picked_up_at = picked_up_at or now()
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise ValueError("Unknown turn.")
            current_workflow = activity_workflow_id()
            if current_workflow is not None:
                if invocation_id is not None:
                    expected_workflow = f"taskonaut-subworkflow:{turn_id}:{invocation_id}"
                elif root_visit is not None:
                    expected_workflow = f"taskonaut-root-visit:{turn_id}:{root_visit}"
                else:
                    expected_workflow = turn.workflow_id
                if not expected_workflow or current_workflow != expected_workflow:
                    raise PermissionError("The preparation caller does not own this turn or invocation.")
            if check_caller:
                if invocation_id is not None:
                    from .agent_graph_models import AgentGraphInvocation, AgentGraphVisit

                    invocation = await db.get(AgentGraphInvocation, invocation_id)
                    caller = (
                        await db.get(AgentGraphVisit, (turn_id, invocation.parent_visit))
                        if invocation is not None else None
                    )
                    if caller is None:
                        raise PermissionError("The invocation caller is unavailable.")
                    expected_parent = (
                        turn.workflow_id if caller.invocation_id is None
                        else f"taskonaut-subworkflow:{turn_id}:{caller.invocation_id}"
                    )
                elif root_visit is not None:
                    expected_parent = turn.workflow_id
                else:
                    expected_parent = None
                if parent_workflow_id != expected_parent:
                    raise PermissionError("The preparation does not match its Temporal parent.")
            actor = await db.get(User, turn.actor_id)
            if actor is None or not actor.enabled:
                raise PermissionError("The requester no longer has access.")
            product_grant = await self._saved_product_grant(db, turn)
            if self.product_authority_enabled:
                try:
                    # Source lock precedes native row locks, as in admission.
                    await self._identity().authorize_admission(db, product_grant)
                except HTTPException as error:
                    if error.status_code in {401, 403}:
                        raise PermissionError("The task's admitted product authority was revoked.") from error
                    raise
                if not await actor_fence(db, actor.id, auth_version=actor.auth_version):
                    raise PermissionError("The requester changed before preparation.")
                cast(Any, actor).product_grant = product_grant
            session = await self.execution_session(db, turn.session_id, actor)
            member = await self.swarms.authorize(db, turn)
            delegation = await db.get(DelegatedSession, session.id)
            generated_delegation = await db.get(DelegatedTurn, turn.id) if delegation else None
            locked = await db.scalar(update(Session).where(
                Session.id == turn.session_id, Session.active_turn == turn.id,
                Session.deleted.is_(False), Session.status.in_(["queued", "running"]),
            ).values(revision=Session.revision + 1).returning(Session.id))
            if locked is None:
                raise PermissionError("This turn is no longer authorized to execute.")
            await db.refresh(turn)
            await db.refresh(session)
            if session.active_turn != turn.id or turn.status not in ("starting", "running"):
                raise PermissionError("This turn is no longer authorized to execute.")
            context = await self.execution_context(db, session, turn_id=turn.id)
            grants = await self.resolve_grants(
                db, actor.id, json.loads(turn.connections), shared_session=context.visibility == "shared",
                surface=context.surface,
            )
            scope = RunScope(
                session.id, turn.id, actor.id, turn.model, grants, session.visibility,
                "automation" if context.surface == "automation" else session.surface,
                product_grant=product_grant,
                swarm_id=member.mission_id if member else None,
                swarm_name=member.name if member else None,
                delegation_depth=delegation.depth if delegation else 0,
                delegation_generated=generated_delegation is not None,
                execution_context=context if delegation or context.surface == "automation" else None,
            )
            if invocation_id is not None:
                goal = await self.goals.authorize(db, turn)
                if goal is not None:
                    scope.goal_generation = goal.generation
                    scope.goal_contract = self.goals.contract(goal)
                if scope.delegation_generated and delegation is not None:
                    inherited = (await saved_authority(self, db, delegation)).grants
                    if inherited != grants:
                        raise PermissionError("The delegated task's original account permissions changed.")
                    scope.grants = inherited
                return await self.prepare_invocation(db, turn, session, scope, invocation_id)
            review = await self.acceptance.reviewer(db, session.id)
            graph_node = None
            contract_outcomes = None
            if review is not None:
                if root_visit is not None:
                    raise PermissionError("An acceptance review has no root graph visit.")
                scope.acceptance_review_id = review.submission_id
                await self.acceptance.authorize_reviewer(db, scope)
                selection_row = await db.scalar(select(Event).where(
                    Event.identity == selection_event_identity(review.submission_id),
                    Event.kind == ACCEPTANCE_REVIEW_SELECTION_KIND,
                    Event.session_id == scope.session_id,
                ))
                review_selection = None
                if selection_row is not None:
                    if selection_row.turn_id != scope.turn_id:
                        raise PermissionError("The acceptance reviewer selection belongs to another turn.")
                    try:
                        review_selection = AcceptanceReviewSelection.model_validate_json(
                            self.security.unseal(selection_row.content),
                        )
                    except (InvalidToken, ValueError):
                        raise PermissionError("The acceptance reviewer selection receipt is invalid.") from None
                if review_selection is not None:
                    if scope.model != review_selection.primary.model:
                        raise PermissionError("The acceptance reviewer model changed after assignment.")
                    authorize_acceptance_review_selection(self.settings, review_selection, actor.role)
                    scope.acceptance_review = review_selection
            else:
                from .agent_graph_models import AgentGraphAuthority

                scope.graph, graph_node = await self.graphs.binding(
                    db, turn.id, root_visit=root_visit,
                    dispatch_receipt=root_visit is not None,
                )
                assert scope.graph is not None
                if root_visit is not None:
                    # The root coordinator is the exact Temporal parent of a
                    # dispatched visit; the child checks this after preparation.
                    scope.caller_workflow_id = turn.workflow_id
                if scope.graph.selection is not None:
                    scope.model = scope.graph.selection.model
                if isinstance(graph_node, AgentNode) and graph_node.outputs:
                    definition = (await self.graphs.definition_for(db, turn.id))[1]
                    contract_outcomes = definition.contract_outcomes(graph_node)
                root_id = self.graphs.root_authority_identity(scope.graph.run_id)
                if await db.get(AgentGraphAuthority, root_id) is not None:
                    scope.authority_id = root_id
            goal = await self.goals.authorize(db, turn)
            if goal is not None:
                scope.goal_generation = goal.generation
                scope.goal_contract = self.goals.contract(goal)
            if scope.delegation_generated and delegation is not None:
                inherited = (await saved_authority(self, db, delegation)).grants
                if inherited != grants:
                    raise PermissionError("The delegated task's original account permissions changed.")
                grants = scope.grants = inherited
            if root_visit is not None and isinstance(graph_node, AgentNode):
                from .agent_graph_evidence_session import evidence_gates, isolated_preparation

                definition = (await self.graphs.definition_for(db, turn.id))[1]
                if gates := evidence_gates(definition, graph_node):
                    return await isolated_preparation(db, self, scope, definition, graph_node, gates)
            if context.surface == "slack" and grants and self.product_connections is None:
                raise PermissionError("Connected accounts are not enabled for Slack delivery.")
            if session.workspace and session.workspace_scope != scope.workspace_key:
                definition = (
                    await self.graphs.definition_for(db, turn.id)
                )[1] if scope.graph is not None else None
                if definition is None or self.graphs.requires_computer(definition, required_only=True):
                    raise PermissionError(
                        "This computer belongs to a different account context. "
                        "Start a new conversation for the changed account selection."
                    )
            if turn.preparation:
                prepared = PREPARED_TURN.validate_json(self.security.unseal(turn.preparation))
                if prepared.scope.goal_contract != scope.goal_contract:
                    raise PermissionError("The prepared engineering goal contract changed.")
                if prepared.scope.authority_id != scope.authority_id:
                    if scope.authority_id is None or prepared.scope.authority_id is None:
                        raise PermissionError("The prepared graph authority changed.")
                    await self.graphs.authorize_authority(
                        db, replace(scope, authority_id=prepared.scope.authority_id),
                    )
                if self.product_authority_enabled and prepared.scope.product_grant != product_grant:
                    raise PermissionError("The prepared task's original product authority changed.")
                if [(g.id, g.revision) for g in prepared.scope.grants] != [
                    (g.id, g.revision) for g in grants
                ]:
                    raise PermissionError("Connection access changed during preparation.")
                if delegation or context.surface == "automation":
                    prepared.scope.execution_context = context
                same_visit = root_visit is None or (
                    prepared.scope.graph is not None
                    and prepared.scope.graph.invocation_id is None
                    and prepared.scope.graph.visit == root_visit
                )
                if same_visit:
                    if (turn.status == "starting" and turn.workflow_id == f"taskonaut-plan-resume-{turn.id}"
                            and prepared.scope.graph == scope.graph and root_visit is None):
                        turn.status = session.status = "running"
                    if (
                        prepared.scope.graph is not None and scope.graph is not None
                        and prepared.scope.graph != scope.graph
                    ):
                        # The saved preparation authorized the visit it was
                        # created for. Once the run cursor advanced, this visit's
                        # own binding and model own dispatch, and a previous
                        # visit's deferred answer never carries over. Same-visit
                        # retries keep the saved preparation unchanged; begin's
                        # dispatch activity persists what it actually dispatches.
                        prepared = replace(
                            prepared,
                            scope=replace(
                                prepared.scope, graph=scope.graph, model=scope.model,
                                history_segment=0,
                            ),
                            graph_node=graph_node,
                            contract_outcomes=contract_outcomes,
                            deferred_results=None,
                        )
                        turn.deferred_results = None
                    return prepared
                # Another root visit owns the single stored slot. Leave its
                # conversation, workspace, deferred answer and subscriptions
                # untouched and rebuild this visit's preparation below.
            if turn.deferred_results and root_visit is None:
                from .delegation import resumed_agents
                scope.background_agents = list(await resumed_agents(self, db, scope))
                scope.background_delegation = bool(scope.background_agents)
            conversation = None
            if root_visit is None:
                if (
                    session.last_actor_id == actor.id and session.last_model == scope.model
                    and session.last_grants == grant_fingerprint(grants)
                    and session.conversation
                ):
                    conversation = self.security.unseal(session.conversation).decode()
                elif session.conversation:
                    conversation = await self.public_conversation(db, turn, scope, include_attachments=True)
            turn.status = "running"
            turn.accepted_at = turn.accepted_at or now()
            session.status = "running"
            prepared = PreparedTurn(
                scope=scope,
                prompt=self.security.unseal(turn.prompt).decode(),
                # A parallel root visit owns its own conversation and workspace;
                # the per-turn and per-session slots belong to another sibling.
                conversation=conversation,
                workspace=json.loads(session.workspace)
                if root_visit is None and session.workspace else None,
                deferred_results=json.loads(self.security.unseal(turn.deferred_results))
                if root_visit is None and turn.deferred_results else None,
                graph_node=graph_node if review is None else None,
                contract_outcomes=contract_outcomes,
            )
            if root_visit is None:
                # The single stored slot is the serial visit's checkpoint. A
                # concurrent root visit must not overwrite it for its siblings.
                turn.preparation = self.security.seal(PREPARED_TURN.dump_json(prepared))
            from .performance import evidence
            observation = evidence(session.id, turn.id, "worker", picked_up_at)
            if root_visit is None:
                db.add(Event(**observation))
            else:
                # Parallel root visits share one turn row; each visit keeps its
                # own first-pickup receipt instead of colliding on the singleton.
                observation["identity"] = f"{observation['identity']}:visit:{root_visit}"
                if await db.scalar(select(Event.id).where(
                    Event.identity == observation["identity"],
                )) is None:
                    db.add(Event(**observation))
            return prepared

    async def prepare_invocation(
        self, db: AsyncSession, turn: Turn, session: Session, scope: RunScope, invocation_id: str,
    ) -> PreparedTurn:
        """Prepare one pinned child from its frozen inputs; never the root turn."""
        from .agent_graph_contracts import AgentNode, SubworkflowNode, subworkflow_workflow_id
        from .agent_graph_models import AgentGraphVisit

        invocation, _plan, node = await self.graphs.require_invocation(db, turn.id, invocation_id)
        if invocation.state not in {"queued", "active"}:
            raise PermissionError("The child invocation is no longer active.")
        binding, bound_node = await self.graphs.binding(db, turn.id, invocation_id=invocation_id)
        if bound_node.id != node.id:
            raise PermissionError("The child invocation cursor changed during preparation.")
        scope.graph = binding
        scope.authority_id = invocation.authority_id
        if binding.selection is not None:
            scope.model = binding.selection.model
        _, authorized_node, policy = await self._authorize_scope(scope, db=db)
        if authorized_node != bound_node or policy is None:
            raise PermissionError("The child invocation authority changed during preparation.")
        caller = await db.get(AgentGraphVisit, (binding.run_id, invocation.parent_visit))
        if caller is None:
            raise PermissionError("The child invocation has no caller visit.")
        scope.caller_workflow_id = (
            turn.workflow_id if caller.invocation_id is None
            else subworkflow_workflow_id(binding.run_id, caller.invocation_id)
        )
        caller_definition = (await self.graphs.definition_for(
            db, turn.id, invocation_id=caller.invocation_id,
        ))[1]
        caller_node = caller_definition.node(caller.node_id)
        if not isinstance(caller_node, SubworkflowNode):
            raise PermissionError("The child invocation was not dispatched by a subworkflow.")
        workspace = None
        if caller_node.workspace == "shared_serial":
            if not session.workspace:
                raise PermissionError("The serialized shared workspace is unavailable.")
            if session.workspace_scope != scope.workspace_key:
                raise PermissionError("The shared workspace belongs to another account context.")
            workspace = json.loads(session.workspace)
        prompt = self.graphs.child_prompt(node, self.graphs.invocation_inputs(invocation))
        contract_outcomes = None
        if isinstance(node, AgentNode) and node.outputs:
            child_definition = (await self.graphs.definition_for(db, turn.id, invocation_id=invocation_id))[1]
            contract_outcomes = child_definition.contract_outcomes(node)
        await self.graphs.record_child_start(db, session.id, binding)
        # The root turn row belongs to the caller; siblings must never share it.
        return PreparedTurn(
            scope=scope,
            prompt=prompt,
            conversation=None,
            workspace=workspace,
            graph_node=node,
            contract_outcomes=contract_outcomes,
            guidance_input_id=None,
        )

    async def public_conversation(
        self, db: AsyncSession, turn: Turn, scope: RunScope, *, include_attachments: bool,
    ) -> str | None:
        """Project published chat context, never another native run's private history."""
        from .message_sources import public_messages

        if turn.session_id != scope.session_id:
            raise PermissionError("Public chat context belongs to another conversation.")
        public = list(await db.scalars(select(Message).where(
            Message.session_id == scope.session_id, Message.turn_id != turn.id,
            Message.created_at < turn.created_at,
        ).order_by(Message.id)))
        if not public:
            return None
        projected = await public_messages(self, db, public)
        history: list[ModelMessage] = []
        for message in public:
            content, _ = projected[message.id]
            if message.role == "assistant":
                history.append(ModelResponse(parts=[TextPart(content=content)]))
            else:
                history.append(ModelRequest(parts=[UserPromptPart(
                    content=f"Earlier public message by {message.author_id}:\n{content}",
                )], metadata={"taskonaut_public_turn": message.turn_id} if include_attachments else None))
        return ConversationTypeAdapter.dump_json(Conversation(
            messages=history, conversation_id=scope.conversation_id,
        )).decode()

    async def authorize_scope(
        self, scope: RunScope, *, input_id: str | None = None, db: AsyncSession | None = None,
        settled_receipt: bool = False, connector_read: GraphConnectorCall | None = None,
    ) -> list[Grant]:
        """Recheck live authority and return the grants read by this check."""
        grants, _, _ = await self._authorize_scope(
            scope, input_id=input_id, db=db, settled_receipt=settled_receipt, connector_read=connector_read,
        )
        return grants

    async def _authorize_scope(
        self, scope: RunScope, *, input_id: str | None = None, db: AsyncSession | None = None,
        settled_receipt: bool = False, connector_read: GraphConnectorCall | None = None,
    ) -> tuple[list[Grant], GraphNode | None, GraphAuthorityPolicy | None]:
        if db is None:
            async with self.sessions() as transaction:
                return await self._authorize_scope(
                    scope, input_id=input_id, db=transaction, settled_receipt=settled_receipt,
                    connector_read=connector_read,
                )
        else:
            actor = await db.get(User, scope.actor_id)
            turn = await db.get(Turn, scope.turn_id)
            if actor is None or not actor.enabled or turn is None:
                raise PermissionError("This execution no longer has an authorized requester.")
            await self._check_product_turn(db, turn, scope.product_grant)
            cast(Any, actor).product_grant = scope.product_grant
            member = await self.swarms.authorize(db, turn, scope=scope)
            review = await self.acceptance.authorize_reviewer(db, scope)
            if scope.acceptance_review_id != (review.submission_id if review else None):
                raise PermissionError("The execution's host-assigned review role changed.")
            goal = await self.goals.authorize(db, turn)
            if scope.goal_generation != (goal.generation if goal else None):
                raise PermissionError("The execution refers to an unknown or superseded goal generation.")
            if scope.goal_contract != (self.goals.contract(goal) if goal else None):
                raise PermissionError("The execution's admitted engineering goal contract changed.")
            if scope.session_id == turn.session_id:
                session = await self._execution_session(db, scope.session_id, actor, member, metadata_only=True)
            else:
                session = await self.execution_session(db, scope.session_id, actor, metadata_only=True)
            settled_child = (
                settled_receipt and scope.graph is not None and scope.graph.invocation_id is None
                and scope.graph.run_id != scope.turn_id and session.active_turn is None
                and session.status == "completed" and turn.status == "completed"
            )
            if (
                turn.actor_id != actor.id or turn.session_id != session.id or (
                    not settled_child
                    and (session.active_turn != turn.id or session.status != "running" or turn.status != "running")
                )
            ):
                raise PermissionError("This execution has been stopped or superseded.")
            if connector_read is not None:
                if settled_receipt or scope.authority_id is None:
                    raise PermissionError("Connector reads require an active graph authority.")
                # Read live grants after the graph and reservation checks, including their awaits.
                await connector_read.authorize(self.graphs, db, scope)
            current = await self.scope_grants(db, scope, session)
            if [(g.id, g.revision) for g in current] != [(g.id, g.revision) for g in scope.grants]:
                raise PermissionError("Connection access changed. Start a fresh authorized turn.")
            if input_id is not None:
                await self._check_input_guidance(db, turn.id, input_id)
            node = policy = None
            if scope.authority_id is None:
                # Only a missing reference needs a separate lookup. Bound calls
                # already compare the entire visit and its authority chain.
                from .agent_graph_models import AgentGraphAdmission, AgentGraphAuthority

                root = await db.scalar(select(AgentGraphAdmission.root_turn_id).where(
                    AgentGraphAdmission.turn_id == turn.id,
                ))
                if root is not None and await db.scalar(select(AgentGraphAuthority.id).where(
                    AgentGraphAuthority.id == self.graphs.root_authority_identity(root),
                )) is not None:
                    raise PermissionError("The admitted graph authority reference is missing.")
            elif connector_read is None:
                node, policy = await self.graphs._authorize_authority(db, scope, settled_receipt=settled_receipt)
            return current, node, policy

    async def authorize_goal_tool(
        self, scope: RunScope, name: str, args: dict[str, Any], *,
        input_id: str | None = None, grant_id: str | None = None, claim: bool = True,
        continuation: bool = False,
        validate_grants: Callable[[list[Grant]], None] | None = None,
        connector_read: GraphConnectorCall | None = None,
    ) -> list[Grant]:
        """Authorize a concrete tool before dispatch; adapters supply resolved grant IDs.

        ``claim=False`` rechecks live authority and the engineering contract for
        an already claimed or confirmed effect without taking a new target claim.
        ``continuation=True`` marks the server-verified reviewed-delivery
        continuation, never a model call or a generic deterministic node.
        """
        grants = await self.authorize_scope(scope, input_id=input_id, connector_read=connector_read)
        if validate_grants is not None:
            validate_grants(grants)
        # authorize_scope already verified live reviewer state against scope.acceptance_review_id.
        if scope.acceptance_review_id is not None and await self.acceptance.authorize_tool(scope, name, args):
            return grants
        admission = (
            self.goals.authorize_tool(
                scope, name, args, grants, grant_id=grant_id, continuation=continuation,
            )
            if scope.goal_contract is not None else
            self.goals.uncontracted_admission(scope, name, args, grant_id=grant_id)
        )
        if admission is not None and claim:
            await self.target_claims.admit(
                scope, target=admission.claim_target or admission.target, effect=admission.effect,
                name=name, args=args, grant_id=grant_id,
            )
        return grants

    @staticmethod
    def guidance_order():
        return select(func.max(Event.id)).where(
            Event.turn_id == Turn.id, Event.kind == "steering_admitted",
        ).scalar_subquery()

    async def _check_input_guidance(self, db: AsyncSession, turn_id: str, input_id: str) -> None:
        pending = await self.latest_guidance(db, turn_id)
        if pending and pending != input_id:
            raise GuidanceChanged("New guidance arrived before this action was dispatched.")

    async def latest_guidance(self, db: AsyncSession, parent_turn_id: str) -> str | None:
        """One admission-order rule for every effect and steering fence."""
        return await db.scalar(select(Turn.id).where(
            Turn.parent_turn == parent_turn_id,
            Turn.status.in_(["steering", "signal_sent", "accepted"]),
        ).order_by(
            self.guidance_order().desc().nulls_last(), Turn.created_at.desc(), Turn.id.desc(),
        ).limit(1))

    async def save_workspace_reference(self, scope: RunScope, reference: dict[str, Any]) -> None:

        from .runner_capacity import RunnerCapacity
        from .runner_contracts import RunnerScope
        from .workspace_recovery import locked_scope

        ref = WORKSPACE_REF.validate_python(reference)
        async with self.sessions.begin() as db:
            if scope.graph is not None:
                await self.graphs.lock_run(db, scope.graph.run_id)
            session, _ = await locked_scope(self, db, scope, status="running")
            await db.execute(select(Turn).where(Turn.id == scope.turn_id).with_for_update().execution_options(
                populate_existing=True,
            ))
            if self.product_connections is None and scope.grants:
                await db.execute(select(Connection).where(
                    Connection.id.in_([grant.id for grant in scope.grants]),
                ).order_by(Connection.id).with_for_update().execution_options(populate_existing=True))
            await self.authorize_scope(scope, db=db)
            previous = WORKSPACE_REF.validate_json(session.workspace) if session.workspace else None
            if previous is not None and (previous != ref or session.workspace_scope != scope.workspace_key):
                raise PermissionError("The workspace reference or its scope changed.")
            if ref.provider == "runner":
                rs = RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key)
                allocation = await RunnerCapacity(self).allocation(
                    scope.session_id, rs, ref.id, db=db, authority=scope,
                )
                if allocation is not None:
                    if allocation.state != "prepared":
                        raise PermissionError("The runner reservation has not been prepared.")
                elif previous is None:
                    raise PermissionError("A new runner reference requires a prepared reservation.")
                else:
                    RunnerCapacity.configured(self.settings, rs, ref.id)
            elif previous is None:
                raise PermissionError("A retained workspace cannot be newly assigned.")
            session.workspace = json.dumps(WORKSPACE_REF.dump_python(ref, mode="json"))
            session.workspace_scope = scope.workspace_key

    async def save_result(
        self, scope: RunScope, *, conversation: str, output: str,
        workspace: dict[str, Any] | None, usage: dict[str, Any],
        deferred: bool = False,
        checkpoint_workspace: bool = False,
    ) -> bool:
        return await self.answers.save_result(
            scope, conversation=conversation, output=output, workspace=workspace,
            usage=usage, deferred=deferred, checkpoint_workspace=checkpoint_workspace,
        )

    async def turn_created_at(self, turn_id: str) -> str | None:
        async with self.sessions() as db:
            return await db.scalar(select(Turn.created_at).where(Turn.id == turn_id))

    async def input_images(self, turn_id: str, *, session_id: str | None = None) -> list[InputImage]:
        async with self.sessions() as db:
            query = select(Upload).join(TurnImage, TurnImage.upload_id == Upload.id).where(
                TurnImage.turn_id == turn_id
            ).order_by(TurnImage.position)
            if session_id is not None:
                query = query.where(Upload.session_id == session_id)
            return [
                InputImage(row.digest, row.media_type, row.name, upload_id=row.id, size=row.size)
                for row in (await db.scalars(query)).all()
            ]

    async def settle(self, turn_id: str, *, snapshot: str | None = None, warning: str | None = None) -> None:
        await self.answers.settle(turn_id, snapshot=snapshot, warning=warning)

    async def fail(
        self, turn_id: str, message: str, *, only_unsettled: bool = False,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        await self.answers.fail(turn_id, message, only_unsettled=only_unsettled, diagnostics=diagnostics)

    async def stop_turns(self, db: AsyncSession, *scope: ColumnElement[bool]) -> tuple[str, ...]:
        if db.get_bind().dialect.name == "sqlite":
            # The legacy SQLite driver does not begin a transaction for WITH … UPDATE.
            connection = await db.connection()
            raw = await connection.get_raw_connection()
            if not raw.driver_connection.in_transaction:
                await connection.exec_driver_sql(BEGIN_IMMEDIATE)
        # Capture each state under the same row lock as the status-only update
        # (FOR NO KEY UPDATE on PostgreSQL), even if a correction requeues first.
        candidates = select(Turn.id, Turn.status).where(
            *scope, Turn.status.in_(STOPPABLE_TURN_STATES),
        ).with_for_update(of=Turn, key_share=True).cte("stopping_turns").prefix_with("MATERIALIZED")
        queued = select(candidates.c.id).where(candidates.c.status == "queued")
        stopped = (await db.execute(update(Turn).where(
            Turn.id.in_(select(candidates.c.id)),
        ).values(status="stopped", finished_at=now()).returning(
            Turn.id, Turn.id.in_(queued).label("was_queued"),
        ))).all()
        await self.graphs.settle_cancelled_queued(db, (turn_id for turn_id, was_queued in stopped if was_queued))
        return tuple(turn_id for turn_id, _ in stopped)

    async def stop(self, actor: User, session_id: str) -> str | None:
        if await self.swarms.stop_session(actor, session_id):
            return None  # Durable native Stop dispatch reconciles every member.
        async with self._admission_session(None) as db:
            session = await self.allowed_session(db, session_id, actor)
            if not await self.same_person(db, actor, session.owner_id) and actor.role != "admin":
                raise HTTPException(403, "Only the conversation owner or an administrator can stop it.")
            workflow_id = None
            if session.active_turn:
                turn = await db.get(Turn, session.active_turn)
                if turn:
                    workflow_id = turn.workflow_id
            await db.execute(update(Session).where(
                Session.id == session_id
            ).values(status="stopped"))
            goal = await db.get(Goal, session_id, populate_existing=True)
            if goal is not None and goal.status == "active":
                self.goals.change(goal, "paused", "Paused by Stop.")
            await self.stop_turns(db, Turn.session_id == session_id)
            await settle_failed_action_attempts(db, session_id)
            # Keep ownership until execution/cleanup acknowledges Stop; don't admit competing work.
            return workflow_id

    async def cancel_run(self, actor: User, turn_id: str) -> CancelledRun:
        """Stop one admitted root lineage, including its delegated child sessions.

        Queued or active work that belongs to another root in the same session
        keeps its state, and the session goal is not paused. The caller fences
        the returned workflows with the normal Stop cancellation path.
        """
        async with self._admission_session(None) as db:
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise HTTPException(404, "Run not found.")
            session = await self.allowed_session(db, turn.session_id, actor)
            owner = await self.same_person(db, actor, session.owner_id)
            requester = await self.same_person(db, actor, turn.actor_id)
            if not owner and not requester and actor.role != "admin":
                raise HTTPException(404, "Run not found.")
            member = await db.get(SwarmMember, session.id)
            if member is not None and member.mission_id != session.id:
                raise HTTPException(409, "A team mission run is stopped from its mission board.")
            if self.product_authority_enabled and requester:
                await self._check_product_turn(db, turn, await self._actor_product_grant(db, actor))
            from .agent_graph_models import AgentGraphAdmission

            admission = await db.get(AgentGraphAdmission, turn.id)
            root = admission.root_turn_id if admission is not None else turn.id
            lineage = set(await db.scalars(select(AgentGraphAdmission.turn_id).where(
                AgentGraphAdmission.root_turn_id == root,
            )))
            lineage.add(root)
            # Steering inputs name their parent rather than the root admission.
            frontier = set(lineage)
            while frontier:
                children = set(await db.scalars(select(Turn.id).where(
                    Turn.parent_turn.in_(frontier),
                )))
                frontier = children - lineage
                lineage |= frontier
            sessions = {session.id}
            turn_ids = set(lineage)
            # A background agent's session is this root's work, never a neighbour.
            for _ in range(8):
                children = set(await db.scalars(select(DelegatedSession.session_id).where(
                    DelegatedSession.parent_turn_id.in_(turn_ids),
                    DelegatedSession.session_id.not_in(sessions),
                )))
                if not children:
                    break
                sessions |= children
                turn_ids |= set(await db.scalars(select(Turn.id).where(
                    Turn.session_id.in_(children),
                )))
            workflows = tuple(dict.fromkeys(await db.scalars(select(Turn.workflow_id).where(
                Turn.id.in_(turn_ids), Turn.status.in_(STOPPABLE_TURN_STATES), Turn.status != "queued",
                Turn.workflow_id.is_not(None),
            ))))
            stopped = await self.stop_turns(db, Turn.id.in_(turn_ids))
            child_sessions = sessions - {session.id}
            stopping_sessions = set(child_sessions)
            if session.active_turn in turn_ids:
                stopping_sessions.add(session.id)
            if stopped and stopping_sessions:
                await db.execute(update(Session).where(
                    Session.id.in_(stopping_sessions),
                ).values(status="stopped", updated_at=now()))
            return CancelledRun(
                turn_ids=stopped,
                workflow_ids=workflows,
            )

    async def delete_session(self, actor: User, session_id: str) -> None:
        """Hide a session and fence work atomically; the existing Stop dispatcher cancels execution."""
        await self.prefetch_session_audiences(actor, [session_id])
        async with self._admission_session(None) as db:
            member = await self.swarms.member(db, session_id)
            # Keep the mission-before-session lock order and commit the deletion
            # together with its team-wide attention fence.
            mission = await self.swarms.lock(db, member.mission_id, actor) if member else None
            owned = await db.get(Session, session_id)
            if owned is None or not await self.same_person(db, actor, owned.owner_id):
                raise HTTPException(404, "Conversation not found.")
            await self.check_source_audience(db, owned, actor)
            locked = await db.scalar(update(Session).where(
                Session.id == session_id, Session.owner_id == owned.owner_id,
            ).values(revision=Session.revision + 1).returning(Session.id))
            if locked is None:
                raise HTTPException(404, "Conversation not found.")
            session = await db.get(Session, session_id)
            assert session is not None
            if session.deleted:
                return
            descendants = {session_id}
            for _ in range(8):
                children = set(await db.scalars(select(DelegatedSession.session_id).where(
                    DelegatedSession.parent_session_id.in_(descendants),
                    DelegatedSession.session_id.not_in(descendants),
                )))
                if not children:
                    break
                descendants |= children
            if mission is not None:
                await self.swarms.stop_in(
                    db, mission, "attention", "A team conversation was deleted. Restore it before resuming.",
                )
            session.deleted = True
            goal = await db.get(Goal, session_id, populate_existing=True)
            if goal is not None and goal.status == "active":
                self.goals.change(goal, "paused", "The conversation was deleted.")
            session.updated_at = now()
            # An answer already being saved retains its confirmed outcome.
            if session.status != "saving":
                session.status = "stopped"
            for child_id in sorted(descendants - {session_id}):
                child = await db.get(Session, child_id, populate_existing=True)
                if child is None or child.deleted:
                    continue
                child.deleted = True
                child.updated_at = now()
                if child.status != "saving":
                    child.status = "stopped"
                child_goal = await db.get(Goal, child_id, populate_existing=True)
                if child_goal is not None and child_goal.status == "active":
                    self.goals.change(child_goal, "paused", "The parent conversation was deleted.")
            await self.stop_turns(db, Turn.session_id.in_(sorted(descendants)))
            for descendant_id in sorted(descendants):
                await settle_failed_action_attempts(db, descendant_id)

    async def restore_session(self, actor: User, session_id: str) -> None:
        await self.prefetch_session_audiences(actor, [session_id], deleted=True)
        async with self.sessions.begin() as db:
            owned = await db.get(Session, session_id)
            if owned is None or not await self.same_person(db, actor, owned.owner_id):
                raise HTTPException(404, "Conversation not found.")
            await self.check_source_audience(db, owned, actor)
            locked = await db.scalar(update(Session).where(
                Session.id == session_id, Session.owner_id == owned.owner_id,
            ).values(revision=Session.revision + 1).returning(Session.id))
            if locked is None:
                raise HTTPException(404, "Conversation not found.")
            session = await db.get(Session, session_id)
            assert session is not None
            if not session.deleted:
                return
            pending = await db.get(ComputerOperation, session_id)
            if session.active_turn or (pending and pending.expires_at > time.time()):
                raise HTTPException(409, "Wait for the task and any desktop action to finish stopping, then restore.")
            session.deleted = False
            session.archived = False
            session.updated_at = now()

    async def stopped(self, turn_id: str, conversation: str | None = None) -> None:
        await self.answers.stopped(turn_id, conversation)

    async def pending_steering(self) -> list[tuple[Turn, Turn]]:
        async with self.sessions() as db:
            cutoff = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
            children = await db.scalars(select(Turn).where(or_(
                Turn.status == "steering",
                and_(Turn.status == "signal_sent", or_(
                    Turn.accepted_at.is_(None), Turn.accepted_at < cutoff,
                )),
            )).order_by(
                self.guidance_order().asc().nulls_first(), Turn.created_at, Turn.id,
            ).limit(100))
            result = []
            for child in children:
                parent = await db.get(Turn, child.parent_turn)
                if parent:
                    result.append((child, parent))
            return result

    async def pending_stops(self) -> list[Turn]:
        async with self.sessions() as db:
            return list((await db.scalars(select(Turn).join(
                Session, Session.active_turn == Turn.id
            ).where(Turn.status == "stopped").limit(100))).all())

    async def signal_attempted(self, turn_id: str) -> None:
        async with self.sessions.begin() as db:
            await self._fence_steering(db, turn_id)
            await db.execute(update(Turn).where(
                Turn.id == turn_id, Turn.status.in_(["steering", "signal_sent"])
            ).values(status="signal_sent", accepted_at=now()))

    async def steering_uncertain(self, turn_id: str) -> None:
        async with self.sessions.begin() as db:
            await self._fence_steering(db, turn_id)
            await db.execute(update(Turn).where(
                Turn.id == turn_id, Turn.status == "signal_sent"
            ).values(
                status="unconfirmed",
                error="Delivery of this correction was not confirmed before the task ended. "
                      "Inspect its saved activity before submitting the work again.",
            ))

    async def prepare_steering(self, parent_id: str, turn_id: str) -> SteeringInput:
        async with self.sessions() as db:
            turn = await db.get(Turn, turn_id)
            parent = await db.get(Turn, parent_id)
            if (
                turn is None or parent is None or turn.parent_turn != parent.id
                or turn.actor_id != parent.actor_id or turn.model != parent.model
                or turn.status not in ("steering", "signal_sent", "accepted")
                or set(json.loads(turn.connections)) != set(json.loads(parent.connections))
                or not await self.graphs.compatible_steering(db, parent.id, turn.id)
            ):
                raise PermissionError("The correction is no longer eligible for this run.")
            if self.product_authority_enabled:
                parent_grant = await self._saved_product_grant(db, parent)
                await self._check_product_turn(db, parent, parent_grant)
                await self._check_product_turn(db, turn, parent_grant)
            return SteeringInput(turn.id, self.security.unseal(turn.prompt).decode(), "asap")

    async def steering_receipt(self, turn_id: str, enqueue_id: str | None) -> None:
        async with self._admission_session(None) as db:
            turn = await self._fence_steering(db, turn_id)
            if turn is None or turn.status not in ("steering", "signal_sent", "accepted"):
                return
            if enqueue_id is None:
                if turn.enqueue_id is not None:
                    raise HTTPException(409, "An accepted correction cannot be replayed as an unconsumed task.")
                turn.status = "queued"
                turn.parent_turn = None
                turn.accepted_at = None
            else:
                turn.status = "accepted"
                turn.enqueue_id = enqueue_id
                turn.accepted_at = now()

    async def _fence_steering(self, db: AsyncSession, turn_id: str) -> Turn | None:
        """Session before Turn, matching admission, promotion, Stop and settlement."""
        turn = await db.get(Turn, turn_id)
        if turn is not None:
            await db.execute(update(Session).where(Session.id == turn.session_id).values(
                revision=Session.revision + 1,
            ))
            await db.refresh(turn)
        return turn

    async def resume(
        self, actor: User, session_id: str, previous_id: str,
        request_key: str, results: dict[str, Any], *, received_at: str | None = None,
        _trusted_wait_expiry: bool = False,
    ) -> Turn:
        admitted_at = now()
        fingerprint = hashlib.sha256(json.dumps(
            {"previous": previous_id, "results": results}, sort_keys=True
        ).encode()).hexdigest()
        try:
            return await self._resume(
                actor, session_id, previous_id, request_key, results, fingerprint,
                received_at=received_at, admitted_at=admitted_at, _trusted_wait_expiry=_trusted_wait_expiry,
            )
        except (IntegrityError, HTTPException) as error:
            if isinstance(error, HTTPException) and error.status_code != 409:
                raise
            async with self.sessions() as db:
                await self.allowed_session(db, session_id, actor)
                existing = await db.scalar(select(Turn).where(
                    Turn.session_id == session_id, Turn.actor_id == actor.id, Turn.request_key == request_key
                ))
                if existing and existing.request_fingerprint == fingerprint:
                    return existing
            if isinstance(error, HTTPException):
                raise
            raise HTTPException(409, "This answer conflicts with an already admitted request.") from error

    async def _resume(
        self, actor: User, session_id: str, previous_id: str,
        request_key: str, results: dict[str, Any], fingerprint: str,
        *, received_at: str | None = None, admitted_at: str | None = None,
        transaction: AsyncSession | None = None, reply: NewMessage | None = None,
        _trusted_wait_expiry: bool = False,
    ) -> Turn:
        if transaction is None:
            await self.prefetch_session_audiences(actor, [session_id])
        async with self._admission_session(transaction) as db:
            product_grant = await self._actor_product_grant(db, actor)
            if not await actor_fence(db, actor.id, auth_version=actor.auth_version):
                raise HTTPException(401, "Your access changed. Sign in again.")
            session = await self.allowed_session(db, session_id, actor)
            existing = await db.scalar(select(Turn).where(
                Turn.session_id == session_id, Turn.actor_id == actor.id, Turn.request_key == request_key
            ))
            if existing:
                if existing.request_fingerprint != fingerprint:
                    raise HTTPException(409, "This request identity belongs to a different answer.")
                await self._check_product_turn(db, existing, product_grant)
                return existing
            previous = await db.get(Turn, previous_id)
            if (
                previous is None or previous.actor_id != actor.id or previous.session_id != session.id
                or previous.status != "waiting" or session.active_turn != previous.id
                or previous.preparation is None
            ):
                raise HTTPException(409, "The pending request changed.")
            mission = await self.swarms.admit(db, actor, session_id, NewMessage(
                prompt="Answer the existing pending request.", request_key=request_key,
                selection=ModelSelection(model=previous.model), connections=json.loads(previous.connections),
            ))
            try:
                member = await self.swarms.authorize(db, previous)
            except PermissionError as error:
                raise HTTPException(409, str(error)) from error
            await self._check_product_turn(db, previous, product_grant)
            original = PREPARED_TURN.validate_json(self.security.unseal(previous.preparation))
            current_grants = await self.scope_grants(db, original.scope, session)
            if self.product_authority_enabled and original.scope.product_grant != product_grant:
                raise HTTPException(403, "An approval cannot replace the task's original product authority.")
            if [(g.id, g.revision) for g in current_grants] != [
                (g.id, g.revision) for g in original.scope.grants
            ]:
                raise HTTPException(403, "Access changed while waiting. This approval cannot restore it.")
            from .graph_wait_deferred import GraphWaitDeferred
            wait = GraphWaitDeferred(self)
            wait_resolution = await wait.validate_resume(
                db, previous, original, results, expiry=_trusted_wait_expiry,
            )
            turn_id = new_id()
            turn = Turn(
                id=turn_id, session_id=session.id, actor_id=actor.id,
                request_key=request_key, request_fingerprint=fingerprint,
                prompt=self.security.seal(""), model=previous.model,
                workflow_id=f"taskonaut-turn-{turn_id}", connections=previous.connections,
                deferred_results=self.security.seal(results),
            )
            claimed = await db.scalar(update(Session).where(
                Session.id == session.id, Session.active_turn == previous.id, Session.status == "waiting",
            ).values(active_turn=turn_id, status="queued", updated_at=now()).returning(Session.id))
            if claimed is None:
                raise HTTPException(409, "Another response already resumed this request.")
            wait.finish_resume(wait_resolution, turn)
            from .browser_login import handoff_login_control
            await handoff_login_control(self, db, actor, previous, results)
            db.add(turn)
            await db.flush()
            await self.graphs.resume(db, previous, turn)
            from .performance import admission
            admission(
                db, turn, received_at or admitted_at or turn.created_at,
                source="http" if received_at else "admission", surface=session.surface,
            )
            await self._bind_product_grant(
                db, turn, product_grant, inherited=await db.get(ProductTurnAuthority, previous.id),
            )
            if reply is not None:
                db.add(Message(
                    session_id=session.id, turn_id=turn.id, author_id=actor.id,
                    role="user", content=self.security.seal(reply.authored_text), identity=f"user:{turn.id}",
                ))
                from .message_sources import record_source
                await record_source(self, db, f"user:{turn.id}", reply)
            if member is not None:
                await self.swarms.bind(db, mission, turn, generated=True)
            automated = await db.get(ProductAutomationTurn, previous.id)
            if automated is None:
                await self.goals.bind(db, turn, resumed_from=previous.id)
            delegated = await db.get(DelegatedTurn, previous.id)
            if delegated is not None:
                db.add(DelegatedTurn(turn_id=turn.id, session_id=delegated.session_id))
            from .agent_messages import resume_mail
            completed_agents = await resume_mail(db, self, previous, turn)
            if original.scope.background_delegation:
                from .delegation import bind_background_resume
                original.scope.background_agents = [
                    child for child in original.scope.background_agents if child not in completed_agents
                ]
                await bind_background_resume(self, db, previous, turn, original.scope)
            if automated is not None:
                db.add(ProductAutomationTurn(turn_id=turn.id, origin_turn_id=automated.origin_turn_id))
            previous.status = "resumed"
            return turn

    async def heal_orphaned_running_sessions(self) -> int:
        """Reset sessions left in `running` without an active or non-terminal turn."""
        terminal_turns = ("completed", "failed", "stopped", "included", "resumed")
        non_terminal = select(Turn.id).where(
            Turn.session_id == Session.id,
            Turn.status.not_in(terminal_turns),
        ).exists()
        healed = 0
        async with self.sessions.begin() as db:
            sessions = list((await db.scalars(
                select(Session).where(
                    Session.deleted.is_(False),
                    Session.status == "running",
                    Session.active_turn.is_(None),
                    ~non_terminal,
                )
            )).all())
            for session in sessions:
                session.status = "idle"
                healed += 1
                included_turns = list((await db.scalars(
                    select(Turn).where(
                        Turn.session_id == session.id,
                        Turn.status == "included",
                        Turn.finished_at.is_(None),
                    )
                )).all())
                stamp = session.updated_at or now()
                for turn in included_turns:
                    turn.finished_at = stamp
        return healed

    async def clear_deleted_session_goals(self) -> int:
        """Clear open/paused/blocked goals attached to deleted sessions."""
        cleared = 0
        async with self.sessions.begin() as db:
            goals = list((await db.scalars(
                select(Goal).join(Session, Session.id == Goal.session_id).where(
                    Session.deleted.is_(True),
                    Goal.status.in_(("active", "paused", "blocked")),
                )
            )).all())
            for goal in goals:
                goal.status = "cleared"
                goal.reason = "Session deleted."
                goal.checked_at = now()
                cleared += 1
        return cleared

    async def archive_stale_sessions(
        self, *, reference_time: datetime | None = None, limit: int = 100,
    ) -> int:
        """Archive stale idle/failed/stopped sessions per bucket without deleting history."""
        current_time = reference_time or datetime.now(UTC)
        settings = self.settings
        failed_statuses = ("failed", "stopped")
        buckets = (
            (
                Session.surface == "automation",
                Session.status.in_(failed_statuses),
                settings.session_auto_archive_automation_failed_hours,
            ),
            (
                Session.surface == "automation",
                Session.status == "idle",
                settings.session_auto_archive_automation_idle_hours,
            ),
            (
                Session.surface == "slack",
                Session.status.in_(failed_statuses),
                settings.session_auto_archive_slack_failed_hours,
            ),
            (
                Session.surface == "slack",
                Session.status == "idle",
                settings.session_auto_archive_slack_idle_hours,
            ),
            (
                Session.surface.not_in(("automation", "slack")),
                Session.status.in_(failed_statuses),
                settings.session_auto_archive_web_failed_hours,
            ),
            (
                Session.surface.not_in(("automation", "slack")),
                Session.status == "idle",
                settings.session_auto_archive_web_idle_hours,
            ),
        )
        enabled_buckets = [bucket for bucket in buckets if bucket[2] > 0]
        if not enabled_buckets or limit <= 0:
            return 0
        terminal_turns = ("completed", "failed", "stopped", "included", "resumed")
        non_terminal = select(Turn.id).where(
            Turn.session_id == Session.id,
            Turn.status.not_in(terminal_turns),
        ).exists()
        open_goal = select(Goal.session_id).where(
            Goal.session_id == Session.id,
            Goal.status.in_(("active", "paused", "blocked")),
        ).exists()
        pinned = select(SessionPreference.session_id).where(
            SessionPreference.session_id == Session.id,
            SessionPreference.pinned.is_(True),
        ).exists()
        pending_effect = select(Effect.id).where(
            Effect.session_id == Session.id,
            Effect.state == "pending",
        ).exists()
        archived = 0
        archived_at = current_time.isoformat()
        async with self.sessions.begin() as db:
            for surface_clause, status_clause, hours in enabled_buckets:
                remaining = limit - archived
                if remaining <= 0:
                    break
                cutoff = current_time - timedelta(hours=hours)
                cutoff_iso = cutoff.isoformat()
                candidates = list((await db.scalars(
                    select(Session).where(
                        Session.archived.is_(False),
                        Session.deleted.is_(False),
                        Session.active_turn.is_(None),
                        surface_clause,
                        status_clause,
                        Session.updated_at <= cutoff_iso,
                        ~non_terminal,
                        ~open_goal,
                        ~pinned,
                        ~pending_effect,
                    ).order_by(Session.updated_at.asc()).limit(remaining)
                )).all())
                for session in candidates:
                    try:
                        updated = datetime.fromisoformat(session.updated_at)
                    except (TypeError, ValueError):
                        continue
                    if updated.tzinfo is None:
                        updated = updated.replace(tzinfo=UTC)
                    if current_time - updated < timedelta(hours=hours):
                        continue
                    session.archived = True
                    archived += 1
                    latest_turn_id = await db.scalar(
                        select(Turn.id)
                        .where(Turn.session_id == session.id)
                        .order_by(Turn.created_at.desc(), Turn.id.desc())
                        .limit(1)
                    )
                    if latest_turn_id is not None:
                        db.add(Event(
                            session_id=session.id,
                            turn_id=latest_turn_id,
                            kind="session_auto_archived",
                            identity=f"session-auto-archived:{session.id}:{cutoff_iso}",
                            content=json.dumps({
                                "surface": session.surface,
                                "status": session.status,
                                "cutoff_hours": hours,
                                "archived_at": archived_at,
                            }),
                        ))
        return archived
