"""Personal folders and owner-controlled chat audiences through the HTTP API."""

import tempfile
import unittest
from pathlib import Path

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import func, select

from taskonaut.api import create_app
from taskonaut.models import Base, Session, SessionFolder, SessionPreference, Turn, User, new_id
from taskonaut.runtime import Runtime
from taskonaut.session_visibility import reconcile
from taskonaut.settings import Settings


class PrivateFolderChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="private-folder-chat-")
        self.addCleanup(directory.cleanup)
        self.runtime = Runtime(Settings(
            _env_file=None, data_dir=Path(directory.name), product_mode="standalone",
            database_url="", encryption_key=Fernet.generate_key().decode(),
        ))
        self.addAsyncCleanup(self.runtime.close)
        self.db = self.runtime.database
        async with self.db.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with self.db.sessions() as db:
            db.add_all([User(id=i, username=i, display_name=i, password="x", role="member",
                             enabled=True, auth_version=1) for i in ("owner", "other")])
            await db.commit()
        token, csrf = self.runtime.security.issue_session("owner", 1)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(
            app=create_app(self.runtime, run_dispatcher=False)), base_url="http://synthetic",
            headers={"origin": "http://synthetic", "x-taskonaut-csrf": csrf})
        self.client.cookies["taskonaut_session"] = token
        self.addAsyncCleanup(self.client.aclose)

    async def create_folder(self, name: str) -> dict:
        response = await self.client.post("/api/session-folders", json={"name": name})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def sign_in(self, user: str):
        token, csrf = self.runtime.security.issue_session(user, 1)
        self.client.cookies["taskonaut_session"] = token
        self.client.headers["x-taskonaut-csrf"] = csrf

    async def change(self, target="shared", current="private", pending=None):
        return await self.client.put("/api/sessions/chat/visibility", json={
            "visibility": target, "expected_visibility": current, "expected_pending_visibility": pending,
        })

    async def test_only_owner_can_share_and_revoke_and_stale_draft_is_refused(self):
        async with self.db.sessions.begin() as db:
            db.add(Session(id="chat", owner_id="owner", model="", visibility="private"))
        url = "/api/sessions/chat/messages"
        self.sign_in("other")
        self.assertEqual((await self.change()).status_code, 404)
        self.assertEqual((await self.client.get(url)).status_code, 404)
        self.sign_in("owner")
        self.assertEqual((await self.change()).status_code, 200)
        self.assertEqual((await self.change()).status_code, 409)
        stale = await self.client.post(url, json={
            "request_key": "old-draft", "prompt": "not for sharing", "expected_visibility": "private",
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.sign_in("other")
        self.assertEqual((await self.client.get(url)).json(), [])
        self.assertEqual((await self.change("private", "shared")).status_code, 403)
        self.sign_in("owner")
        self.assertEqual((await self.change("private", "shared")).status_code, 200)
        self.sign_in("other")
        self.assertEqual((await self.client.get(url)).status_code, 404)

    async def test_visibility_change_excludes_archive_deleted_and_external_sessions(self):
        async with self.db.sessions.begin() as db:
            db.add(Session(id="chat", owner_id="owner", model="", visibility="private", archived=True))
        self.assertEqual((await self.change()).status_code, 403)
        async with self.db.sessions.begin() as db:
            row = await db.get(Session, "chat")
            row.archived = False
            row.surface = "slack"
        self.assertEqual((await self.change()).status_code, 403)
        async with self.db.sessions.begin() as db:
            row = await db.get(Session, "chat")
            row.surface = "web"
            row.deleted = True
        self.assertEqual((await self.change()).status_code, 404)

    async def test_deferred_visibility_is_cancellable_and_fenced_by_owner_and_turns(self):
        async with self.db.sessions.begin() as db:
            db.add(Session(id="chat", owner_id="owner", model="", visibility="private", active_turn="t"))
            await db.flush()
            db.add(Turn(id="t", session_id="chat", actor_id="owner", request_key="one", request_fingerprint="fp",
                        prompt="x", model="test", status="running", workflow_id="workflow"))
        self.assertEqual((await self.change()).status_code, 200)
        await reconcile(self.db)
        self.assertEqual((await self.change()).status_code, 409)
        self.assertEqual((await self.change("private", pending="shared")).status_code, 200)
        async with self.db.sessions.begin() as db:
            row = await db.get(Session, "chat")
            self.assertEqual(row.visibility, "private")
            row.active_turn = None
        self.assertEqual((await self.change()).status_code, 200)
        await reconcile(self.db)
        async with self.db.sessions.begin() as db:
            self.assertEqual((await db.get(Session, "chat")).visibility, "private")
            (await db.get(Turn, "t")).status = "completed"
        await reconcile(self.db)
        async with self.db.sessions.begin() as db:
            self.assertEqual((await db.get(Session, "chat")).visibility, "shared")
            (await db.get(Turn, "t")).status = "queued"
        self.assertEqual((await self.change("private", "shared")).status_code, 200)
        refused = await self.client.post("/api/sessions/chat/messages", json={
            "request_key": "new-goal", "prompt": "/goal Start more work", "expected_visibility": "shared",
        })
        self.assertEqual(refused.status_code, 409, refused.text)
        async with self.db.sessions.begin() as db:
            (await db.get(User, "owner")).enabled = False
            (await db.get(Turn, "t")).status = "failed"
        await reconcile(self.db)
        async with self.db.sessions() as db:
            self.assertEqual((await db.get(Session, "chat")).visibility, "private")

    async def test_changed_owner_authority_cancels_pending_publication(self):
        async with self.db.sessions.begin() as db:
            db.add(Session(id="chat", owner_id="owner", model="", visibility="private"))
            await db.flush()
            db.add(Turn(id="t", session_id="chat", actor_id="owner", request_key="one", request_fingerprint="fp",
                        prompt="x", model="test", status="queued", workflow_id="workflow"))
        self.assertEqual((await self.change()).status_code, 200)
        async with self.db.sessions.begin() as db:
            (await db.get(User, "owner")).auth_version += 1
            (await db.get(Turn, "t")).status = "stopped"
        await reconcile(self.db)
        async with self.db.sessions() as db:
            self.assertEqual((await db.get(Session, "chat")).visibility, "private")

    async def counts(self) -> tuple[int, int]:
        async with self.db.sessions() as db:
            sessions = await db.scalar(select(func.count()).select_from(Session))
            preferences = await db.scalar(select(func.count()).select_from(SessionPreference))
        return sessions or 0, preferences or 0

    async def test_private_folder_chat_saves_the_resolved_folder_without_a_second_write(self):
        folder = await self.create_folder("Reports")
        renamed = await self.client.patch(f"/api/session-folders/{folder['id']}", json={"name": "Reports 2026"})
        self.assertEqual(renamed.status_code, 200, renamed.text)

        response = await self.client.post("/api/sessions", json={
            "visibility": "private", "folder_id": folder["id"],
        })
        self.assertEqual(response.status_code, 200, response.text)
        created = response.json()
        self.assertEqual(created["visibility"], "private")
        self.assertEqual(created["owner_id"], "owner")
        self.assertEqual(created["surface"], "web")
        self.assertIsNone(created["active_turn"])
        self.assertEqual(created["folder"], "Reports 2026")
        self.assertEqual(await self.counts(), (1, 1))

        async with self.db.sessions() as db:
            preference = await db.get(SessionPreference, ("owner", created["id"]))
            self.assertIsNotNone(preference)
            self.assertEqual(preference.folder, "Reports 2026")
        detail = await self.client.get(f"/api/sessions/{created['id']}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["session"]["folder"], "Reports 2026")
        messages = await self.client.get(f"/api/sessions/{created['id']}/messages")
        self.assertEqual(messages.status_code, 200, messages.text)
        self.assertEqual(messages.json(), [])

    async def test_plain_session_summary_has_an_empty_folder_and_no_preference(self):
        response = await self.client.post("/api/sessions", json={"visibility": "shared"})
        self.assertEqual(response.status_code, 200, response.text)
        created = response.json()
        self.assertEqual(created["folder"], "")
        self.assertEqual(await self.counts(), (1, 0))

    async def test_shared_chat_keeps_the_folder_personal(self):
        folder = await self.create_folder("Reports")
        response = await self.client.post("/api/sessions", json={
            "visibility": "shared", "folder_id": folder["id"],
        })
        self.assertEqual(response.status_code, 200, response.text)
        created = response.json()
        self.assertEqual(created["visibility"], "shared")
        self.assertEqual(created["folder"], "Reports")
        self.assertEqual(await self.counts(), (1, 1))
        url = f"/api/sessions/{created['id']}"
        self.sign_in("other")
        detail = await self.client.get(url)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["session"]["folder"], "")
        self.assertEqual((await self.client.post("/api/sessions", json={
            "visibility": "shared", "folder_id": folder["id"],
        })).status_code, 404)
        self.assertEqual(await self.counts(), (1, 1))
        self.sign_in("owner")
        self.assertEqual((await self.client.get(url)).json()["session"]["folder"], "Reports")

    async def test_folder_chat_does_not_implicitly_share(self):
        folder = await self.create_folder("Reports")
        response = await self.client.post("/api/sessions", json={"folder_id": folder["id"]})
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(await self.counts(), (0, 0))

    async def test_missing_and_foreign_folders_do_not_create_orphan_sessions(self):
        foreign_id = new_id()
        async with self.db.sessions() as db:
            db.add(SessionFolder(id=foreign_id, user_id="other", name="Foreign"))
            await db.commit()

        for folder_id in (new_id(), foreign_id):
            response = await self.client.post("/api/sessions", json={
                "visibility": "private", "folder_id": folder_id,
            })
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(response.json()["detail"], "Folder not found.")
            self.assertEqual(await self.counts(), (0, 0))

    async def test_recreated_folder_with_the_same_name_does_not_receive_the_old_id(self):
        first = await self.create_folder("Reports")
        removed = await self.client.delete(f"/api/session-folders/{first['id']}")
        self.assertEqual(removed.status_code, 200, removed.text)
        second = await self.create_folder("Reports")
        self.assertNotEqual(first["id"], second["id"])

        stale = await self.client.post("/api/sessions", json={
            "visibility": "private", "folder_id": first["id"],
        })
        self.assertEqual(stale.status_code, 404, stale.text)
        self.assertEqual(await self.counts(), (0, 0))

        current = await self.client.post("/api/sessions", json={
            "visibility": "private", "folder_id": second["id"],
        })
        self.assertEqual(current.status_code, 200, current.text)
        self.assertEqual(current.json()["folder"], "Reports")
        self.assertEqual(await self.counts(), (1, 1))
