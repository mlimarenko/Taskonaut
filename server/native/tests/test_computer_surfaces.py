"""Computer commands, leases and stream fencing with real application authorization."""

import asyncio
import base64
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.workspaces import Workspace, WorkspaceRef
from sqlalchemy import select, update

from taskonaut.acceptance_contracts import (
    BrowserAcceptancePolicy,
    BrowserAssertion,
    BrowserTargetBinding,
    BrowserViewport,
)
from taskonaut.browser import agent_request, browser_capability
from taskonaut.browser_login import BrowserLogin, login_result
from taskonaut.browser_outcomes import BROWSER_OUTCOME, BrowserNotDispatched
from taskonaut.browser_policy import BrowserKeyboardStep, task_identity
from taskonaut.computer import (
    DESKTOP_VERSION,
    GUEST,
    DesktopCommandFailed,
    guest_request,
    lease,
    request,
    supports_surface,
)
from taskonaut.computer_stream import (
    authenticate_socket,
    bind,
    relay,
    release,
    routes,
    until_reconnect,
    upstream,
    validate,
)
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.models import (
    Base,
    ComputerDesktop,
    ComputerLease,
    ComputerOperation,
    Event,
    Session,
    SessionLink,
    Turn,
    User,
)
from taskonaut.runner_contracts import RunnerBinding, RunnerScope
from taskonaut.runner_control import ObservationError
from taskonaut.runner_workspace import RunnerBackend
from taskonaut.security import Security
from taskonaut.settings import Settings

IDENTITY = "desktop:storage"


class GuestDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def test_guest_failure_code_is_emitted_without_exception_text_before_any_dispatch(self):
        secret = "private-guest-argument-value"
        for deadline, expected in ((0, "timeout"), (secret, "invalid")):
            with self.subTest(expected=expected):
                result = subprocess.run(
                    [sys.executable, str(GUEST), json.dumps({"action": "start", "deadline": deadline, "secret": secret})],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr.strip(), "taskonaut-desktop-failure=" + expected)
                self.assertIn("error", json.loads(result.stdout))
                self.assertNotIn(secret, result.stdout + result.stderr)

    async def test_prepared_helper_failure_does_not_expose_guest_output(self):
        scope = RunnerScope(actor_id="actor", workspace_key="a" * 64)
        binding = RunnerBinding(
            runner_id="desktop", storage_id="storage", scope=scope,
            image="runner@sha256:" + "a" * 64, source_sha="b" * 40, helpers_sha256="c" * 64,
            shell_url="http://shell.internal:8080", desktop_url="http://desktop.internal:8080",
        )
        workspace = Workspace(RunnerBackend(
            SimpleNamespace(runner_bindings=[binding]), scope=scope, ref=WorkspaceRef(provider="runner", id=IDENTITY),
        ))
        vm = SimpleNamespace(lock=asyncio.Lock())
        vm.request = AsyncMock(side_effect=[{"state": "running"}, {
            "state": "done", "exit_code": 1, "stdout": base64.b64encode(b"private-value").decode(),
            "stderr": base64.b64encode(b"private-value").decode(),
        }])
        with (
            patch("taskonaut.runner_workspace.RunnerControl.get", new=AsyncMock(return_value=vm)),
            self.assertRaises(DesktopCommandFailed) as error,
        ):
            await guest_request(workspace, {"action": "start"})
        self.assertNotIn("private-value", str(error.exception.detail))
        command = vm.request.await_args_list[0].args[1]["command"]
        self.assertEqual(command[:2], ["python3", "/opt/taskonaut/helpers/desktop.py"])


class ComputerSurfaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_focus_geometry_dispatch_and_missing_measurement_refusal(self):
        policy = BrowserAcceptancePolicy(
            target_url="https://test.invalid/report", allowed_origins=("https://test.invalid",),
            scenario="Inspect focus.", viewport=BrowserViewport(width=320, height=800),
            assertions=(BrowserAssertion(kind="focus_geometry_in_view", role="button", expected="Retry"),),
        )
        self.scope.goal_contract = SimpleNamespace(terms=SimpleNamespace(acceptance_policy=policy))
        ctx = SimpleNamespace(deps=self.scope, workspace=self.workspace)
        tool = next(t for t in browser_capability(self.database).tools if t.name == "browser_assert")
        observed = {"url": policy.target_url, "url_truncated": False, "viewport": policy.viewport.model_dump(),
                    "focused": True, "focus_geometry_in_view": True}
        with patch("taskonaut.browser.agent_request", new=AsyncMock(return_value=observed)) as inspect:
            self.assertTrue((await tool.function(ctx)).return_value["passed"])
            self.assertTrue(inspect.await_args.args[3]["focus_geometry"])
            inspect.return_value = {**observed, "focus_geometry_in_view": False}
            self.assertFalse((await tool.function(ctx)).return_value["passed"])
            inspect.return_value = {**observed, "focus_geometry_in_view": None}
            with self.assertRaisesRegex(ToolFailed, "did not measure"):
                await tool.function(ctx)

    async def test_assertions_observe_the_owner_target_and_refuse_missing_measurements(self):
        policy = BrowserAcceptancePolicy(
            target_url="https://test.invalid/report", allowed_origins=("https://test.invalid",),
            scenario="Tab to the retry button.", viewport=BrowserViewport(width=320, height=800),
            assertions=(BrowserAssertion(kind="focused", role="button", expected="Retry"),
                        BrowserAssertion(kind="horizontal_overflow", expected="0")),
        )
        self.scope.goal_contract = SimpleNamespace(terms=SimpleNamespace(acceptance_policy=policy))
        ctx = SimpleNamespace(deps=self.scope, workspace=self.workspace)
        tool = next(t for t in browser_capability(self.database).tools if t.name == "browser_assert")
        observed = {"url": policy.target_url, "url_truncated": False, "viewport": policy.viewport.model_dump(),
                    "focused": True, "horizontal_overflow": 0}
        with patch("taskonaut.browser.agent_request", new=AsyncMock(return_value=observed)) as inspect:
            result = await tool.function(ctx, tab_id="tab")
            self.assertTrue(result.return_value["passed"])
            inspect.assert_awaited_once_with(self.database, self.scope, self.workspace, {
                "action": "inspect", "tab_id": "tab", "focus_target": {"role": "button", "name": "Retry"},
            }, writing=False)
            for change in (None, {"url": "https://test.invalid/unrelated"}, {"url_truncated": True}, {"viewport": None},
                           {"focused": None}, {"horizontal_overflow": False},
                           {"viewport": {"width": 1440, "height": 800}}):
                inspect.side_effect = ToolFailed("Inspection interrupted") if change is None else None
                inspect.return_value = {**observed, **(change or {})}
                with self.subTest(change=change), self.assertRaises(ToolFailed):
                    await tool.function(ctx, tab_id="tab")
                async with self.database.sessions() as db:
                    row = await db.scalar(select(Event).where(Event.kind == "browser_assertion"))
                    receipt = json.loads(self.security.unseal(row.content))
                    self.assertFalse(receipt["passed"])
                    self.assertTrue(receipt["refusal"])
            prefix = policy.target_url.ljust(2048, "a")
            self.scope.goal_contract.terms.acceptance_policy = policy.model_copy(update={"target_url": prefix})
            inspect.return_value = {"url": prefix, "viewport": policy.viewport.model_dump(),
                                    "focused": True, "horizontal_overflow": 0}
            with self.assertRaisesRegex(ToolFailed, "complete page URL"):
                await tool.function(ctx, tab_id="tab")

    async def test_keyboard_sequence_and_multi_viewport_receipts_stay_distinct(self):
        desktop = BrowserViewport(width=1280, height=720)
        narrow = BrowserViewport(width=320, height=800)
        binding = BrowserTargetBinding(
            source_sha="a" * 40, deployment_target="staging-web", deployment_generation=2,
        )
        step = BrowserKeyboardStep(key="Tab", role="button", expected="Retry", require_in_view=True)
        policy = BrowserAcceptancePolicy(
            target_url="https://test.invalid/report", allowed_origins=("https://test.invalid",),
            scenario="Verify desktop and narrow keyboard focus.",
            viewports=(desktop, narrow),
            target_binding=binding,
            # A sealed keyboard acceptance declares mutation authority; the
            # read-only boundary refuses keyboard sequences in its own test.
            allow_mutations=True,
            assertions=(
                BrowserAssertion(kind="keyboard_sequence", steps=(step,)),
                BrowserAssertion(kind="horizontal_overflow", expected="0"),
            ),
        )
        self.scope.goal_contract = SimpleNamespace(terms=SimpleNamespace(acceptance_policy=policy))
        ctx = SimpleNamespace(deps=self.scope, workspace=self.workspace)
        tool = next(t for t in browser_capability(self.database).tools if t.name == "browser_assert")
        good_keyboard = [{
            "key": "Tab", "focused": True, "role": "button", "name": "Retry", "focus_geometry_in_view": True,
        }]
        observed_desktop = {
            "url": policy.target_url, "url_truncated": False, "viewport": desktop.model_dump(),
            "horizontal_overflow": 0, "keyboard_results": good_keyboard,
        }
        observed_narrow = {
            "url": policy.target_url, "url_truncated": False, "viewport": narrow.model_dump(),
            "horizontal_overflow": 0, "keyboard_results": good_keyboard,
        }
        with patch("taskonaut.browser.agent_request", new=AsyncMock(return_value=observed_desktop)) as inspect:
            first = await tool.function(ctx, tab_id="tab")
            self.assertTrue(first.return_value["passed"])
            self.assertTrue(inspect.await_args.kwargs["writing"])
            self.assertEqual(inspect.await_args.args[3]["keyboard_sequence"], [step.model_dump(mode="json")])

            inspect.return_value = observed_narrow
            second = await tool.function(ctx, tab_id="tab")
            self.assertTrue(second.return_value["passed"])

            inspect.return_value = {**observed_narrow, "keyboard_results": None}
            with self.assertRaisesRegex(ToolFailed, "keyboard sequence"):
                await tool.function(ctx, tab_id="tab")

            inspect.return_value = observed_narrow
            self.assertTrue((await tool.function(ctx, tab_id="tab")).return_value["passed"])

            inspect.return_value = {**observed_narrow, "viewport": {"width": 800, "height": 600}}
            with self.assertRaisesRegex(ToolFailed, "required size"):
                await tool.function(ctx, tab_id="tab")

        async with self.database.sessions() as db:
            rows = (await db.scalars(select(Event).where(Event.kind == "browser_assertion"))).all()
        receipts = [json.loads(self.security.unseal(row.content)) for row in rows]
        by_viewport = {
            (r["viewport"]["width"], r["viewport"]["height"]): r
            for r in receipts if isinstance(r.get("viewport"), dict)
        }
        self.assertIn((1280, 720), by_viewport)
        self.assertIn((320, 800), by_viewport)
        self.assertTrue(by_viewport[(1280, 720)]["passed"])
        self.assertTrue(by_viewport[(320, 800)]["passed"])
        self.assertEqual(by_viewport[(1280, 720)]["target_binding"], binding.model_dump(mode="json"))
        self.assertEqual(by_viewport[(320, 800)]["target_binding"], binding.model_dump(mode="json"))

    async def test_sealed_read_only_policy_refuses_keyboard_sequence_before_dispatch(self):
        step = BrowserKeyboardStep(key="Tab", role="button", expected="Retry")
        acceptance = BrowserAcceptancePolicy(
            target_url="https://test.invalid/report", allowed_origins=("https://test.invalid",),
            scenario="Tab to the retry button.",
            assertions=(BrowserAssertion(kind="keyboard_sequence", steps=(step,)),),
        )
        terms = EngineeringGoalTerms(
            version=1, allowed_targets=("workspace:session",), allowed_effects=("read",),
            deadline=None, acceptance_phase="research", acceptance_policy=acceptance,
        )
        snapshot = GoalContractSnapshot(
            generation=1, session_id="session", objective="Verify the form", terms=terms,
        )
        async with self.database.sessions.begin() as db:
            db.add(Goal(
                session_id="session", owner_id="actor", auth_version=1, source_turn_id="turn",
                objective=self.security.seal("Verify the form"), status="active", generation=1,
                model="test", grants_key=RunScope("session", "turn", "actor", "test").grants_key,
                contract_terms=self.security.seal(terms.model_dump_json()),
            ))
            db.add(GoalTurn(
                turn_id="turn", session_id="session", generation=1,
                contract_snapshot=self.security.seal(snapshot.model_dump_json()), settled=False,
            ))
        self.scope.goal_generation = 1
        self.scope.goal_contract = snapshot
        ctx = SimpleNamespace(deps=self.scope, workspace=self.workspace)
        tool = next(t for t in browser_capability(self.database).tools if t.name == "browser_assert")
        with self.assertRaises(ToolFailed):
            await tool.function(ctx)
        # The refusal precedes any guest dispatch, so no key is ever pressed.
        self.assertEqual(self.commands, [])
        async with self.database.sessions() as db:
            row = await db.scalar(select(Event).where(Event.kind == "browser_assertion"))
            receipt = json.loads(self.security.unseal(row.content))
        self.assertFalse(receipt["passed"])
        self.assertIn("keyboard input", receipt["refusal"])

    async def test_explicit_keyboard_assertions_are_not_blocked_without_a_sealed_contract(self):
        step = BrowserKeyboardStep(key="Tab", role="button", expected="Retry")
        ctx = SimpleNamespace(deps=self.scope, workspace=self.workspace)
        tool = next(t for t in browser_capability(self.database).tools if t.name == "browser_assert")
        observed = {
            "url": "https://test.invalid/report", "url_truncated": False,
            "viewport": {"width": 1280, "height": 720},
            "keyboard_results": [{
                "key": "Tab", "focused": True, "role": "button", "name": "Retry",
                "focus_geometry_in_view": False,
            }],
        }
        with patch("taskonaut.browser.agent_request", new=AsyncMock(return_value=observed)) as inspect:
            result = await tool.function(ctx, assertions=[
                BrowserAssertion(kind="keyboard_sequence", steps=(step,)),
            ])
        self.assertTrue(result.return_value["passed"])
        self.assertTrue(inspect.await_args.kwargs["writing"])
        self.assertEqual(inspect.await_args.args[3]["keyboard_sequence"], [step.model_dump(mode="json")])

    async def test_keyboard_sequence_verdict_uses_the_final_post_navigation_url(self):
        step = BrowserKeyboardStep(key="Enter", role="button", expected="Submit")
        policy = BrowserAcceptancePolicy(
            target_url="https://test.invalid/report", allowed_origins=("https://test.invalid",),
            scenario="Submit the form.",
            assertions=(BrowserAssertion(kind="keyboard_sequence", steps=(step,)),),
            allow_mutations=True,
        )
        self.scope.goal_contract = SimpleNamespace(terms=SimpleNamespace(acceptance_policy=policy))
        ctx = SimpleNamespace(deps=self.scope, workspace=self.workspace)
        tool = next(t for t in browser_capability(self.database).tools if t.name == "browser_assert")
        observed = {
            "url": "https://test.invalid/after-submit", "url_truncated": False,
            "viewport": policy.viewport.model_dump(),
            "keyboard_results": [{
                "key": "Enter", "focused": True, "role": "button", "name": "Submit",
                "focus_geometry_in_view": False,
            }],
        }
        with (
            patch("taskonaut.browser.agent_request", new=AsyncMock(return_value=observed)),
            self.assertRaisesRegex(ToolFailed, "not the owner's target"),
        ):
            await tool.function(ctx)
        async with self.database.sessions() as db:
            row = await db.scalar(select(Event).where(Event.kind == "browser_assertion"))
            receipt = json.loads(self.security.unseal(row.content))
        self.assertFalse(receipt["passed"])
        self.assertEqual(receipt["url"], "https://test.invalid/after-submit")

    async def test_unknown_tool_failure_logs_only_class_and_opaque_effect_reference(self):
        secret = "private-exception-url-and-environment-value"
        ctx = SimpleNamespace(deps=self.scope, run_id="run", tool_call_id="call", workspace=self.workspace)
        tool = browser_capability(self.database).tools[0]
        with (
            patch("taskonaut.browser.agent_request", new=AsyncMock(side_effect=OSError(secret))) as dispatched,
            self.assertLogs("taskonaut.browser", level="WARNING") as recorded,
        ):
            result = await tool.function(ctx, "https://example.com", True)
        self.assertEqual(result.metadata[BROWSER_OUTCOME], "unknown")
        self.assertNotIn(secret, result.return_value)
        self.assertNotIn(secret, "\n".join(recorded.output))
        self.assertIn("error_class=OSError", "\n".join(recorded.output))
        self.assertIn("effect_ref=", "\n".join(recorded.output))
        self.assertEqual(dispatched.await_count, 1)

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="computer-surfaces-")
        self.addCleanup(self.directory.cleanup)
        self.settings = Settings(_env_file=None, data_dir=self.directory.name)
        self.security = Security(Fernet.generate_key())
        self.database = Database(self.settings, self.security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.user = User(id="actor", username="actor", display_name="Actor", password="unused")
        self.scope = RunScope("session", "turn", "actor", "test", visibility="private")
        self.reference = WorkspaceRef(provider="runner", id=IDENTITY)
        runner_scope = RunnerScope(actor_id="actor", workspace_key=self.scope.workspace_key)
        self.settings.runner_bindings = [RunnerBinding(
            runner_id="desktop", storage_id="storage", scope=runner_scope,
            image="runner@sha256:" + "a" * 64, source_sha="b" * 40, helpers_sha256="c" * 64,
            shell_url="http://shell.internal:8080", desktop_url="http://desktop.internal:8080",
        )]
        self.session = Session(
            id="session", owner_id="actor", model="test", visibility="private", status="running",
            active_turn="turn", workspace=TypeAdapter(WorkspaceRef).dump_json(self.reference).decode(), workspace_scope=self.scope.workspace_key,
        )
        async with self.database.sessions.begin() as db:
            db.add(self.user)
            await db.flush()
            db.add(self.session)
            await db.flush()
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", model="test", status="running",
                request_key="request", request_fingerprint="test", prompt="test", workflow_id="workflow",
            ))
            db.add(SessionLink(id="link", session_id="session", actor_id="actor", kind="source",
                               url="https://test.invalid/report", title="Report", origin_trusted=True))
            db.add(ComputerDesktop(session_id="session", workspace_id=IDENTITY, version=DESKTOP_VERSION))
        self.token, _ = self.security.issue_session("actor", self.user.auth_version)
        self.runtime = SimpleNamespace(
            settings=self.settings, database=self.database, security=self.security, product_identity=None,
        )
        self.commands, self.dispatches = [], []
        self.unknown = False
        self.lost_dispatch = False

        async def respond(path, payload):
            if path == "/command":
                self.commands.append(payload)
                self.dispatches.append(json.loads(payload["command"][2]))
                if self.lost_dispatch:
                    raise ObservationError("Lost command ACK")
                return {"state": "running"}
            if path == "/command/read":
                if self.unknown:
                    raise ObservationError("Unobservable command result")
                return {"state": "done", "exit_code": 0, "stdout": base64.b64encode(b'{"available":true}').decode(), "stderr": ""}
            if path == "/command/stop":
                return {"state": "done"}
            raise AssertionError("Unexpected runner operation")

        vm = SimpleNamespace(lock=asyncio.Lock(), request=respond, alive=AsyncMock(return_value=True))
        patcher = patch("taskonaut.runner_workspace.RunnerControl.get", new=AsyncMock(return_value=vm))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.workspace = Workspace(RunnerBackend(self.settings, scope=runner_scope, ref=self.reference))

    async def test_human_and_agent_commands_reconnect_same_saved_computer(self):
        self.assertTrue((await request(self.runtime, self.session, {"action": "frame"}, actor_id="actor"))["available"])
        result = await agent_request(self.database, self.scope, self.workspace, {"action": "inspect"}, writing=False)
        self.assertTrue(result["available"])
        await agent_request(self.database, self.scope, self.workspace, {"action": "read"}, writing=False, surface="desktop")
        self.assertEqual([value["action"] for value in self.dispatches], ["frame", "browser", "desktop"])
        async with self.database.sessions() as db:
            saved = await db.get(Session, "session")
            self.assertEqual(json.loads(saved.workspace)["id"], IDENTITY)
        self.assertEqual(self.workspace.ref, self.reference)

    async def test_human_lease_blocks_agent_writes_before_dispatch_but_not_reads(self):
        await lease(self.runtime, "session", self.user, "claim", "client")
        with self.assertRaises(BrowserNotDispatched):
            await agent_request(self.database, self.scope, self.workspace, {"action": "open", "url": "https://test.invalid"}, writing=True)
        self.assertEqual(self.commands, [])
        await agent_request(self.database, self.scope, self.workspace, {"action": "inspect"}, writing=False)
        self.assertEqual(len(self.dispatches), 1)

    async def test_prepared_policy_travels_with_the_browser_command(self):
        await agent_request(
            self.database, self.scope, self.workspace,
            {"action": "open", "url": "https://test.invalid/report"}, writing=True,
        )
        policy = self.dispatches[-1]["command"]["policy"]
        self.assertEqual(policy["identity"], task_identity(self.reference, self.scope))
        self.assertEqual(policy["allowed_origins"], ["https|test.invalid|443"])
        self.assertIn("click", policy["permitted_actions"])
        self.assertIn("inspect", policy["permitted_actions"])
        self.assertEqual(policy["capture_root"], f"/workspace/.taskonaut/browser-captures/{policy['identity']}")
        self.assertEqual(policy["download_root"], f"/downloads/{policy['identity']}")
        self.assertTrue(policy["redacted_traces"])

    async def test_unstructured_browser_action_is_refused_before_dispatch(self):
        await agent_request(self.database, self.scope, self.workspace, {"action": "inspect"}, writing=False)
        dispatched = len(self.commands)
        with self.assertRaises(BrowserNotDispatched):
            await agent_request(
                self.database, self.scope, self.workspace, {"action": "cdp", "text": "Runtime.evaluate"},
                writing=True,
            )
        self.assertEqual(len(self.commands), dispatched)

    async def test_screenshot_outside_the_task_area_is_refused(self):
        tool = browser_capability(self.database).tools[1]
        ctx = SimpleNamespace(deps=self.scope, run_id="run", tool_call_id="call", workspace=self.workspace)
        with (
            patch("taskonaut.browser.agent_request", new=AsyncMock(return_value={"path": "/etc/passwd"})),
            self.assertRaises(ToolFailed),
        ):
            await tool.function(ctx, "", "screenshot")

    async def test_unsupported_provider_and_lambda_browser_refuse_before_dispatch(self):
        for provider in ["unknown", "lambda"]:
            other = WorkspaceRef(provider=provider, id="existing")
            self.session.workspace = TypeAdapter(WorkspaceRef).dump_json(other).decode()
            with self.assertRaises(HTTPException):
                await request(self.runtime, self.session, {"action": "browser"}, actor_id="actor")
            unsupported = SimpleNamespace(ref=other)
            with self.assertRaises(BrowserNotDispatched):
                await agent_request(self.database, self.scope, unsupported, {"action": "read"}, writing=False)
        self.assertEqual(self.commands, [])
        self.assertFalse(supports_surface("lambda", "desktop"))
        self.assertFalse(supports_surface("lambda", "stream"))
        self.assertFalse(supports_surface("lambda", "browser_login"))

    async def test_unknown_command_result_keeps_write_fence_without_replay(self):
        self.unknown = True
        with self.assertRaises(ObservationError):
            await agent_request(self.database, self.scope, self.workspace, {"action": "click", "x": 1, "y": 1}, writing=True)
        self.assertEqual(len(self.dispatches), 1)
        count = len(self.commands)
        async with self.database.sessions() as db:
            self.assertIsNotNone(await db.get(ComputerOperation, "session"))
        with self.assertRaises(BrowserNotDispatched):
            await agent_request(self.database, self.scope, self.workspace, {"action": "click", "x": 1, "y": 1}, writing=True)
        self.assertEqual(len(self.commands), count)

    async def test_lost_command_ack_is_observed_without_resubmitting(self):
        self.lost_dispatch = True
        await agent_request(self.database, self.scope, self.workspace, {"action": "click", "x": 1, "y": 1}, writing=True)
        self.assertEqual(len(self.dispatches), 1)
        commands = [value for value in self.commands if len(value["command"]) > 1 and value["command"][1] == "/opt/taskonaut/helpers/desktop.py"]
        self.assertEqual(len(commands), 1)

    async def test_runner_browser_login_checks_saved_computer_at_admission_and_result(self):
        metadata = await BrowserLogin(self.database).prepare(self.scope, IDENTITY, "https://test.invalid", "Sign in")
        async with self.database.sessions.begin() as db:
            result = await login_result(db, "session", metadata, "signed_in")
            self.assertEqual(result["status"], "user_reported_signed_in")
            desktop = await db.get(ComputerDesktop, "session")
            desktop.workspace_id = "changed"
        async with self.database.sessions() as db:
            with self.assertRaises(HTTPException):
                await login_result(db, "session", metadata, "signed_in")

    async def access(self):
        await lease(self.runtime, "session", self.user, "claim", "client")
        return await bind(self.runtime, "session", self.user, "client", controlling=True, session_token=self.token)

    async def test_reconnect_epoch_and_delayed_finalizer_do_not_release_new_control(self):
        old = await self.access()
        current = await bind(self.runtime, "session", self.user, "client", controlling=True, session_token=self.token)
        with self.assertRaises(HTTPException):
            await validate(self.runtime, old)
        await release(self.runtime, old)
        await validate(self.runtime, current)
        async with self.database.sessions() as db:
            self.assertIsNotNone(await db.get(ComputerLease, "session"))

    async def test_runner_stream_forwards_binary_on_both_modes_and_closes_at_eof(self):
        requests = []

        async def peer(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.0 200 Connection Established\r\n\r\n")
            await writer.drain()
            requests.append(await reader.readexactly(3))
            writer.write(b"\x00\xffdata")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(peer, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            runner = SimpleNamespace(url=f"http://127.0.0.1:{port}", auth_headers={"Authorization": "Bearer test"})
            access = await self.access()
            with patch("taskonaut.computer_stream.RunnerControl.get", new=AsyncMock(return_value=runner)) as get:
                for controlling in (False, True):
                    active = access if controlling else replace(access, epoch=None)
                    async with upstream(self.runtime, active) as stream:
                        await stream.send(b"\x00\xffx")
                        self.assertEqual(b"".join([chunk async for chunk in stream]), b"\x00\xffdata")
            self.assertEqual(get.await_count, 2)
            self.assertIn(b"CONNECT /desktop/stream/view ", requests[0])
            self.assertIn(b"CONNECT /desktop/stream/control ", requests[2])
            self.assertEqual(requests[1::2], [b"\x00\xffx", b"\x00\xffx"])
        finally:
            server.close()
            await server.wait_closed()

    async def test_runner_stream_rejects_non_successful_connect(self):
        async def peer(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.0 403 Forbidden\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(peer, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            runner = SimpleNamespace(url=f"http://127.0.0.1:{port}", auth_headers={"Authorization": "Bearer test"})
            access = await self.access()
            with (
                patch("taskonaut.computer_stream.RunnerControl.get", new=AsyncMock(return_value=runner)),
                self.assertRaises(HTTPException),
            ):
                async with upstream(self.runtime, access):
                    self.fail("rejected CONNECT must not expose a stream")
        finally:
            server.close()
            await server.wait_closed()

    async def test_current_auth_and_retained_cookie_are_rechecked(self):
        access = await self.access()
        with self.assertRaises(HTTPException):
            await validate(self.runtime, replace(access, session_token="invalid"))
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(enabled=False))
        with self.assertRaises(HTTPException):
            await validate(self.runtime, access)

    async def test_unauthenticated_socket_is_not_admitted(self):
        async def unused(*args):
            raise AssertionError("Unauthenticated socket must not exchange messages")

        socket = WebSocket({"type": "websocket", "headers": [], "path": "/", "query_string": b""}, unused, unused)
        with self.assertRaises(HTTPException) as error:
            await authenticate_socket(self.runtime, socket, cookie_name="taskonaut_session")
        self.assertEqual(error.exception.status_code, 401)

    async def test_input_revalidates_authority_before_send(self):
        access = await self.access()
        sent = []
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(auth_version=2))

        class Client:
            async def receive(self):
                return {"type": "websocket.receive", "bytes": b"input"}

        class Remote:
            async def send(self, value):
                sent.append(value)

            async def __aiter__(self):
                await asyncio.Event().wait()
                yield b"unreachable"

        with self.assertRaises(HTTPException):
            await relay(self.runtime, Client(), Remote(), access)
        self.assertEqual(sent, [])

    async def test_stalled_authority_is_bounded_and_joined_without_forwarding_input(self):
        access = await self.access()
        completed = asyncio.Event()
        sent = []

        async def stalled(user_id):
            try:
                await asyncio.Event().wait()
            finally:
                completed.set()

        class Client:
            async def receive(self):
                return {"type": "websocket.receive", "bytes": b"input"}

        class Remote:
            async def send(self, data):
                sent.append(data)

            async def __aiter__(self):
                await asyncio.Event().wait()
                yield b"unreachable"

        with (
            patch.object(self.database, "user", stalled),
            patch("taskonaut.computer_stream.ACCESS_TIMEOUT_SECONDS", 0.02),
            self.assertRaises(TimeoutError),
        ):
            await relay(self.runtime, Client(), Remote(), access)
        self.assertTrue(completed.is_set())
        self.assertEqual(sent, [])

    async def test_quiescence_cancels_and_joins_setup_and_active_relay(self):
        for active in [False, True]:
            reconnect, entered, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
            finalizers = []

            @asynccontextmanager
            async def remote(active=active, entered=entered, closed=closed):
                try:
                    if not active:
                        entered.set()
                        await asyncio.Event().wait()
                    yield
                finally:
                    closed.set()

            async def operation(remote=remote, entered=entered, finalizers=finalizers):
                async with remote():
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        finalizers.append("relay joined")

            task = asyncio.create_task(until_reconnect(operation(), reconnect))
            await asyncio.wait_for(entered.wait(), 2)
            reconnect.set()
            await asyncio.wait_for(task, 2)
            self.assertTrue(closed.is_set())
            self.assertEqual(finalizers, ["relay joined"] if active else [])

    async def test_authenticated_route_quiesces_setup_and_duplex_without_surrendering_lease(self):
        for setup in [True, False]:
            await self.exercise_route_quiescence(setup)

    async def exercise_route_quiescence(self, setup):
        client_id = "00000000-0000-0000-0000-000000000001"
        await lease(self.runtime, "session", self.user, "claim", client_id)
        reconnect, entered, closed, input_sent = (asyncio.Event() for _ in range(4))
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        incoming.put_nowait({"type": "websocket.connect"})

        class Remote:
            async def send(self, data):
                self_input.append(data)
                input_sent.set()

            async def __aiter__(self):
                yield b"RFB\x00\xff"
                await asyncio.Event().wait()

        self_input = []

        @asynccontextmanager
        async def upstream(runtime, access):
            self.assertEqual(json.loads(access.workspace)["id"], IDENTITY)
            self.assertTrue(access.controlling)
            try:
                entered.set()
                if setup:
                    await asyncio.Event().wait()
                yield Remote()
            finally:
                closed.set()

        socket = WebSocket({
            "type": "websocket", "scheme": "ws", "server": ("app.test", 80),
            "path": "/api/sessions/session/computer/stream", "query_string": b"",
            "headers": [(b"origin", b"http://app.test"), (b"host", b"app.test"),
                        (b"cookie", ("taskonaut_session=" + self.token).encode())],
            "state": {"taskonaut_reconnect": reconnect},
        }, incoming.get, outgoing.put)
        endpoint = routes(self.runtime, cookie_name="taskonaut_session").routes[0].endpoint
        with patch("taskonaut.computer_stream.upstream", upstream):
            task = asyncio.create_task(endpoint(socket, "session", UUID(client_id), True))
            self.assertEqual((await asyncio.wait_for(outgoing.get(), 3))["type"], "websocket.accept")
            await asyncio.wait_for(entered.wait(), 3)
            if not setup:
                packet = await asyncio.wait_for(outgoing.get(), 3)
                self.assertEqual(packet["bytes"], b"RFB\x00\xff")
                incoming.put_nowait({"type": "websocket.receive", "bytes": b"input\xff"})
                await asyncio.wait_for(input_sent.wait(), 3)
                self.assertEqual(self_input, [b"input\xff"])
            reconnect.set()
            await asyncio.wait_for(task, 3)
        self.assertTrue(closed.is_set())
        self.assertEqual((await outgoing.get())["type"], "websocket.close")
        async with self.database.sessions() as db:
            current = await db.get(ComputerLease, "session")
            self.assertEqual(current.actor_id, self.user.id)


class StreamBoundaryTests(unittest.TestCase):
    def test_wrong_origin_and_retiring_worker_never_authenticate_or_dispatch(self):
        runtime = SimpleNamespace(settings=SimpleNamespace(public_url="https://app.test"))
        app = FastAPI()
        reconnect = asyncio.Event()

        class State:
            async def __call__(self, scope, receive, send):
                scope.setdefault("state", {})["taskonaut_reconnect"] = reconnect
                await app(scope, receive, send)

        app.include_router(routes(runtime, cookie_name="taskonaut_session"))
        from starlette.websockets import WebSocketDisconnect
        with TestClient(State()) as client:
            url = "/api/sessions/session/computer/stream?client_id=00000000-0000-0000-0000-000000000001"
            with self.assertRaises(WebSocketDisconnect), client.websocket_connect(url, headers={"origin": "https://wrong.test"}):
                self.fail("Wrong origin admitted")
            reconnect.set()
            with self.assertRaises(WebSocketDisconnect), client.websocket_connect(url, headers={"origin": "https://app.test"}):
                self.fail("Retiring worker admitted")
