"""Tests for unified runner mode, local preview policy, and browser guest loopback SSRF guard."""
import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from pydantic import ValidationError
from pydantic_ai.workspaces import WorkspaceRef

from taskonaut.acceptance_contracts import BrowserAcceptancePolicy
from taskonaut.browser_policy import (
    BrowserAssertion,
    active_preview_origin,
    for_scope,
    preview_origin,
    record_preview_event,
)
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.models import Base, Session, Turn, User
from taskonaut.runner_contracts import (
    PreparedRunnerSlot,
    RunnerAssignmentUnassigned,
    RunnerBinding,
    RunnerHealth,
    RunnerScope,
)
from taskonaut.runner_preparation import MARKER
from taskonaut.runner_service import DesktopLifecycle, SlotRuntime
from taskonaut.security import Security
from taskonaut.settings import Settings

GUEST = Path(__file__).resolve().parents[1] / "browser_guest.py"
START = Path(__file__).resolve().parents[3] / "images" / "runner" / "start.py"
COMPOSE = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "compose.runner.yaml"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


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


def _shell_slot(index: int = 1) -> PreparedRunnerSlot:
    return PreparedRunnerSlot(
        runner_id=f"shell-{index}",
        image="runner@sha256:" + "a" * 64,
        source_sha="b" * 40,
        storage_id=f"sstore-{index}",
        helpers_sha256="c" * 64,
        shell_url=f"http://shell-{index}.internal:8080",
        projects_id=f"sprojects-{index}",
        downloads_id=f"sdownloads-{index}",
        home_id=f"shome-{index}",
        journal_id=f"sjournal-{index}",
    )


class UnifiedContractsTests(unittest.TestCase):
    def test_unified_slot_and_binding_contracts(self):
        scope = RunnerScope(actor_id="actor", workspace_key="d" * 64)
        shell = _shell_slot()
        self.assertNotIn("unified", shell.model_dump())

        slot = _unified_slot()
        self.assertIsNone(slot.desktop)
        self.assertTrue(slot.model_dump()["unified"])
        self.assertEqual(slot.supported_modes(), ("shell", "desktop"))
        self.assertEqual(slot.endpoint_for("shell"), slot.shell_url)
        self.assertEqual(slot.endpoint_for("desktop"), slot.shell_url)

        binding = slot.identity_for(scope)
        self.assertTrue(binding.unified)
        self.assertEqual(binding.shell_url, binding.desktop_url)
        # Non-unified bindings still forbid shell_url == desktop_url.
        with self.assertRaises(ValidationError):
            RunnerBinding(**{**binding.model_dump(), "unified": False})

        # Settings allows unified slot's single endpoint while still blocking collisions across slots.
        Settings(_env_file=None, runner_capacity=[slot])
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, runner_capacity=[slot, _unified_slot(2).model_copy(update={"shell_url": slot.shell_url})])

        # Health and unassigned accept mode="unified" and reject spoofing across modes.
        unified_health = RunnerHealth(**binding.identity.model_dump(), mode="unified", status="ready", protocol=2)
        unified_health.require_binding(binding, "shell")
        unified_health.require_binding(binding, "desktop")
        shell_binding = shell.identity_for(scope)
        with self.assertRaises(PermissionError):
            unified_health.require_binding(shell_binding, "shell")
        wrong_unified = RunnerHealth(**binding.identity.model_dump(), mode="shell", status="ready", protocol=2)
        with self.assertRaises(PermissionError):
            wrong_unified.require_binding(binding, "shell")

        unassigned = RunnerAssignmentUnassigned(status="unassigned", mode="unified", protocol=2)
        self.assertEqual(unassigned.mode, "unified")

    def test_start_script_and_compose_template(self):
        start = _load_module("runner_start_unified_test", START)
        with (
            patch.object(start.sys, "argv", ["start", "--mode", "unified"]),
            patch.object(start, "admit") as admit,
            patch.object(start, "verify_metadata") as verify,
            patch.object(start.os, "execv") as execv,
        ):
            start.main()
        admit.assert_called_once_with("unified")
        verify.assert_called_once()
        execv.assert_called_once()

        compose = COMPOSE.read_text()
        self.assertIn('command: ["--mode", "unified"]', compose)
        self.assertNotIn("\n  init: true", compose)
        self.assertNotIn("\n    init: true", compose)
        self.assertIn("mem_limit: 2g", compose)
        self.assertIn("pids_limit: 512", compose)
        self.assertIn("/var/cache/taskonaut", compose)


