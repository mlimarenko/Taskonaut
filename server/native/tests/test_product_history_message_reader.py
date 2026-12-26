"""Bounded reads of projected messages in earlier conversations."""

import dataclasses
import json
import os
import secrets
import tempfile
import unittest
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import psycopg
from app.config import Settings as ProductSettings
from app.db import Store
from app.schema_initializers import (
    initialize_authentication_policy,
    initialize_external_identities,
    initialize_session_folders,
    initialize_user_roles,
)
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.models import Base
from taskonaut.product_history import MAX_MESSAGE_CHARS, ProductHistoryAdapter, ProfileReadMarkers
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.product_routes import routes as product_routes
from taskonaut.slack_audience import historical_messages

POSTGRES = os.environ.get("TASKONAUT_TEST_POSTGRES")
ISSUER = "https://issuer.example.test"
ORIGIN = "http://localhost"
END = "QA-MESSAGE-END"


@unittest.skipUnless(POSTGRES, "isolated PostgreSQL fixture not configured")
class ProductHistoryMessageReaderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        suffix = uuid4().hex[:12]
        self.product, self.native = f"taskonaut_history_{suffix}", f"taskonaut_history_native_{suffix}"
        with psycopg.connect(POSTGRES, autocommit=True) as db:
            db.execute(f'CREATE SCHEMA "{self.product}"')
            db.execute(f'CREATE SCHEMA "{self.native}"')
        self.addCleanup(self.drop_schemas)
        directory = tempfile.TemporaryDirectory(prefix="history-message-pg-")
        self.addCleanup(directory.cleanup)
        settings = ProductSettings(
            _env_file=None, data_dir=Path(directory.name), public_url=ORIGIN,
            taskonaut_database_url=POSTGRES, taskonaut_database_schema=self.product,
            taskonaut_native_schema=self.native, session_secret=secrets.token_urlsafe(48),
            encryption_key=Fernet.generate_key().decode(), oidc_issuer=ISSUER,
            oidc_client_id="fixture", oidc_client_secret=secrets.token_urlsafe(32),
            oidc_allowed_endpoint_origins=[ISSUER], organization_allowed_domains="example.test",
            organization_admin_emails="admin@example.test",
        )
        self.store = Store(Path(directory.name), database_url=POSTGRES,
                           database_schema=self.product, database_initialize=True)
        self.addCleanup(self.store.database.close)
        for initialize in (initialize_authentication_policy, initialize_external_identities,
                           initialize_user_roles, initialize_session_folders):
            initialize(self.store)
        self.store.execute("INSERT INTO authentication_policy VALUES (1,'both',1,'setup','now')")
        self.claims = {
            who: {"issuer": ISSUER, "domain": "example.test", "sub": who, "email": f"{who}@example.test"}
            for who in ("member", "other")
        }
        self.ids = {who: self.store.external_identity(claim, method="oidc")
                    for who, claim in self.claims.items()}
        self.engine = create_async_engine(
            "postgresql+asyncpg://" + POSTGRES.split("://", 1)[1],
            connect_args={"server_settings": {"search_path": f'"{self.native}",pg_catalog'}},
        )
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.identity = ProductIdentityAdapter(settings, self.engine, schema=self.product,
                                               native_engine=self.engine)
        self.history = ProductHistoryAdapter(
            self.identity, self.engine, schema=self.product,
            read_markers=ProfileReadMarkers(self.engine, self.native),
        )
        self.member = await self.identity.current(self.ids["member"])
        self.other = await self.identity.current(self.ids["other"])
        self.native_users = {
            principal.id: SimpleNamespace(id=principal.id, auth_version=principal.native_auth_version)
            for principal in (self.member, self.other)
        }

    def routes_app(self) -> FastAPI:
        async def actor(request: Request, response: Response):
            principal = await self.identity.authenticate(request)
            request.state.product_principal = principal
            return self.native_users[principal.id]

        runtime = SimpleNamespace(
            product_identity=self.identity, product_history=self.history,
            product_files=None, product_continuations=None,
            database=SimpleNamespace(
                user=AsyncMock(side_effect=lambda user_id: self.native_users.get(user_id)),
                slack_mentions=None, tracer=None,
            ),
        )
        app = FastAPI()
        app.include_router(product_routes(runtime, actor))
        return app

    def drop_schemas(self):
        with psycopg.connect(POSTGRES, autocommit=True) as db:
            db.execute(f'DROP SCHEMA IF EXISTS "{self.product}" CASCADE')
            db.execute(f'DROP SCHEMA IF EXISTS "{self.native}" CASCADE')

    def headers(self, who):
        response = Response()
        sid = self.identity.legacy_security.new_session(response, identity=self.claims[who])
        cookie = SimpleCookie(response.headers["set-cookie"])["workspace_session"].value
        return {"origin": ORIGIN, "cookie": f"workspace_session={cookie}",
                "x-csrf-token": self.identity.legacy_security.csrf(sid)}

    def seed_run(self, run_id, owner, *, private=True):
        self.store.execute(
            """INSERT INTO runs
               (id,prompt,repo_url,mode,status,plugins,created_at,updated_at,model,owner_id,private_owner_id)
               VALUES (?,?,?,'chat','completed','[]','now','now','qa-history',?,?)""",
            (run_id, "Synthetic history", "", owner, owner if private else ""),
        )

    def seed_message(self, run_id, content, *, role="user", status="completed"):
        return self.store.rows(
            """INSERT INTO messages(run_id,role,content,status,client_id,created_at,user_id,revision)
               VALUES (?,?,?,?,?,'2026-12-12T00:00:00+00:00',?,1) RETURNING id""",
            (run_id, role, content, status, uuid4().hex, self.member.id),
        )[0]["id"]

    async def test_read_markers_persist_in_profile_and_control_unread(self):
        run_id = uuid4().hex
        self.seed_run(run_id, self.member.id)
        async with self.engine.begin() as db:
            await db.execute(text(
                "INSERT INTO taskonaut_users(id,username,display_name,password,role,enabled,auth_version,preferences) "
                "VALUES(:id,'member','Member','x','admin',true,1,:preferences)"
            ), {"id": self.member.id, "preferences": '{"general":{"delivery_mode":"asap"},"keep":true}'})
        page = await self.history.sessions(self.member, limit=1)
        session = page["sessions"][0]
        self.assertEqual(session["id"], run_id)
        self.assertTrue(session["unread"])
        self.assertNotIn("read_marker_key", session)
        self.assertNotIn("completion_marker", session)
        self.assertNotIn("unread_source", session)
        app = self.routes_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            marked = await client.post(
                f"/api/history/sessions/{run_id}/read", params={"source": "legacy"},
                headers=self.headers("member"),
            )
        self.assertEqual(marked.status_code, 200)
        self.assertEqual(marked.json(), {"id": run_id, "unread": False})
        page = await self.history.sessions(self.member, limit=1)
        self.assertFalse(page["sessions"][0]["unread"])
        markers = await self.history.read_markers.read(self.member.id)
        self.assertEqual(markers, {run_id: "now"})
        async with self.engine.connect() as db:
            stored = await db.scalar(text(
                "SELECT preferences FROM taskonaut_users WHERE id=:id"
            ), {"id": self.member.id})
        document = json.loads(stored)
        self.assertEqual(document["general"], {"delivery_mode": "asap"})
        self.assertIs(document["keep"], True)
        self.assertEqual(document["legacy_session_reads"], {run_id: "now"})
        other = await self.history.sessions(self.other, limit=1)
        self.assertEqual(other["sessions"], [])

    async def test_root_titles_use_the_displayed_title_and_not_message_or_prompt_matches(self):
        shown, hidden, private = (uuid4().hex for _ in range(3))
        for key in (shown, hidden, private):
            self.seed_run(key, self.other.id if key == private else self.member.id)
            self.store.execute("UPDATE runs SET prompt=? WHERE id=?", ("Scope 50%_A", key))
        self.store.execute("UPDATE runs SET display_title=? WHERE id=?", ("Scope 500BA", hidden))
        self.seed_message(hidden, "Scope 50%_A")
        page = await self.history.sessions(self.member, root_title="50%_a", limit=1)
        self.assertEqual([row["id"] for row in page["sessions"]], [shown])
        self.assertNotIn("match", page["sessions"][0])
        self.assertFalse(page["has_more"])

    async def test_personal_credential_roots_use_current_requester_not_navigation_ownership(self):
        own, linked, foreign = (uuid4().hex for _ in range(3))
        self.store.execute("""INSERT INTO users(id,kind,name,email,created_at,updated_at,slack_instance_id,
                           slack_team_id,slack_user_id,profile_eligible,profile_checked_at)
                           VALUES('teammate','slack','Teammate',?,'now','now','one','T12345678','U12345678',1,?)""",
                           (self.claims["member"]["email"], datetime.now(UTC).isoformat()))
        for key, actor in ((own, self.member.id), (linked, "teammate"), (foreign, self.other.id)):
            self.seed_run(key, self.member.id, private=False)
            self.store.execute("UPDATE runs SET active_user_id=? WHERE id=?", (actor, key))
        page = await self.history.sessions(self.member, personal_credential=True, root_title="Synthetic", limit=2)
        self.assertEqual({row["id"] for row in page["sessions"]}, {own, linked})
        self.assertFalse(page["has_more"])
        self.store.execute("UPDATE users SET profile_conflict=1 WHERE id='teammate'")
        page = await self.history.sessions(self.member, personal_credential=True, limit=1)
        self.assertEqual([row["id"] for row in page["sessions"]], [own])
        self.assertFalse(page["has_more"])

    async def test_parts_reassemble_unicode_without_loading_the_tail_in_the_list(self):
        run_id = uuid4().hex
        self.seed_run(run_id, self.member.id)
        edge = "А" * MAX_MESSAGE_CHARS
        self.seed_message(run_id, edge)
        body = edge + "😀" + "Б" * (MAX_MESSAGE_CHARS - 2) + "\r\n" + END
        message_id = self.seed_message(run_id, body, role="assistant")
        first, long = (await self.history.messages(self.member, run_id))["messages"]
        self.assertNotIn("content_paging", first)
        self.assertFalse(first["content_truncated"])
        self.assertTrue(long["content_truncated"])
        self.assertEqual(long["content"], edge)
        paging = long["content_paging"]
        self.assertEqual(paging["parts"], 3)
        parts = [await self.history.message_part(self.member, run_id, message_id,
                                                revision=paging["revision"], part=i) for i in (1, 2, 3)]
        self.assertEqual("".join(p.content for p in parts), body)
        self.assertTrue(all(0 < len(p.content) <= MAX_MESSAGE_CHARS for p in parts))

    async def test_route_binds_the_part_to_the_requested_message_and_revision(self):
        run_id = uuid4().hex
        self.seed_run(run_id, self.member.id)
        message_id = self.seed_message(run_id, "В" * MAX_MESSAGE_CHARS + END)
        shared_parent, child_id = uuid4().hex, uuid4().hex
        self.seed_run(shared_parent, self.member.id, private=False)
        self.seed_run(child_id, self.member.id, private=False)
        self.store.execute("UPDATE runs SET parent_run_id=? WHERE id=?", (shared_parent, child_id))
        app = self.routes_app()
        legacy_sid = "legacy-shared-history-session"
        legacy_cookie = self.identity.legacy_security.signer.dumps({
            "sid": legacy_sid, "role": "admin", "method": "password",
        })
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            for legacy_path in (
                f"/api/product/sessions/{run_id}",
                f"/api/product/sessions/{run_id}/messages",
                f"/api/product/sessions/{run_id}/children",
            ):
                self.assertEqual((await client.get(legacy_path)).status_code, 404)
            refused = await client.get("/api/history/sessions", params={"source": "legacy"}, headers={
                "origin": ORIGIN, "cookie": f"workspace_session={legacy_cookie}",
                "x-csrf-token": self.identity.legacy_security.csrf(legacy_sid),
            })
            self.assertEqual(refused.status_code, 401)
            headers = self.headers("member")
            url = f"/api/history/sessions/{run_id}/messages"
            page = await client.get(url, params={"source": "legacy"}, headers=headers)
            self.assertEqual(page.status_code, 200)
            revision = page.json()["messages"][0]["content_paging"]["revision"]
            query = {"source": "legacy", "revision": revision, "part": 2}
            endpoint = f"{url}/{message_id}"
            detail = await client.get(endpoint, params=query, headers=headers)
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.headers["cache-control"], "no-store")
            self.assertEqual(
                detail.json(),
                {"session_id": run_id, "message_id": message_id, "content": END, "revision": revision, "part": 2},
            )
            for params in (
                {"source": "legacy", "part": 2}, {"source": "legacy", "revision": revision},
                {"revision": revision, "part": 2}, {**query, "part": 0},
                {**query, "part": 3}, {**query, "part": 10**12}, {**query, "revision": "bad"},
            ):
                reply = await client.get(endpoint, params=params, headers=headers)
                self.assertEqual(reply.status_code, 422)
                self.assertNotIn(END, reply.text)
            denied = await client.get(endpoint, params=query, headers=self.headers("other"))
            self.assertEqual(denied.status_code, 404)
            children = await client.get(
                f"/api/history/sessions/{shared_parent}/children", params={"source": "legacy"}, headers=headers,
            )
            self.assertEqual(children.status_code, 200)
            self.assertEqual([item["id"] for item in children.json()["sessions"]], [child_id])
            self.assertEqual(children.json()["sessions"][0]["source"], "legacy")
            self.assertEqual(children.json()["sessions"][0]["key"], f"legacy:{child_id}")
            self.assertEqual(
                (await client.get(
                    f"/api/history/sessions/{shared_parent}/children", params={"source": "native"}, headers=headers,
                )).status_code,
                422,
            )
            self.assertEqual(
                (await client.post(
                    f"/api/history/sessions/{run_id}/read", params={"source": "native"}, headers=headers,
                )).status_code,
                422,
            )
            self.store.execute("UPDATE messages SET revision=revision+1 WHERE id=?", (message_id,))
            changed = await client.get(endpoint, params=query, headers=headers)
            self.assertEqual(changed.status_code, 409)
            self.assertNotIn(END, changed.text)

    async def test_last_part_changes_even_if_the_size_prefix_and_revision_stay_the_same(self):
        run_id = uuid4().hex
        self.seed_run(run_id, self.member.id)
        body = "Ж" * (64 * MAX_MESSAGE_CHARS)
        message_id = self.seed_message(run_id, body + END)
        msg, = (await self.history.messages(self.member, run_id))["messages"]
        self.assertEqual(msg["content_paging"]["parts"], 65)
        query = {"revision": msg["content_paging"]["revision"], "part": 65}
        part = await self.history.message_part(self.member, run_id, message_id, **query)
        self.assertEqual(part.content, END)
        self.store.execute("UPDATE messages SET content=? WHERE id=?", (body + END.lower(), message_id))
        with self.assertRaises(HTTPException) as changed:
            await self.history.message_part(self.member, run_id, message_id, **query)
        self.assertEqual(changed.exception.status_code, 409)

    async def test_a_public_message_still_requires_the_original_reader_and_current_grant(self):
        run_id = uuid4().hex
        self.seed_run(run_id, self.member.id, private=False)
        message_id = self.seed_message(run_id, "a" * MAX_MESSAGE_CHARS + END)
        msg, = (await self.history.messages(self.member, run_id))["messages"]
        query = {"revision": msg["content_paging"]["revision"], "part": 2}
        with self.assertRaises(HTTPException) as denied:
            await self.history.message_part(self.other, run_id, message_id, **query)
        self.assertEqual(denied.exception.status_code, 409)
        stale = dataclasses.replace(self.member, authority_version="0" * 64)
        with self.assertRaises(HTTPException) as expired:
            await self.history.message_part(stale, run_id, message_id, **query)
        self.assertEqual(expired.exception.status_code, 401)

    async def test_parts_exclude_other_runs_and_hidden_or_replaced_rows(self):
        run_id, other_run = uuid4().hex, uuid4().hex
        self.seed_run(run_id, self.member.id)
        self.seed_run(other_run, self.member.id)
        text = "a" * MAX_MESSAGE_CHARS + END
        target = self.seed_message(run_id, text)
        other = self.seed_message(run_id, text)
        foreign = self.seed_message(other_run, text)
        deleted = self.seed_message(run_id, text, status="deleted")
        service = self.seed_message(run_id, text, role="tool")
        first, second = (await self.history.messages(self.member, run_id))["messages"]
        query = {"revision": first["content_paging"]["revision"], "part": 2}
        self.assertNotEqual(first["content_paging"], second["content_paging"])
        with self.assertRaises(HTTPException) as replaced:
            await self.history.message_part(self.member, run_id, other, **query)
        self.assertEqual(replaced.exception.status_code, 409)
        for rejected in (foreign, deleted, service):
            with self.assertRaises(HTTPException) as missing:
                await self.history.message_part(self.member, run_id, rejected, **query)
            self.assertEqual(missing.exception.status_code, 404)

        async def delete_while_reading(conn, principal, session_id, rows):
            self.store.execute("UPDATE messages SET status='deleted' WHERE id=?", (target,))

        self.history.decorate_messages = delete_while_reading
        with self.assertRaises(HTTPException) as gone:
            await self.history.message_part(self.member, run_id, target, **query)
        self.assertEqual(gone.exception.status_code, 404)

    async def test_projection_strips_only_the_receipt_prefix_and_rechecks_the_audience(self):
        run_id = uuid4().hex
        self.seed_run(run_id, self.member.id)
        prefix = "Slack reply from U12345678:\n"
        raw = prefix + "Б" * (MAX_MESSAGE_CHARS - len(prefix)) + prefix + END
        message_id = self.seed_message(run_id, raw)
        assistant_id = self.seed_message(run_id, raw, role="assistant")
        self.store.execute("""INSERT INTO users(id,kind,name,created_at,updated_at,slack_instance_id,
                           slack_team_id,slack_user_id) VALUES('teammate','slack','Teammate','now','now',
                           'one','T12345678','U12345678')""")
        self.store.execute("UPDATE messages SET user_id='teammate' WHERE id=?", (message_id,))
        self.store.execute("""INSERT INTO slack_receipts(instance_id,event_id,team_id,channel,message_ts,
                           user_id,run_id,message_id) VALUES('one','reply','T12345678','C12345678','1.1',
                           'U12345678',?,?)""", (run_id, message_id))
        database = SimpleNamespace(engine=self.engine, _identity=lambda: self.identity)
        slack = SimpleNamespace(runtime=SimpleNamespace(product_history=self.history, database=database))

        async def decorate(conn, principal, session_id, rows):
            await historical_messages(slack, conn, principal, session_id, rows)

        self.history.decorate_messages = decorate
        msg, assistant = (await self.history.messages(self.member, run_id))["messages"]
        self.assertEqual(msg["source"], "slack")
        reply = await self.history.message_part(self.member, run_id, assistant_id,
                                                revision=assistant["content_paging"]["revision"], part=1)
        self.assertEqual(reply.content, raw[:MAX_MESSAGE_CHARS])
        query = {"revision": msg["content_paging"]["revision"], "part": 2}
        part = await self.history.message_part(self.member, run_id, message_id, **query)
        self.assertEqual(msg["content"] + part.content, raw.removeprefix(prefix))
        self.store.execute("UPDATE slack_receipts SET instance_id='two' WHERE message_id=?", (message_id,))
        with self.assertRaises(HTTPException) as changed:
            await self.history.message_part(self.member, run_id, message_id, **query)
        self.assertEqual(changed.exception.status_code, 409)
        self.store.execute("UPDATE slack_receipts SET instance_id='one' WHERE message_id=?", (message_id,))
        checks = iter(({run_id}, set()))

        async def audience(conn, principal, ids):
            return next(checks)

        self.history.slack_access = audience
        with self.assertRaises(HTTPException) as denied:
            await self.history.message_part(self.member, run_id, message_id, **query)
        self.assertEqual(denied.exception.status_code, 404)

    async def test_continuation_access_is_rechecked_after_the_last_message_read(self):
        run_id = uuid4().hex
        self.seed_run(run_id, self.member.id)
        message_id = self.seed_message(run_id, "a" * MAX_MESSAGE_CHARS + END)
        msg, = (await self.history.messages(self.member, run_id))["messages"]
        allowed = {run_id}
        reads = 0

        async def continuation_access(conn, principal, ids):
            return allowed.intersection(ids)

        async def revoke_during_read(conn, principal, session_id, rows):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.assertEqual(await conn.scalar(text("SHOW transaction_isolation")), "repeatable read")
                self.assertEqual(await conn.scalar(text("SHOW transaction_read_only")), "on")
                allowed.clear()

        self.history.continuation_access = continuation_access
        self.history.decorate_messages = revoke_during_read
        with self.assertRaises(HTTPException) as denied:
            await self.history.message_part(self.member, run_id, message_id,
                                            revision=msg["content_paging"]["revision"], part=2)
        self.assertEqual(denied.exception.status_code, 404)

    async def test_change_during_audience_refresh_is_seen_in_the_final_snapshot(self):
        run_id = uuid4().hex
        self.seed_run(run_id, self.member.id)
        prefix = "a" * MAX_MESSAGE_CHARS
        message_id = self.seed_message(run_id, prefix + END)
        msg, = (await self.history.messages(self.member, run_id))["messages"]
        refreshes = 0

        async def change_tail(principal, ids):
            nonlocal refreshes
            refreshes += 1
            if refreshes == 2:
                self.store.execute("UPDATE messages SET content=? WHERE id=?", (prefix + END.lower(), message_id))

        self.history.slack_prefetch = change_tail
        with self.assertRaises(HTTPException) as denied:
            await self.history.message_part(self.member, run_id, message_id,
                                            revision=msg["content_paging"]["revision"], part=2)
        self.assertEqual(denied.exception.status_code, 404)
