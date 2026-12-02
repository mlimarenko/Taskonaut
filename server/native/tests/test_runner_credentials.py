"""Credential commands never enter a shared runner."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.credentials import Resolve
from fastapi import HTTPException
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.workspaces import WorkspaceRef
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.worker import ExecuteActivityInput

from taskonaut.contracts import RunScope
from taskonaut.effects import EffectReceipts, confirm_effect
from taskonaut.execution import AuthorizedActivity
from taskonaut.models import Effect
from taskonaut.product_credential_execution import ProductCredentialExecution
from taskonaut.product_credential_tools import run_command


class RunnerCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Effect.__table__.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.service = SimpleNamespace(database=SimpleNamespace(sessions=self.sessions), materialize=AsyncMock())
        self.scope = SimpleNamespace(actor_id="actor", session_id="session", turn_id="turn")
        self.workspace = SimpleNamespace(run=AsyncMock(), ref=None)
        self.context = SimpleNamespace(tool_call_id="call", deps=self.scope, workspace=self.workspace)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def add_effect(self, identity, *, session="session", turn="turn", actor="actor", state="pending", resolution=None,
                         tool="credentials_run"):
        async with self.sessions.begin() as db:
            db.add(Effect(id=identity, session_id=session, turn_id=turn, actor_id=actor,
                          tool_name=tool, arguments="opaque", fingerprint="fingerprint",
                          state=state, resolution=resolution))

    async def invoke(self, identity, handle="env"):
        args = SimpleNamespace(request_ids=[handle], command="command-canary", timeout=1)
        with (patch("taskonaut.product_credential_tools.effect_id", return_value=identity),
              self.assertRaises(ToolFailed) as failure):
            await run_command(self.service, self.context, args)
        self.assertFalse("command-canary" in str(failure.exception), "Command text was returned.")
        self.service.materialize.assert_not_awaited()
        self.workspace.run.assert_not_awaited()
        return str(failure.exception)

    async def test_pending_refusal_and_repeat_never_dispatch(self):
        await self.add_effect("effect")
        for reference, handle in ((WorkspaceRef(provider="runner", id="assigned"), "env"),
                                  (WorkspaceRef(provider="runner", id="assigned"), "file"),
                                  (WorkspaceRef(provider="runner", id="deleted"), "env"),
                                  (WorkspaceRef(provider="docker", id="denied"), "file"),
                                  (None, "env")):
            self.workspace.ref = reference
            self.assertIn("not dispatched", await self.invoke("effect", handle))
        async with self.sessions() as db:
            self.assertEqual((await db.get(Effect, "effect")).state, "not_dispatched")

    async def test_foreign_claimed_and_confirmed_are_preserved(self):
        for identity, kwargs, expected in (
            ("foreign", {"session": "other"}, "unknown"),
            ("claimed", {"session": "claimed-session", "resolution": "dispatched"}, "unknown"),
            ("confirmed", {"state": "confirmed"}, "already confirmed"),
        ):
            await self.add_effect(identity, **kwargs)
            if identity == "claimed":
                self.scope.session_id = "claimed-session"
            self.assertIn(expected, await self.invoke(identity))
            self.scope.session_id = "session"
            async with self.sessions() as db:
                row = await db.get(Effect, identity)
                self.assertEqual(row.state, kwargs.get("state", "pending"))
                self.assertEqual(row.resolution, kwargs.get("resolution"))

    async def test_foreign_owners_and_settled_failure_are_untouched(self):
        for identity, kwargs in (
            ("foreign-actor", {"actor": "someone-else"}),
            ("foreign-turn", {"turn": "other-turn"}),
            ("foreign-tool", {"tool": "other-tool"}),
            ("failed", {"state": "failed", "resolution": "settled"}),
        ):
            self.scope.session_id = identity
            await self.add_effect(identity, session=identity, **kwargs)
            self.assertIn("unknown", await self.invoke(identity))
            async with self.sessions() as db:
                row = await db.get(Effect, identity)
                self.assertEqual(row.state, kwargs.get("state", "pending"))
                self.assertEqual(row.resolution, kwargs.get("resolution"))
                self.assertIsNone(row.settled_at)

    async def test_missing_identity_or_receipt_does_not_change_pending(self):
        await self.add_effect("effect")
        self.context.tool_call_id = None
        self.assertIn("unknown", await self.invoke("effect"))
        self.context.tool_call_id = "call"
        self.assertIn("unknown", await self.invoke("missing"))
        async with self.sessions() as db:
            row = await db.get(Effect, "effect")
            self.assertEqual(row.state, "pending")
            self.assertIsNone(row.resolution)
            self.assertIsNone(row.settled_at)

    async def test_authority_errors_preserve_credential_effect_evidence(self):
        hook = EffectReceipts(self.service.database)
        call = ToolCallPart("credentials_run", {}, tool_call_id="call")
        tool = ToolDefinition(name="credentials_run")
        for error_type in ("TaskonautGuidanceChanged", "TaskonautPermissionDenied", "TaskonautMissingExecutionScope"):
            for initial, marker, expected, message in (
                ("pending", None, "not_dispatched", "before dispatch"),
                ("pending", "dispatched", "pending", "unknown"),
                ("confirmed", "dispatched", "confirmed", "already confirmed"),
                ("failed", "dispatched", "failed", "unknown"),
            ):
                identity = f"{error_type}-{initial}-{marker}"
                self.scope.session_id = identity
                await self.add_effect(identity, session=identity, state=initial, resolution=marker)
                error = ActivityError(
                    "activity failed", scheduled_event_id=1, started_event_id=2, identity="worker",
                    activity_type="tool", activity_id="activity", retry_state=None,
                )
                error.__cause__ = ApplicationError("authority changed", type=error_type)
                with (self.subTest(error_type=error_type, state=initial, marker=marker),
                      patch("taskonaut.effects.effect_id", return_value=identity),
                      self.assertRaises(ToolFailed) as failure):
                    await hook.on_tool_execute_error(self.context, call=call, tool_def=tool, args={}, error=error)
                self.assertIn(message, str(failure.exception))
                async with self.sessions() as db:
                    row = await db.get(Effect, identity)
                    self.assertEqual(row.state, expected)
                    self.assertEqual(row.resolution, marker)
                    if expected == "not_dispatched":
                        self.assertIsNotNone(row.settled_at)
                    else:
                        self.assertIsNone(row.settled_at)

    async def test_generic_confirmation_cannot_confirm_uncertain_credential_effects(self):
        hook = EffectReceipts(self.service.database)
        for identity, state, tool, expected in (
            ("credential-pending", "pending", "credentials_run", "pending"),
            ("credential-failed", "failed", "credentials_run", "failed"),
            ("credential-confirmed", "confirmed", "credentials_run", "confirmed"),
            ("shell-pending", "pending", "shell", "confirmed"),
        ):
            await self.add_effect(identity, session=identity, state=state, resolution="dispatched", tool=tool)
            if state == "confirmed":
                async with self.sessions.begin() as db:
                    row = await db.get(Effect, identity)
                    row.settled_at = "existing-evidence"
            await hook.confirm(identity)
            async with self.sessions() as db:
                row = await db.get(Effect, identity)
                self.assertEqual(row.state, expected)
                self.assertEqual(row.resolution, "dispatched")
                if identity == "shell-pending":
                    self.assertIsNotNone(row.settled_at)
                elif state == "confirmed":
                    self.assertEqual(row.settled_at, "existing-evidence")
                else:
                    self.assertIsNone(row.settled_at)
        await confirm_effect(self.service.database, "credential-failed")
        async with self.sessions() as db:
            row = await db.get(Effect, "credential-failed")
            self.assertEqual(row.state, "confirmed")
            self.assertIsNotNone(row.settled_at)

    async def test_revoked_authority_allows_refusal_evidence_but_blocks_tool(self):
        await self.add_effect("effect")
        scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test")
        database = SimpleNamespace(sessions=self.sessions, authorize_scope=AsyncMock(side_effect=PermissionError()))
        receipts = EffectReceipts(database)

        async def invoke(input):
            return await input.fn(*input.args)

        downstream = SimpleNamespace(execute_activity=AsyncMock(side_effect=invoke))
        interceptor = AuthorizedActivity(downstream, database)
        evidence = ExecuteActivityInput(fn=receipts.credential_refusal, args=[scope, "effect"], executor=None, headers={})
        info = SimpleNamespace(activity_type="agent__taskonaut__capability__taskonaut_effects__credential_refusal")
        with patch("taskonaut.execution.activity.info", return_value=info):
            self.assertEqual(await interceptor.execute_activity(evidence), "not_dispatched")
        database.authorize_scope.assert_not_awaited()
        downstream.execute_activity.assert_awaited_once_with(evidence)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Effect, "effect")).state, "not_dispatched")

        downstream.execute_activity.reset_mock()
        business = ExecuteActivityInput(fn=AsyncMock(), args=[scope], executor=None, headers={})
        info.activity_type = "agent__taskonaut__toolset__taskonaut_product_credentials_v1__call_tool"
        with (patch("taskonaut.execution.activity.info", return_value=info),
              self.assertRaises(ApplicationError) as denied):
            await interceptor.execute_activity(business)
        self.assertEqual(denied.exception.type, "TaskonautPermissionDenied")
        database.authorize_scope.assert_awaited_once_with(scope, input_id=None)
        downstream.execute_activity.assert_not_awaited()
        business.fn.assert_not_awaited()

    async def test_unsupported_request_rejected_before_storage(self):
        service = object.__new__(ProductCredentialExecution)
        args = SimpleNamespace(format="env", model_dump=lambda **_: {
            "provider": "generic", "name": "other", "format": "env"})
        with self.assertRaises(HTTPException) as failure:
            await service.request(self.scope, "run", "call", args)
        self.assertIn("isolated", failure.exception.detail)

    async def test_webhook_broker_checks_scope_and_lifetime_before_decrypt(self):
        service = object.__new__(ProductCredentialExecution)
        service.authorize = AsyncMock()
        secret = {"scope": "organization", "provider": "generic", "name": "webhook-signing-secret",
                  "format": "env", "lifetime": "persistent", "expires_at": "", "encrypted": "ciphertext"}
        service.authorized_request = AsyncMock(return_value=(None, secret))
        decrypt = unittest.mock.Mock(return_value='{"WEBHOOK_SECRET":"nonsecret-canary-1234"}')
        service.vault = SimpleNamespace(security=SimpleNamespace(decrypt=decrypt))
        result = await service.webhook_secret(self.scope, "run", "request", db=object())
        self.assertTrue(result.get_secret_value() == "nonsecret-canary-1234", "Webhook value did not match.")
        decrypt.assert_called_once_with("ciphertext")
        for key, value in (("scope", "personal"), ("lifetime", "session"), ("expires_at", "tomorrow")):
            invalid = {**secret, key: value}
            service.authorized_request.return_value = (None, invalid)
            decrypt.reset_mock()
            with self.assertRaises(HTTPException):
                await service.webhook_secret(self.scope, "run", "request", db=object())
            decrypt.assert_not_called()

    async def test_unsupported_pending_form_refuses_provide_before_store(self):
        service = object.__new__(ProductCredentialExecution)
        row = SimpleNamespace(session_id="session", actor_id="actor", generation=0, status="pending",
                              capability='{"provider":"generic","name":"other","format":"env"}')
        db = SimpleNamespace(scalar=AsyncMock(return_value=row))
        transaction = AsyncMock()
        transaction.__aenter__.return_value = db
        service.database = SimpleNamespace(sessions=SimpleNamespace(begin=lambda: transaction),
                                           allowed_session=AsyncMock())
        service.identity = SimpleNamespace(authorize_admission=AsyncMock())
        service.prefetch_audience = AsyncMock()
        service.writer = AsyncMock()
        service.current_actor = AsyncMock()
        service.equivalent = AsyncMock(return_value=True)
        service.insert_secret = AsyncMock()
        principal = SimpleNamespace(id="actor", role="user", grant=object())
        body = Resolve(value="nonsecret-canary", scope="personal", generation=0)
        with self.assertRaises(HTTPException) as failure:
            await service.resolve(None, principal, "request", body)
        self.assertIn("isolated", failure.exception.detail)
        service.insert_secret.assert_not_awaited()

    async def test_unsupported_form_describes_decline_only(self):
        service = object.__new__(ProductCredentialExecution)
        row = SimpleNamespace(session_id="session", actor_id="actor", status="pending",
                              capability='{"provider":"generic","name":"other","format":"env"}')
        db = SimpleNamespace(get=AsyncMock(return_value=row), execute=AsyncMock())
        transaction = AsyncMock()
        transaction.__aenter__.return_value = db
        service.database = SimpleNamespace(sessions=SimpleNamespace(begin=lambda: transaction),
                                           allowed_session=AsyncMock())
        service.identity = SimpleNamespace(authorize_admission=AsyncMock())
        service.prefetch_audience = AsyncMock()
        service.current_actor = AsyncMock()
        service.equivalent = AsyncMock(return_value=True)
        service.public = lambda row: {"status": row.status}
        principal = SimpleNamespace(id="actor", role="user", grant=object())
        result = await service.describe(principal, "request")
        self.assertTrue(result["can_resolve"])
        self.assertEqual((result["credentials"], result["scopes"], result["lifetimes"]), ([], [], []))
        self.assertIn("Only decline", result["note"])
        self.assertIn("isolated", result["note"])
        db.execute.assert_not_awaited()

    async def test_unsupported_form_decline_resumes_without_secret(self):
        service = object.__new__(ProductCredentialExecution)
        row = SimpleNamespace(id="request", session_id="session", turn_id="turn", actor_id="actor",
                              authority_version=1, generation=0, status="pending",
                              capability='{"provider":"generic","name":"other","format":"env"}')
        turn = SimpleNamespace(id="turn", status="waiting")
        session = SimpleNamespace(active_turn="turn")
        db = SimpleNamespace(scalar=AsyncMock(side_effect=[row, session]), get=AsyncMock(return_value=turn))
        transaction = AsyncMock()
        transaction.__aenter__.return_value = db
        service.database = SimpleNamespace(sessions=SimpleNamespace(begin=lambda: transaction),
                                           allowed_session=AsyncMock(), _saved_product_grant=AsyncMock())
        original = SimpleNamespace(id="actor", authority_version=1)
        service.identity = SimpleNamespace(authorize_admission=AsyncMock(return_value=original))
        service.prefetch_audience = AsyncMock()
        service.writer = AsyncMock()
        service.current_actor = AsyncMock()
        service.equivalent = AsyncMock(return_value=True)
        service.pending_call = unittest.mock.Mock()
        service.audit = AsyncMock()
        service.insert_secret = AsyncMock()
        service.secret = AsyncMock()
        service.resume_resolved = AsyncMock(return_value={"resolved": True, "resumed": True})
        principal = SimpleNamespace(id="actor", role="user", grant=object())
        result = await service.resolve(None, principal, "request", Resolve(decision="decline", generation=0))
        self.assertEqual(row.status, "declined")
        self.assertIsNone(row.secret_id)
        self.assertEqual(result, {"resolved": True, "resumed": True})
        service.resume_resolved.assert_awaited_once_with("turn", "session")
        service.insert_secret.assert_not_awaited()
        service.secret.assert_not_awaited()
