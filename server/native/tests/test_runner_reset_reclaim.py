"""Tests for inode-preserving Assignment.reset(), POST /reset, reclaim, and dedup."""
import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select

from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.models import Base, Event, Session, Turn, User
from taskonaut.runner_auth import RunnerAuthority
from taskonaut.runner_capacity import RunnerCapacity
from taskonaut.runner_contracts import (
    PreparedDesktopSlot,
    PreparedRunnerSlot,
    RunnerAssignmentUnassigned,
    RunnerScope,
    slot_digest,
)
from taskonaut.runner_control import ObservationError, RunnerControl
from taskonaut.runner_preparation import (
    MARKER,
    Assignment,
    _clean_runtime_tmp,
    _wipe_root_preserving_marker,
)
from taskonaut.runner_service import Runtime, SlotRuntime, make_server
from taskonaut.runner_workspace import RunnerBackend
from taskonaut.security import Security
from taskonaut.settings import Settings


def _unified_slot(index: int = 1) -> PreparedRunnerSlot:
    return PreparedRunnerSlot(
        runner_id=f"unified-{index}",
        image="runner@sha256:" + "a" * 64,
        source_sha="b" * 40,
        storage_id=f"ustore-{index}",
        helpers_sha256="c" * 64,
        shell_url=f"http://unified-{index}.internal:8080",
        projects_id=f"uprojects-{index}",
        downloads_id=f"udownloads-{index}",
        home_id=f"uhome-{index}",
        journal_id=f"ujournal-{index}",
        unified=True,
    )


def _paired_slot(index: int = 2) -> PreparedRunnerSlot:
    return PreparedRunnerSlot(
        runner_id=f"paired-{index}",
        image="runner@sha256:" + "a" * 64,
        source_sha="b" * 40,
        storage_id=f"pstore-{index}",
        helpers_sha256="c" * 64,
        shell_url=f"http://shell-{index}.internal:8080",
        projects_id=f"pprojects-{index}",
        downloads_id=f"pdownloads-{index}",
        home_id=f"phome-{index}",
        journal_id=f"pjournal-{index}",
        desktop=PreparedDesktopSlot(
            url=f"http://desktop-{index}.internal:8080",
            home_id=f"pdhome-{index}",
            journal_id=f"pdjournal-{index}",
        ),
    )


_ORIG_FSTAT = os.fstat


def _fake_root_fstat(fd: int) -> os.stat_result:
    st = _ORIG_FSTAT(fd)
    return os.stat_result((st.st_mode & ~0o077, st.st_ino, st.st_dev, st.st_nlink, 0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))


