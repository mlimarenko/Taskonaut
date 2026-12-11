"""Synthetic machine identity, delegation and revocation contracts.

These tests sign tokens with a locally generated RS256 key and never contact a
provider. They prove the token profile, principal binding, frozen admission
deadline, append-only revocation epoch and cross-scope denials.
"""

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import jwt
from app.config import Settings as ProductSettings
from app.oidc import OIDCSignIn
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.database import Database
from taskonaut.models import Base, ProductTurnAuthority, Session, Turn, User
from taskonaut.product_identity import (
    ProductGrant,
    ProductIdentityAdapter,
    ProductPrincipal,
)
from taskonaut.product_machine import admit, create, live_sessions, require, revoke
from taskonaut.product_machine_models import (
    ProductExecutionDelegation,
    ProductExecutionDelegationRevocation,
)
from taskonaut.product_machine_routes import routes as delegation_routes
from taskonaut.product_routes import ProductReadService
from taskonaut.product_routes import routes as history_routes
from taskonaut.product_schema import register_application_models

ISSUER = "https://keycloak.example.test/realms/main"
MACHINE_ID = "machine:" + "a" * 64
SUBJECT = "service-account-machine-opaque"
CLIENT = "taskonaut-machine"
AUDIENCE = "taskonaut-api"
KID = "test-key"


def bearer(token: str) -> Request:
    return Request({
        "type": "http", "method": "POST", "scheme": "https",
        "path": "/api/history/sessions", "query_string": b"",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
        "server": ("test.example.test", 443), "client": ("127.0.0.1", 1),
    })


class MachineIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_key = self.private_key.public_key()
        self.settings = ProductSettings(
            _env_file=None,
            oidc_issuer=ISSUER, oidc_client_id="taskonaut-web", oidc_client_secret="web-secret",
            oidc_allowed_endpoint_origins=["https://keycloak.example.test"],
            organization_allowed_domains="example.test",
            organization_admin_emails="admin@example.test",
            session_secret="s" * 32, encryption_key=Fernet.generate_key().decode(),
            oidc_machine_client_id=CLIENT, oidc_machine_audience=AUDIENCE,
            oidc_machine_subject=SUBJECT, oidc_machine_user_id=MACHINE_ID,
        )
        source = Path(self.directory.name) / "source.sqlite"
        self.source_path = source
        await self._sqlite(
            source,
            "CREATE TABLE users (id TEXT PRIMARY KEY, kind TEXT NOT NULL, email TEXT NOT NULL, "
            "name TEXT, created_at TEXT NOT NULL, enabled INTEGER, auth_version INTEGER)",
            "CREATE TABLE user_roles (email TEXT PRIMARY KEY, role TEXT NOT NULL, revision INTEGER NOT NULL)",
            "CREATE TABLE external_identities (issuer TEXT NOT NULL, subject TEXT NOT NULL, "
            "email TEXT NOT NULL, user_id TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(issuer,subject))",
            f"INSERT INTO users VALUES ('{MACHINE_ID}', 'machine', '', 'Machine Principal', "
            f"'{datetime.now(UTC).isoformat()}', 1, 1)",
        )
        self.source_engine = create_async_engine(
            f"sqlite+aiosqlite:///file:{source}?mode=ro&uri=true",
        )
        self.addAsyncCleanup(self.source_engine.dispose)
        owner = object.__new__(OIDCSignIn)
        owner.settings = self.settings
        owner.signing_key = self._signing_key
        self.identity = ProductIdentityAdapter(self.settings, self.source_engine, oidc=owner)

        register_application_models()
        self.native_engine = create_async_engine(
            f"sqlite+aiosqlite:///{self.directory.name}/native.sqlite",
        )
        self.addAsyncCleanup(self.native_engine.dispose)
        async with self.native_engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(User.__table__.insert().values(
                id=MACHINE_ID, username="product:machine", display_name="Machine Principal",
                password="", role="member", enabled=True, auth_version=1,
            ))
            await connection.execute(Session.__table__.insert().values(
                id="session-1", owner_id=MACHINE_ID, model="test-model", visibility="private",
            ))
            await connection.execute(Turn.__table__.insert().values(
                id="turn-1", session_id="session-1", actor_id=MACHINE_ID, request_key="request-1",
                request_fingerprint="f" * 64, prompt="prompt", model="test-model",
                workflow_id="taskonaut-turn-turn-1",
            ))
        self.db = async_sessionmaker(self.native_engine, expire_on_commit=False)

    @staticmethod
    async def _sqlite(path: Path, *statements: str) -> None:
        import sqlite3

        connection = sqlite3.connect(path)
        try:
            for statement in statements:
                connection.execute(statement)
            connection.commit()
        finally:
            connection.close()

    async def _signing_key(self, kid: str):
        if kid != KID:
            raise ValueError("Unknown OIDC signing key")
        return self.public_key

    def token(self, *, header=None, claims=None, remove=()) -> str:
        moment = int(datetime.now(UTC).timestamp())
        body = {
            "iss": ISSUER, "aud": AUDIENCE, "azp": CLIENT, "sub": SUBJECT,
            "typ": "Bearer", "iat": moment, "exp": moment + 300, "jti": "synthetic",
        }
        body.update(claims or {})
        for key in remove:
            body.pop(key, None)
        return jwt.encode(
            body, self.private_key, algorithm="RS256",
            headers={"alg": "RS256", "kid": KID, "typ": "at+jwt", **(header or {})},
        )

    async def authenticate(self, token: str, *, admin: bool = False) -> ProductPrincipal:
        return await self.identity.authenticate(bearer(token), admin=admin)

    def principal(self, *, seconds: int = 300, delegation: str | None = None) -> ProductPrincipal:
        return ProductPrincipal(
            id=MACHINE_ID, kind="machine", method="oidc", email="", name="Machine Principal",
            role="member", enabled=True, authority_version="a" * 64,
            token_deadline=(datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(),
            delegation_id=delegation,
        )

    async def test_machine_token_authenticates_a_non_admin_principal(self):
        principal = await self.authenticate(self.token())
        self.assertEqual(principal.id, MACHINE_ID)
        self.assertEqual((principal.kind, principal.role, principal.method), ("machine", "member", "oidc"))
        self.assertFalse(principal.individual)
        self.assertTrue(principal.machine)
        self.assertIsNotNone(principal.token_deadline)
        self.assertEqual(principal.csrf_token, "")
        with self.assertRaises(HTTPException) as denied:
            await self.authenticate(self.token(), admin=True)
        self.assertEqual(denied.exception.status_code, 403)

    async def test_history_reader_reuses_the_original_principal_but_rechecks_revocation(self):
        principal = await self.identity.authenticate(bearer(self.token()))
        user = User(id=principal.id, auth_version=principal.native_auth_version)
        runtime = SimpleNamespace(
            product_identity=self.identity, database=SimpleNamespace(user=AsyncMock(return_value=user)),
        )
        incoming, actor_user = None, user

        async def actor(request: Request) -> User:
            request.state.product_principal = incoming
            return actor_user

        app = FastAPI()
        app.include_router(history_routes(runtime, actor))
        page = {"sessions": [], "has_more": False, "next_offset": None}
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test") as client:
            with (
                patch.object(self.identity, "authenticate", wraps=self.identity.authenticate) as authenticate,
                patch.object(self.identity, "require_current", wraps=self.identity.require_current) as current,
                patch.object(ProductReadService, "native_list", AsyncMock(return_value=page)) as native,
                patch.object(ProductReadService, "native_search", AsyncMock(return_value=page)) as search,
                patch.object(ProductReadService, "native_recheck", AsyncMock(return_value=set())),
            ):
                path = "/api/history/sessions?source=native"
                self.assertEqual((await client.get(path)).status_code, 401)
                incoming = principal
                actor_user = User(id="other", auth_version=user.auth_version)
                self.assertEqual((await client.get(path)).status_code, 403)
                native.assert_not_awaited()

                actor_user = user
                response = await client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertIs(native.await_args.args[0].principal, principal)
                self.assertEqual(current.await_count, 2)

                async def revoke_during_read(*_args, **_kwargs):
                    await self._sqlite(self.source_path, f"UPDATE users SET enabled=0 WHERE id='{MACHINE_ID}'")
                    return {"sessions": [{"id": "never-release", "title": "Private marker"}],
                            "has_more": False, "next_offset": None}

                search.side_effect = revoke_during_read
                revoked = await client.get("/api/history/search?source=native&q=synthetic")
                self.assertEqual(revoked.status_code, 401)
                self.assertNotIn("Private marker", revoked.text)
                search.assert_awaited_once()
                self.assertEqual(current.await_count, 4)
                native.reset_mock()
                self.assertEqual((await client.get(path)).status_code, 401)
                native.assert_not_awaited()
            authenticate.assert_not_awaited()

    async def test_token_profile_rejects_wrong_binding_and_browser_tokens(self):
        moment = int(datetime.now(UTC).timestamp())
        rejected = {
            "id-token-header": self.token(header={"typ": "JWT"}),
            "missing-header-type": self.token(header={"typ": None}),
            "payload-type": self.token(claims={"typ": "ID"}),
            "wrong-issuer": self.token(claims={"iss": "https://other.example.test/realms/main"}),
            "wrong-audience": self.token(claims={"aud": "taskonaut-web"}),
            "audience-list-without-api": self.token(claims={"aud": ["account"]}),
            "wrong-client": self.token(claims={"azp": "taskonaut-web"}),
            "wrong-subject": self.token(claims={"sub": "another-service-account"}),
            "expired": self.token(claims={"iat": moment - 600, "exp": moment - 1}),
            "not-yet-valid": self.token(claims={"nbf": moment + 600}),
            "missing-azp": self.token(remove=("azp",)),
            "missing-sub": self.token(remove=("sub",)),
        }
        for name, token in rejected.items():
            with self.subTest(name=name), self.assertRaises(HTTPException) as error:
                await self.authenticate(token)
            self.assertEqual(error.exception.status_code, 401)
        with self.assertRaises(HTTPException) as scheme:
            await self.identity.authenticate(Request({
                "type": "http", "method": "POST", "scheme": "https", "path": "/api/history/sessions",
                "query_string": b"", "headers": [(b"authorization", b"JWT " + self.token().encode())],
                "server": ("test.example.test", 443), "client": ("127.0.0.1", 1),
            }))
        self.assertEqual(scheme.exception.status_code, 401)
        listed = await self.authenticate(self.token(claims={"aud": [AUDIENCE, "account"]}))
        self.assertEqual(listed.id, MACHINE_ID)

    async def test_bad_bearer_never_falls_back_to_a_browser_cookie(self):
        cookie = self.identity.legacy_security.signer.dumps(
            {"sid": "browser", "role": "admin", "method": "local"},
        )
        request = Request({
            "type": "http", "method": "POST", "scheme": "https", "path": "/api/history/sessions",
            "query_string": b"",
            "headers": [(b"authorization", b"Bearer not-a-token"),
                        (b"cookie", f"workspace_session={cookie}".encode())],
            "server": ("test.example.test", 443), "client": ("127.0.0.1", 1),
        })
        with self.assertRaises(HTTPException) as error:
            await self.identity.authenticate(request)
        self.assertEqual(error.exception.status_code, 401)

    async def test_machine_account_must_be_the_configured_non_person(self):
        async def current(user_id: str):
            return await self.identity.current(user_id)

        self.assertEqual((await current(MACHINE_ID)).role, "member")
        self.identity.settings = self.settings.model_copy(update={
            "oidc_machine_user_id": "machine:" + "b" * 64,
        })
        with self.assertRaises(HTTPException):
            await self.identity.current(MACHINE_ID)
        self.identity.settings = self.settings

        await self._sqlite(self.source_path, f"UPDATE users SET enabled=0 WHERE id='{MACHINE_ID}'")
        with self.assertRaises(HTTPException):
            await self.identity.current(MACHINE_ID)


class MachineDelegationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        register_application_models()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.directory.name}/native.sqlite")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(User.__table__.insert().values(
                id=MACHINE_ID, username="product:machine", display_name="Machine Principal",
                password="", role="member", enabled=True, auth_version=1,
            ))
            for index, (session_id, turn_id) in enumerate((
                ("session-1", "turn-1"), ("session-2", "turn-2"),
            )):
                await connection.execute(Session.__table__.insert().values(
                    id=session_id, owner_id=MACHINE_ID, model="test-model", visibility="private",
                ))
                await connection.execute(Turn.__table__.insert().values(
                    id=turn_id, session_id=session_id, actor_id=MACHINE_ID,
                    request_key=f"request-{index}", request_fingerprint="f" * 64,
                    prompt="prompt", model="test-model", workflow_id=f"taskonaut-turn-{turn_id}",
                ))
        self.db = async_sessionmaker(self.engine, expire_on_commit=False)

    def principal(self, *, seconds: int = 300, delegation: str | None = None) -> ProductPrincipal:
        return ProductPrincipal(
            id=MACHINE_ID, kind="machine", method="oidc", email="", name="Machine Principal",
            role="member", enabled=True, authority_version="a" * 64,
            token_deadline=(datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(),
            delegation_id=delegation,
        )

    async def delegation(
        self, *, readership: str = "outputs", operations=None, hours: int = 2,
        targets: tuple[str, ...] = ("session-1",),
    ):
        async with self.db.begin() as db:
            return await create(
                db, principal_id=MACHINE_ID, workflow_id="graph-1", revision=3,
                targets=targets,
                operations=frozenset(operations or {"create", "resume", "read", "notify"}),
                readership=readership,
                deadline=datetime.now(UTC) + timedelta(hours=hours),
            )

    async def test_admission_freezes_the_minimum_of_token_delegation_and_root(self):
        delegation = await self.delegation()
        async with self.db.begin() as db:
            delegated = await admit(
                db, self.principal(seconds=60), actor_id=MACHINE_ID, session_id="session-1",
                workflow_id="graph-1", revision=3, requested_deadline=None,
                delegation_id=delegation.id,
            )
            # The explicit delegation is the permission to outlive the token.
            self.assertEqual(
                datetime.fromisoformat(delegated.deadline), delegation.deadline,
            )
            self.assertEqual(delegated.delegation_id, delegation.id)
            self.assertEqual(delegated.delegation_epoch, 1)

            rooted = await admit(
                db, self.principal(seconds=3600), actor_id=MACHINE_ID, session_id="session-1",
                workflow_id="graph-1", revision=3,
                requested_deadline=datetime.now(UTC) + timedelta(minutes=5),
                delegation_id=delegation.id,
            )
            self.assertLess(
                datetime.fromisoformat(rooted.deadline),
                datetime.now(UTC) + timedelta(minutes=6),
            )

            token_only = await admit(
                db, self.principal(seconds=120), actor_id=MACHINE_ID, session_id="session-1",
                workflow_id="graph-1", revision=3, requested_deadline=None, delegation_id=None,
            )
            self.assertIsNone(token_only.delegation_id)
            self.assertLessEqual(
                datetime.fromisoformat(token_only.deadline),
                datetime.fromisoformat(self.principal(seconds=120).token_deadline),
            )

    async def test_cross_scope_workflow_target_and_operation_are_denied(self):
        delegation = await self.delegation()
        async with self.db.begin() as db:
            attempts = (
                {"session_id": "session-2", "workflow_id": "graph-1", "revision": 3},
                {"session_id": "session-1", "workflow_id": "graph-2", "revision": 3},
                {"session_id": "session-1", "workflow_id": "graph-1", "revision": 4},
            )
            for attempt in attempts:
                with self.subTest(attempt=attempt), self.assertRaises(HTTPException) as error:
                    await admit(
                        db, self.principal(), actor_id=MACHINE_ID,
                        requested_deadline=None, delegation_id=delegation.id, **attempt,
                    )
                self.assertEqual(error.exception.status_code, 403)
            with self.assertRaises(HTTPException):
                await admit(
                    db, self.principal(), actor_id="machine:" + "b" * 64,
                    session_id="session-1", workflow_id="graph-1", revision=3,
                    requested_deadline=None, delegation_id=delegation.id,
                )
        narrow = await self.delegation(operations={"read"})
        async with self.db.begin() as db:
            with self.assertRaises(HTTPException):
                await admit(
                    db, self.principal(), actor_id=MACHINE_ID, session_id="session-1",
                    workflow_id="graph-1", revision=3, requested_deadline=None,
                    delegation_id=narrow.id,
                )

    async def test_revocation_blocks_new_admission_resume_and_never_revives(self):
        delegation = await self.delegation()
        grant = ProductGrant(MACHINE_ID, "a" * 64)
        async with self.db.begin() as db:
            await Database._bind_product_grant(
                db, await db.get(Turn, "turn-1"), grant,
                self.principal(delegation=delegation.id),
                None, "graph-1", 3,
            )
            binding = await db.get(ProductTurnAuthority, "turn-1")
            self.assertEqual(binding.delegation_epoch, 1)
            await require(db, binding, operation="resume")
            await revoke(db, delegation.id, reason="synthetic")
            with self.assertRaises(HTTPException) as revoked:
                await require(db, binding, operation="resume")
            self.assertEqual(revoked.exception.status_code, 403)
        async with self.db.begin() as db:
            with self.assertRaises(HTTPException):
                await admit(
                    db, self.principal(), actor_id=MACHINE_ID, session_id="session-1",
                    workflow_id="graph-1", revision=3, requested_deadline=None,
                    delegation_id=delegation.id,
                )

    async def test_resume_inherits_the_original_root_authority(self):
        delegation = await self.delegation(hours=4)
        grant = ProductGrant(MACHINE_ID, "a" * 64)
        async with self.db.begin() as db:
            await Database._bind_product_grant(
                db, await db.get(Turn, "turn-1"), grant, self.principal(seconds=120),
                None, "graph-1", 3,
            )
        async with self.db.begin() as db:
            original = await db.get(ProductTurnAuthority, "turn-1")
            await Database._bind_product_grant(
                db, await db.get(Turn, "turn-2"), grant,
                self.principal(seconds=3600, delegation=delegation.id),
                datetime.now(UTC).isoformat(), "graph-1", 3, inherited=original,
            )
        async with self.db.begin() as db:
            resumed = await db.get(ProductTurnAuthority, "turn-2")
            self.assertEqual(
                (resumed.deadline, resumed.delegation_id, resumed.delegation_epoch),
                (original.deadline, original.delegation_id, original.delegation_epoch),
            )
            self.assertLess(
                datetime.fromisoformat(resumed.deadline),
                datetime.fromisoformat(original.deadline) + timedelta(seconds=1),
            )

    async def test_expired_output_and_readership_are_not_readable(self):
        grant = ProductGrant(MACHINE_ID, "a" * 64)
        none = await self.delegation(readership="none")
        async with self.db.begin() as db:
            await Database._bind_product_grant(
                db, await db.get(Turn, "turn-1"), grant,
                self.principal(delegation=none.id), None, "graph-1", 3,
            )
        async with self.db.begin() as db:
            binding = await db.get(ProductTurnAuthority, "turn-1")
            with self.assertRaises(HTTPException) as denied:
                await require(db, binding, operation="read")
            self.assertEqual(denied.exception.status_code, 403)
        async with self.db.begin() as db:
            stale = await db.get(ProductTurnAuthority, "turn-1")
            stale.deadline = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        async with self.db.begin() as db:
            self.assertEqual(await live_sessions(db, MACHINE_ID, ["session-1"]), set())

    async def test_delegation_and_revocation_rows_are_immutable(self):
        delegation = await self.delegation()
        async with self.db.begin() as db:
            await revoke(db, delegation.id, reason="synthetic")
        from sqlalchemy.exc import DBAPIError

        for statement in (
            update(ProductExecutionDelegation).where(
                ProductExecutionDelegation.id == delegation.id,
            ).values(epoch=9),
            update(ProductExecutionDelegationRevocation).where(
                ProductExecutionDelegationRevocation.delegation_id == delegation.id,
            ).values(epoch=99),
            delete(ProductExecutionDelegationRevocation).where(
                ProductExecutionDelegationRevocation.delegation_id == delegation.id,
            ),
            delete(ProductExecutionDelegation).where(
                ProductExecutionDelegation.id == delegation.id,
            ),
        ):
            with self.subTest(statement=str(statement)), self.assertRaises(DBAPIError):
                async with self.db.begin() as db:
                    await db.execute(statement)

    async def test_notification_delivery_requires_the_delegated_operation(self):
        delegation = await self.delegation(operations={"create", "resume", "read"})
        grant = ProductGrant(MACHINE_ID, "a" * 64)
        async with self.db.begin() as db:
            await Database._bind_product_grant(
                db, await db.get(Turn, "turn-1"), grant,
                self.principal(delegation=delegation.id), None, "graph-1", 3,
            )
        async with self.db.begin() as db:
            binding = await db.get(ProductTurnAuthority, "turn-1")
            with self.assertRaises(HTTPException):
                await require(db, binding, operation="notify")
        open_delegation = await self.delegation(targets=("session-2",))
        async with self.db.begin() as db:
            await Database._bind_product_grant(
                db, await db.get(Turn, "turn-2"), grant,
                self.principal(delegation=open_delegation.id), None, "graph-1", 3,
            )
        async with self.db.begin() as db:
            await require(db, await db.get(ProductTurnAuthority, "turn-2"), operation="notify")


class MachineDelegationRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        register_application_models()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.directory.name}/native.sqlite")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.machine = ProductPrincipal(
            id=MACHINE_ID, kind="machine", method="oidc", email="", name="Machine Principal",
            role="member", enabled=True, authority_version="a" * 64,
        )
        self.human = ProductPrincipal(
            id="oidc:" + "b" * 64, kind="oidc", method="oidc", email="member@example.test",
            name="Member", role="member", enabled=True, authority_version="b" * 64,
        )
        self.admin = ProductPrincipal(
            id="oidc:" + "c" * 64, kind="oidc", method="oidc", email="admin@example.test",
            name="Admin", role="admin", enabled=True, authority_version="c" * 64,
        )
        self.identity = SimpleNamespace(
            native_engine=self.engine, current=self.current,
        )
        self.viewer = self.human

        async def actor(request: Request) -> User:
            request.state.product_principal = self.viewer
            return User(id=self.viewer.id, username=self.viewer.id, display_name="Actor", password="")

        app = FastAPI()
        app.include_router(delegation_routes(self.identity, actor))
        self.client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def current(self, user_id: str) -> ProductPrincipal:
        if user_id != MACHINE_ID:
            raise HTTPException(401, "Unknown account")
        return self.machine

    async def test_machine_principal_cannot_own_other_durable_owners(self):
        from taskonaut.contracts import NewMessage
        from taskonaut.goals import Goals
        from taskonaut.product_automations import routes as automation_routes
        from taskonaut.swarm_routes import routes as swarm_routes

        machine_user = User(
            id=MACHINE_ID, username="product:machine", display_name="Machine Principal", password="",
        )
        machine_user.product_principal = self.machine
        with self.assertRaises(HTTPException) as goal:
            await Goals.command(
                None, machine_user, "session-1",
                NewMessage(prompt="/goal synthetic", request_key="machine-goal"),
            )
        self.assertEqual(goal.exception.status_code, 403)

        identity = SimpleNamespace(authenticate=AsyncMock(return_value=self.machine))

        async def swarm_actor() -> User:
            return machine_user

        for router, path in (
            (automation_routes(SimpleNamespace(identity=identity, events=None)), "/api/product/automations"),
            (swarm_routes(SimpleNamespace(database=SimpleNamespace(swarms=SimpleNamespace())),
                          swarm_actor), "/api/sessions/session-1/swarm"),
        ):
            app = FastAPI()
            app.include_router(router)
            client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test")
            try:
                denied = await client.get(path)
            finally:
                await client.aclose()
            self.assertEqual(denied.status_code, 403, denied.text)

    async def test_only_an_administrator_can_create_and_revoke(self):
        payload = {
            "principal_id": MACHINE_ID, "workflow_id": "graph-1", "revision": 3,
            "targets": ["session-1"], "operations": ["create", "resume", "read"],
            "readership": "outputs",
            "deadline": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        }
        for viewer in (self.human, self.machine):
            self.viewer = viewer
            denied = await self.client.post("/api/admin/machine-delegations", json=payload)
            self.assertEqual(denied.status_code, 403, denied.text)
        self.viewer = self.admin
        created = await self.client.post("/api/admin/machine-delegations", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        delegation_id = created.json()["id"]
        self.assertEqual(len(delegation_id), 64)
        revoked = await self.client.post(
            f"/api/admin/machine-delegations/{delegation_id}/revoke", json={"reason": "synthetic"},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(revoked.json()["epoch"], 2)


if __name__ == "__main__":
    unittest.main()
