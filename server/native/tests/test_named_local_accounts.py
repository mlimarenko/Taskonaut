import os
import secrets
import unittest
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
from app.config import Settings
from cryptography.fernet import Fernet
from fastapi import HTTPException, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.deployment_bootstrap import transfer_external_grants
from taskonaut.deployment_config import InstallationError
from taskonaut.models import Base, Session, Turn, User
from taskonaut.notification_models import NotificationDestination
from taskonaut.product_auth import authenticate_local, password_login, register_local, seed_local_admin
from taskonaut.product_automation_context_models import ProductAutomationExecutionContext
from taskonaut.product_automation_models import ProductAutomationBinding
from taskonaut.product_automations import ProductAutomationService
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.security import password_hash
from taskonaut.settings_api import UserEdit, change_user


def request(cookie=""):
    return Request({"type": "http", "method": "POST", "path": "/api/login",
                    "headers": [(b"origin", b"http://localhost"), (b"cookie", cookie.encode())],
                    "client": ("127.0.0.1", 1)})


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "isolated PostgreSQL required")
class NamedLocalAccounts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = os.environ["TASKONAUT_TEST_POSTGRES"]
        self.source = "taskonaut_accounts_" + uuid4().hex[:16]
        native = self.source + "_native"
        with psycopg.connect(url) as conn:
            conn.execute(f'CREATE SCHEMA "{self.source}"')
            conn.execute(f'CREATE SCHEMA "{native}"')
            conn.execute(f'CREATE TABLE "{self.source}".users (id text primary key, kind text, '
                         'email text, name text, created_at text, updated_at text)')
            conn.execute(f'CREATE TABLE "{self.source}".authentication_policy '
                         '(id int primary key, login_policy text, revision int)')
            conn.execute(f"""INSERT INTO "{self.source}".authentication_policy VALUES(1,'local',1)""")

        def drop():
            with psycopg.connect(url) as conn:
                conn.execute(f'DROP SCHEMA "{self.source}" CASCADE')
                conn.execute(f'DROP SCHEMA "{native}" CASCADE')

        self.addCleanup(drop)
        engine = create_async_engine("postgresql+asyncpg://" + url.split("://", 1)[1],
                                     connect_args={"server_settings": {"search_path": f'"{native}",pg_catalog'}})
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        settings = Settings(_env_file=None, taskonaut_database_url=url, taskonaut_database_schema=self.source,
                            taskonaut_native_schema=native, public_url="http://localhost",
                            session_secret=secrets.token_urlsafe(32), encryption_key=Fernet.generate_key().decode())
        self.identity = ProductIdentityAdapter(settings, engine)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.runtime = SimpleNamespace(
            product=SimpleNamespace(identity=self.identity, security=self.identity.legacy_security),
            product_identity=self.identity,
            database=SimpleNamespace(sessions=self.sessions, limit_login=AsyncMock(), stop_turns=AsyncMock()),
        )

    async def test_cutover_preserves_only_still_authorized_external_grants(self):
        owner = "machine:" + secrets.token_hex(32)
        settings = self.identity.settings.model_copy(update={
            "oidc_machine_user_id": owner, "oidc_machine_client_id": "worker",
            "oidc_machine_audience": "api", "oidc_machine_subject": "worker",
            "oidc_issuer": "https://issuer.example", "oidc_client_id": "browser",
            "oidc_client_secret": secrets.token_hex(),
        })
        async with self.sessions.begin() as db:
            await db.execute(text(f"""INSERT INTO "{self.source}".users
                VALUES(:owner,'machine','','Worker','stamp','stamp')"""), {"owner": owner})
            db.add(User(id=owner, username=owner, display_name="Worker", password="!"))
        identity = ProductIdentityAdapter(settings, self.identity.source_engine)
        current = (await identity.current(owner)).authority_version

        previous = {"WORKSPACE_MEMBER_PASSWORD": secrets.token_urlsafe(24)}

        class Before(ProductIdentityAdapter):
            def _authority_version(self, authority):
                authority["policy"]["password"] = previous["WORKSPACE_MEMBER_PASSWORD"]
                return super()._authority_version(authority)

        old = (await Before(settings, self.identity.source_engine).current(owner)).authority_version
        self.assertNotEqual(old, current)
        fingerprint = ProductAutomationService._context_fingerprint
        stale = secrets.token_hex(32)
        async with self.sessions.begin() as db:
            binding = ProductAutomationBinding(id="job", owner_id=owner, authority_version=old,
                                               source_revision=1, definition_digest="a" * 64)
            db.add(binding)
            await db.flush()
            saved = ProductAutomationExecutionContext(
                automation_id="job", generation=1, owner_id=owner, authority_version=old,
                fingerprint=fingerprint("job", 1, owner, old, [], {}),
            )
            callback = NotificationDestination(id=str(uuid4()), owner_id=owner, url="https://example.test",
                                               secret=secrets.token_hex(), authority_version=stale)
            db.add_all([saved, callback])
            db.add(Session(id="session", owner_id=owner, model="test"))
            await db.flush()
            turn = Turn(id="turn", session_id="session", actor_id=owner, request_key="one",
                        request_fingerprint="fp", prompt="test", model="test", status="waiting", workflow_id="wf")
            db.add(turn)
            with self.assertRaisesRegex(InstallationError, "parked graph waits"):
                await transfer_external_grants(db, settings, {})
            self.assertEqual(binding.authority_version, old)
            turn.status = "completed"
            await transfer_external_grants(db, settings, {})
            self.assertEqual(binding.authority_version, old)
            await transfer_external_grants(db, settings, previous)
            await transfer_external_grants(db, settings, previous)
            self.assertEqual(binding.authority_version, current)
            self.assertEqual(saved.authority_version, current)
            self.assertEqual(saved.fingerprint, fingerprint("job", 1, owner, current, [], {}))
            self.assertEqual(callback.authority_version, stale)

    async def test_bootstrap_does_not_replace_password_and_revocation_is_per_account(self):
        initial, changed = secrets.token_urlsafe(20), secrets.token_urlsafe(20)
        async with self.sessions.begin() as db:
            owner = await seed_local_admin(db, self.source, "first", initial)
        response = Response()
        await password_login(self.runtime, "first", initial, request(), response)
        cookie = SimpleCookie(response.headers["set-cookie"])["workspace_session"].value
        browser = request("workspace_session=" + cookie)
        principal = await self.identity.authenticate(browser)
        self.assertTrue(principal.individual)
        self.assertEqual(principal.id, owner)
        async with self.sessions.begin() as db:
            admin = await self.identity.project_native_user(db, principal)
        with self.assertRaises(HTTPException) as error:
            await change_user(self.runtime, admin, owner, UserEdit(enabled=False))
        self.assertEqual(error.exception.status_code, 409)
        await change_user(self.runtime, admin, owner, UserEdit(password=changed))
        async with self.sessions.begin() as db:
            self.assertEqual(await seed_local_admin(db, self.source, "first", initial), owner)
            self.assertEqual((await db.get(User, owner)).auth_version, 2)
        with self.assertRaises(HTTPException):
            await self.identity.authenticate(browser)
        with self.assertRaises(HTTPException):
            await authenticate_local(self.runtime, "first", initial)
        self.assertEqual(await authenticate_local(self.runtime, "first", changed), owner)
        old = self.identity.legacy_security.signer.dumps({"method": "password", "sid": "old", "role": "admin"})
        with self.assertRaises(HTTPException):
            await self.identity.authenticate(request("workspace_session=" + old))

    async def test_same_password_does_not_determine_identity_or_role(self):
        password = secrets.token_urlsafe(24)
        async with self.sessions.begin() as db:
            owner = await seed_local_admin(db, self.source, "first", password)
            member = User(username="second", display_name="Second", role="member", password=password_hash(password))
            await register_local(db, self.source, member)
        self.assertNotEqual(member.id, owner)
        self.assertEqual(await authenticate_local(self.runtime, "second", password), member.id)
        with self.assertRaises(HTTPException) as denied:
            await authenticate_local(self.runtime, "second", password, admin_only=True)
        self.assertEqual(denied.exception.status_code, 403)
        principal = await self.identity.current(owner)
        async with self.sessions.begin() as db:
            admin = await self.identity.project_native_user(db, principal)
        await change_user(self.runtime, admin, member.id, UserEdit(enabled=False))
        with self.assertRaises(HTTPException):
            await authenticate_local(self.runtime, "second", password)
        self.assertEqual(await authenticate_local(self.runtime, "first", password, admin_only=True), owner)
