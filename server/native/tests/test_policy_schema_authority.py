"""The Settings policy route must address the explicit product schema, not search_path."""

import os
import secrets
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import psycopg
from app.config import Settings
from app.db import Store
from app.security import Security
from app.user_roles import UserRoles
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request, Response
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.models import User
from taskonaut.product_auth import password_login, seed_local_admin
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.settings_api import routes

POSTGRES = os.environ.get("TASKONAUT_TEST_POSTGRES")


def request(cookie=""):
    headers = [(b"origin", b"http://localhost")]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    return Request({"type": "http", "method": "PUT", "path": "/api/settings/authentication",
                    "query_string": b"", "headers": headers,
                    "server": ("localhost", 80), "client": ("127.0.0.1", 1)})


@unittest.skipUnless(POSTGRES, "isolated PostgreSQL fixture not configured")
class PolicySchemaAuthorityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        suffix = uuid4().hex[:8]
        self.product = f"taskonaut_policy_{suffix}"
        self.native = f"taskonaut_native_{suffix}"
        self.sentinel = f"taskonaut_sentinel_{suffix}"
        self.public_owned = []
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            for schema in (self.product, self.native, self.sentinel):
                admin.execute(f'CREATE SCHEMA "{schema}"')
            admin.execute(f'CREATE TABLE "{self.sentinel}".authentication_policy '
                          "(id integer PRIMARY KEY, login_policy text NOT NULL, revision integer NOT NULL, "
                          "updated_by text NOT NULL, updated_at text NOT NULL)")
            admin.execute(f'INSERT INTO "{self.sentinel}".authentication_policy '
                          "VALUES (1, 'sso', 9, 'sentinel', 'then')")
            admin.execute(f'CREATE TABLE "{self.sentinel}".login_states (state_hash text NOT NULL)')
            admin.execute(f'INSERT INTO "{self.sentinel}".login_states VALUES (\'sentinel-state\')')
        self.addCleanup(self.drop)
        self.directory = TemporaryDirectory(prefix="policy-schema-")
        self.addCleanup(self.directory.cleanup)
        self.settings = Settings(
            _env_file=None, public_url="http://localhost",
            taskonaut_database_url=POSTGRES, taskonaut_database_schema=self.product,
            taskonaut_native_schema=self.native,
            session_secret="s" * 32, encryption_key=Fernet.generate_key().decode(),
        )
        self.store = Store(Path(self.directory.name), database_url=POSTGRES,
                           database_schema=self.product, database_initialize=True)
        self.addCleanup(self.store.database.close)
        from app.schema_initializers import initialize_authentication_policy, initialize_user_roles
        initialize_authentication_policy(self.store)
        initialize_user_roles(self.store)
        self.store.execute("INSERT INTO authentication_policy(id,login_policy,revision,updated_by,updated_at) "
                           "VALUES (1,'both',1,'bootstrap','then')")
        self.store.execute("INSERT INTO login_states(state_hash,browser_hash,nonce,verifier,return_path,expires) "
                           "VALUES ('pending','browser','nonce','verifier','/',1.0)")
        self.engine = create_async_engine(
            "postgresql+asyncpg://" + POSTGRES.split("://", 1)[1], pool_pre_ping=True,
            connect_args={"server_settings": {"search_path": f'"{self.native}",public'}},
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.adapter = ProductIdentityAdapter(
            self.settings, self.engine, schema=self.product,
            native_engine=self.engine,
        )
        self.runtime = SimpleNamespace(
            product=SimpleNamespace(
                settings=self.settings,
                security=Security(self.settings, UserRoles(self.store, self.settings)),
                store=self.store, identity=self.adapter, oidc=None,
            ),
            product_identity=self.adapter,
            database=SimpleNamespace(
                sessions=async_sessionmaker(self.engine, expire_on_commit=False),
                limit_login=AsyncMock(),
                user=AsyncMock(return_value=SimpleNamespace(auth_version=1)),
            ),
        )

    def public_sentinel(self):
        """A default search_path resolves these unqualified names first."""
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            for name, sql, insert in (
                ("authentication_policy",
                 ("CREATE TABLE public.authentication_policy (id integer PRIMARY KEY, "
                  "login_policy text NOT NULL, revision integer NOT NULL, "
                  "updated_by text NOT NULL, updated_at text NOT NULL)"),
                 "INSERT INTO public.authentication_policy VALUES (1, 'local', 5, 'public', 'then')"),
                ("login_states", "CREATE TABLE public.login_states (state_hash text NOT NULL)",
                 "INSERT INTO public.login_states VALUES ('public-state')"),
            ):
                if admin.execute("SELECT to_regclass(%s)", (f"public.{name}",)).fetchone()[0] is not None:
                    continue
                admin.execute(sql)
                admin.execute(insert)
                self.public_owned.append(name)

    def drop(self):
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            for schema in (self.product, self.native, self.sentinel):
                admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            for name in self.public_owned:
                admin.execute(f"DROP TABLE IF EXISTS public.{name}")

    async def login(self):
        """Normal product password sign-in, then the real authority transaction."""
        response = Response()
        password = secrets.token_urlsafe(24)
        async with self.engine.begin() as conn:
            await conn.run_sync(User.__table__.create)
        async with self.runtime.database.sessions.begin() as db:
            await seed_local_admin(db, self.product, "admin", password)
        await password_login(self.runtime, "admin", password, request(), response)
        cookie = response.headers["set-cookie"].split(";", 1)[0]
        principal = await self.adapter.authenticate(request(cookie))
        return {"origin": "http://localhost", "cookie": cookie,
                "x-csrf-token": principal.csrf_token}

    def client(self):
        async def actor(request: Request):
            principal = await self.adapter.authenticate(request, mutation=True)
            async with self.runtime.database.sessions.begin() as db:
                return await self.adapter.project_native_user(db, principal)

        app = FastAPI()
        app.include_router(routes(self.runtime, actor))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")

    async def put(self, headers, login_policy, revision):
        async with self.client() as client:
            return await client.put("/api/settings/authentication",
                                    headers=headers, json={"login_policy": login_policy, "revision": revision})

    def policy(self, schema):
        with psycopg.connect(POSTGRES) as connection:
            return connection.execute(
                f'SELECT login_policy,revision FROM "{schema}".authentication_policy WHERE id=1',
            ).fetchone()

    async def test_stale_revision_conflicts_on_the_settings_route(self):
        headers = await self.login()
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(f'UPDATE "{self.product}".authentication_policy SET revision=2')
        result = await self.put(headers, "local", 1)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(self.policy(self.product), ("both", 2))

    async def test_route_mutation_targets_only_the_product_schema(self):
        headers = await self.login()
        self.public_sentinel()
        result = await self.put(headers, "local", 1)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["login_policy"], "local")
        self.assertEqual(self.policy(self.product), ("local", 2))
        self.assertEqual(self.policy(self.sentinel), ("sso", 9))
        self.assertEqual(self.policy("public"), ("local", 5))
        with psycopg.connect(POSTGRES) as connection:
            self.assertEqual(connection.execute(
                f'SELECT count(*) FROM "{self.product}".login_states').fetchone()[0], 0)
            self.assertEqual(connection.execute(
                f'SELECT state_hash FROM "{self.sentinel}".login_states').fetchall(), [("sentinel-state",)])
            self.assertEqual(connection.execute("SELECT state_hash FROM public.login_states").fetchall(),
                             [("public-state",)])

    async def test_failed_route_write_is_sanitized_and_rolls_back(self):
        headers = await self.login()
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(f'DROP TABLE "{self.product}".login_states')
        result = await self.put(headers, "local", 1)
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()["detail"], "Authentication policy could not be saved.")
        self.assertEqual(self.policy(self.product), ("both", 1))
        self.assertEqual(self.policy(self.sentinel), ("sso", 9))
