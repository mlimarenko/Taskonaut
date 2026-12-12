"""Standalone administrator recovery through the native account and login paths."""

import getpass
import io
import json
import secrets
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlalchemy import select

from taskonaut import deployment
from taskonaut.api import create_app
from taskonaut.deployment_config import InstallationError
from taskonaut.local_account import change_local_account
from taskonaut.models import Session, Turn, User
from taskonaut.product_schema import PRODUCT_SCHEMA_VERSION
from taskonaut.runtime import Runtime
from taskonaut.security import check_password
from taskonaut.settings import Settings

BUILD = "a" * 40


class TtyInput(io.StringIO):
    def isatty(self):
        return True


class LocalAdministratorRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.initial_password = secrets.token_urlsafe(24)
        self.rotated_password = secrets.token_urlsafe(24)
        self.settings = Settings(
            _env_file=None, data_dir=self.directory, administrator="admin",
            workspace_password=self.initial_password, encryption_key=secrets.token_urlsafe(32),
        )
        self.runtime = Runtime(self.settings)
        self.addAsyncCleanup(self.runtime.close)
        self.database = self.runtime.database
        await self.database.start()
        self.environment = {"DATA_DIR": str(self.directory)}
        self.values = {"TASKONAUT_PRODUCT_MODE": "standalone", "TASKONAUT_BUILD_SHA": BUILD}
        self.state = {
            "phase": "initialized", "revision": BUILD, "upgrade": None, "activation_pending": False,
            "standalone_lock_protocol": 1, "schemas": {"native": {"app_schema": PRODUCT_SCHEMA_VERSION}},
        }

    async def administrator(self):
        async with self.database.sessions() as db:
            row = await db.scalar(select(User).where(User.username == "admin"))
            self.assertIsNotNone(row)
            return row

    async def recover(self, password, *, values=None, state=None, schema_error=None):
        args = SimpleNamespace(password_stdin=True)
        with (
            patch.object(deployment.deployment_checks, "settings", return_value=self.settings),
            patch.object(deployment.deployment_bootstrap, "installation_lock", return_value=nullcontext()),
            patch.object(deployment.deployment_bootstrap, "verify", side_effect=schema_error),
            patch.object(sys, "stdin", io.StringIO(password + "\n")),
        ):
            return await deployment.reset_administrator_password(
                args, self.environment, state or self.state, values or self.values,
            )

    def test_stdin_mode_refuses_terminal_input(self):
        with patch.object(sys, "stdin", TtyInput()), self.assertRaises(InstallationError) as raised:
            deployment.read_recovery_password(True)
        self.assertIn("redirected standard input", str(raised.exception))

    def test_interactive_mode_requires_a_terminal(self):
        with patch.object(sys, "stdin", io.StringIO()), self.assertRaises(InstallationError) as raised:
            deployment.read_recovery_password(False)
        self.assertIn("Use --password-stdin", str(raised.exception))

    def test_interactive_mode_stops_before_reading_with_echo(self):
        terminal = TtyInput(self.rotated_password)
        with (
            patch.object(sys, "stdin", terminal),
            patch.object(getpass, "getpass", getpass.fallback_getpass),
            self.assertRaisesRegex(InstallationError, "Hidden password input"),
        ):
            deployment.read_recovery_password(False)
        self.assertEqual(terminal.tell(), 0)

    def client(self):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.runtime, run_dispatcher=False)),
            base_url="https://test",
        )
        self.addAsyncCleanup(client.aclose)
        return client

    async def login(self, client, password, expected=200):
        result = await client.post("/api/login", json={"username": "admin", "password": password})
        self.assertEqual(result.status_code, expected)

    async def test_supplied_initial_password_signs_in_and_recovery_keeps_identity_and_data(self):
        admin = await self.administrator()
        client = self.client()
        await self.login(client, self.initial_password)
        self.assertEqual((await client.get("/api/me")).status_code, 200)
        self.assertEqual((admin.role, admin.enabled, admin.auth_version), ("admin", True, 1))
        original = (admin.id, admin.display_name, admin.preferences)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="session-proof", owner_id=admin.id, title="Retained", model="synthetic"))
            db.add(Turn(
                id="turn-proof", session_id="session-proof", actor_id=admin.id,
                request_key="recovery-proof", request_fingerprint="f" * 64, prompt="Retained",
                model="synthetic", status="running", workflow_id="workflow-proof",
            ))
        installation = self.directory / "installation.json"
        config = self.directory / ".env"
        installation_bytes = json.dumps({"synthetic": secrets.token_hex(16)}).encode()
        config_bytes = (
            f"WORKSPACE_PASSWORD={secrets.token_urlsafe(24)}\n"
            f"ENCRYPTION_KEY={secrets.token_urlsafe(32)}\n"
        ).encode()
        installation.write_bytes(installation_bytes)
        config.write_bytes(config_bytes)
        receipt = await self.recover(self.rotated_password)

        self.assertEqual(receipt, {"administrator": "admin", "password": "changed", "sessions": "revoked"})
        self.assertTrue(installation.read_bytes() == installation_bytes)
        self.assertTrue(config.read_bytes() == config_bytes)
        fresh = await self.administrator()
        self.assertEqual((fresh.id, fresh.display_name, fresh.preferences), original)
        self.assertEqual((fresh.role, fresh.enabled), ("admin", True))
        self.assertEqual(fresh.auth_version, 2)
        self.assertEqual((await client.get("/api/me")).status_code, 401)
        await self.login(client, self.initial_password, 401)
        await self.login(client, self.rotated_password)
        self.assertEqual((await client.get("/api/me")).json()["user"]["id"], admin.id)
        async with self.database.sessions() as db:
            self.assertIsNotNone(await db.get(Session, "session-proof"))
            turn = await db.get(Turn, "turn-proof")
            self.assertEqual(turn.status, "stopped")
            self.assertIsNotNone(turn.finished_at)

    async def test_settings_password_change_still_revokes_the_previous_session(self):
        client = self.client()
        await self.login(client, self.initial_password)
        me = (await client.get("/api/me")).json()
        result = await client.patch(
            f"/api/settings/users/{me['user']['id']}",
            headers={"x-taskonaut-csrf": me["csrf"]},
            json={"password": self.rotated_password},
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await client.get("/api/me")).status_code, 401)
        await self.login(client, self.rotated_password)

    async def test_recovery_revokes_and_removes_the_administrators_mcp_tokens(self):
        client = self.client()
        await self.login(client, self.initial_password)
        path = "/api/settings/mcp-tokens"
        csrf = (await client.get("/api/me")).json()["csrf"]
        response = await client.post(path, headers={"x-taskonaut-csrf": csrf}, json={"name": "Desktop"})
        self.assertEqual(response.status_code, 201)
        issued = response.json()
        with self.assertRaises(InstallationError):
            await self.recover(self.initial_password)
        self.assertEqual((await client.get(path)).json(), [issued["credential"]])

        await self.recover(self.rotated_password)
        denied = await client.post("/mcp", headers={"Authorization": f"Bearer {issued['token']}"})
        self.assertEqual(denied.status_code, 401)
        await self.login(client, self.rotated_password)
        self.assertEqual((await client.get(path)).json(), [])

    async def test_same_password_is_refused_before_any_state_change(self):
        admin = await self.administrator()
        async with self.database.sessions.begin() as db:
            db.add(Session(id="same-password-session", owner_id=admin.id, title="Retained", model="synthetic"))
            db.add(Turn(
                id="same-password-turn", session_id="same-password-session", actor_id=admin.id,
                request_key="same-password-proof", request_fingerprint="f" * 64, prompt="Retained",
                model="synthetic", status="running", workflow_id="same-password-workflow",
            ))
        with self.assertRaises(InstallationError) as raised:
            await self.recover(self.initial_password)
        self.assertIn("must differ from the current password", str(raised.exception))
        fresh = await self.administrator()
        self.assertTrue(check_password(self.initial_password, fresh.password))
        self.assertEqual(fresh.auth_version, 1)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, "same-password-turn")).status, "running")
        self.assertFalse((self.directory / "installation.json").exists())

    async def test_shared_owner_requires_a_secretstr_password(self):
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(User).where(User.username == "admin"))
            with self.assertRaises(TypeError):
                await change_local_account(self.database, db, row, {"password": self.rotated_password})
        fresh = await self.administrator()
        self.assertTrue(check_password(self.initial_password, fresh.password))
        self.assertEqual(fresh.auth_version, 1)

    async def test_short_or_empty_input_rolls_back_without_touching_the_account(self):
        for label, password in (("empty", ""), ("short", "too-short")):
            with self.subTest(case=label), self.assertRaises(InstallationError):
                await self.recover(password)
            admin = await self.administrator()
            self.assertTrue(check_password(self.initial_password, admin.password))
            self.assertEqual(admin.auth_version, 1)
        self.assertFalse((self.directory / "installation.json").exists())

    async def test_missing_or_non_administrator_account_is_refused_without_creation(self):
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(User).where(User.username == "admin"))
            row.role = "member"
        with self.assertRaises(InstallationError) as raised:
            await self.recover(self.rotated_password)
        self.assertIn("enabled administrator", str(raised.exception))
        self.assertTrue(check_password(self.initial_password, (await self.administrator()).password))

        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(User).where(User.username == "admin"))
            await db.delete(row)
        with self.assertRaises(InstallationError) as raised:
            await self.recover(self.rotated_password)
        self.assertIn("never creates one", str(raised.exception))
        async with self.database.sessions() as db:
            self.assertIsNone(await db.scalar(select(User).where(User.username == "admin")))

    async def test_split_and_uninitialized_states_are_refused(self):
        split = {"TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_BUILD_SHA": BUILD}
        with self.assertRaises(InstallationError) as raised:
            await self.recover(self.rotated_password, values=split)
        self.assertIn("split local sign-in uses its own workspace password", str(raised.exception))
        for state in (
            {**self.state, "phase": "prepared"},
            {**self.state, "revision": "b" * 40},
            {**self.state, "upgrade": {"phase": "migrating"}},
            {**self.state, "activation_pending": True},
            {**self.state, "standalone_lock_protocol": None},
            {**self.state, "schemas": {"native": {"app_schema": "other"}}},
        ):
            with self.subTest(state=state), self.assertRaises(InstallationError):
                await self.recover(self.rotated_password, state=state)
        with self.assertRaisesRegex(InstallationError, "schema mismatch"):
            await self.recover(self.rotated_password, schema_error=InstallationError("schema mismatch"))
        with deployment.standalone_lock(self.environment), self.assertRaisesRegex(InstallationError, "still running"):
            await self.recover(self.rotated_password)
        admin = await self.administrator()
        self.assertTrue(check_password(self.initial_password, admin.password))
        self.assertEqual(admin.auth_version, 1)
        self.assertFalse((self.directory / "installation.json").exists())


if __name__ == "__main__":
    unittest.main()