class ResetFilesystemTests(unittest.TestCase):
    def test_wipe_root_preserves_inode_and_marker_without_following_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            outside = Path(tmp) / "outside"
            root.mkdir(mode=0o700)
            outside.mkdir(mode=0o700)
            sentinel = outside / "keep.txt"
            sentinel.write_text("must-survive")

            before_ino = root.stat().st_ino
            marker = root / MARKER
            marker.mkdir(mode=0o700)
            (marker / "receipt.json").write_text("{}\n")
            (marker / "recovery.json").write_text("{}\n")

            (root / "file.txt").write_text("delete")
            nested = root / "a" / "b"
            nested.mkdir(parents=True)
            (nested / "c.txt").write_text("delete")
            (root / "escape-dir").symlink_to(outside)
            (root / "escape-file").symlink_to(sentinel)

            _wipe_root_preserving_marker(root)

            self.assertEqual(root.stat().st_ino, before_ino)
            self.assertEqual(os.listdir(root), [MARKER])
            self.assertTrue((marker / "receipt.json").exists())
            self.assertTrue((marker / "recovery.json").exists())
            self.assertEqual(sentinel.read_text(), "must-survive")

    def test_clean_runtime_tmp_removes_only_runner_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            xdg = troot / "taskonaut-xdg"
            xdg.mkdir()
            (xdg / "state").write_text("x")
            nd = troot / "taskonaut-native-desktop"
            nd.mkdir()
            (nd / "trace.jsonl").write_text("x")
            dbus = troot / "taskonaut-dbus"
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(dbus))
            lock = troot / ".X99-lock"
            lock.write_text("1234\n")
            x11 = troot / ".X11-unix"
            x11.mkdir()
            x99 = x11 / "X99"
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(x99))
            unrelated = troot / "keep-me"
            unrelated.write_text("ok")

            _clean_runtime_tmp(troot)

            for gone in (xdg, nd, dbus, lock, x99):
                self.assertFalse(os.path.lexists(gone))
            self.assertTrue(x11.is_dir())
            self.assertEqual(unrelated.read_text(), "ok")

    def test_assignment_reset_wipes_journal_retains_pins_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            projects, home, journal, downloads, troot = (
                base / name for name in ("projects", "home", "journal", "downloads", "tmp")
            )
            for path in (projects, home, journal, downloads, troot):
                path.mkdir(mode=0o700)
                if path is not troot and path is not journal:
                    (path / MARKER).mkdir(mode=0o700)
            for name in ("storage-id", "preparation.json", "recovery.json"):
                (journal / name).write_text(f"keep-{name}\n")
            for dirname in ("commands", "shell-commands", "desktop-commands"):
                (journal / dirname / "job").mkdir(parents=True)
                (journal / dirname / "job" / "receipt.json").write_text("{}")
            for fname in (
                "assignment.json",
                "assignment.pending",
                "desktop-start.json",
                "desktop-generation.json",
                "desktop-clean-stop.json",
                "desktop-profile.json",
                "desktop-profile-intent.json",
                "desktop-launch.pending",
                "desktop-history-abc123.json",
            ):
                (journal / fname).write_text("{}\n")
            (projects / "dirty.txt").write_text("bye")
            (home / ".cache").mkdir()
            (home / ".cache" / "x").write_text("bye")
            (downloads / "file.bin").write_bytes(b"123")
            (troot / ".X99-lock").write_text("42\n")

            slot = _unified_slot()
            with patch("taskonaut.runner_preparation.validate"):
                assignment = Assignment(slot, projects, home, journal, downloads, mode="unified")
            with (
                patch("taskonaut.runner_preparation.os.fstat", side_effect=_fake_root_fstat),
                patch("taskonaut.runner_preparation.validate") as validate_mock,
            ):
                first = assignment.reset(tmp_root=troot)
                second = assignment.reset(tmp_root=troot)

            self.assertEqual(first, {"status": "unassigned", "mode": "unified", "protocol": 2})
            self.assertEqual(second, {"status": "unassigned", "mode": "unified", "protocol": 2})
            self.assertEqual(validate_mock.call_count, 2)
            for kept in ("storage-id", "preparation.json", "recovery.json"):
                self.assertEqual((journal / kept).read_text(), f"keep-{kept}\n")
            remaining_journal = set(os.listdir(journal))
            self.assertEqual(remaining_journal, {"storage-id", "preparation.json", "recovery.json", "assignment.lock"})
            self.assertEqual(os.listdir(projects), [MARKER])
            self.assertEqual(os.listdir(home), [MARKER])
            self.assertEqual(os.listdir(downloads), [MARKER])
            self.assertFalse((troot / ".X99-lock").exists())


class SlotResetEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.slot = _unified_slot()
        self.scope = RunnerScope(actor_id="actor", workspace_key="d" * 64)
        self.identity = self.slot.identity_for(self.scope).identity
        self.assignment_mock = MagicMock()
        self.assignment_mock.load.return_value = self.identity
        self.assignment_mock.reset.return_value = {"status": "unassigned", "mode": "unified", "protocol": 2}
        with (
            patch("taskonaut.runner_service.Assignment", return_value=self.assignment_mock),
            patch("taskonaut.runner_service.DesktopLifecycle") as desktop_cls,
        ):
            desktop_mock = desktop_cls.return_value
            desktop_mock.observe.return_value = SimpleNamespace(status="stopped", start_id=None)
            self.desktop_mock = desktop_mock
            self.runtime = SlotRuntime(
                self.slot, base / "j", base / "w", base / "h", base / "d", mode="unified",
            )
        self.preview_mock = MagicMock()
        self.runtime.preview = self.preview_mock

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        public.pop("key_ops", None)
        public.update(kid="test", alg="RS256", use="sig")
        self.authority = RunnerAuthority(
            "https://issuer.example", "system:serviceaccount:taskonaut:worker", {"keys": [public]},
        )
        now = int(time.time())
        self.token = jwt.encode(
            {"iss": self.authority.issuer, "sub": self.authority.subject,
             "aud": ["taskonaut-runner-control"], "iat": now, "nbf": now, "exp": now + 600},
            key, algorithm="RS256", headers={"kid": "test"},
        )
        self.server = make_server(self.runtime, self.authority, ("127.0.0.1", 0))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _post(self, path: str, body: dict, headers: dict[str, str]):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        conn.request("POST", path, body=json.dumps(body), headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_reset_requires_auth_and_slot_digest(self):
        status, _ = self._post("/reset", {}, {})
        self.assertEqual(status, 401)
        status, _ = self._post(
            "/reset", {}, {"Authorization": "Bearer " + self.token, "X-Taskonaut-Runner-Identity": "wrong"},
        )
        self.assertEqual(status, 401)

    def test_reset_stops_all_and_is_idempotent_when_unassigned(self):
        headers = {
            "Authorization": "Bearer " + self.token,
            "X-Taskonaut-Runner-Identity": slot_digest(self.slot),
        }
        with patch("taskonaut.runner_service.fence_guest_processes") as fence:
            status, raw = self._post("/reset", {"slot": self.slot.model_dump()}, headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw), {"status": "unassigned", "mode": "unified", "protocol": 2})
            self.preview_mock.stop.assert_called_once()
            self.desktop_mock.close.assert_called_once()
            fence.assert_called_once_with(uid=10000)
            self.assignment_mock.reset.assert_called_once()
            self.assertIsNone(self.runtime.runtime)
            self.assertIsNone(self.runtime.shell_runtime)
            self.assertIsNone(self.runtime.desktop_runtime)

            # Second call when already unassigned stays idempotent.
            self.assignment_mock.load.return_value = None
            status2, raw2 = self._post("/reset", {}, headers)
            self.assertEqual(status2, 200)
            self.assertEqual(json.loads(raw2), {"status": "unassigned", "mode": "unified", "protocol": 2})

    def test_bound_runtime_rejects_reset(self):
        bound = Runtime(self.identity, "shell", Path(self.tmp.name), Path(self.tmp.name))
        server = make_server(bound, self.authority, ("127.0.0.1", 0))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        conn.request(
            "POST", "/reset", body="{}",
            headers={"Authorization": "Bearer " + self.token, "X-Taskonaut-Runner-Identity": slot_digest(self.slot)},
        )
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 401)


class ReclaimAndAcquireDedupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="reclaim-")
        self.addCleanup(self.tmp.cleanup)
        self.token_file = Path(self.tmp.name) / "token"
        self.token_file.write_text("control-token")
        self.unified = _unified_slot(1)
        self.paired = _paired_slot(2)
        self.settings = Settings(
            _env_file=None,
            data_dir=self.tmp.name,
            runner_capacity=[self.unified, self.paired],
            runner_identity_token_file=self.token_file,
        )
        self.db = Database(self.settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.db.engine.dispose)
        async with self.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.scopes = [RunScope(f"s{i}", f"t{i}", "actor", "test", visibility="shared") for i in (1, 2, 3)]
        async with self.db.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            for scope in self.scopes:
                db.add(Session(
                    id=scope.session_id, owner_id="actor", model="test", visibility="shared",
                    status="running", active_turn=scope.turn_id,
                ))
                await db.flush()
                db.add(Turn(
                    id=scope.turn_id, session_id=scope.session_id, actor_id="actor", model="test",
                    status="running", request_key=scope.turn_id, request_fingerprint="test",
                    prompt="test", workflow_id=scope.turn_id,
                ))
        self.capacity = RunnerCapacity(self.db)

    def _rscope(self, scope: RunScope) -> RunnerScope:
        return RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key)

    async def test_reclaim_unified_dedups_reset_and_releases_slot(self):
        scope = self.scopes[0]
        rs = self._rscope(scope)
        await self.capacity.resolve(scope.session_id, rs, allocate=True, authority=scope, modes=("shell", "desktop"))
        control = MagicMock()
        control.reset = AsyncMock(return_value=RunnerAssignmentUnassigned(status="unassigned", mode="unified", protocol=2))

        self.assertTrue(await self.capacity.reclaim(scope.session_id, control=control))
        control.reset.assert_awaited_once_with(self.unified, mode="shell")

        # Calling reclaim again after release is a no-op.
        control.reset.reset_mock()
        self.assertFalse(await self.capacity.reclaim(scope.session_id, control=control))
        control.reset.assert_not_awaited()

        # Slot is reusable by another session now.
        next_scope = self.scopes[2]
        reused = await self.capacity.resolve(
            next_scope.session_id, self._rscope(next_scope), allocate=True, authority=next_scope, modes=("shell", "desktop"),
        )
        self.assertEqual(reused.runner_id, self.unified.runner_id)

    async def test_reclaim_fail_closed_keeps_slot_reserved_on_reset_error(self):
        self.settings.runner_capacity = [self.paired]
        scope = self.scopes[0]
        rs = self._rscope(scope)
        await self.capacity.resolve(scope.session_id, rs, allocate=True, authority=scope, modes=("shell", "desktop"))

        control = MagicMock()
        control.reset = AsyncMock(side_effect=[
            RunnerAssignmentUnassigned(status="unassigned", mode="desktop", protocol=2),
            ObservationError("second endpoint unreachable"),
        ])
        with self.assertRaises(ObservationError):
            await self.capacity.reclaim(scope.session_id, control=control)
        self.assertEqual(control.reset.await_count, 2)

        async with self.db.sessions() as db:
            releases = list(await db.scalars(select(Event).where(Event.kind == "runner_release")))
        self.assertEqual(releases, [])

    async def test_runner_control_reset_validates_response(self):
        control = RunnerControl(self.settings)
        ok_resp = httpx.Response(
            200, json={"status": "unassigned", "mode": "unified", "protocol": 2},
            request=httpx.Request("POST", self.unified.shell_url + "/reset"),
        )
        with patch("taskonaut.runner_control.httpx.AsyncClient.post", new=AsyncMock(return_value=ok_resp)) as post:
            res = await control.reset(self.unified, mode="shell")
            self.assertEqual(res.status, "unassigned")
            self.assertEqual(res.mode, "unified")
            self.assertEqual(post.call_args.kwargs["headers"]["X-Taskonaut-Runner-Identity"], slot_digest(self.unified))

        bad_resp = httpx.Response(
            200, json={"status": "unassigned", "mode": "shell", "protocol": 2},
            request=httpx.Request("POST", self.unified.shell_url + "/reset"),
        )
        with (
            patch("taskonaut.runner_control.httpx.AsyncClient.post", new=AsyncMock(return_value=bad_resp)),
            self.assertRaises(ObservationError),
        ):
            await control.reset(self.unified, mode="shell")

    async def test_runner_backend_acquire_deduplicates_unified_endpoint(self):
        self.settings.runner_capacity = [self.unified]
        scope = self.scopes[0]
        rs = self._rscope(scope)
        backend = RunnerBackend(
            self.settings, scope=rs, database=self.db, session_id=scope.session_id, authority=scope,
        )
        with patch.object(backend.control, "assignment", new=AsyncMock(side_effect=[False, True])) as assign:
            binding = await backend._acquire()
        self.assertEqual(binding.runner_id, self.unified.runner_id)
        self.assertEqual(assign.await_count, 2)
        self.assertTrue(assign.await_args_list[0].kwargs["observe"])
        self.assertFalse(assign.await_args_list[1].kwargs.get("observe", False))


if __name__ == "__main__":
    unittest.main()
