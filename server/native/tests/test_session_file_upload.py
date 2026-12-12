import os
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from sqlalchemy import func, select

from taskonaut import images
from taskonaut.agent_graph_evidence_session import EVENT_KIND
from taskonaut.api import COOKIE, create_app
from taskonaut.images import can_upload_session_file
from taskonaut.models import Base, Event, Message, Session, Turn, TurnImage, Upload, User
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings


POSTGRES = os.environ.get("TASKONAUT_TEST_POSTGRES")
ORIGIN = "http://localhost"
CONTENT = "Synthetic files in a chat.\r\n".encode()


class SessionFileUploadTests(unittest.IsolatedAsyncioTestCase):
    postgres = False

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="session-upload-")
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.schema = ""
        if self.postgres:
            self.schema = "session_upload_" + uuid4().hex[:12]
            with psycopg.connect(POSTGRES, autocommit=True) as db:
                db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
            self.addCleanup(self.drop_schema)
        settings = Settings(
            _env_file=None, data_dir=self.data_dir, database_url=POSTGRES if self.postgres else "",
            database_schema=self.schema, native_schema_mode="verify" if self.postgres else "auto",
            encryption_key=secrets.token_urlsafe(48),
            public_url=ORIGIN, artifact_bucket="", gateway_url="", default_model="", model_routes=[],
        )
        settings.provision_models(())
        self.runtime = Runtime(settings)
        self.addAsyncCleanup(self.runtime.close)
        async with self.runtime.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.runtime.database.sessions.begin() as db:
            owner, member = (
                User(username=name, display_name=name, password="unused", role="member") for name in ("owner", "member")
            )
            db.add_all([owner, member])
            await db.flush()
            shared = Session(owner_id=owner.id, visibility="shared", title="Shared", model="")
            private = Session(owner_id=owner.id, visibility="private", title="Private", model="")
            archived = Session(owner_id=owner.id, visibility="shared", title="Archived", archived=True, model="")
            db.add_all([shared, private, archived])
            await db.flush()
            self.owner, self.member = owner.id, member.id
            self.shared, self.private, self.archived = shared.id, private.id, archived.id
            self.shared_revision = shared.revision
        self.app = create_app(self.runtime, run_dispatcher=False)

    def drop_schema(self):
        with psycopg.connect(POSTGRES, autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    def client(self, actor, *, csrf=True):
        cookie, token = self.runtime.security.issue_session(actor, 1)
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN, cookies={COOKIE: cookie},
            headers={"origin": ORIGIN, "x-taskonaut-csrf": token if csrf else ""},
        )

    @staticmethod
    async def save(client, session_id, *, name="файл.txt", content=CONTENT):
        return await client.post(f"/api/sessions/{session_id}/uploads", params={"name": name}, content=content)

    async def test_saved_file_has_the_chat_audience_and_is_not_a_message_attachment(self):
        async with self.client(self.owner) as owner:
            draft = await owner.post("/api/uploads", params={"name": "draft.txt"}, content=b"Private draft")
            saved = await self.save(owner, self.shared)
            private = await self.save(owner, self.private)
            for response in (draft, saved, private):
                self.assertEqual(response.status_code, 201, response.text)
            draft_id, file_id, private_id = (response.json()["id"] for response in (draft, saved, private))
            workspace = await owner.get(f"/api/sessions/{self.shared}/workspace")
            self.assertEqual(workspace.status_code, 200, workspace.text)
            self.assertTrue(workspace.json()["can_upload"])
            self.assertEqual([(row["id"], row["size"]) for row in workspace.json()["sources"]], [(file_id, len(CONTENT))])
            for misplaced in (draft_id, private_id):
                response = await owner.get(f"/api/sessions/{self.shared}/file-preview/upload/{misplaced}/download")
                self.assertEqual(response.status_code, 404, response.text)
        async with self.client(self.member) as member:
            workspace = await member.get(f"/api/sessions/{self.shared}/workspace")
            self.assertEqual(workspace.status_code, 200, workspace.text)
            self.assertFalse(workspace.json()["can_upload"])
            scope = f"/api/sessions/{self.shared}/file-preview/upload/{file_id}"
            preview = await member.get(scope)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.json()["text"], CONTENT.decode())
            downloaded = await member.get(scope + "/download")
            self.assertEqual(downloaded.status_code, 200, downloaded.text)
            self.assertEqual(downloaded.content, CONTENT)
            self.assertTrue(downloaded.headers["content-disposition"].startswith("attachment;"))
            for hidden in (draft_id, private_id):
                self.assertEqual((await member.get(f"/api/uploads/{hidden}")).status_code, 404)
        async with self.runtime.database.sessions() as db:
            self.assertIsNone((await db.get(Upload, draft_id)).session_id)
            self.assertEqual((await db.get(Upload, file_id)).session_id, self.shared)
            self.assertEqual((await db.get(Session, self.shared)).revision, self.shared_revision)
            for model in (Message, Turn, TurnImage):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model)), 0)

    async def test_declined_uploads_store_no_file(self):
        async with self.runtime.database.sessions.begin() as db:
            deleted = Session(owner_id=self.owner, model="", deleted=True)
            evidence = Session(owner_id=self.owner, model="", visibility="private")
            db.add_all([deleted, evidence])
            await db.flush()
            turn = Turn(
                session_id=evidence.id, actor_id=self.owner, model="", status="completed",
                request_key="evidence", request_fingerprint="evidence", prompt="",
                workflow_id="evidence-fixture",
            )
            db.add(turn)
            await db.flush()
            db.add(Event(
                session_id=evidence.id, turn_id=turn.id, kind=EVENT_KIND, identity="evidence-fixture",
                content=self.runtime.security.seal("{}"),
            ))
        async with self.client(self.member) as member:
            self.assertEqual((await self.save(member, self.shared)).status_code, 403)
            self.assertEqual((await self.save(member, self.private)).status_code, 404)
        async with self.client(self.owner, csrf=False) as owner:
            self.assertEqual((await self.save(owner, self.shared)).status_code, 403)
        async with self.client(self.owner) as owner:
            self.assertEqual((await self.save(owner, self.archived)).status_code, 403)
            self.assertEqual((await self.save(owner, deleted.id)).status_code, 404)
            self.assertEqual((await self.save(owner, evidence.id)).status_code, 403)
            self.assertEqual((await self.save(owner, self.shared, name="not-an-image.png")).status_code, 422)
        async with self.runtime.database.sessions() as db:
            machine = await db.get(User, self.owner)
            machine.product_principal = SimpleNamespace(machine=True)
            self.assertFalse(await can_upload_session_file(self.runtime.database, db, await db.get(Session, self.shared), machine))
            self.assertEqual(await db.scalar(select(func.count()).select_from(Upload)), 0)
        self.assertFalse(self.runtime.objects.directory.exists())

    async def test_archive_while_storing_does_not_publish_a_file(self):
        put = self.runtime.objects.put

        async def store_then_archive(content):
            digest = await put(content)
            async with self.runtime.database.sessions.begin() as db:
                session = await db.get(Session, self.shared)
                session.archived = True
            return digest

        async with self.client(self.owner) as owner:
            with patch.object(self.runtime.objects, "put", side_effect=store_then_archive):
                refused = await self.save(owner, self.shared)
            self.assertEqual(refused.status_code, 403, refused.text)
            workspace = await owner.get(f"/api/sessions/{self.shared}/workspace")
            self.assertEqual(workspace.status_code, 200, workspace.text)
            self.assertEqual(workspace.json()["sources"], [])
            self.assertFalse(workspace.json()["can_upload"])

    async def test_sqlite_write_fence_prevents_archive_between_recheck_and_insert(self):
        if self.postgres:
            self.skipTest("SQLite-specific write reservation")

        checks = 0

        async def try_archive_after_check(*args):
            nonlocal checks
            permitted = await can_upload_session_file(*args)
            checks += 1
            if checks == 2:
                with closing(sqlite3.connect(self.data_dir / "taskonaut.db", timeout=0)) as writer:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        writer.execute("UPDATE taskonaut_sessions SET archived = 1 WHERE id = ?", (self.shared,))
            return permitted

        async with self.client(self.owner) as owner:
            with patch.object(images, "can_upload_session_file", side_effect=try_archive_after_check):
                saved = await self.save(owner, self.shared)
            self.assertEqual(saved.status_code, 201, saved.text)
        self.assertEqual(checks, 2)


@unittest.skipUnless(POSTGRES, "isolated PostgreSQL fixture not configured")
class SessionFileUploadPostgresTests(SessionFileUploadTests):
    postgres = True
