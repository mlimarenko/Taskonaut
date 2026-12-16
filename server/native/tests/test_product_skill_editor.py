"""Product skill mutations against isolated canonical and native PostgreSQL schemas."""

import asyncio
import hashlib
import hmac
import json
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
from test_personal_mcp import TOKENS, mcp_client

from taskonaut.api import create_app
from taskonaut.models import Base, Effect, Session, Turn
from taskonaut.product_auth import seed_local_admin
from taskonaut.product_automations import ProductAutomationService
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.product_mcp import PersonalMcp
from taskonaut.product_skill_catalog import ProductSkillCatalog, routes
from taskonaut.product_skill_tools import CreateSkill, ProductSkillTools
from taskonaut.runtime import Runtime
from taskonaut.security import Security as NativeSecurity
from taskonaut.settings import Settings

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
            organization_admin_emails="admin@example.test",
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
        async with self.sessions.begin() as db:
            self.local_admin_id = await seed_local_admin(
                db, self.product, "admin", "local-admin-password",
            )
        self.identity = ProductIdentityAdapter(settings, self.engine, schema=self.product,
                                               native_engine=self.engine)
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
        security = self.identity.legacy_security
        sid = "local-admin-editor-session"
        cookie = security.signer.dumps({
            "sid": sid, "role": "admin", "method": "password",
            "user_id": self.local_admin_id, "auth_version": 1,
        })
        self.headers["local"] = {"origin": ORIGIN, "cookie": f"workspace_session={cookie}",
                                 "x-csrf-token": security.csrf(sid)}
        legacy_sid = "legacy-shared-editor-session"
        legacy_cookie = security.signer.dumps({
            "sid": legacy_sid, "role": "admin", "method": "password",
        })
        self.headers["shared"] = {"origin": ORIGIN, "cookie": f"workspace_session={legacy_cookie}",
                                  "x-csrf-token": security.csrf(legacy_sid)}

    def drop_schemas(self):
        with psycopg.connect(POSTGRES, autocommit=True) as db:
            db.execute(f'DROP SCHEMA IF EXISTS "{self.product}" CASCADE')
            db.execute(f'DROP SCHEMA IF EXISTS "{self.native}" CASCADE')

    def body(self, **overrides):
        return {"name": "example", "description": "d", "instructions": "i", "scope": "personal",
                "request_key": str(uuid4()), **overrides}

    async def create(self, who="member", **overrides):
        return await self.client.post("/api/product/skills", json=self.body(**overrides), headers=self.headers[who])

    async def test_personal_mcp_skill_edits_use_the_same_product_grant_and_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Runtime(Settings(
                _env_file=None, data_dir=Path(directory), database_url="sqlite+aiosqlite:///:memory:",
                product_mode="standalone", installation_id="fixture", public_url=ORIGIN,
                encryption_key=Fernet.generate_key().decode(),
            ))
            self.addAsyncCleanup(runtime.close)
            runtime.database.sessions = self.sessions
            runtime.product_identity = runtime.database.product_identity = self.identity
            runtime.product_skill_catalog = self.catalog
            app = create_app(runtime, run_dispatcher=False)
            server = next(r.endpoint for r in app.routes if isinstance(getattr(r, "endpoint", None), PersonalMcp))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as browser:
                issued = await browser.post(TOKENS, headers=self.headers["member"],
                                            json={"name": "Editor", "portal_access": True})
                self.assertEqual(issued.status_code, 201)
                async with server.manager.run(), mcp_client(app, issued.json()["token"]) as client:
                    denied = await client.call_tool("create_skill", {"body": self.body(scope="organization")})
                    self.assertTrue(denied.is_error)
                    created = await client.call_tool("create_skill", {"body": self.body(files={"guide.txt": "before"})})
                    self.assertFalse(created.is_error, created)
                    key = created.structured_content["result"]["id"]
                    file_args = {"skill_id": key, "revision": 1, "path": "guide.txt"}
                    file = await client.call_tool("get_skill_file", file_args)
                    self.assertEqual(file.structured_content["result"], "before")
                    edit = {"skill_id": key, "body": {
                        "description": "d", "instructions": "updated", "expected_revision": 1,
                        "file_changes": {"added": {"guide.txt": "after"}},
                    }}
                    self.assertFalse((await client.call_tool("update_skill", edit)).is_error)
                    self.assertTrue((await client.call_tool("update_skill", edit)).is_error)
                    self.assertTrue((await client.call_tool("get_skill_file", file_args)).is_error)
                    file = await client.call_tool("get_skill_file", {**file_args, "revision": 2})
                    self.assertEqual(file.structured_content["result"], "after")
                    old = await client.call_tool("get_skill", {"skill_id": key, "revision": 1})
                    self.assertTrue(old.is_error)
                    current = await client.call_tool("get_skill", {"skill_id": key, "revision": 2})
                    self.assertEqual(current.structured_content["result"]["instructions"], "updated")
                    url = f"/api/product/skills/{key}"
                    self.assertEqual((await self.client.get(url, headers=self.headers["member"])).json()["instructions"],
                                     "updated")
                    self.assertEqual((await self.client.get(url, headers=self.headers["other"])).status_code, 404)

    async def test_search_uses_unicode_case_even_for_a_c_locale_description(self):
        self.store.execute('ALTER TABLE skills ALTER COLUMN description TYPE text COLLATE "C"')
        saved = await self.create(description="ИНДЕКС")
        self.assertEqual(saved.status_code, 201)
        found = await self.client.get("/api/product/skills", params={"q": "индекс"}, headers=self.headers["member"])
        self.assertEqual(found.status_code, 200)
        self.assertEqual([row["id"] for row in found.json()["skills"]], [saved.json()["id"]])

    async def test_creation_lookup_is_owner_scoped_and_reads_the_current_revision(self):
        body = self.body(name="recover", scope="organization")
        lookup = f"/api/product/skills/creations/{body['request_key']}"
        admin = self.headers["admin"]
        self.assertEqual((await self.client.get(lookup, headers=admin)).status_code, 404)
        first = await self.client.post("/api/product/skills", json=body, headers=admin)
        self.assertEqual(first.status_code, 201)
        skill = f"/api/product/skills/{first.json()['id']}"
        member = self.headers["member"]
        self.assertEqual((await self.client.get(skill, headers=member)).status_code, 200)
        self.assertEqual((await self.client.get(lookup, headers=member)).status_code, 404)
        changed = await self.client.post("/api/product/skills", json={**body, "description": "draft"}, headers=admin)
        self.assertEqual(changed.status_code, 409)
        updated = await self.client.patch(skill, headers=admin, json={
            "expected_revision": 1, "description": "updated", "instructions": "current",
        })
        self.assertEqual(updated.status_code, 200)
        found = await self.client.get(lookup, headers=admin)
        self.assertEqual(found.status_code, 200)
        self.assertEqual(found.headers["cache-control"], "no-store")
        self.assertEqual(found.json(), (await self.client.get(skill, headers=admin)).json())
        self.assertEqual((found.json()["revision"], found.json()["instructions"]), (2, "current"))
        personal = await self.create("member", request_key=body["request_key"])
        self.assertEqual(personal.status_code, 201)
        self.assertEqual((await self.client.get(lookup, headers=member)).json()["id"], personal.json()["id"])
        self.assertEqual((await self.client.get(lookup, headers=admin)).json()["id"], first.json()["id"])

    async def test_real_auth_scope_retries_revisions_and_files(self):
        body = self.body()
        headers = self.headers["member"]
        self.assertEqual((await self.client.post("/api/product/skills", json=body,
                                                 headers=self.headers["shared"])).status_code, 401)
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
        local = await self.create("local", name="local-org", scope="organization")
        self.assertEqual(local.status_code, 201, local.text)
        local_personal = await self.create("local", name="local-personal")
        self.assertEqual(local_personal.status_code, 201, local_personal.text)
        async with self.sessions() as db:
            actions = (await db.execute(text(f'SELECT action FROM "{self.product}".skill_audit'))).scalars().all()
        self.assertIn("skill_archive", actions)
        self.assertIn("skill_restore", actions)
        self.assertTrue(any(action.startswith("settings_create:") and len(action) == 80 for action in actions))
        self.assertNotIn("updated", " ".join(actions))

    async def test_supporting_files_round_trip_changes_and_revision_fences(self):
        headers = self.headers["member"]
        # BOM, CRLF, a tab, NFC and combining Unicode must survive storage and download.
        checklist = "\ufeffline one\r\nline two\té e\u0301\n"
        readme = "plain UTF-8 text\n"
        body = self.body(name="attachments", files={"notes/checklist.txt": checklist, "docs/readme.md": readme})
        created = await self.client.post("/api/product/skills", json=body, headers=headers)
        self.assertEqual(created.status_code, 201, created.text)
        skill_id = created.json()["id"]
        path = f"/api/product/skills/{skill_id}"
        detail = (await self.client.get(path, headers=headers)).json()
        self.assertEqual([(file["path"], file["size"], file["sha256"]) for file in detail["files"]], [
            ("docs/readme.md", len(readme.encode()), hashlib.sha256(readme.encode()).hexdigest()),
            ("notes/checklist.txt", len(checklist.encode()), hashlib.sha256(checklist.encode()).hexdigest()),
        ])
        raw = await self.client.get(f"{path}/files/notes/checklist.txt?revision=1", headers=headers)
        self.assertEqual((raw.status_code, raw.text), (200, checklist))
        self.assertEqual((raw.headers["content-type"], raw.headers["cache-control"]), ("text/plain; charset=utf-8", "no-store"))

        # Repeating the accepted create is idempotent; a different file set under the same key is not.
        self.assertEqual((await self.client.post("/api/product/skills", json=body, headers=headers)).json(), created.json())
        changed = await self.client.post("/api/product/skills", json={
            **body, "files": {"notes/checklist.txt": "different"},
        }, headers=headers)
        self.assertEqual(changed.status_code, 409)

        # A text-only edit keeps the current bundle instead of rewriting files.
        edited = await self.client.patch(path, headers=headers, json={
            "expected_revision": 1, "description": "d2", "instructions": "i2",
        })
        self.assertEqual(edited.status_code, 200, edited.text)
        async with self.sessions() as db:
            bundles = await db.scalar(text(
                f'SELECT count(*) FROM "{self.product}".skill_bundles WHERE skill_id=:id'), {"id": skill_id})
        self.assertEqual(bundles, 1)

        # Replace one file and remove the other at the revision the client read.
        replaced = await self.client.patch(path, headers=headers, json={
            "expected_revision": 2, "description": "d2", "instructions": "i2",
            "file_changes": {"added": {"notes/checklist.txt": "replacement\n"}, "removed": ["docs/readme.md"]},
        })
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual([file["path"] for file in (await self.client.get(path, headers=headers)).json()["files"]],
                         ["notes/checklist.txt"])
        self.assertEqual((await self.client.get(f"{path}/files/docs/readme.md?revision=3", headers=headers)).status_code,
                         404)

        # Removing the last file stores an explicit empty set rather than retaining the old bundle.
        emptied = await self.client.patch(path, headers=headers, json={
            "expected_revision": 3, "description": "d2", "instructions": "i2",
            "file_changes": {"added": {}, "removed": ["notes/checklist.txt"]},
        })
        self.assertEqual(emptied.status_code, 200, emptied.text)
        self.assertEqual((await self.client.get(path, headers=headers)).json()["files"], [])
        # A later text-only edit must not resurrect the previous non-empty bundle.
        later = await self.client.patch(path, headers=headers, json={
            "expected_revision": 4, "description": "d3", "instructions": "i3",
        })
        self.assertEqual(later.status_code, 200, later.text)
        self.assertEqual((await self.client.get(path, headers=headers)).json()["files"], [])
        # Replaying the settled write is a conflict and creates no second audit or bundle.
        async with self.sessions() as db:
            before = await db.scalar(text(f'SELECT count(*) FROM "{self.product}".skill_bundles WHERE skill_id=:id'),
                                     {"id": skill_id})
        replay = await self.client.patch(path, headers=headers, json={
            "expected_revision": 3, "description": "d2", "instructions": "i2",
            "file_changes": {"added": {}, "removed": ["notes/checklist.txt"]},
        })
        self.assertEqual(replay.status_code, 409)
        async with self.sessions() as db:
            after = await db.scalar(text(f'SELECT count(*) FROM "{self.product}".skill_bundles WHERE skill_id=:id'),
                                    {"id": skill_id})
            audits = (await db.execute(text(
                f'SELECT action FROM "{self.product}".skill_audit WHERE skill_id=:id ORDER BY id'), {"id": skill_id}
            )).scalars().all()
        self.assertEqual(after, before)
        self.assertEqual(audits, ["settings_create:" + hmac.new(
            self.identity.legacy_security.secret.encode(),
            (json.dumps({key: body[key] for key in ("description", "instructions", "name", "scope", "request_key")},
                        ensure_ascii=False, separators=(",", ":")) + ":" + json.dumps(
                body["files"], sort_keys=True, ensure_ascii=False, separators=(",", ":"))).encode(),
            hashlib.sha256,
        ).hexdigest(), "skill_update", "skill_update", "skill_update", "skill_update"])

        # Unsafe paths and unknown removals are rejected without changing files.
        unsafe = await self.client.patch(path, headers=headers, json={
            "expected_revision": 5, "description": "d3", "instructions": "i3",
            "file_changes": {"added": {"../escape.txt": "x"}, "removed": []},
        })
        self.assertEqual(unsafe.status_code, 422)
        unknown = await self.client.patch(path, headers=headers, json={
            "expected_revision": 5, "description": "d3", "instructions": "i3",
            "file_changes": {"added": {}, "removed": ["missing.txt"]},
        })
        self.assertEqual(unknown.status_code, 422)
        denied = await self.client.patch(path, headers=self.headers["other"], json={
            "expected_revision": 5, "description": "d3", "instructions": "i3",
            "file_changes": {"added": {"other.txt": "x"}, "removed": []},
        })
        self.assertEqual(denied.status_code, 404)

    async def test_file_limits_apply_to_the_result_without_changing_the_previous_revision(self):
        headers = self.headers["member"]
        files = {f"notes/{i}.txt": "" for i in range(49)}
        files["full.txt"] = "я" * 131_072
        body = self.body(name="file-limits", files=files)
        created = await self.client.post("/api/product/skills", headers=headers, json=body)
        self.assertEqual(created.status_code, 201)
        path = f'/api/product/skills/{created.json()["id"]}'
        draft = {"expected_revision": 1, "description": "change", "instructions": "change"}
        for added in ({"another.txt": ""}, {"notes/0.txt": "x"}, {"full.txt": "a\0b"}):
            rejected = await self.client.patch(path, headers=headers, json={**draft, "file_changes": {"added": added}})
            self.assertEqual(rejected.status_code, 422)
        current = (await self.client.get(path, headers=headers)).json()
        self.assertEqual((current["revision"], current["instructions"]), (1, body["instructions"]))
        self.assertEqual(len(current["files"]), 50)
        swapped = await self.client.patch(path, headers=headers, json={
            **draft, "file_changes": {"removed": ["full.txt"], "added": {"another.txt": "ok"}},
        })
        self.assertEqual(swapped.status_code, 200)
        async with self.sessions() as db:
            _, previous = await self.catalog._stored_bundle(db, created.json()["id"], 1)
            self.assertEqual(previous, files)
        stale = await self.client.get(f"{path}/files/full.txt?revision=1", headers=headers)
        self.assertEqual(stale.status_code, 409)
        current = (await self.client.get(path, headers=headers)).json()
        self.assertEqual({row["path"] for row in current["files"]}, set(files) - {"full.txt"} | {"another.txt"})

    async def test_legacy_creation_fingerprint_without_files_is_stable(self):
        headers = self.headers["member"]
        body = self.body(name="legacy-request", request_key=str(uuid4()))
        legacy_payload = json.dumps(
            {key: body[key] for key in ("description", "instructions", "name", "scope", "request_key")},
            ensure_ascii=False, separators=(",", ":"),
        )
        fingerprint = hmac.new(
            self.identity.legacy_security.secret.encode(), legacy_payload.encode(), hashlib.sha256,
        ).hexdigest()
        principal = await self.identity.current(self.ids["member"])
        async with self.sessions.begin() as db:
            await self.catalog.write(
                db, principal, action="skill_create", name=body["name"], description=body["description"],
                instructions=body["instructions"], scope=body["scope"],
                client_id=f"settings:{body['request_key']}", audit_action=f"settings_create:{fingerprint}",
            )
        repeated = await self.client.post("/api/product/skills", json=body, headers=headers)
        self.assertEqual(repeated.status_code, 201, repeated.text)
        async with self.sessions() as db:
            count = await db.scalar(text(f'SELECT count(*) FROM "{self.product}".skills'))
        self.assertEqual(count, 1)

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
