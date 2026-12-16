"""Explicit, read-only product identity authority for the Pydantic core.

Integration contract (the caller owns activation and reviewed schema migrations):

* Standalone mode keeps its current Security/Database path and no adapter.
* Existing-product mode supplies app.config.Settings with the ORIGINAL explicit
  SESSION_SECRET and raw Fernet ENCRYPTION_KEY, plus an existing AsyncEngine.
  No Store, login enrollment, schema initialization or agent runtime is imported.
* API actor dependency:
    principal = await identity.authenticate(request, mutation=is_mutation)
    Read requests first use read_native_user in a read session. Missing native
    users and mutations use project_native_user in a write transaction.
    return user
  Return principal.csrf_token from /me. The browser can send the same verified
  token as both x-csrf-token and X-Taskonaut-CSRF. Exact legacy Origin remains required.
  Recheck identity.require_request_current(request) before returning sensitive
  data after awaits; long-lived streams must recheck the saved grant repeatedly.
* At the START of Database._submit's existing transaction:
    grant = getattr(actor, "product_grant", None)
    await identity.authorize_admission(db, grant)
  Retain the native enabled/auth_version and session/turn fences. Persist grant
  with the turn and PreparedTurn/RunScope; never reconstruct it from a mirror.
* Database.authorize_scope, called by the existing native activity interceptor,
  compares scope.product_grant with the immutable turn binding, then calls
  identity.authorize_admission in the same native SQL session on EVERY business
  activity attempt, tool/model call and resumed approval. Missing grants fail
  closed in product mode. Existing evidence-only settlement may still record a
  confirmed result after revocation; it grants no authority to perform new work.
  This is a live activity-side check, not a workflow-replayed authorization result.
* Product IDs are not UUIDs: widen native User.id and all user-ID/FK columns to
  at least 512 characters before activation. Never truncate, hash or reassign IDs.
* UserRoles owns organization roles. Named local accounts own their credentials,
  role and revocation epoch in taskonaut_users. Never project over these rows.

``legacy_security.decrypt`` reads explicitly legacy-tagged ciphertext only.
Native Security derives a different key and uses a different session salt.
Do not try both decoders or exchange cookies between those formats.

The legacy users schema currently has no enabled/auth_version columns. Existing
columns, if present, are honored; live user_roles revisions, account deletion,
login policy and Access bindings are checked regardless. Native local controls
are read on every check when present. Upstream IdP revocation still follows the
existing validated assertion/cookie policy; this is not an IdP introspection API.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Protocol, cast

from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired
from sqlalchemy import inspect, select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from .models import User

if TYPE_CHECKING:
    from app.config import Settings as ProductSettings


class ProductAuthorityBusy(SQLAlchemyError):
    """A transient gate wait, never an authorization denial or permission change."""


@dataclass(frozen=True)
class ProductGrant:
    user_id: str
    authority_version: str


class _GrantedUser(Protocol):
    product_grant: ProductGrant
    product_principal: ProductPrincipal | None


@dataclass(frozen=True)
class ProductPrincipal:
    id: str
    kind: str
    method: str
    email: str
    name: str
    role: str
    enabled: bool
    authority_version: str
    linked_user_id: str | None = None
    csrf_token: str = field(default="", repr=False, compare=False)
    account_created_at: str = field(default="", repr=False)
    native_auth_version: int = field(default=1, repr=False)
    role_revision: int = field(default=0, repr=False)
    # Request-only machine binding. A short-lived access token authenticates the
    # caller; these values are never stored as a second credential or replayed.
    token_deadline: str | None = field(default=None, repr=False, compare=False)
    delegation_id: str | None = field(default=None, repr=False, compare=False)

    @property
    def individual(self) -> bool:
        return ((self.kind == "local" and self.method == "password")
                or (self.kind in {"google", "cloudflare", "oidc"} and self.method in {"oidc", "cloudflare"}))

    @property
    def machine(self) -> bool:
        return self.kind == "machine"

    @property
    def grant(self) -> ProductGrant:
        return ProductGrant(self.id, self.authority_version)


class SlackAuthority(Protocol):
    async def current(
        self, db: AsyncSession, row: Mapping[str, Any], controls: tuple[bool, int],
    ) -> ProductPrincipal: ...


class _RoleConnection:
    """Adapt the shared role/revision query to this async SQL session."""

    def __init__(self, session: Any, table: str):
        self.session, self.table = session, table

    def execute(self, statement: str, parameters: tuple[str, ...]):
        if statement != "SELECT role,revision FROM user_roles WHERE email=?" or len(parameters) != 1:
            raise RuntimeError("The product role query changed; review its identity adapter.")
        return self.session.execute(
            text(f"SELECT role,revision FROM {self.table} WHERE email=:email"), {"email": parameters[0]},
        ).mappings()


class _AuthorityConnection:
    """Run the shared synchronous readiness evaluator inside an async transaction."""

    def __init__(self, session: Any, schema: str | None, *, lock_controls: bool = False):
        self.session, self.schema, self.lock_controls = session, schema, lock_controls

    def execute(self, statement: str, parameters: tuple = ()):
        if self.schema:
            # The shared readiness evaluator and policy owner read and write these
            # tables; the adapter connection's search_path is not the tenant.
            statement = re.sub(
                r'\b(users|user_roles|external_identities|authentication_policy|login_states)\b',
                lambda match: f'"{self.schema}"."{match.group()}"', statement,
            )
        if self.lock_controls and '"taskonaut_users"' in statement:
            statement += ' FOR UPDATE'
        pieces = statement.split('?')
        if len(pieces) != len(parameters) + 1:
            raise ValueError('Unexpected authority query parameters.')
        sql = pieces[0] + ''.join(f':p{index}{part}' for index, part in enumerate(pieces[1:]))
        return self.session.execute(text(sql), {f'p{i}': value for i, value in enumerate(parameters)}).mappings()


class ProductIdentityAdapter:
    session_cookie = "workspace_session"
    csrf_header = "x-csrf-token"
    delegation_header = "x-taskonaut-delegation"

    def __init__(
        self,
        legacy_settings: ProductSettings,
        source_engine: AsyncEngine,
        *,
        schema: str | None = None,
        native_engine: AsyncEngine | None = None,
        oidc: Any | None = None,
    ):
        # Lazy imports keep the standalone native package independent of app/.
        from app.cloudflare_access import CloudflareAccess
        from app.security import Security
        from app.user_roles import UserRoles

        if not legacy_settings.session_secret or not legacy_settings.encryption_key:
            raise ValueError("Product identity requires explicit legacy SESSION_SECRET and Fernet ENCRYPTION_KEY.")
        backend = source_engine.dialect.name
        if backend not in {"postgresql", "sqlite"}:
            raise ValueError("Unsupported product identity database.")
        uri = source_engine.url.query.get("uri")
        if backend == "sqlite" and (
            source_engine.url.query.get("mode") != "ro"
            or not isinstance(uri, str) or uri.lower() != "true"
        ):
            raise ValueError("SQLite product identity sources must use mode=ro; no empty-database fallback.")
        self.schema = schema or (legacy_settings.taskonaut_database_schema if backend == "postgresql" else None)
        if self.schema is not None and not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", self.schema):
            raise ValueError("Invalid product identity schema.")
        self.settings = legacy_settings
        self.source_engine = source_engine
        self.native_engine = native_engine or source_engine
        self.native_schema = legacy_settings.taskonaut_native_schema
        if backend == 'postgresql' and (not self.native_schema or not re.fullmatch(r'[a-z][a-z0-9_]{0,62}', self.native_schema)):
            raise ValueError('An explicit native schema is required for product authority.')
        if backend == 'postgresql':
            source, native = source_engine.url, self.native_engine.url
            if (source.host, source.port or 5432, source.database) != (native.host, native.port or 5432, native.database):
                raise ValueError('Product authority requires one PostgreSQL database.')
        self._controls_engine: AsyncEngine | None = None
        self.slack_authority: SlackAuthority | None = None
        # The existing configured OIDC discovery/JWKS/PyJWT owner validates
        # machine access tokens. No second token store or signing key exists.
        self.oidc = oidc
        # No role service is attached here: Security handles signed-session and
        # CSRF validation without blocking SQL. Current roles are resolved below
        # through the unchanged UserRoles.role_in implementation.
        self.legacy_security = Security(legacy_settings)
        self.roles = UserRoles(SimpleNamespace(schema_updates=False), legacy_settings)
        self.access = CloudflareAccess(legacy_settings)

    def _table(self, name: str) -> str:
        return f'"{self.schema}"."{name}"' if self.schema else f'"{name}"'

    @asynccontextmanager
    async def _reader(self, engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
        async with engine.connect() as connection, connection.begin():
            if engine.dialect.name == "postgresql":
                await connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                await connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
                await connection.execute(text(
                    "SELECT pg_advisory_xact_lock_shared(726941, CAST(CAST(:schema AS regnamespace) AS oid)::int)"
                ), {"schema": self.schema})
            async with AsyncSession(bind=connection, expire_on_commit=False) as db:
                yield db

    async def _native_controls(self, user_id: str, db: AsyncSession | None = None, *, lock: bool = False) -> tuple[bool, int]:
        async def read(session: AsyncSession) -> tuple[bool, int]:
            connection = await session.connection()
            if connection.dialect.name == 'postgresql':
                row = (await session.execute(text(
                    f'SELECT enabled,auth_version FROM "{self.native_schema}"."taskonaut_users" WHERE id=:id'
                    + (' FOR UPDATE' if lock else '')
                ), {'id': user_id})).first()
                return (bool(row.enabled) and row.auth_version >= 1, row.auth_version) if row else (True, 1)
            if self._controls_engine is not connection.engine:
                schema = User.__table__.schema
                if connection.dialect.name == "postgresql" and schema is None:
                    schema = await connection.scalar(text("SELECT current_schema()"))
                exists = await connection.run_sync(
                    lambda conn: inspect(conn).has_table(User.__tablename__, schema=schema)
                )
                if not exists:
                    return True, 1
                # Cache only positive schema discovery, never account authority.
                # A later missing table fails the SELECT below closed.
                self._controls_engine = connection.engine
            row = (await session.execute(select(User.enabled, User.auth_version).where(User.id == user_id))).first()
            return (bool(row.enabled), row.auth_version) if row else (True, 1)

        if db is not None:
            return await read(db)
        async with self._reader(self.native_engine) as session:
            return await read(session)

    @staticmethod
    def source_user_enabled(row: Mapping[str, Any], enabled: bool = True) -> bool:
        from app.authentication import source_user_enabled

        return enabled and source_user_enabled(row)

    def _authority_version(self, authority: dict[str, Any]) -> str:
        return hmac.new(
            self.legacy_security.secret.encode(),
            json.dumps(authority, sort_keys=True, separators=(",", ":")).encode(),
            hashlib.sha256,
        ).hexdigest()

    async def _current(self, db: AsyncSession, user_id: str, controls: tuple[bool, int]) -> ProductPrincipal:
        row = (await db.execute(
            text(f"SELECT * FROM {self._table('users')} WHERE id=:id"), {"id": user_id},
        )).mappings().first()
        if row is None:
            raise HTTPException(401, "The product account is no longer available.")
        kind, email = row["kind"], (row["email"] or "").strip().lower()
        enabled = self.source_user_enabled(dict(row), controls[0])
        if kind == "slack":
            if self.slack_authority is None:
                raise HTTPException(401, "Signed Slack authority is not configured.")
            return await self.slack_authority.current(db, dict(row), (enabled, controls[1]))
        policy = None
        if kind != 'machine':
            result = (await db.execute(text(
                f'SELECT login_policy,revision FROM {self._table("authentication_policy")} WHERE id=1'
            ))).mappings().first()
            from app.authentication import MODES, AuthenticationPolicy
            if not result or result['login_policy'] not in MODES or type(result['revision']) is not int or result['revision'] < 1:
                raise HTTPException(503, 'Current authentication policy is unavailable.')
            policy = AuthenticationPolicy(result['login_policy'], result['revision'])
        revision = 0
        binding = None
        if kind in {"google", "cloudflare", "oidc"}:
            if policy is None:
                raise HTTPException(503, 'Current authentication policy is unavailable.')
            if not self.roles.eligible(email):
                raise HTTPException(401, "The product account is outside the allowed organization.")
            if self.settings.cloudflare_access_login and policy.permits('oidc'):
                method, issuer = 'cloudflare', self.access.issuer
            elif self.settings.oidc_enabled() and policy.permits('oidc'):
                method, issuer = 'oidc', self.settings.oidc_issuer
            else:
                raise HTTPException(401, "This product sign-in method is no longer enabled.")
            binding = (await db.execute(text(
                f"SELECT issuer,subject,email,user_id FROM {self._table('external_identities')} "
                "WHERE issuer=:issuer AND user_id=:id"
            ), {'issuer': issuer, 'id': user_id})).mappings().first()
            if binding is None or binding['email'] != email:
                raise HTTPException(401, 'The external account mapping requires review.')
            role, revision = await db.run_sync(
                lambda session: self.roles.role_and_revision_in(
                    _RoleConnection(session, self._table("user_roles")), email,
                )
            )
        elif kind == "local" and user_id.startswith("local:") and not email and self.schema:
            if not policy or not policy.permits("password") or self.settings.cloudflare_access_login:
                raise HTTPException(401, "Local sign-in is disabled.")
            account = (await db.execute(text(
                f'SELECT role,display_name FROM "{self.native_schema}".taskonaut_users '
                'WHERE id=:id AND enabled AND auth_version=:epoch'
            ), {"id": user_id, "epoch": controls[1]})).one_or_none()
            if account is None:
                raise HTTPException(401, "This local account is unavailable.")
            method, role = "password", account.role
        elif kind == "machine":
            # The canonical machine account is a non-admin service principal.
            # Its exact issuer/client/audience/subject binding is configuration,
            # not a JWT claim, so a token cannot select its own authority.
            if (user_id != self.settings.oidc_machine_user_id or email
                    or not self.settings.oidc_machine_client_id
                    or not self.settings.oidc_machine_audience
                    or not self.settings.oidc_machine_subject or not self.settings.oidc_enabled()):
                raise HTTPException(401, "The machine account binding requires review.")
            method, issuer = "oidc", self.settings.oidc_issuer
            role, revision = "member", 0
        else:
            # Slack accounting links are not individual login identities.
            raise HTTPException(401, "An existing individual product account is required.")
        if role not in {"admin", "member"} or not enabled:
            raise HTTPException(401, "The product account is disabled or invalid.")
        authority = {
            "id": user_id, "kind": kind, "method": method, "email": email, "role": role,
            "account_created_at": row["created_at"],
            "role_revision": revision, "native_auth_version": controls[1],
            "source_versions": {key: row[key] for key in ("auth_version", "session_version") if key in row},
            "binding": dict(binding) if binding else None,
            "machine": {
                "client_id": self.settings.oidc_machine_client_id,
                "audience": self.settings.oidc_machine_audience,
                "subject": self.settings.oidc_machine_subject,
                "user_id": self.settings.oidc_machine_user_id,
            } if kind == "machine" else None,
            "policy": {
                'oidc_policy': self.legacy_security.oidc_policy(),
                "domains": sorted(self.settings.organization_domains()),
                "access_audience": self.settings.cloudflare_access_audience,
            },
        }
        if policy is not None:
            authority['policy_revision'] = policy.revision
        version = self._authority_version(authority)
        return ProductPrincipal(
            id=user_id, kind=kind, method=method, email=email,
            name=account.display_name if kind == "local" else row["name"] or email or user_id,
            role=role, enabled=True, authority_version=version, linked_user_id=row.get("linked_user_id"),
            account_created_at=row["created_at"], native_auth_version=controls[1],
            role_revision=revision,
        )

    async def current(self, user_id: str) -> ProductPrincipal:
        try:
            async with self._reader(self.source_engine) as db:
                controls = await self._native_controls(user_id, db) if self.schema else await self._native_controls(user_id)
                return await self._current(db, user_id, controls)
        except SQLAlchemyError:
            raise HTTPException(503, "Current product authority is unavailable.") from None

    @staticmethod
    def _grant(value: ProductGrant | ProductPrincipal | None) -> ProductGrant:
        grant = value.grant if isinstance(value, ProductPrincipal) else value
        if not isinstance(grant, ProductGrant) or not grant.user_id or not re.fullmatch(
            r"[0-9a-f]{64}", grant.authority_version,
        ):
            raise HTTPException(401, "A saved product authority grant is required.")
        return grant

    async def require_current(self, grant: ProductGrant | ProductPrincipal | None) -> ProductPrincipal:
        grant = self._grant(grant)
        principal = await self.current(grant.user_id)
        if not hmac.compare_digest(principal.authority_version, grant.authority_version):
            raise HTTPException(401, "Product authority changed; fresh authorization is required.")
        return principal

    async def verified_individual_owner(self, db: AsyncSession, actor_id: str) -> str | None:
        """Resolve a verified relationship, never issue an owner's authority.

        Caller retains its admitted Slack actor grant and canonical writer lock.
        Accounting/manual links alone are deliberately not an authentication path.
        """
        from app.identities import PROFILE_MAX_AGE_SECONDS

        if not (self.settings.oidc_enabled() or self.settings.cloudflare_access_login):
            return None
        actor = (await db.execute(text(
            f"SELECT * FROM {self._table('users')} WHERE id=:id AND kind='slack'",
        ), {"id": actor_id})).mappings().first()
        if (
            actor is None or not actor.get("profile_eligible") or actor.get("profile_conflict")
            or not actor.get("email") or actor.get("link_status") in {"review", "email_changed", "ineligible"}
        ):
            return None
        try:
            age = (datetime.now(UTC) - datetime.fromisoformat(actor["profile_checked_at"])).total_seconds()
        except (TypeError, ValueError):
            return None
        if not 0 <= age < PROFILE_MAX_AGE_SECONDS or not self.roles.eligible(actor["email"]):
            return None
        owners = (await db.execute(text(
            f"SELECT id FROM {self._table('users')} WHERE kind IN ('google','cloudflare','oidc') AND email=:email",
        ), {"email": actor["email"]})).scalars().all()
        if len(owners) != 1 or not (await self._native_controls(owners[0], db))[0]:
            return None
        return owners[0]

    async def individual_for_admission(self, db: AsyncSession, raw_grant: ProductGrant) -> ProductPrincipal:
        """Capture individual authority during an explicit authenticated action.

        Retain the raw actor/scope/effect as provenance. This is never a schedule
        or replay-time resolver: future work must reuse the returned saved grant.
        No source account is created, and accounting links are not sufficient.
        """
        principal = await self.authorize_admission(db, raw_grant)
        if principal.individual:
            return principal
        if principal.kind != "slack" or principal.method != "slack":
            raise HTTPException(403, "An independently verified individual is required.")
        owner = await self.verified_individual_owner(db, principal.id)
        if owner is None:
            raise HTTPException(403, "A fresh, unambiguous verified individual relationship is required.")
        await db.scalar(select(User).where(User.id == owner).with_for_update(read=True))
        individual = await self._current(db, owner, await self._native_controls(owner, db))
        if not individual.individual:
            raise HTTPException(403, "The linked account is not an eligible individual.")
        return individual

    async def authenticate_machine(
        self, request: Request, authorization: str, *, admin: bool = False,
    ) -> ProductPrincipal:
        """Authenticate one explicit machine bearer token; never a browser session."""
        from dataclasses import replace

        from jwt import PyJWTError

        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "A bearer machine token is required.")
        if admin:
            raise HTTPException(403, "A machine principal is not an organization administrator.")
        if self.oidc is None or not getattr(self.oidc, "machine_configured", False):
            raise HTTPException(401, "Machine access is not configured.")
        try:
            assertion = await self.oidc.verify_machine_access(authorization[len("Bearer "):].strip())
        except (PyJWTError, ValueError, TypeError):
            raise HTTPException(401, "A valid machine access token is required.") from None
        if (
            assertion.issuer != self.settings.oidc_issuer
            or assertion.client_id != self.settings.oidc_machine_client_id
            or assertion.audience != self.settings.oidc_machine_audience
            or assertion.subject != self.settings.oidc_machine_subject
        ):
            raise HTTPException(401, "The machine token binding changed.")
        principal = await self.current(self.settings.oidc_machine_user_id)
        if not principal.machine or principal.role != "member":
            raise HTTPException(403, "A non-administrator machine principal is required.")
        deadline = datetime.fromtimestamp(assertion.expires_at, UTC)
        if datetime.now(UTC) >= deadline:
            raise HTTPException(401, "The machine access token expired.")
        delegation = request.headers.get(self.delegation_header, "")
        if delegation and not re.fullmatch(r"[0-9a-f]{64}", delegation):
            raise HTTPException(400, "Invalid execution delegation.")
        return replace(
            principal, csrf_token="", token_deadline=deadline.isoformat(),
            delegation_id=delegation or None,
        )

    async def access_identity(self, request: Request) -> dict | None:
        from app.cloudflare_access import AccessUnavailable
        from jwt import PyJWTError

        if not self.access.enabled:
            return None
        try:
            return await self.access.check(
                "/api/product/identity", "GET", request.headers.get("cf-access-jwt-assertion", ""),
            )
        except AccessUnavailable:
            raise HTTPException(503, "Access verification is temporarily unavailable.") from None
        except (PyJWTError, ValueError, TypeError):
            raise HTTPException(401, "A valid product Access assertion is required.") from None

    async def external_principal(self, identity: Mapping[str, str]) -> ProductPrincipal:
        async with self._reader(self.source_engine) as db:
            binding = (await db.execute(text(
                f"SELECT user_id FROM {self._table('external_identities')} "
                "WHERE issuer=:issuer AND subject=:subject AND email=:email"
            ), {
                "issuer": identity["issuer"], "subject": identity["sub"], "email": identity["email"],
            })).mappings().first()
            if binding is None:
                raise HTTPException(401, "This external identity must be enrolled by the product first.")
            user_id = binding["user_id"]
            controls = await self._native_controls(user_id, db) if self.schema else await self._native_controls(user_id)
            return await self._current(db, user_id, controls)

    async def authenticate(self, request: Request, *, mutation: bool = False, admin: bool = False) -> ProductPrincipal:
        from dataclasses import replace

        authorization = request.headers.get("authorization")
        if authorization is not None:
            # An explicit machine header is the only machine path. Never fall
            # back to a cookie, a raw JWT, or another authorization scheme.
            principal = await self.authenticate_machine(request, authorization, admin=admin)
            request.state.product_identity_grant = principal.grant
            return principal

        # Ignore even prepopulated state: the assertion must be checked here.
        verified = Request({**request.scope, "state": {}})
        access_identity = await self.access_identity(request)
        if self.settings.cloudflare_access_login:
            try:
                info = self.legacy_security.signer.loads(
                    request.cookies.get(self.session_cookie, ""), max_age=43200,
                )
            except (BadSignature, SignatureExpired):
                info = None
            if (
                not access_identity or not isinstance(info, dict) or info.get("method") != "cloudflare"
                or info.get("identity") != access_identity
                or info.get("audience") != self.settings.cloudflare_access_audience
                or not isinstance(info.get("sid"), str) or not info["sid"]
            ):
                raise HTTPException(401, "Use an existing verified product sign-in.")
            verified.state.access_session = info
        info = self.legacy_security.cookie_info(verified)
        if not info:
            raise HTTPException(401, "Sign in to the product.")
        sid = info['sid']
        if mutation:
            self.legacy_security.check_origin(request)
            if not hmac.compare_digest(request.headers.get('x-csrf-token', ''), self.legacy_security.csrf(sid)):
                raise HTTPException(403, 'Refresh the page and try again.')
        method = info["method"]
        if method in {'oidc', 'cloudflare'}:
            identity = info['identity']
            if method == 'cloudflare' and access_identity is None:
                raise HTTPException(401, "A verified Access identity is required.")
            principal = await self.external_principal(identity)
        else:
            principal = await self.current(info["user_id"])
            if principal.native_auth_version != info["auth_version"] or principal.role != info["role"]:
                raise HTTPException(401, "Your access changed. Sign in again.")
        if method in {"oidc", "cloudflare"} and principal.email != info["identity"]["email"].strip().lower():
            raise HTTPException(401, "The product identity mapping changed.")
        if principal.method != method:
            raise HTTPException(401, "The product sign-in method changed.")
        if admin and principal.role != "admin":
            raise HTTPException(403, "An organization administrator must perform this action.")
        request.state.product_identity_grant = principal.grant
        return replace(principal, csrf_token=self.legacy_security.csrf(sid))

    async def require_request_current(self, request: Request) -> ProductPrincipal:
        return await self.require_current(getattr(request.state, "product_identity_grant", None))

    @asynccontextmanager
    async def _policy_transaction(self, *, write: bool):
        async with self.source_engine.connect() as connection, connection.begin():
            if connection.dialect.name == 'postgresql':
                await connection.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
                await connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
                lock = 'pg_advisory_xact_lock' if write else 'pg_advisory_xact_lock_shared'
                await connection.execute(text(
                    f'SELECT {lock}(726941, CAST(CAST(:schema AS regnamespace) AS oid)::int)'
                ), {'schema': self.schema})
            elif write:
                await connection.exec_driver_sql('BEGIN IMMEDIATE')
            async with AsyncSession(bind=connection, expire_on_commit=False) as db:
                yield db

    async def _policy_actor(self, db: AsyncSession, request: Request, *, mutation: bool):
        grant = self._grant(getattr(request.state, 'product_identity_grant', None))
        if request.headers.get('authorization') is not None:
            raise HTTPException(403, 'A browser administrator is required.')
        if self.settings.cloudflare_access_login:
            try:
                info = self.legacy_security.signer.loads(request.cookies.get(self.session_cookie, ''), max_age=43200)
            except (BadSignature, SignatureExpired):
                info = None
            if not isinstance(info, dict) or info.get('method') != 'cloudflare':
                raise HTTPException(401, 'Sign in to the product.')
        else:
            info = self.legacy_security.cookie_info(request)
        if not info or not isinstance(info.get('sid'), str) or not info['sid']:
            raise HTTPException(401, 'Sign in to the product.')
        if mutation:
            self.legacy_security.check_origin(request)
            if not hmac.compare_digest(request.headers.get('x-csrf-token', ''), self.legacy_security.csrf(info['sid'])):
                raise HTTPException(403, 'Refresh the page and try again.')
        controls = await self._native_controls(grant.user_id, db, lock=mutation)
        principal = await self._current(db, grant.user_id, controls)
        if not hmac.compare_digest(principal.authority_version, grant.authority_version):
            raise HTTPException(401, 'Product authority changed; sign in again.')
        method = info.get('method', 'password')
        if principal.method != method or principal.role != 'admin' or principal.machine:
            raise HTTPException(403, 'A browser administrator is required.')
        if method in ('oidc', 'cloudflare'):
            identity = info.get('identity', {})
            binding = (await db.execute(text(
                f'SELECT user_id FROM {self._table("external_identities")} '
                'WHERE issuer=:issuer AND subject=:subject AND email=:email'
            ), {'issuer': identity.get('issuer'), 'subject': identity.get('sub'), 'email': identity.get('email')})).scalar()
            if binding != principal.id:
                raise HTTPException(401, 'The product identity mapping changed.')
        elif principal.id != info.get("user_id") or principal.native_auth_version != info.get("auth_version"):
            raise HTTPException(401, 'The product identity mapping changed.')
        return principal

    async def _policy_snapshot(self, db: AsyncSession, *, lock_controls: bool = False):
        from app.authentication import MODES, AuthenticationPolicy, readiness_in

        row = (await db.execute(text(
            f'SELECT login_policy,revision FROM {self._table("authentication_policy")} WHERE id=1'
        ))).mappings().first()
        if not row or row['login_policy'] not in MODES or type(row['revision']) is not int or row['revision'] < 1:
            raise HTTPException(503, 'Current authentication policy is unavailable.')
        local, sso = await db.run_sync(lambda session: readiness_in(
            _AuthorityConnection(session, self.schema, lock_controls=lock_controls and bool(self.schema)),
            self.settings, self.roles,
        ))
        return AuthenticationPolicy(row['login_policy'], row['revision']), local, sso

    async def authentication_state(self, request: Request):
        try:
            async with self._policy_transaction(write=False) as db:
                await self._policy_actor(db, request, mutation=False)
                return await self._policy_snapshot(db)
        except SQLAlchemyError:
            raise HTTPException(503, 'Current authentication policy is unavailable.') from None

    async def apply_authentication_policy(self, request: Request, mode: str, revision: int):
        from app.authentication import (
            PolicyConflict,
            PolicyError,
            PolicyNoAdministrator,
            PolicyNotConfigured,
            apply_policy_in,
        )

        if self.settings.cloudflare_access_login:
            raise HTTPException(422, 'Sign-in policy cannot be changed in this installation.')
        try:
            async with self._policy_transaction(write=True) as db:
                principal = await self._policy_actor(db, request, mutation=True)

                def mutate(session):
                    return apply_policy_in(
                        _AuthorityConnection(session, self.schema), self.settings, self.roles,
                        mode=mode, revision=revision, actor=principal.id,
                    )

                policy, local, sso, changed = await db.run_sync(mutate)
            reauthenticate = changed and not policy.permits(
                'password' if principal.method == 'local' else principal.method,
            )
            return policy, local, sso, reauthenticate
        except PolicyConflict as error:
            raise HTTPException(409, str(error)) from None
        except PolicyNotConfigured as error:
            raise HTTPException(422, str(error)) from None
        except PolicyNoAdministrator as error:
            raise HTTPException(409, str(error)) from None
        except PolicyError as error:
            raise HTTPException(422, str(error)) from None
        except SQLAlchemyError:
            raise HTTPException(503, 'Authentication policy could not be saved.') from None

    async def authorize_admission(
        self, db: AsyncSession, grant: ProductGrant | ProductPrincipal | None,
    ) -> ProductPrincipal:
        grant = self._grant(grant)
        bind = db.get_bind()
        source = self.source_engine.url
        target = bind.engine.url
        native = self.native_engine.url
        if (
            bind.dialect.name != "postgresql" or self.source_engine.dialect.name != "postgresql"
            or (source.host, source.port or 5432, source.database) !=
               (target.host, target.port or 5432, target.database)
            or (native.host, native.port or 5432, native.database) !=
               (target.host, target.port or 5432, target.database)
            or not db.in_transaction()
        ):
            raise HTTPException(503, "Product admission requires one explicit PostgreSQL transaction and database.")
        # This is the SAME lock namespace used by app.database.begin_write.
        # Shared read ownership allows native concurrency but serializes against
        # canonical role/mapping writers, including inserting an absent role row.
        try:
            await db.execute(text(
                "SELECT pg_advisory_xact_lock_shared(726941, CAST(CAST(:schema AS regnamespace) AS oid)::int)"
            ), {"schema": self.schema})
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) != "55P03":
                raise
            logging.getLogger(__name__).warning("Canonical authorization gate is busy: sqlstate=55P03")
            # The caller's transaction rolls back. Never retry a mutation or
            # turn contention into missing permission or an empty inventory.
            raise ProductAuthorityBusy("Account access is busy. Try again shortly.") from None
        principal = await self._current(db, grant.user_id, await self._native_controls(grant.user_id, db))
        if not hmac.compare_digest(principal.authority_version, grant.authority_version):
            raise HTTPException(401, "Product authority changed before admission.")
        return principal

    async def read_native_user(self, db: AsyncSession, principal: ProductPrincipal) -> User | None:
        """Use authenticated authority without updating the native profile cache."""
        user = await db.get(User, principal.id)
        if user is None:
            return None
        username = "product:" + hashlib.sha256(principal.id.encode()).hexdigest()
        if principal.kind != "local" and user.username != username:
            raise HTTPException(409, "Product identity conflicts with an existing native account.")
        if not user.enabled or user.auth_version != principal.native_auth_version:
            raise HTTPException(401, "Your access changed. Sign in again.")
        # Request-only values must never flush over a concurrent profile/revocation
        # write. The response middleware rechecks this original grant after awaits.
        db.expunge(user)
        user.display_name, user.role = principal.name[:200], principal.role
        granted = cast(_GrantedUser, user)
        granted.product_grant = principal.grant
        granted.product_principal = principal
        return user

    async def project_native_user(self, db: AsyncSession, principal: ProductPrincipal) -> User:
        """A native FK/profile cache, never the source of product authority."""
        backend = db.get_bind().dialect.name
        if backend not in {"postgresql", "sqlite"}:
            raise HTTPException(503, "Unsupported native identity projection database.")
        if backend == "postgresql":
            # Canonical writers already hold this transaction's source lock.
            # A second pool checkout can deadlock behind a competing writer.
            await db.connection()
            fresh = await self.authorize_admission(db, principal.grant)
        else:
            fresh = await self.require_current(principal.grant)
        if fresh.kind == "local":
            user = await db.scalar(select(User).where(User.id == fresh.id).with_for_update()
                                   .execution_options(populate_existing=True))
            if not user or not user.enabled or user.auth_version != fresh.native_auth_version:
                raise HTTPException(401, "Your access changed. Sign in again.")
            granted = cast(_GrantedUser, user)
            granted.product_grant = fresh.grant
            granted.product_principal = fresh
            return user
        username = "product:" + hashlib.sha256(fresh.id.encode()).hexdigest()
        insert = postgres_insert if backend == "postgresql" else sqlite_insert
        # Both ID and derived username are unique. Concurrent first projections
        # must arbitrate both indexes, then verify the exact canonical ID.
        await db.execute(insert(User).values(
            id=fresh.id, username=username, display_name=fresh.name[:200], role=fresh.role,
            password="!product-managed-no-native-password!", enabled=True, auth_version=1,
        ).on_conflict_do_nothing())
        user = await db.scalar(
            select(User).where(User.id == fresh.id).with_for_update().execution_options(populate_existing=True)
        )
        if user is None or user.username != username:
            raise HTTPException(409, "Product identity conflicts with an existing native account.")
        elif not user.enabled:
            raise HTTPException(401, "This native account is disabled.")
        else:
            if backend == "postgresql":
                # A local revocation could win while the projection waited for
                # this user row; recheck the epoch under the acquired row lock.
                fresh = await self.authorize_admission(db, principal.grant)
            user.display_name, user.role = fresh.name[:200], fresh.role
        # No preference, Slack identity, local disable or local epoch is reset.
        # This server-authored request context is intentionally not an ORM field.
        granted = cast(_GrantedUser, user)
        granted.product_grant = principal.grant
        granted.product_principal = principal
        return user
