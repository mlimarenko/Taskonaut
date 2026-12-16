"""The private launch preview runs in the product admission transaction.

The HTTP route uses the real ``ProductIdentityAdapter`` admission, the real
canonical ``ProductConnections`` catalog and the isolated PostgreSQL schemas.
A preview for a new private conversation has no Session to scope it, so the
route must authorize the actor directly. It must return exactly the accounts
the graph declares, agree with an existing private Session, leave no Session
or catalog grant behind, and still refuse private access for a shared login.
"""

import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
from app.config import Settings as ProductSettings
from app.connection_authority import AUTHORITY
from app.db import Store, now
from app.schema_initializers import initialize_authentication_policy, initialize_user_roles
from app.security import Security as ProductSecurity
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    ConnectorToolRef,
)
from taskonaut.database import Database
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Session, User
from taskonaut.product_connections import ProductConnections
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.security import Security, password_hash
from taskonaut.settings import Settings, _operating_candidate

POSTGRES = os.environ.get("TASKONAUT_TEST_POSTGRES")
MODEL = "preview-model"
OWNER = "11111111-1111-4111-8111-111111111111"
OWNER_EMAIL = "owner@example.test"
MEMBER = "local:6f1c2e4a-7b8d-4f90-a1b2-c3d4e5f60718"
MEMBER_LOGIN = "member"
MEMBER_PASSWORD = "synthetic-member-password"
ISSUER = "https://idp.example.test"
GITLAB_BASE = "https://git.example.test/installation"
FIRST = "2a222222-2222-4222-8222-222222222222"
SECOND = "3b333333-3333-4333-8333-333333333333"
FOREIGN = "4c444444-4444-4444-8444-444444444444"
DECLARED = {FIRST: "Declared first", SECOND: "Declared second"}
FOREIGN_NAME = "Foreign third"


