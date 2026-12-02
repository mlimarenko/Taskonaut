"""A repeated shell delivery observes the original command; it never sends it again."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace

from cryptography.fernet import Fernet
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from pydantic_ai.workspaces import FileEntry, Workspace
from pydantic_ai_harness.shell import ShellToolset

from taskonaut.agent import HarnessActivityContext
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.effects import EffectReceipts, effect_id
from taskonaut.models import Base, Effect, Session, Turn, User
from taskonaut.runner_control import UnknownCommand
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.shell_recovery import ReadyShellToolset
from taskonaut.workspace_providers import GuestCommandBackend

LAUNCHER_OUTPUT = b"12345 12345\n"


class JournalGuest(GuestCommandBackend):
    """One guest that journals a command by the identity it was dispatched under."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.journal: dict[str, dict] = {}
        self.posts: list[dict] = []
        self.reads: list[str] = []

    async def _get(self) -> JournalGuest:
        return self

    async def _pinned_ready(self, vm) -> None:
        return None

    async def _pinned_request(self, vm, path, body, authorize):
        await authorize(path == "/command")
        return await vm.request(path, body)

    async def request(self, path, body):
        if path == "/command":
            self.posts.append(body)
            self.journal[body["id"]] = {
                "fingerprint": hashlib.sha256(
                    json.dumps(body, sort_keys=True, separators=(",", ":")).encode(),
                ).hexdigest(),
                "state": "done", "stdout": LAUNCHER_OUTPUT, "stderr": b"", "exit_code": 0,
                "timed_out": False,
            }
            return {"state": "running"}
        if path == "/command/read":
            entry = self.journal.get(body["id"])
            if entry is None:
                raise UnknownCommand("The journal has no such command")
            self.reads.append(body["id"])
            return {
                "state": entry["state"], "exit_code": entry["exit_code"], "timed_out": entry["timed_out"],
                "output_limited": False, "fingerprint": entry["fingerprint"],
                "stdout": base64.b64encode(entry["stdout"]).decode(),
                "stderr": base64.b64encode(entry["stderr"]).decode(),
            }
        if path == "/command/stop":
            return {"ok": True}
        raise AssertionError(f"Unexpected guest operation {path}")

    async def alive(self) -> bool:
        return True

    async def working_dir(self) -> str:
        return "/workspace"

    async def realpath(self, path: str) -> str:
        return path

    async def read_bytes(self, path: str) -> bytes:
        if path.endswith("status.json"):
            return b'{"pid": 12345, "exit_code": 0}'
        raise FileNotFoundError(path)

    async def write_bytes(self, path: str, data: bytes) -> None:
        return None

    async def stat(self, path: str) -> FileEntry:
        return FileEntry(name="file", path=path, is_dir=False, size=len(LAUNCHER_OUTPUT))

    async def list_dir(self, path: str):
        return []

    async def make_dir(self, path: str) -> None:
        return None

    async def remove(self, path: str) -> None:
        raise FileNotFoundError(path)

    async def exists(self, path: str) -> bool:
        return False


class ShellRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="shell-recovery-")
        self.addCleanup(self.directory.cleanup)
        self.database = Database(
            Settings(_env_file=None, data_dir=self.directory.name), Security(Fernet.generate_key()),
        )
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.user = User(id="actor", username="actor", display_name="Actor", password="unused")
        self.scope = RunScope("session", "turn", "actor", "test", visibility="private")
        async with self.database.sessions.begin() as db:
            db.add(self.user)
            await db.flush()
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private",
                           status="running", active_turn="turn"))
            await db.flush()
            db.add(Turn(id="turn", session_id="session", actor_id="actor", model="test", status="running",
                        request_key="request", request_fingerprint="test", prompt="test", workflow_id="workflow"))
        self.guest = JournalGuest()
        native = ShellToolset(id="shell-recovery", allowed_commands=[], denied_commands=[],
                              denied_operators=[], default_timeout=10, max_output_chars=4096,
                              persist_cwd=False, allow_interactive=False, tools=("shell",))
        self.toolset = ReadyShellToolset(native, self.database, default_timeout=10)
        self.native = native
        self.schema = RunContext(deps=self.scope, model=TestModel(), usage=RunUsage(), run_id="run",
                                 tool_call_id="shell-call", metadata={}, workspace=Workspace(self.guest))
        self.ctx = HarnessActivityContext(deps=self.scope, model=TestModel(), usage=RunUsage(), run_id="run",
                                          tool_call_id="shell-call", metadata={},
                                          workspace=self.schema.workspace)
        tools = await self.toolset.get_tools(self.schema)
        definition = (await EffectReceipts(self.database).prepare_tools(
            self.schema, [tools["shell"].tool_def]))[0]
        self.tool = replace(tools["shell"], tool_def=definition)
        self.args = native.tools["shell"].function_schema.validator.validate_python(
            {"command": "true", "mode": "background"},
        )
        self.identity = effect_id(self.schema, ToolCallPart("shell", self.args, tool_call_id="shell-call"))

    async def reserve(self) -> None:
        await EffectReceipts(self.database).reserve(
            self.scope, self.identity, "shell", self.args, shell_readiness=True,
        )

    async def receipt(self) -> tuple[str, dict]:
        async with self.database.sessions() as db:
            row = await db.get(Effect, self.identity)
            return row.state, json.loads(self.database.security.unseal(row.resolution))

    async def test_dispatch_persists_the_identity_before_the_command_runs(self):
        await self.reserve()
        result = await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        self.assertIn("PID: 12345", result)
        state, receipt = await self.receipt()
        self.assertEqual(state, "pending")
        self.assertEqual(receipt["shell_phase"], "dispatched")
        self.assertEqual(receipt["command_id"], self.identity[:32])
        self.assertEqual(receipt["request"]["id"], self.identity[:32])
        self.assertEqual(receipt["request"]["command"], self.guest.posts[0]["command"])
        self.assertEqual(receipt["journal_fingerprint"], self.guest.journal[self.identity[:32]]["fingerprint"])
        self.assertEqual(len(self.guest.posts), 1)

    async def test_a_repeated_delivery_observes_the_journal_without_a_second_post(self):
        await self.reserve()
        await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        self.guest.reads.clear()
        with self.assertRaises(ToolFailed) as error:
            await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        message = str(error.exception)
        self.assertIn("was started", message)
        self.assertIn("outcome is unknown", message)
        self.assertIn("Do not repeat it", message)
        self.assertNotIn("12345 12345", message)
        self.assertNotIn("exit code 0", message)
        self.assertEqual(len(self.guest.posts), 1)
        self.assertEqual(self.guest.reads, [self.identity[:32]])
        state, receipt = await self.receipt()
        self.assertEqual(state, "confirmed")
        self.assertEqual(receipt["shell_phase"], "settled")
        self.assertEqual(receipt["result"]["exit_code"], 0)

    async def test_a_failed_launcher_settles_not_dispatched(self):
        await self.reserve()
        await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        entry = self.guest.journal[self.identity[:32]]
        entry.update(exit_code=122, stdout=b"", stderr=b" mv base64")
        with self.assertRaises(ToolFailed) as error:
            await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        message = str(error.exception)
        self.assertIn("did not run", message)
        self.assertIn("122", message)
        self.assertIn("mv base64", message)
        self.assertEqual(len(self.guest.posts), 1)
        state, _ = await self.receipt()
        self.assertEqual(state, "not_dispatched")

    async def test_an_unsettled_launcher_journal_stays_pending(self):
        await self.reserve()
        await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        entry = self.guest.journal[self.identity[:32]]
        entry.update(state="running", exit_code=None)
        from taskonaut import execution_budget

        async with execution_budget.attempt(asyncio.get_running_loop().time() + 0.5):
            with self.assertRaises(ToolFailed) as error:
                await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        self.assertIn("cannot be inferred", str(error.exception))
        self.assertEqual(len(self.guest.posts), 1)
        state, receipt = await self.receipt()
        self.assertEqual(state, "pending")
        self.assertEqual(receipt["shell_phase"], "dispatched")

    async def test_an_absent_journal_entry_settles_not_dispatched(self):
        await self.reserve()
        await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        self.guest.journal.clear()
        with self.assertRaises(ToolFailed) as error:
            await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        self.assertIn("did not run", str(error.exception))
        self.assertEqual(len(self.guest.posts), 1)
        state, receipt = await self.receipt()
        self.assertEqual(state, "not_dispatched")
        self.assertEqual(receipt["shell_phase"], "not_dispatched")

    async def test_a_legacy_claim_without_an_identity_is_not_dispatched(self):
        await self.reserve()
        await self.toolset.transition(
            self.ctx, self.identity, {"shell_phase": "reserved"}, {"shell_phase": "checking", "claim": "old"},
        )
        with self.assertRaises(ToolFailed) as error:
            await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        self.assertIn("Do not repeat it", str(error.exception))
        self.assertEqual(self.guest.posts, [])
        state, receipt = await self.receipt()
        self.assertEqual(state, "pending")
        self.assertEqual(receipt["shell_phase"], "checking")

    async def test_a_legacy_dispatched_receipt_without_an_identity_is_not_dispatched(self):
        await self.reserve()
        await self.toolset.transition(
            self.ctx, self.identity, {"shell_phase": "reserved"}, {"shell_phase": "dispatched"},
        )
        with self.assertRaises(ToolFailed):
            await self.toolset.call_tool("shell", self.args, self.ctx, self.tool)
        self.assertEqual(self.guest.posts, [])
        state, _ = await self.receipt()
        self.assertEqual(state, "pending")


class ShellTimeoutTests(unittest.IsolatedAsyncioTestCase):
    """The foreground wait never outlives the attempt that owns it."""

    def setUp(self):
        native = ShellToolset(id="shell-timeout", allowed_commands=[], denied_commands=[],
                              denied_operators=[], default_timeout=30, max_output_chars=4096,
                              persist_cwd=False, allow_interactive=False, tools=("shell",))
        self.toolset = ReadyShellToolset(native, SimpleNamespace(), default_timeout=30)

    async def bounded(self, remaining: float, args: dict) -> dict:
        from taskonaut import execution_budget

        async with execution_budget.attempt(asyncio.get_running_loop().time() + remaining):
            return self.toolset.bounded_arguments(args)

    async def test_the_wait_stays_inside_the_activity_budget(self):
        args = {"command": "true", "mode": "background", "timeout": None}
        self.assertIsNone((await self.bounded(600, args))["timeout"])
        self.assertAlmostEqual((await self.bounded(10, args))["timeout"], 8, delta=0.5)
        self.assertEqual((await self.bounded(2, args))["timeout"], 1.0)

    async def test_a_requested_wait_is_capped_but_never_raised(self):
        self.assertEqual((await self.bounded(600, {"command": "true", "timeout": 5}))["timeout"], 5)
        self.assertAlmostEqual((await self.bounded(4, {"command": "true", "timeout": 5}))["timeout"], 2, delta=0.5)

    async def test_an_unbounded_attempt_keeps_the_requested_wait(self):
        args = {"command": "true", "mode": "background", "timeout": None}
        self.assertEqual(self.toolset.bounded_arguments(args), args)
