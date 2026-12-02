"""Graph-bound workspace commands retain their dispatch and journal identities."""

import asyncio
import base64
import hashlib
import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_gitlab_account_authority
from pydantic_ai import Conversation, ConversationTypeAdapter
from pydantic_ai.workspaces import WorkspaceUnavailableError
from sqlalchemy import update

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    GraphReference,
    LiteralBinding,
    NodeResult,
    WorkspaceCommandSpec,
    WorkspaceNode,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.contracts import NewMessage
from taskonaut.inference_usage import InferenceUsage
from taskonaut.models import Effect, Session, Turn, User
from taskonaut.runner_contracts import RunnerBinding, RunnerScope
from taskonaut.runner_control import ObservationError
from taskonaut.workspace_operations import WorkspaceOperations


class WorkspaceOperationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        runner_scope = RunnerScope(actor_id=self.scope.actor_id, workspace_key=self.scope.workspace_key)
        self.binding = RunnerBinding(runner_id="test", scope=runner_scope, image="test@sha256:" + "b" * 64,
            source_sha="c" * 40, storage_id="store", helpers_sha256="d" * 64,
            shell_url="http://runner.internal:8080", desktop_url="http://runner.internal:8081")
        self.database.settings.runner_bindings = [self.binding]
        self.node = WorkspaceNode(id="run", label="Run", workspace=self.binding.identity, remote_inference=False,
            inputs={"stdin": LiteralBinding(value="abc")},
            command=WorkspaceCommandSpec(argv=("/bin/echo", "example"), cwd=".", timeout_seconds=2,
                                         max_output_bytes=1024),
            outcomes=("success", "failure", "timeout", "output_limit"))
        definition = AgentGraphDefinition(id="graph", name="Graph", entry_node_id="run", nodes=(self.node,),
            edges=tuple(AgentEdge(id=f"e-{outcome}", source_node_id="run", on_outcome=outcome, target_node_id=None)
                        for outcome in self.node.outcomes))
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id="graph", revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat()))
            db.add(AgentGraphRun(turn_id="turn", node_id="run", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="run", started_at=datetime.now(UTC).isoformat()))
        async with self.database.sessions() as db:
            graph, _ = await graphs.binding(db, "turn")
        self.scope = replace(self.scope, graph=graph)
        self.posts = []
        self.fingerprint = None
        self.lost_ack = False
        self.fail_read = False
        self.settlement = {"exit_code": 0, "timed_out": False, "output_limited": False}
        async def request(path, body):
            if path == "/health":
                return {**self.binding.identity.model_dump(), "mode": "shell", "status": "ready", "protocol": 2}
            self.posts.append(path)
            if path == "/command":
                self.assertNotIn("env", body)
                self.assertEqual(body["cwd"], ".")
                wire = {**body, "identity": self.binding.identity.model_dump(), "mode": "shell"}
                self.fingerprint = hashlib.sha256(json.dumps(wire, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                if self.lost_ack:
                    raise ObservationError("Synthetic lost acknowledgement")
                return {"state": "running"}
            if self.fail_read:
                raise ObservationError("Synthetic unavailable journal")
            return {"state": "done", "fingerprint": self.fingerprint, **self.settlement,
                    "stdout": base64.b64encode(b"ok").decode(), "stderr": ""}
        self.vm = SimpleNamespace(binding=self.binding, lock=asyncio.Lock(), request=AsyncMock(),
                                  _post=AsyncMock(side_effect=request))
        self.vm_patch = patch("taskonaut.runner_workspace.RunnerBackend._get", new=AsyncMock(return_value=self.vm))
        self.vm_patch.start()
        self.addCleanup(self.vm_patch.stop)
        self.operations = WorkspaceOperations(self.database)

    async def test_command_settles_once_and_recovery_returns_original(self):
        with patch.object(self.database, "authorize_goal_tool", wraps=self.database.authorize_goal_tool) as authorize:
            first = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        args, kwargs = authorize.await_args
        self.assertEqual(args[1], "workspace_command")
        self.assertEqual(args[2], {"path": ".", "cwd": ".", "argv": ["/bin/echo", "example"],
                                   "stdin": "abc", "timeout_seconds": 2, "max_output_bytes": 1024})
        self.assertEqual(kwargs["input_id"], "turn")
        async with self.database.sessions() as db:
            row = await db.get(Effect, first["effect_id"])
            self.assertEqual(row.tool_name, "workspace_command")
        recovered = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn", recover=True)
        self.assertEqual(first, recovered)
        self.assertEqual((first["exit_code"], first["stdout"], first["output_limited"]), (0, "ok", False))
        self.assertEqual(self.posts.count("/command"), 1)
        self.assertEqual(len(first["command_id"]), 32)

    async def test_graph_executes_workspace_and_persists_exit_branch(self):
        self.settlement["exit_code"] = 7
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.prompt = self.database.security.seal("fixture")
        result = await self.database.graphs.execute_deterministic(self.scope, "turn")
        self.assertEqual(result.outcome, self.node.failure_outcome)
        self.assertEqual(result.data["exit_code"], 7)
        self.assertEqual(result.data["stdout"], "ok")
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="a" * 64))
        self.assertTrue(await self.database.graphs.complete(self.scope, result, conversation, objects))
        async with self.database.sessions() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            stored = NodeResult.model_validate_json(self.database.security.unseal(visit.output))
            self.assertEqual(stored, result)
            self.assertIsNotNone(visit.output_digest)
            self.assertIsNone(visit.next_visit)
        self.assertEqual(self.posts.count("/command"), 1)
        self.assertIn("/command/read", self.posts)

    async def test_submitted_narrowed_workspace_reserves_and_settles_output(self):
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        graph = AgentGraphDefinition(id="workspace-seam", name="Workspace seam", entry_node_id="run",
            nodes=(self.node,), edges=tuple(AgentEdge(id=f"e-{outcome}", source_node_id="run", on_outcome=outcome,
                target_node_id=None) for outcome in self.node.outcomes))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="workspace-seam-session", owner_id="actor", model=self.database.settings.default_model,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "workspace-seam-session", NewMessage(
            prompt="Run bounded command", request_key="workspace-seam", connections=[self.grant.id],
            graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "workspace-seam-session")
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, prepared.scope)
            denied = await self.database.graphs.narrow_authority(db, prepared.scope, "denied",
                policy.model_copy(update={"tools": (), "capability_pins": ()}))
            child = await self.database.graphs.narrow_authority(db, prepared.scope, "child", policy)
        with self.assertRaises(PermissionError):
            await self.database.graphs.execute_deterministic(replace(prepared.scope, authority_id=denied.id), turn.id)
        self.assertEqual(self.posts, [])
        child_scope = replace(prepared.scope, authority_id=child.id)
        result = await self.database.graphs.execute_deterministic(child_scope, turn.id)
        self.assertEqual(result.data["stdout"], "ok")
        self.assertEqual(self.posts.count("/command"), 1)
        async with self.database.sessions() as db:
            from sqlalchemy import select

            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == turn.id))).all()
            self.assertEqual({row.kind for row in rows}, {"tool", "output"})
            self.assertEqual(next(row.settled_units for row in rows if row.kind == "output"),
                             len(result.model_dump_json().encode()))

    async def test_recovery_uses_the_original_workspace_output_reservation(self):
        from sqlalchemy import select

        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        graph = AgentGraphDefinition(id="workspace-recovery", name="Workspace recovery", entry_node_id="run",
            nodes=(self.node,), edges=tuple(AgentEdge(id=f"e-{outcome}", source_node_id="run", on_outcome=outcome,
                target_node_id=None) for outcome in self.node.outcomes))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="workspace-recovery-session", owner_id="actor",
                           model=self.database.settings.default_model, visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "workspace-recovery-session", NewMessage(
            prompt="Run bounded command", request_key="workspace-recovery", connections=[self.grant.id],
            graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "workspace-recovery-session")
            session.active_turn, session.status = turn.id, "queued"
        prepared = await self.database.prepare(turn.id)
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, prepared.scope)
            child = await self.database.graphs.narrow_authority(db, prepared.scope, "recovery",
                policy.model_copy(update={"inference_requests": 1, "output_bytes": 262144}))
        child_scope = replace(prepared.scope, authority_id=child.id)

        self.fail_read = True
        with self.assertRaises(PermissionError):
            await self.database.graphs.execute_deterministic(child_scope, turn.id)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == turn.id))).all()
        output = next(row for row in rows if row.kind == "output")
        self.assertEqual((output.reserved_units, output.settled_units), (262144, None))
        self.assertEqual(self.posts.count("/command"), 1)

        self.fail_read = False
        result = await self.database.graphs.recover_deterministic(child_scope, turn.id)
        self.assertEqual(result.data["stdout"], "ok")
        self.assertEqual(self.posts.count("/command"), 1)
        async with self.database.sessions() as db:
            settled = await db.get(AgentGraphReservation, output.id)
        self.assertEqual(settled.settled_units, len(result.model_dump_json().encode()))

    async def test_bad_input_and_guidance_cannot_contact_runner(self):
        with self.assertRaises(PermissionError):
            await self.operations.execute(self.scope, self.node, {"stdin": "x" * 65537}, "turn")
        with self.assertRaises(PermissionError):
            await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "stale")
        self.assertEqual(self.posts, [])

    async def test_retained_workspace_without_scope_refuses_before_io(self):
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, self.scope.session_id)
            session.workspace = json.dumps({"provider": "runner", "id": self.binding.workspace_id})
            session.workspace_scope = None
        with self.assertRaises(PermissionError):
            await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.vm._post.assert_not_awaited()
        self.assertEqual(self.posts, [])

    async def test_revoked_scope_or_short_deadline_never_contact_runner(self):
        with (patch.object(self.database.graphs, "remaining_seconds", new=AsyncMock(return_value=1)),
              self.assertRaises(PermissionError)):
            await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        async with self.database.sessions.begin() as db:
            await db.execute(update(User).where(User.id == "actor").values(enabled=False))
        with self.assertRaises(PermissionError):
            await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.vm._post.assert_not_awaited()

    async def test_changed_actor_or_workspace_is_denied_before_io(self):
        with self.assertRaises((PermissionError, ValueError, WorkspaceUnavailableError)):
            await self.operations.execute(replace(self.scope, actor_id="other"), self.node, {"stdin": "abc"}, "turn")
        self.vm._post.assert_not_awaited()

    async def test_lost_ack_observes_journal_without_resending(self):
        self.lost_ack = True
        result = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(self.posts.count("/command"), 1)

    async def test_preflight_consumes_dispatch_window_without_command_post(self):
        remaining = 5
        health_calls = 0
        original_post = self.vm._post.side_effect

        async def slow_preflight(path, body):
            nonlocal remaining, health_calls
            if path == "/health":
                health_calls += 1
                if health_calls == 2:
                    remaining = 1
            return await original_post(path, body)

        self.vm._post.side_effect = slow_preflight
        with (patch.object(self.database.graphs, "remaining_seconds", new=AsyncMock(side_effect=lambda *_: remaining)),
              self.assertRaisesRegex(PermissionError, "remaining graph deadline")):
            await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.assertEqual(health_calls, 2)
        self.assertNotIn("/command", self.posts)

    async def test_recovery_observes_with_less_than_command_timeout_remaining(self):
        self.fail_read = True
        with self.assertRaises(PermissionError):
            await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.fail_read = False
        with patch.object(self.database.graphs, "remaining_seconds", new=AsyncMock(return_value=1)):
            result = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn", recover=True)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(self.posts.count("/command"), 1)
        self.assertEqual(self.posts.count("/command/read"), 2)

    async def test_unavailable_journal_recovers_without_second_dispatch(self):
        self.fail_read = True
        with self.assertRaises(PermissionError):
            await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.fail_read = False
        result = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn", recover=True)
        self.assertEqual(result["stdout"], "ok")
        self.assertEqual(self.posts.count("/command"), 1)

    async def test_changed_request_cannot_recover(self):
        await self.operations.execute(self.scope, self.node, {"stdin": "first"}, "turn")
        before = len(self.posts)
        with self.assertRaises(PermissionError):
            await self.operations.execute(self.scope, self.node, {"stdin": "second"}, "turn", recover=True)
        self.assertEqual(len(self.posts), before)

    async def test_nonzero_exit_is_preserved(self):
        self.settlement["exit_code"] = 7
        result = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.assertEqual(result["exit_code"], 7)

    async def test_timeout_is_preserved(self):
        self.settlement.update(exit_code=-9, timed_out=True)
        result = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.assertTrue(result["timed_out"])

    async def test_output_limit_is_preserved(self):
        self.settlement.update(exit_code=-9, output_limited=True)
        result = await self.operations.execute(self.scope, self.node, {"stdin": "abc"}, "turn")
        self.assertTrue(result["output_limited"])
