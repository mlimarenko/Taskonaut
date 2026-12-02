"""Product consumers must resolve the saved runner, not a scope-wide candidate."""

import unittest
from unittest.mock import AsyncMock, patch

import test_runner_capacity
import test_workspace_operations
from fastapi import HTTPException
from pydantic_ai.workspaces import WorkspaceUnavailableError

from taskonaut.computer import lease
from taskonaut.models import ComputerLease, Session, User
from taskonaut.product_continuation_restore import WorkspaceRecoveryTransport


class RunnerCapacityConsumerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_workspace_operations.WorkspaceOperationTests.asyncSetUp(self)

    async def test_workspace_command_selects_exact_identity_with_same_scope_bindings(self):
        other = self.binding.model_copy(update={"runner_id": "other", "storage_id": "other-store"})
        self.database.settings.runner_bindings = [other, self.binding]
        result = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.assertEqual(result["stdout"], "ok")
        self.assertEqual(self.posts.count("/command"), 1)

    async def test_workspace_command_rejects_changed_full_identity_before_transport(self):
        self.database.settings.runner_bindings = [self.binding.model_copy(update={"source_sha": "e" * 40})]
        with self.assertRaises(PermissionError):
            await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.assertEqual(self.posts, [])

    async def test_recovery_rejects_wrong_saved_reference_before_transport(self):
        runtime = type("Runtime", (), {"settings": self.database.settings, "database": self.database})()
        transport = WorkspaceRecoveryTransport(runtime)
        with patch("taskonaut.runner_workspace.RunnerBackend._get", new_callable=AsyncMock) as get:
            with self.assertRaises(WorkspaceUnavailableError):
                await transport.native(self.scope, {}, {"provider": "runner", "id": "wrong:store"})
            get.assert_not_awaited()

class RunnerRecoveryIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_runner_capacity.CapacityTest.asyncSetUp(self)

    async def test_shell_only_reservation_cannot_claim_desktop(self):
        import json

        scope = self.scopes[0]
        runner_scope = test_runner_capacity.CapacityTest.runner_scope(self, scope)
        binding = await self.capacity.resolve(scope.session_id, runner_scope, allocate=True, authority=scope)
        async with self.db.sessions.begin() as db:
            session = await db.get(Session, scope.session_id)
            session.workspace = json.dumps({"provider": "runner", "id": binding.workspace_id})
            session.workspace_scope = scope.workspace_key
            user = await db.get(User, scope.actor_id)
        runtime = type("Runtime", (), {"settings": self.settings, "database": self.db})()
        with (patch("taskonaut.computer.authorize", new=AsyncMock(return_value=session)),
              self.assertRaises(HTTPException) as refused):
            await lease(runtime, scope.session_id, user, "claim")
        self.assertEqual(refused.exception.status_code, 409)
        async with self.db.sessions() as db:
            self.assertIsNone(await db.get(ComputerLease, scope.session_id))
    async def test_other_session_cannot_recover_same_scope_reservation(self):
        first, second = self.scopes[:2]
        runner_scope = test_runner_capacity.CapacityTest.runner_scope(self, first)
        binding = await self.capacity.resolve(first.session_id, runner_scope, allocate=True, authority=first)
        self.assertEqual(runner_scope, test_runner_capacity.CapacityTest.runner_scope(self, second))
        runtime = type("Runtime", (), {"settings": self.settings, "database": self.db})()
        with patch("taskonaut.runner_workspace.RunnerBackend._get", new_callable=AsyncMock) as get:
            with self.assertRaises(WorkspaceUnavailableError):
                await WorkspaceRecoveryTransport(runtime).native(
                    second, {}, {"provider": "runner", "id": binding.workspace_id},
                )
            get.assert_not_awaited()