@unittest.skipUnless(POSTGRES, "isolated PostgreSQL fixture not configured")
class PrivateLaunchPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        suffix = uuid4().hex[:8]
        self.product = f"taskonaut_preview_{suffix}"
        self.native = f"taskonaut_preview_native_{suffix}"
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            for schema in (self.product, self.native):
                admin.execute(f'CREATE SCHEMA "{schema}"')
        self.addCleanup(self.drop)

        self.directory = tempfile.TemporaryDirectory(prefix="graph-preview-pg-")
        self.addCleanup(self.directory.cleanup)
        self.product_settings = ProductSettings(
            _env_file=None,
            public_url="http://localhost",
            taskonaut_database_url=POSTGRES,
            taskonaut_database_schema=self.product,
            taskonaut_native_schema=self.native,
            taskonaut_schema_mode="verify",
            session_secret="s" * 32,
            encryption_key=Fernet.generate_key().decode(),
            oidc_issuer=ISSUER,
            oidc_client_id="preview-client",
            oidc_client_secret=secrets.token_urlsafe(16),
            oidc_allowed_endpoint_origins=[ISSUER],
            organization_allowed_domains="example.test",
            organization_admin_emails=OWNER_EMAIL,
        )
        self.product_security = ProductSecurity(self.product_settings)
        self.store = Store(
            Path(self.directory.name),
            database_url=POSTGRES,
            database_schema=self.product,
            database_initialize=True,
        )
        self.addCleanup(self.store.database.close)
        self.initialize_source()

        token = _operating_candidate.set({})
        try:
            self.native_settings = Settings(
                _env_file=None,
                data_dir=Path(self.directory.name),
                database_url=POSTGRES,
                product_mode="existing",
                database_schema=self.native,
                native_schema_mode="verify",
                default_model=MODEL,
                model_routes=[InferenceRoute(alias=MODEL, model=MODEL, transport="litellm")],
            )
        finally:
            _operating_candidate.reset(token)
        self.native_settings.provision_models((MODEL,))
        self.database = Database(self.native_settings, Security(Fernet.generate_key()))
        self.database.graphs.live_model_routes = None
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.sessions.begin() as db:
            db.add(
                User(
                    id=OWNER, username=OWNER, display_name=OWNER, password="unused",
                    role="admin", enabled=True, auth_version=1,
                )
            )
            db.add(
                User(
                    id=MEMBER, username=MEMBER_LOGIN, display_name="Member",
                    password=password_hash(MEMBER_PASSWORD), role="member",
                    enabled=True, auth_version=1,
                )
            )

        self.source_engine = create_async_engine(
            "postgresql+asyncpg://" + POSTGRES.split("://", 1)[1],
        )
        self.addAsyncCleanup(self.source_engine.dispose)
        self.identity = ProductIdentityAdapter(
            self.product_settings,
            self.source_engine,
            schema=self.product,
            native_engine=self.database.engine,
        )
        self.database.product_identity = self.identity
        self.connections = ProductConnections(
            SimpleNamespace(
                store_proxy=self.store,
                security=self.product_security,
                settings=self.product_settings,
                identity=self.identity,
            ),
            SimpleNamespace(execution_schema=None),
        )
        self.database.product_connections = self.connections
        self.grants = {
            instance_id: grant.id
            for instance_id, grant in self.connections._grant_pairs(
                OWNER,
                shared_session=False,
                surface="web",
            )
        }
        self.assertEqual(set(self.grants), {FIRST, SECOND, FOREIGN})
        self.assertEqual(len(set(self.grants.values())), 3)

        definition = self.graph()
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, OWNER)
            draft = await self.database.graphs.save(definition, 0, actor, transaction=db)
            self.publication = await self.database.graphs.publish(
                definition.id,
                draft.version,
                actor,
                transaction=db,
            )

    def initialize_source(self):
        initialize_authentication_policy(self.store)
        initialize_user_roles(self.store)
        created = now()
        self.store.execute(
            "INSERT INTO authentication_policy(id,login_policy,revision,updated_by,updated_at) "
            "VALUES (1,'both',1,'bootstrap',?)",
            (created,),
        )
        self.store.execute(
            "INSERT INTO users(id,kind,email,name,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            (OWNER, "google", OWNER_EMAIL, "Owner", created, created),
        )
        self.store.execute(
            "INSERT INTO users(id,kind,email,name,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            (MEMBER, "local", "", "Member", created, created),
        )
        self.store.execute(
            "INSERT INTO external_identities(issuer,subject,email,user_id,created_at) VALUES (?,?,?,?,?)",
            (ISSUER, "subject-owner", OWNER_EMAIL, OWNER, created),
        )
        self.store.execute(
            "INSERT INTO user_roles(email,role,revision,updated_by,updated_at) VALUES (?,?,?,?,?)",
            (OWNER_EMAIL, "admin", 1, "bootstrap", created),
        )
        for instance_id, name in (*DECLARED.items(), (FOREIGN, FOREIGN_NAME)):
            credentials = {
                "base_url": GITLAB_BASE,
                "token": f"token-{instance_id}",
                "account_scope": "full",
                "kind": "personal",
                AUTHORITY: f"authority-{instance_id}",
            }
            self.store.execute(
                "INSERT INTO connections(instance_id,provider,name,encrypted,label,generation,updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    instance_id,
                    "gitlab",
                    name,
                    self.product_security.encrypt(json.dumps(credentials)),
                    name,
                    1,
                    created,
                ),
            )

    def graph(self):
        first, second = (
            AgentNode(
                id="first",
                label="01",
                outcomes=("done",),
                selection=ModelSelection(model=MODEL),
                instructions="First declared account.",
                tools=(
                    ConnectorToolRef(
                        operation="gitlab_project",
                        grant_id=self.grants[FIRST],
                        required=True,
                    ),
                ),
            ),
            AgentNode(
                id="second",
                label="02",
                outcomes=("done",),
                selection=ModelSelection(model=MODEL),
                instructions="Second declared account.",
                tools=(
                    ConnectorToolRef(
                        operation="gitlab_project",
                        grant_id=self.grants[SECOND],
                        required=True,
                    ),
                ),
            ),
        )
        return AgentGraphDefinition(
            id="private-preview",
            name="Private preview",
            entry_node_id="first",
            nodes=(first, second),
            edges=(
                AgentEdge(
                    id="first-done", source_node_id="first", on_outcome="done", target_node_id="second"
                ),
                AgentEdge(id="second-done", source_node_id="second", on_outcome="done", target_node_id=None),
            ),
        )

    def drop(self):
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            for schema in (self.product, self.native):
                admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

    def client(self, user_id, principal):
        async def actor(_request: Request):
            user = User(
                id=user_id,
                username=user_id,
                display_name=user_id,
                password="unused",
                role=principal.role,
                enabled=True,
                auth_version=principal.native_auth_version,
            )
            user.product_grant = principal.grant
            return user

        app = FastAPI()
        app.include_router(routes(SimpleNamespace(database=self.database), actor))
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )

    def preview_url(self):
        reference = self.publication.graph
        return f"/api/agent-graphs/{reference.id}/revisions/{reference.revision}/connections"

    async def session_count(self):
        async with self.database.sessions() as db:
            return await db.scalar(select(func.count()).select_from(Session))

    def catalog_rows(self):
        return {
            name: self.store.rows(f"SELECT count(*) AS count FROM {name}")[0]["count"]
            for name in ("connections", "connection_audit", "personal_slack_grants")
        }

    async def test_new_private_preview_returns_only_declared_accounts_without_a_session(self):
        principal = await self.identity.current(OWNER)
        url = self.preview_url()
        before_sessions = await self.session_count()
        before_catalog = self.catalog_rows()

        async with self.client(OWNER, principal) as client:
            response = await client.get(url, params={"visibility": "private"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["missing_required"], 0)
        self.assertEqual(
            {item["id"] for item in body["connections"]},
            {self.grants[FIRST], self.grants[SECOND]},
        )
        self.assertNotIn(self.grants[FOREIGN], {item["id"] for item in body["connections"]})
        self.assertEqual(
            {item["name"] for item in body["connections"]},
            set(DECLARED.values()),
        )
        self.assertEqual(await self.session_count(), before_sessions)
        self.assertEqual(self.catalog_rows(), before_catalog)

    async def test_existing_private_session_preview_agrees_and_old_shared_login_is_denied(self):
        principal = await self.identity.current(OWNER)
        url = self.preview_url()
        session_id = "session-private-preview"
        async with self.database.sessions.begin() as db:
            db.add(
                Session(
                    id=session_id,
                    owner_id=OWNER,
                    model=MODEL,
                    visibility="private",
                    surface="web",
                    status="running",
                )
            )
        after_insert = await self.session_count()

        async with self.client(OWNER, principal) as client:
            response = await client.get(url, params={"session_id": session_id})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            {item["id"] for item in response.json()["connections"]},
            {self.grants[FIRST], self.grants[SECOND]},
        )
        self.assertEqual(await self.session_count(), after_insert)

        member = await self.identity.current(MEMBER)
        self.assertTrue(member.individual)
        async with self.client(MEMBER, member) as client:
            private_preview = await client.get(url, params={"visibility": "private"})
            shared_preview = await client.get(url)
        self.assertEqual(private_preview.status_code, 200, private_preview.text)
        self.assertEqual(shared_preview.status_code, 200, shared_preview.text)
        for preview in (private_preview, shared_preview):
            self.assertEqual(
                {item["id"] for item in preview.json()["connections"]},
                {self.grants[FIRST], self.grants[SECOND]},
            )
        self.assertEqual(await self.session_count(), after_insert)

        security = self.identity.legacy_security
        legacy_sid = "legacy-shared-preview"
        legacy_cookie = security.signer.dumps({
            "sid": legacy_sid, "role": "admin", "method": "password",
        })
        request = Request({
            "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": "/api/agent-graphs", "raw_path": b"/api/agent-graphs",
            "query_string": b"",
            "headers": [(b"cookie", f"workspace_session={legacy_cookie}".encode())],
            "client": ("127.0.0.1", 50000), "server": ("test", 80),
        })
        with self.assertRaises(HTTPException) as refused:
            await self.identity.authenticate(request)
        self.assertEqual(refused.exception.status_code, 401)


if __name__ == "__main__":  # pragma: no cover - unittest discovery entrypoint
    unittest.main()
