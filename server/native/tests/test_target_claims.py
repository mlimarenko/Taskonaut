"""Durable target claims fence one canonical target across workers."""

import hashlib
import json
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import update

from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEffect,
    ConnectorEvidence,
)
from taskonaut.contracts import Grant, RunScope
from taskonaut.database import Database
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.models import Base, Connection, Effect, Session, Turn, User, now
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.target_claim_models import TargetClaim


class TargetClaimTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="target-claims-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(directory.name), database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone", database_schema="",
        )
        self.database = Database(self.settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Connection(id="grant", owner_id="actor", kind="gitlab", name="GitLab",
                              credential="sealed", read_only=False, revision=1, policy="{}"))

    async def asyncTearDown(self):
        await self.database.engine.dispose()

    async def scope(self, session_id: str, turn_id: str, *, contract: bool = True) -> RunScope:
        scope = RunScope(
            session_id, turn_id, "actor", self.settings.default_model,
            [Grant(id="grant", kind="gitlab", revision=1, credential="sealed")],
            "private", "web",
        )
        snapshot = None
        if contract:
            terms = EngineeringGoalTerms(
                version=1, allowed_targets=(f"workspace:{session_id}", "grant:grant"),
                allowed_effects=("read", "write"),
                deadline=datetime.now(UTC) + timedelta(minutes=10), acceptance_phase="source",
            )
            snapshot = GoalContractSnapshot(
                generation=1, session_id=session_id, objective="Ship the change", terms=terms,
            )
            scope.goal_generation = 1
            scope.goal_contract = snapshot
        async with self.database.sessions.begin() as db:
            db.add(Session(id=session_id, owner_id="actor", model=self.settings.default_model,
                           visibility="private", surface="web", status="running"))
            await db.flush()
            db.add(Turn(id=turn_id, session_id=session_id, actor_id="actor",
                        model=self.settings.default_model, status="running", request_key=f"key-{turn_id}",
                        request_fingerprint="request", prompt=self.security.seal(""),
                        workflow_id=f"workflow-{turn_id}", connections='["grant"]'))
            await db.flush()
            if snapshot is not None:
                terms = snapshot.terms
                db.add(Goal(session_id=session_id, owner_id="actor", auth_version=1,
                            objective=self.security.seal("Ship the change"), status="active", generation=1,
                            model=self.settings.default_model, connections='["grant"]',
                            grants_key=scope.grants_key,
                            contract_terms=self.security.seal(terms.model_dump_json())))
                db.add(GoalTurn(turn_id=turn_id, session_id=session_id, generation=1,
                                contract_snapshot=self.security.seal(snapshot.model_dump_json())))
            session = await db.get(Session, session_id)
            assert session is not None
            session.active_turn = turn_id
        return scope

    async def claim_row(self, target: str) -> TargetClaim | None:
        async with self.database.sessions() as db:
            return await db.get(TargetClaim, target)

    async def test_two_competing_tasks_have_one_writer(self):
        first = await self.scope("first", "turn-first")
        second = await self.scope("second", "turn-second")
        args = {"actions": []}
        await self.database.authorize_goal_tool(first, "gitlab_create_commit", args, grant_id="grant")
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(second, "gitlab_create_commit", args, grant_id="grant")
        claim = await self.claim_row("grant:grant")
        assert claim is not None
        self.assertEqual((claim.epoch, claim.state, claim.session_id), (1, "claimed", "first"))

    async def test_uncontracted_tasks_share_one_grant_fence(self):
        first = await self.scope("first", "turn-first", contract=False)
        second = await self.scope("second", "turn-second", contract=False)
        args = {"actions": []}
        await self.database.authorize_goal_tool(first, "gitlab_create_commit", args, grant_id="grant")
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(second, "gitlab_create_commit", args, grant_id="grant")
        claim = await self.claim_row("grant:grant")
        assert claim is not None
        self.assertEqual((claim.epoch, claim.state, claim.session_id), (1, "claimed", "first"))

    async def test_uncontracted_publish_uses_the_same_grant_fence(self):
        first = await self.scope("first", "turn-first", contract=False)
        second = await self.scope("second", "turn-second", contract=False)
        args = {"project_id": "1", "merge_request_iid": 2}
        await self.database.authorize_goal_tool(
            first, "gitlab_merge_merge_request", args, grant_id="grant",
        )
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                second, "gitlab_merge_merge_request", args, grant_id="grant",
            )
        claim = await self.claim_row("grant:grant")
        assert claim is not None
        self.assertEqual((claim.effect, claim.session_id), ("publish", "first"))

    async def test_routine_workspace_write_gets_bounded_pre_authorization(self):
        scope = await self.scope("first", "turn-first")
        # The claim stamps its expiry from the owning module's clock, after the
        # authorization awaits; freezing that clock proves the contract itself
        # instead of racing a second boundary.
        stamp = int(time.time())
        with patch("taskonaut.target_claims.time") as clock:
            clock.time.return_value = stamp
            await self.database.authorize_goal_tool(scope, "write_file", {"path": "src/app.py"})
        claim = await self.claim_row("workspace:first")
        assert claim is not None
        self.assertEqual((claim.effect, claim.state, claim.turn_id), ("write", "claimed", "turn-first"))
        self.assertEqual(claim.expires_at, stamp + 60)

    async def test_publish_and_delete_require_explicit_contract_admission(self):
        scope = await self.scope("first", "turn-first")
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                scope, "gitlab_merge_merge_request", {"project_id": "1", "merge_request_iid": 2},
                grant_id="grant",
            )
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                scope, "gitlab_create_commit", {"actions": [{"action": "delete"}]}, grant_id="grant",
            )
        self.assertIsNone(await self.claim_row("grant:grant"))

    async def test_connector_dispatch_rechecks_the_claim_before_claiming(self):
        scope = await self.scope("first", "turn-first")
        digest = hashlib.sha256(b"inputs").hexdigest()
        await self.database.target_claims.claim(
            scope, target="grant:grant", effect="write", intent="gitlab_create_commit", digest=digest,
        )
        binding = ConnectorBinding(
            scope=scope, operation="gitlab_create_commit", grant_id="grant",
            run_id="run", call_id="call", input_id="turn-first",
        )
        arguments = {"actions": []}
        fingerprint = hashlib.sha256(
            f"gitlab_create_commit:{json.dumps(arguments, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        evidence = ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin", phase="reserved",
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="pending-effect", session_id=scope.session_id, turn_id=scope.turn_id,
                actor_id=scope.actor_id, tool_name="gitlab_create_commit",
                arguments=self.security.seal(json.dumps(arguments)), fingerprint=fingerprint,
                resolution=self.security.seal(evidence.model_dump_json()), state="pending",
            ))

        async def authorize() -> None:
            return None

        effect = ConnectorEffect(
            self.database, "pending-effect", binding, "gitlab_create_commit", arguments, authorize,
        )
        await effect.prepare(None, {"ok": True})
        effect.claim_fence = ("grant:grant", "write", digest)
        async with self.database.sessions.begin() as db:
            await db.execute(update(TargetClaim).where(TargetClaim.target == "grant:grant").values(
                expires_at=int(time.time()) - 5,
            ))
        with self.assertRaises(PermissionError):
            await effect.claim("POST", "/projects", {})
        async with self.database.sessions() as db:
            row = await db.get(Effect, "pending-effect")
            assert row is not None
            retained = ConnectorEvidence.model_validate_json(self.security.unseal(row.resolution or ""))
        self.assertEqual((row.state, retained.phase, retained.dispatch), ("pending", "reserved", None))

    async def test_expired_claim_refuses_dispatch_and_keeps_confirmed_effect(self):
        scope = await self.scope("first", "turn-first")
        digest = hashlib.sha256(b"inputs").hexdigest()
        verdict = await self.database.target_claims.claim(
            scope, target="grant:grant", effect="write", intent="gitlab_create_commit", digest=digest,
        )
        await self.record_confirmed_effect(scope)
        async with self.database.sessions.begin() as db:
            await db.execute(update(TargetClaim).where(TargetClaim.target == "grant:grant").values(
                expires_at=int(time.time()) - 5,
            ))
        with self.assertRaises(PermissionError):
            await self.database.target_claims.verify(
                scope, target="grant:grant", epoch=verdict.epoch, digest=digest, effect="write",
            )
        # A confirmed effect stays reconcilable: recovery rechecks authority but
        # does not acquire a new target claim.
        await self.database.authorize_goal_tool(
            scope, "gitlab_create_commit", {"actions": []}, grant_id="grant", claim=False,
        )
        state, evidence = await self.retained_effect(scope)
        self.assertEqual(state, "confirmed")
        self.assertEqual(evidence.phase, "dispatch_claimed")

    async def test_workspace_observation_after_expiry_needs_no_live_claim(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from taskonaut.agent_graph_contracts import (
            GraphBinding,
            GraphReference,
            WorkspaceCommandSpec,
            WorkspaceNode,
        )
        from taskonaut.runner_contracts import RunnerIdentity, RunnerScope
        from taskonaut.workspace_operations import WorkspaceOperations

        scope = await self.scope("first", "turn-first", contract=False)
        visit = 1
        scope.graph = GraphBinding(
            run_id="run", graph=GraphReference(id="graph", revision=1),
            revision_digest="a" * 64, manifest_digest="b" * 64, node_id="run", visit=visit,
            policy_digest="c" * 64,
        )
        workspace = RunnerIdentity(
            runner_id="runner", scope=RunnerScope(actor_id="actor", workspace_key=scope.workspace_key),
            image="runner@sha256:" + "b" * 64, source_sha="c" * 40, storage_id="store",
            helpers_sha256="d" * 64,
        )
        node = WorkspaceNode(
            id="run", label="Run", workspace=workspace, remote_inference=False,
            command=WorkspaceCommandSpec(argv=("/bin/true",), timeout_seconds=1, max_output_bytes=1024),
            outcomes=("success", "failure", "timeout", "output_limit"),
        )
        identity = hashlib.sha256(
            f"{scope.turn_id}:{scope.root_run_id}:visit_{visit}".encode()
        ).hexdigest()
        request = {"id": identity[:32], "command": ["/bin/true"], "timeout": 1, "cwd": ".", "stdin": "",
                   "max_output_bytes": 1024}
        journal_fingerprint = hashlib.sha256(json.dumps(
            {**request, "identity": node.workspace.model_dump(), "mode": "shell"},
            sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        original = {"workspace": node.workspace.model_dump(mode="json"),
                    "command": node.command.model_dump(mode="json"), "stdin": "", "input_id": "turn-first"}
        fingerprint = hashlib.sha256(
            f"workspace_command:{json.dumps(original, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        receipt = {"version": 1, "phase": "claimed", "command_id": identity[:32],
                   "journal_fingerprint": journal_fingerprint}
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id=identity, session_id=scope.session_id, turn_id=scope.turn_id,
                actor_id=scope.actor_id, tool_name="workspace_command",
                arguments=self.security.seal(json.dumps(original)), fingerprint=fingerprint,
                resolution=self.security.seal(json.dumps(receipt)), state="pending",
            ))
            db.add(TargetClaim(
                target="workspace:first", epoch=1, actor_id="actor", session_id="first",
                turn_id="turn-first", intent="workspace_command", effect="write", digests="[]",
                policy_generation=0, policy_key=scope.grants_key, state="claimed",
                expires_at=int(time.time()) - 5,
            ))

        class Backend:
            calls: list[bool] = []

            def __init__(self, *args, **kwargs) -> None:
                return None

            async def pinned(self, request, fingerprint=None, *, dispatch, authorize):
                self.calls.append(dispatch)
                await authorize(False)
                return {"exit_code": 0, "timed_out": False, "output_limited": False,
                        "stdout": "ok", "stderr": ""}

        with patch("taskonaut.workspace_operations.RunnerBackend", Backend), \
             patch("taskonaut.workspace_operations.RunnerCapacity.resolve",
                   new=AsyncMock(return_value=SimpleNamespace(identity=node.workspace, workspace_id="ws"))), \
             patch.object(self.database.graphs, "authorize", new=AsyncMock(return_value=node)), \
             patch.object(self.database.graphs, "remaining_seconds", new=AsyncMock(return_value=600)):
            result = await WorkspaceOperations(self.database).execute(
                scope, node, {}, "turn-first", recover=True,
            )
        self.assertEqual(result["stdout"], "ok")
        self.assertEqual(Backend.calls, [False])

    async def test_stale_epoch_changed_digest_and_policy_refuse(self):
        scope = await self.scope("first", "turn-first")
        digest = hashlib.sha256(b"inputs").hexdigest()
        verdict = await self.database.target_claims.claim(
            scope, target="grant:grant", effect="write", intent="gitlab_create_commit", digest=digest,
        )
        await self.database.target_claims.verify(
            scope, target="grant:grant", epoch=verdict.epoch, digest=digest, effect="write",
        )
        with self.assertRaises(PermissionError):
            await self.database.target_claims.verify(
                scope, target="grant:grant", epoch=verdict.epoch + 1, digest=digest, effect="write",
            )
        with self.assertRaises(PermissionError):
            await self.database.target_claims.verify(
                scope, target="grant:grant", epoch=verdict.epoch,
                digest=hashlib.sha256(b"other").hexdigest(), effect="write",
            )
        with self.assertRaises(PermissionError):
            await self.database.target_claims.verify(
                replace(scope, goal_generation=2), target="grant:grant", epoch=verdict.epoch,
                digest=digest, effect="write",
            )
        with self.assertRaises(PermissionError):
            await self.database.target_claims.verify_holder(
                replace(scope, actor_id="other"), target="grant:grant", digest=digest, effect="write",
            )
        await self.database.target_claims.verify_holder(
            scope, target="grant:grant", digest=digest, effect="write",
        )

    async def test_revoked_authority_refuses_new_dispatch_and_keeps_effect(self):
        scope = await self.scope("first", "turn-first")
        await self.database.authorize_goal_tool(
            scope, "gitlab_create_commit", {"actions": []}, grant_id="grant",
        )
        await self.record_confirmed_effect(scope)
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, "grant")
            assert connection is not None
            connection.enabled = False
        with self.assertRaises((PermissionError, HTTPException)):
            await self.database.authorize_goal_tool(
                scope, "gitlab_create_commit", {"actions": []}, grant_id="grant",
            )
        claim = await self.claim_row("grant:grant")
        assert claim is not None
        self.assertEqual((claim.epoch, claim.state), (1, "claimed"))
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, "grant")
            assert connection is not None
            connection.enabled = True
            user = await db.get(User, "actor")
            assert user is not None
            user.enabled = False
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                scope, "gitlab_create_commit", {"actions": []}, grant_id="grant",
            )
        state, evidence = await self.retained_effect(scope)
        self.assertEqual(state, "confirmed")
        self.assertEqual(evidence.phase, "dispatch_claimed")

    async def test_the_next_turn_writes_without_waiting_for_the_claim_ttl(self):
        first = await self.scope("first", "turn-first")
        await self.database.target_claims.claim(
            first, target="grant:grant", effect="write", intent="gitlab_create_commit",
            digest=hashlib.sha256(b"one").hexdigest(),
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn-first")
            assert turn is not None
            turn.status = "completed"
            db.add(Turn(
                id="turn-second", session_id="first", actor_id="actor",
                model=self.settings.default_model, status="running", request_key="key-turn-second",
                request_fingerprint="request", prompt=self.security.seal(""),
                workflow_id="workflow-turn-second", connections='["grant"]',
            ))
            session = await db.get(Session, "first")
            assert session is not None
            session.active_turn = "turn-second"
        verdict = await self.database.target_claims.claim(
            replace(first, turn_id="turn-second"), target="grant:grant", effect="write",
            intent="gitlab_create_commit", digest=hashlib.sha256(b"two").hexdigest(),
        )
        self.assertEqual(verdict.epoch, 2)
        claim = await self.claim_row("grant:grant")
        assert claim is not None
        self.assertEqual((claim.session_id, claim.turn_id), ("first", "turn-second"))

    async def test_parallel_calls_of_one_holder_stay_verifiable(self):
        scope = await self.scope("first", "turn-first")
        one = hashlib.sha256(b"one").hexdigest()
        two = hashlib.sha256(b"two").hexdigest()
        for digest in (one, two):
            await self.database.target_claims.claim(
                scope, target="grant:grant", effect="write", intent="gitlab_create_commit",
                digest=digest,
            )
        for digest in (one, two):
            await self.database.target_claims.verify_holder(
                scope, target="grant:grant", digest=digest, effect="write",
            )
        with self.assertRaises(PermissionError):
            await self.database.target_claims.verify_holder(
                scope, target="grant:grant", digest=hashlib.sha256(b"unadmitted").hexdigest(),
                effect="write",
            )

    async def test_a_takeover_waits_only_for_the_previous_holder_effect(self):
        first = await self.scope("first", "turn-first")
        await self.database.target_claims.claim(
            first, target="grant:grant", effect="write", intent="gitlab_create_commit",
            digest=hashlib.sha256(b"one").hexdigest(),
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn-first")
            assert turn is not None
            turn.status = "completed"
            db.add(Turn(
                id="turn-second", session_id="first", actor_id="actor",
                model=self.settings.default_model, status="running", request_key="key-turn-second",
                request_fingerprint="request", prompt=self.security.seal(""),
                workflow_id="workflow-turn-second", connections='["grant"]',
            ))
            session = await db.get(Session, "first")
            assert session is not None
            session.active_turn = "turn-second"
            db.add(Effect(
                id="pending-effect", session_id="first", turn_id="turn-first", actor_id="actor",
                tool_name="gitlab_create_commit", arguments=self.security.seal("{}"),
                fingerprint="f" * 64, state="pending",
            ))
        follow = replace(first, turn_id="turn-second")
        with self.assertRaisesRegex(PermissionError, "unresolved effect"):
            await self.database.target_claims.claim(
                follow, target="grant:grant", effect="write", intent="gitlab_create_commit",
                digest=hashlib.sha256(b"two").hexdigest(),
            )
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, "pending-effect")
            assert row is not None
            row.state = "confirmed"
            # The claimant's own pending effect belongs to its own turn and must
            # not block the takeover that reserves it.
            db.add(Effect(
                id="own-effect", session_id="first", turn_id="turn-second", actor_id="actor",
                tool_name="workspace_command", arguments=self.security.seal("{}"),
                fingerprint="e" * 64, state="pending",
            ))
        verdict = await self.database.target_claims.claim(
            follow, target="grant:grant", effect="write", intent="gitlab_create_commit",
            digest=hashlib.sha256(b"two").hexdigest(),
        )
        self.assertEqual(verdict.epoch, 2)

    async def test_an_expired_claim_of_the_same_turn_is_renewed(self):
        scope = await self.scope("first", "turn-first")
        one = hashlib.sha256(b"one").hexdigest()
        two = hashlib.sha256(b"two").hexdigest()
        await self.database.target_claims.claim(
            scope, target="workspace:first", effect="write", intent="workspace_command", digest=one,
        )
        async with self.database.sessions.begin() as db:
            await db.execute(update(TargetClaim).where(TargetClaim.target == "workspace:first").values(
                expires_at=int(time.time()) - 5,
            ))
            db.add(Effect(
                id="own-effect", session_id="first", turn_id="turn-first", actor_id="actor",
                tool_name="workspace_command", arguments=self.security.seal("{}"),
                fingerprint="e" * 64, state="pending",
            ))
        verdict = await self.database.target_claims.claim(
            scope, target="workspace:first", effect="write", intent="workspace_command", digest=two,
        )
        self.assertEqual(verdict.epoch, 2)
        await self.database.target_claims.verify_holder(
            scope, target="workspace:first", digest=one, effect="write",
        )

    async def record_confirmed_effect(self, scope: RunScope) -> None:
        binding = ConnectorBinding(
            scope=scope, operation="gitlab_create_commit", grant_id="grant",
            run_id="run", call_id="call", input_id="turn-first",
        )
        arguments = {"actions": []}
        fingerprint = hashlib.sha256(
            f"gitlab_create_commit:{json.dumps(arguments, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        evidence = ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin", phase="dispatch_claimed",
            dispatch=ConnectorDispatch(method="POST", path="/projects", payload={}, before=None,
                                       desired={}, claimed_at=now()),
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="effect", session_id=scope.session_id, turn_id=scope.turn_id,
                actor_id=scope.actor_id, tool_name="gitlab_create_commit",
                arguments=self.security.seal(json.dumps(arguments)), fingerprint=fingerprint,
                resolution=self.security.seal(evidence.model_dump_json()),
                state="confirmed", settled_at=now(),
            ))

    async def retained_effect(self, scope: RunScope):
        binding = ConnectorBinding(
            scope=scope, operation="gitlab_create_commit", grant_id="grant",
            run_id="run", call_id="call", input_id="turn-first",
        )

        async def authorize() -> None:
            return None

        effect = ConnectorEffect(
            self.database, "effect", binding, "gitlab_create_commit", {"actions": []}, authorize,
        )
        return await effect.retained_state()


if __name__ == "__main__":
    unittest.main()