class UnifiedSlotRuntimeTests(unittest.TestCase):
    def test_shell_runs_without_desktop_ready_and_desktop_gates_on_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            slot = _unified_slot()
            identity = slot.identity_for(RunnerScope(actor_id="actor", workspace_key="d" * 64)).identity
            assignment = MagicMock()
            assignment.load.return_value = identity
            with (
                patch("taskonaut.runner_service.Assignment", return_value=assignment),
                patch("taskonaut.runner_service.DesktopLifecycle") as desktop_cls,
            ):
                desktop = desktop_cls.return_value
                desktop.observe.return_value = SimpleNamespace(status="stopped", start_id=None)
                sr = SlotRuntime(slot, base / "j", base / "w", base / "h", base / "d", mode="unified")

            health = sr.dispatch("/health", {})
            self.assertEqual(health["mode"], "unified")
            self.assertIsNotNone(sr.shell_runtime)
            self.assertIsNotNone(sr.desktop_runtime)
            self.assertEqual(sr.shell_runtime.commands_dir, "shell-commands")
            self.assertEqual(sr.desktop_runtime.commands_dir, "desktop-commands")

            with patch.object(sr.shell_runtime, "dispatch", return_value={"state": "running"}) as shell_dispatch:
                res = sr.dispatch("/command", {"id": "1" * 32, "identity": identity.model_dump(), "mode": "shell", "command": ["true"]})
                self.assertEqual(res, {"state": "running"})
                shell_dispatch.assert_called_once()

            with self.assertRaisesRegex(PermissionError, "Desktop is not ready"):
                sr.dispatch("/command", {"id": "2" * 32, "identity": identity.model_dump(), "mode": "desktop", "command": ["true"]})

            sr.preview = MagicMock()
            sr.preview.start.return_value = {"state": "running", "url": "http://127.0.0.1:12345"}
            started = sr.dispatch("/preview/start", {"identity": identity.model_dump(), "mode": "desktop", "command": ["true"], "port": 12345})
            self.assertEqual(started["state"], "running")

    def test_unified_desktop_start_allows_shell_dotfiles_in_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "j"
            home = base / "h"
            root.mkdir(mode=0o700)
            home.mkdir(mode=0o700)
            (home / MARKER).mkdir(mode=0o700)
            (home / ".cache").mkdir()  # Written by shell before desktop start
            (root / "preparation.json").write_text("{}\n")

            slot = _unified_slot()
            identity = slot.identity_for(RunnerScope(actor_id="actor", workspace_key="d" * 64)).identity
            orig_fstat = os.fstat

            def fake_root_fstat(fd: int) -> os.stat_result:
                st = orig_fstat(fd)
                return os.stat_result((st.st_mode & ~0o077, st.st_ino, st.st_dev, st.st_nlink, 0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

            with (
                patch("taskonaut.runner_service.fcntl.flock"),
                patch("taskonaut.runner_service.os.fstat", side_effect=fake_root_fstat),
                patch("taskonaut.runner_preparation.os.fstat", side_effect=fake_root_fstat),
            ):
                lifecycle = DesktopLifecycle(slot, root, home, mode="unified")
                self.addCleanup(lifecycle.release)
                # Without desktop-profile-intent.json, .cache in home passes the virgin check
                # and proceeds to create desktop-profile-intent.json (we stop right after via launcher).
                from taskonaut.runner_contracts import RunnerDesktopStartRequest

                seen = []

                def stop_launcher(create):
                    seen.append(create)
                    raise RuntimeError("reached launcher")

                lifecycle.launcher = stop_launcher
                with self.assertRaisesRegex(RuntimeError, "reached launcher"):
                    lifecycle._start_locked(RunnerDesktopStartRequest(identity=identity, start_id="s0"))
                self.assertEqual(seen, [True])
                self.assertTrue((root / "desktop-profile-intent.json").exists())

                # With desktop-profile-intent.json present (and no prior start), start must fail closed.
                for leftover in ("desktop-start.json", "desktop-generation.json", "desktop-launch.pending"):
                    (root / leftover).unlink(missing_ok=True)
                with self.assertRaisesRegex(PermissionError, "not virgin"):
                    lifecycle._start_locked(RunnerDesktopStartRequest(identity=identity, start_id="s1"))


class LocalPreviewPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="preview-policy-")
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(_env_file=None, data_dir=self.tmp.name)
        self.db = Database(self.settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.db.engine.dispose)
        async with self.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.db.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private"))
            await db.flush()
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", model="test",
                status="running", request_key="turn", request_fingerprint="test",
                prompt="test", workflow_id="turn",
            ))
        self.reference = WorkspaceRef(provider="runner", id="unified-1:ustore-1")

    def _scope_with_policy(self, policy: BrowserAcceptancePolicy) -> RunScope:
        return RunScope(
            "session", "turn", "actor", "test", visibility="private",
            goal_contract=SimpleNamespace(terms=SimpleNamespace(acceptance_policy=policy)),
        )

    def test_browser_acceptance_policy_allow_local_preview(self):
        classic = BrowserAcceptancePolicy(
            target_url="https://example.com/",
            allowed_origins=("https://example.com",),
            scenario="Check page",
            assertions=(BrowserAssertion(kind="text", expected="Hello"),),
        )
        self.assertNotIn("allow_local_preview", classic.model_dump())

        with self.assertRaises(ValidationError):
            BrowserAcceptancePolicy(
                target_url="/login",
                allowed_origins=(),
                scenario="Check local preview",
                assertions=(BrowserAssertion(kind="text", expected="Sign in"),),
            )

        local = BrowserAcceptancePolicy(
            target_url="/login",
            allowed_origins=(),
            allow_local_preview=True,
            scenario="Check local preview",
            assertions=(BrowserAssertion(kind="url", expected="/login"),),
        )
        self.assertTrue(local.allow_local_preview)

        with self.assertRaises(ValidationError):
            BrowserAcceptancePolicy(
                target_url="//evil.example/login",
                allowed_origins=(),
                allow_local_preview=True,
                scenario="Reject protocol-relative URL",
                assertions=(BrowserAssertion(kind="text", expected="x"),),
            )

    def test_preview_origin_validation(self):
        self.assertEqual(preview_origin("http://127.0.0.1:10000"), "http://127.0.0.1:10000")
        self.assertEqual(preview_origin("http://127.0.0.1:19999/app"), "http://127.0.0.1:19999")
        for bad in (
            "http://127.0.0.1:9222",
            "http://127.0.0.1:8080",
            "http://127.0.0.1:5900",
            "http://127.0.0.1:5901",
            "http://127.0.0.1:9999",
            "http://127.0.0.1:20000",
            "http://localhost:12345",
            "https://127.0.0.1:12345",
            "http://example.com:12345",
        ):
            self.assertIsNone(preview_origin(bad), bad)

    async def test_for_scope_injects_only_active_sealed_preview_origin(self):
        local_policy = BrowserAcceptancePolicy(
            target_url="/",
            allowed_origins=(),
            allow_local_preview=True,
            scenario="Verify preview",
            assertions=(BrowserAssertion(kind="text", expected="Ready"),),
        )
        scope = self._scope_with_policy(local_policy)
        now = time.time()

        # No event yet -> empty allowed_origins.
        prepared_empty = await for_scope(self.db, scope, self.reference, starting=False, now=now)
        self.assertEqual(prepared_empty.allowed_origins, ())

        # Active sealed event -> injects exact origin.
        await record_preview_event(
            self.db, scope, self.reference.id,
            preview_id="pv1", url="http://127.0.0.1:12345", expires_at=now + 300, active=True,
        )
        prepared_active = await for_scope(self.db, scope, self.reference, starting=False, now=now)
        self.assertEqual(prepared_active.allowed_origins, ("http|127.0.0.1|12345",))

        # Non-preview acceptance policy does NOT receive preview origin.
        classic_policy = BrowserAcceptancePolicy(
            target_url="https://example.com/",
            allowed_origins=("https://example.com",),
            scenario="Verify prod",
            assertions=(BrowserAssertion(kind="text", expected="Ready"),),
        )
        prepared_classic = await for_scope(
            self.db, self._scope_with_policy(classic_policy), self.reference, starting=False, now=now,
        )
        self.assertEqual(prepared_classic.allowed_origins, ("https|example.com|443",))

        # Expired or deactivated event -> omitted.
        self.assertIsNone(await active_preview_origin(self.db, "session", self.reference.id, now=now + 600))
        await record_preview_event(
            self.db, scope, self.reference.id,
            preview_id="pv1", url="http://127.0.0.1:12345", expires_at=now + 300, active=False,
        )
        prepared_stopped = await for_scope(self.db, scope, self.reference, starting=False, now=now)
        self.assertEqual(prepared_stopped.allowed_origins, ())

    def test_guest_blocks_loopback_open_unless_explicitly_allowed(self):
        guest = _load_module("taskonaut_guest_ssrf_test", GUEST)
        policy = {"allowed_origins": ["https|example.com|443", "http|127.0.0.1|12345"]}
        guest.require_origin("open", "https://example.com/", policy)
        guest.require_origin("open", "https://other.example/", policy)
        guest.require_origin("open", "http://127.0.0.1:12345/app", policy)
        for blocked in (
            "http://127.0.0.1:9222/json/list",
            "http://127.0.0.1:8080/health",
            "http://127.0.0.1:5900/",
            "http://127.0.0.1:5901/",
            "http://localhost:8080/",
            "http://[::1]:9222/",
            "http://127.0.0.2:12345/",
        ):
            with self.subTest(url=blocked), self.assertRaises(ValueError):
                guest.require_origin("open", blocked, policy)
        # Human path (policy=None) remains unrestricted.
        guest.require_origin("open", "http://127.0.0.1:9222/", None)


if __name__ == "__main__":
    unittest.main()
