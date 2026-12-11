"""Product skill mutations against isolated canonical and native PostgreSQL schemas."""

import asyncio
import os
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import psycopg
from app.config import Settings as ProductSettings
from app.db import Store
from app.schema_initializers import (
    initialize_authentication_policy,
    initialize_external_identities,
    initialize_skills,
    initialize_user_roles,
)
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Response
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.models import Base, Effect, Session, Turn
from taskonaut.product_automations import ProductAutomationService
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.product_skill_catalog import ProductSkillCatalog, routes
from taskonaut.product_skill_tools import CreateSkill, ProductSkillTools
from taskonaut.security import Security as NativeSecurity

POSTGRES = os.environ.get("TASKONAUT_TEST_POSTGRES")
ISSUER = "https://issuer.example.test"
ORIGIN = "http://localhost"


@unittest.skipUnless(POSTGRES, "isolated PostgreSQL fixture not configured")
class SkillEditorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        suffix = uuid4().hex[:12]
        self.product, self.native = f"taskonaut_skill_{suffix}", f"taskonaut_skill_native_{suffix}"
        with psycopg.connect(POSTGRES, autocommit=True) as db:
            db.execute(f'CREATE SCHEMA "{self.product}"')
            db.execute(f'CREATE SCHEMA "{self.native}"')
        self.addCleanup(self.drop_schemas)
        directory = tempfile.TemporaryDirectory(prefix="skill-editor-pg-")
        self.addCleanup(directory.cleanup)
        settings = ProductSettings(
            _env_file=None, data_dir=Path(directory.name), public_url=ORIGIN,
            taskonaut_database_url=POSTGRES, taskonaut_database_schema=self.product,
            taskonaut_native_schema=self.native, session_secret="test-session-secret-" * 3,
            encryption_key=Fernet.generate_key().decode(), oidc_issuer=ISSUER,
            oidc_client_id="fixture", oidc_client_secret="fixture-secret",
            oidc_allowed_endpoint_origins=[ISSUER], organization_allowed_domains="example.test",
            organization_admin_emails="admin@example.test", workspace_password="test-workspace-password-long",
        )
        self.store = Store(Path(directory.name), database_url=POSTGRES,
                           database_schema=self.product, database_initialize=True)
        self.addCleanup(self.store.database.close)
        for initialize in (initialize_authentication_policy, initialize_external_identities,
                           initialize_user_roles, initialize_skills):
            initialize(self.store)
        self.store.execute("INSERT INTO authentication_policy VALUES (1,'both',1,'setup','now')")
        self.claims = {
            who: {"issuer": ISSUER, "domain": "example.test", "sub": who, "email": f"{who}@example.test"}
            for who in ("admin", "member", "other")
        }
        self.ids = {who: self.store.external_identity(claim, method="oidc") for who, claim in self.claims.items()}
        self.store.execute(
            "INSERT INTO user_roles(email,role,revision,updated_by,updated_at) VALUES (?,?,?,?,?)",
            ("admin@example.test", "admin", 1, "setup", "now"),
        )
        self.engine = create_async_engine(
            "postgresql+asyncpg://" + POSTGRES.split("://", 1)[1],
            connect_args={"server_settings": {"search_path": f'"{self.native}",pg_catalog'}},
        )
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.identity = ProductIdentityAdapter(settings, self.engine, schema=self.product,
                                               native_engine=self.engine, allow_shared_identities=True)
        self.catalog = ProductSkillCatalog(self.identity)
        self.database = SimpleNamespace(sessions=self.sessions, engine=self.engine,
                                        security=NativeSecurity(Fernet.generate_key()),
                                        settings=SimpleNamespace(temporal_queue="test"))
        app = FastAPI()
        app.include_router(routes(self.catalog, self.database))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)
        self.addAsyncCleanup(self.client.aclose)
        self.headers = {}
        for who, claims in self.claims.items():
            response = Response()
            sid = self.identity.legacy_security.new_session(response, identity=claims)
            cookie = SimpleCookie(response.headers["set-cookie"])["workspace_session"].value
            self.headers[who] = {"origin": ORIGIN, "cookie": f"workspace_session={cookie}",
                                 "x-csrf-token": self.identity.legacy_security.csrf(sid)}
        self.store.identity({"method": "password", "role": "admin"})
        response = Response()
        sid = self.identity.legacy_security.new_session(response, role="admin")
        cookie = SimpleCookie(response.headers["set-cookie"])["workspace_session"].value
        self.headers["shared"] = {"origin": ORIGIN, "cookie": f"workspace_session={cookie}",
                                  "x-csrf-token": self.identity.legacy_security.csrf(sid)}

    def drop_schemas(self):
        with psycopg.connect(POSTGRES, autocommit=True) as db:
            db.execute(f'DROP SCHEMA IF EXISTS "{self.product}" CASCADE')
            db.execute(f'DROP SCHEMA IF EXISTS "{self.native}" CASCADE')

    def body(self, **overrides):
        return {"name": "example", "description": "d", "instructions": "i", "scope": "personal",
                "request_key": str(uuid4()), **overrides}

    async def create(self, who="member", **overrides):
        return await self.client.post("/api/product/skills", json=self.body(**overrides), headers=self.headers[who])

    async def test_real_auth_scope_retries_revisions_and_files(self):
        body = self.body()
        headers = self.headers["member"]
        for bad in ({**headers, "origin": "http://other"}, {**headers, "x-csrf-token": "bad"}):
            self.assertEqual((await self.client.post("/api/product/skills", json=body, headers=bad)).status_code, 403)
        self.assertEqual((await self.create(scope="organization")).status_code, 403)
        created = await self.client.post("/api/product/skills", json=body, headers=headers)
        self.assertEqual(created.status_code, 201, created.text)
        identity = created.json()["id"]
        path = f"/api/product/skills/{identity}"
        self.assertEqual((await self.client.get(path, headers=self.headers["other"])).status_code, 404)
        self.assertEqual((await self.client.patch(path, json={"description": "x", "instructions": "x",
                          "expected_revision": 1}, headers=self.headers["other"])).status_code, 404)
        self.assertEqual((await self.client.post("/api/product/skills", json=body, headers=headers)).json(),
                         created.json())
        self.assertEqual((await self.client.post("/api/product/skills", json={**body, "instructions": "different"},
                                                 headers=headers)).status_code, 409)
        self.assertEqual((await self.create()).status_code, 409)
        principal = await self.identity.current(self.ids["member"])
        async with self.sessions.begin() as db:
            await self.catalog.write(db, principal, action="skill_update", skill_id=identity, revision=1,
                                     name="example", description="d", instructions="i",
                                     files={"guide.txt": "retained"})
        edit = {"description": "updated", "instructions": "updated", "expected_revision": 2}
        outcomes = await asyncio.gather(*(self.client.patch(path, json=edit, headers=headers) for _ in range(2)))
        self.assertEqual(sorted(response.status_code for response in outcomes), [200, 409])
        self.assertEqual((await self.client.post("/api/product/skills", json=body, headers=headers)).json(),
                         created.json())
        self.assertEqual((await self.client.patch(path + "/archive",
                          json={"archived": True, "expected_revision": 2}, headers=headers)).status_code, 409)
        for revision, archived in ((3, True), (4, False)):
            response = await self.client.patch(path + "/archive",
                                               json={"archived": archived, "expected_revision": revision},
                                               headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["archived"], archived)
            if archived:
                listing = (await self.client.get("/api/product/skills?archived=true", headers=headers)).json()
                self.assertTrue(next(skill for skill in listing["skills"] if skill["id"] == identity)["can_manage"])
        detail = (await self.client.get(path, headers=headers)).json()
        self.assertEqual((detail["revision"], detail["instructions"], detail["files"][0]["path"]),
                         (5, "updated", "guide.txt"))
        invocation = await self.catalog.invocation(principal.grant, "personal:example", shared=False)
        self.assertEqual((invocation["revision"], invocation["supporting_files"]["guide.txt"]), (5, "retained"))
        admin = await self.create("admin", name="org", scope="organization")
        self.assertEqual(admin.status_code, 201, admin.text)
        org_path = f'/api/product/skills/{admin.json()["id"]}'
        member_detail = (await self.client.get(org_path, headers=headers)).json()
        self.assertFalse(member_detail["can_manage"])
        self.assertFalse(member_detail["capabilities"]["update"])
        admin_detail = (await self.client.get(org_path, headers=self.headers["admin"])).json()
        self.assertTrue(admin_detail["can_manage"])
        shared = await self.create("shared", name="shared-org", scope="organization")
        self.assertEqual(shared.status_code, 201, shared.text)
        self.assertEqual((await self.create("shared", name="shared-personal")).status_code, 403)
        async with self.sessions() as db:
            actions = (await db.execute(text(f'SELECT action FROM "{self.product}".skill_audit'))).scalars().all()
        self.assertIn("skill_archive", actions)
        self.assertIn("skill_restore", actions)
        self.assertTrue(any(action.startswith("settings_create:") and len(action) == 80 for action in actions))
        self.assertNotIn("updated", " ".join(actions))

    async def test_role_change_after_authentication_is_rejected(self):
        authenticate = self.identity.authenticate

        async def change_role(request, **kwargs):
            principal = await authenticate(request, **kwargs)
            self.store.execute("UPDATE user_roles SET role='member',revision=revision+1 WHERE email=?",
                               ("admin@example.test",))
            return principal

        with patch.object(self.identity, "authenticate", side_effect=change_role):
            response = await self.create("admin", scope="organization")
        self.assertEqual(response.status_code, 401, response.text)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(text(f'SELECT count(*) FROM "{self.product}".skills')), 0)

    async def test_epoch_change_after_authentication_is_rejected(self):
        principal = await self.identity.current(self.ids["member"])
        async with self.sessions.begin() as db:
            await self.identity.project_native_user(db, principal)
        authenticate = self.identity.authenticate

        async def revoke(request, **kwargs):
            actor = await authenticate(request, **kwargs)
            async with self.engine.begin() as db:
                await db.execute(text(f'UPDATE "{self.native}".taskonaut_users SET auth_version=auth_version+1 '
                                      "WHERE id=:id"), {"id": actor.id})
            return actor

        with patch.object(self.identity, "authenticate", side_effect=revoke):
            response = await self.create()
        self.assertEqual(response.status_code, 401, response.text)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(text(f'SELECT count(*) FROM "{self.product}".skills')), 0)

    async def test_epoch_change_after_admission_is_rechecked_during_projection(self):
        principal = await self.identity.current(self.ids["member"])
        async with self.sessions.begin() as db:
            await self.identity.project_native_user(db, principal)
        authorize = self.identity.authorize_admission
        changed = False

        async def revoke_after_admission(db, grant):
            nonlocal changed
            actor = await authorize(db, grant)
            if not changed:
                changed = True
                async with self.engine.begin() as other:
                    await asyncio.wait_for(other.execute(
                        text(f'UPDATE "{self.native}".taskonaut_users '
                             "SET auth_version=auth_version+1 WHERE id=:id"), {"id": actor.id},
                    ), timeout=3)
            return actor

        with patch.object(self.identity, "authorize_admission", side_effect=revoke_after_admission):
            response = await self.create()
        self.assertEqual(response.status_code, 401, response.text)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(text(f'SELECT count(*) FROM "{self.product}".skills')), 0)

    async def test_agent_receipt_atomicity_and_direct_conversation_fences(self):
        principal = await self.identity.current(self.ids["member"])
        session_id, turn_id, receipt_id = str(uuid4()), str(uuid4()), uuid4().hex
        async with self.sessions.begin() as db:
            await self.identity.project_native_user(db, principal)
            db.add(Session(id=session_id, owner_id=principal.id, model="test", visibility="private",
                           surface="web", active_turn=turn_id))
            await db.flush()
            db.add(Turn(id=turn_id, session_id=session_id, actor_id=principal.id, request_key="turn",
                        request_fingerprint="f", prompt="test", model="test", workflow_id=turn_id))
            await db.flush()
            db.add(Effect(id=receipt_id, session_id=session_id, turn_id=turn_id, actor_id=principal.id,
                          tool_name="skill_create", arguments="{}", fingerprint="f", state="pending"))
        authority = ProductAutomationService(self.database, self.identity, self.identity.settings, AsyncMock())
        authority.authorize_scope_in = AsyncMock()
        authority.automated_session = AsyncMock(return_value=False)
        authority.human_origin = AsyncMock(return_value="human")
        scope = SimpleNamespace(root_run_id="run", delegation_generated=False, surface="web",
                                product_grant=principal.grant, session_id=session_id, turn_id=turn_id,
                                actor_id=principal.id, visibility="private",
                                authority=SimpleNamespace(visibility="private", surface="web"))
        tools = ProductSkillTools(self.catalog, authority)
        request = CreateSkill(name="tool-skill", description="d", instructions="i", scope="personal")
        with self.assertRaises(HTTPException) as denied:
            await tools.mutate(scope, "wrong-run", receipt_id, "skill_create", request)
        self.assertEqual(denied.exception.status_code, 403)
        result = await tools.mutate(scope, "run", receipt_id, "skill_create", request)
        self.assertEqual(await tools.mutate(scope, "run", receipt_id, "skill_create", request), result)
        with self.assertRaises(HTTPException) as conflict:
            await tools.mutate(scope, "run", receipt_id, "skill_create",
                               request.model_copy(update={"instructions": "different"}))
        self.assertEqual(conflict.exception.status_code, 409)
        next_receipt = uuid4().hex
        async with self.sessions.begin() as db:
            db.add(Effect(id=next_receipt, session_id=session_id, turn_id=turn_id, actor_id=principal.id,
                          tool_name="skill_create", arguments="{}", fingerprint="f", state="pending"))
        with self.assertRaises(IntegrityError):
            await tools.mutate(scope, "run", next_receipt, "skill_create", request)
        async with self.sessions.begin() as db:
            session = await db.get(Session, session_id)
            session.visibility = "shared"
        scope.visibility = scope.authority.visibility = "shared"
        for attempt in (request, request.model_copy(update={"scope": "organization"})):
            with self.assertRaises(HTTPException) as fenced:
                await tools.mutate(scope, "run", next_receipt, "skill_create", attempt)
            self.assertEqual(fenced.exception.status_code, 403)
        async with self.sessions() as db:
            receipt = await db.scalar(select(Effect).where(Effect.id == receipt_id))
            pending = await db.scalar(select(Effect).where(Effect.id == next_receipt))
            count = await db.scalar(text(f'SELECT count(*) FROM "{self.product}".skills WHERE name=:name'),
                                    {"name": "tool-skill"})
        self.assertEqual((receipt.state, pending.state, pending.resolution, count), ("confirmed", "pending", None, 1))
