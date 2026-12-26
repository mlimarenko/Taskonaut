"""Durable target claims fence one canonical target across workers."""

import asyncio
import hashlib
import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.integrations.accounts import gitlab_connection
from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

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
from taskonaut.integrations.review_job_admission import review_job_target
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.target_claim_models import TargetClaim
from taskonaut.target_claims import TargetClaimBusy, TargetClaimRefused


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

    async def scope(
        self, session_id: str, turn_id: str, *, contract: bool = True,
        effects: tuple[str, ...] = ("read", "write"), targets: tuple[str, ...] | None = None,
        database: Database | None = None, provider: str = "gitlab",
    ) -> RunScope:
        scope = RunScope(
            session_id, turn_id, "actor", self.settings.default_model,
            [Grant(id="grant", kind=provider, revision=1, credential="sealed")],
            "private", "web",
        )
        snapshot = None
        if contract:
            terms = EngineeringGoalTerms(
                version=1, allowed_targets=targets or (f"workspace:{session_id}", "grant:grant"),
                allowed_effects=effects,
                deadline=datetime.now(UTC) + timedelta(minutes=10), acceptance_phase="source",
            )
            snapshot = GoalContractSnapshot(
                generation=1, session_id=session_id, objective="Ship the change", terms=terms,
            )
            scope.goal_generation = 1
            scope.goal_contract = snapshot
        store = database or self.database
        async with store.sessions.begin() as db:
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

    async def claim_row(self, target: str, *, database: Database | None = None) -> TargetClaim | None:
        async with (database or self.database).sessions() as db:
            return await db.get(TargetClaim, target)

    async def claim_rows(self, *, database: Database | None = None) -> list[TargetClaim]:
        async with (database or self.database).sessions() as db:
            return list(await db.scalars(select(TargetClaim)))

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

    async def test_youtrack_project_search_and_issue_transitions_share_one_grant(self):
        async with self.database.sessions.begin() as db:
            await db.execute(update(Connection).where(Connection.id == "grant").values(kind="youtrack"))
        first = await self.scope("first", "turn-first", provider="youtrack")
        second = await self.scope("second", "turn-second", provider="youtrack", contract=False)

        async def admit(scope, operation, **args):
            await self.database.authorize_goal_tool(scope, operation, args, grant_id="grant")

        find = "youtrack_issue_find_or_create"
        await admit(first, find, project="0-1", query="slow search")
        await admit(second, find, project="0-2", query="slow search")
        with self.assertRaises(TargetClaimRefused):
            await admit(second, find, project="0-1", query="search")
        await admit(first, "youtrack_issue_claim", project="0-1", issue_id="3-1")
        await admit(second, "youtrack_issue_claim", project="0-1", issue_id="3-2")
        for operation in ("youtrack_issue_claim", "youtrack_issue_stop", "youtrack_issue_settle"):
            with self.subTest(operation=operation), self.assertRaises(TargetClaimRefused):
                await admit(second, operation, project="0-2", issue_id="3-1")
        with self.assertRaises(TargetClaimRefused):
            await admit(second, "youtrack_issue_update", issue_id="PRJ-1")

    async def test_youtrack_exact_issue_selections_parallelize_and_keep_fences(self):
        async with self.database.sessions.begin() as db:
            await db.execute(update(Connection).where(Connection.id == "grant").values(kind="youtrack"))
        first = await self.scope("first", "turn-first", provider="youtrack")
        second = await self.scope("second", "turn-second", provider="youtrack")
        third = await self.scope("third", "turn-third", provider="youtrack")

        async def admit(scope, operation, **args):
            await self.database.authorize_goal_tool(scope, operation, args, grant_id="grant")

        find = "youtrack_issue_find_or_create"
        await admit(first, find, project="0-1", issue_id="PIP-912", summary="One")
        await admit(second, find, project="0-1", issue_id="PIP-913", summary="Two")
        selected = {row.target for row in await self.claim_rows() if row.session_id in {"first", "second"}}
        self.assertEqual(selected, {
            "grant:grant:youtrack-issue:PIP-912", "grant:grant:youtrack-issue:PIP-913",
        })
        with self.assertRaises(TargetClaimRefused):
            await admit(third, find, project="0-1", issue_id="PIP-912", summary="One")
        await admit(first, find, project="0-1", issue_id="3-1", summary="One")
        for operation, extra in (
            (find, {"issue_id": "3-1", "summary": "One"}),
            ("youtrack_issue_claim", {"issue_id": "3-1"}),
            ("youtrack_issue_stop", {"issue_id": "3-1"}),
            ("youtrack_issue_settle", {"issue_id": "3-1"}),
        ):
            with self.subTest(operation=operation), self.assertRaises(TargetClaimRefused):
                await admit(third, operation, project="0-1", **extra)
        await admit(third, "youtrack_issue_claim", project="0-1", issue_id="3-3")
        await admit(first, find, project="0-1", query="needle", summary="Needle")
        with self.assertRaises(TargetClaimRefused):
            await admit(second, find, project="0-1", query="needle", summary="Needle")
        await admit(third, find, project="0-1", issue_id="PIP-914", summary="Four")

    async def test_distinct_gitlab_projects_and_branches_share_one_grant(self):
        scopes = [
            await self.scope("first", "turn-first"),
            await self.scope("second", "turn-second"),
            await self.scope("third", "turn-third"),
        ]
        requests = [
            {"project_id": "1", "branch": "taskonaut/one", "start_sha": "a" * 40, "actions": []},
            {"project_id": "1", "branch": "taskonaut/two", "start_sha": "a" * 40, "actions": []},
            {"project_id": "2", "branch": "taskonaut/one", "start_sha": "a" * 40, "actions": []},
        ]
        for scope, args in zip(scopes, requests):
            await self.database.authorize_goal_tool(scope, "gitlab_create_commit", args, grant_id="grant")
        rows = await self.claim_rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({row.target for row in rows}), 3)
        self.assertEqual({row.session_id for row in rows}, {"first", "second", "third"})
        self.assertTrue(all(row.target.startswith("grant:grant:gitlab-branch:") for row in rows))

    async def test_one_gitlab_branch_or_merge_request_conflicts(self):
        effects = ("read", "write", "publish")
        first = await self.scope("first", "turn-first", effects=effects)
        second = await self.scope("second", "turn-second", effects=effects)
        commit = {"project_id": "1", "branch": "taskonaut/one", "start_sha": "a" * 40, "actions": []}
        await self.database.authorize_goal_tool(first, "gitlab_create_commit", commit, grant_id="grant")
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                second, "gitlab_create_commit", commit, grant_id="grant",
            )
        await self.database.authorize_goal_tool(
            second, "gitlab_create_commit", {**commit, "branch": "taskonaut/two"}, grant_id="grant",
        )
        merge_request = {"project_id": "1", "iid": 2}
        await self.database.authorize_goal_tool(
            first, "gitlab_merge_merge_request", merge_request, grant_id="grant",
        )
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                second, "gitlab_merge_merge_request", merge_request, grant_id="grant",
            )
        await self.database.authorize_goal_tool(
            second, "gitlab_merge_merge_request", {**merge_request, "iid": 3}, grant_id="grant",
        )
        create = {"project_id": "1", "source_branch": "taskonaut/one", "target_branch": "main", "title": "T"}
        await self.database.authorize_goal_tool(
            first, "gitlab_create_merge_request", create, grant_id="grant",
        )
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                second, "gitlab_create_merge_request", create, grant_id="grant",
            )

    async def test_commit_and_merge_request_from_one_branch_share_a_target(self):
        effects = ("read", "write", "publish")
        first = await self.scope("first", "turn-first", effects=effects)
        second = await self.scope("second", "turn-second", effects=effects)
        commit = {"project_id": "1", "branch": "taskonaut/one", "start_sha": "a" * 40, "actions": []}
        create = {
            "project_id": "1", "source_branch": "taskonaut/one", "target_branch": "main", "title": "T",
        }
        await self.database.authorize_goal_tool(first, "gitlab_create_commit", commit, grant_id="grant")
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                second, "gitlab_create_merge_request", create, grant_id="grant",
            )
        rows = await self.claim_rows()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].target.startswith("grant:grant:gitlab-branch:"))

    async def test_foreign_pending_effect_blocks_the_merge_request_update(self):
        effects = ("read", "write", "publish")
        first = await self.scope("first", "turn-first", effects=effects)
        second = await self.scope("second", "turn-second", effects=effects)
        update = {"project_id": "1", "iid": 2, "before_image": "a" * 64, "title": "T"}
        await self.database.authorize_goal_tool(
            first, "gitlab_update_merge_request", update, grant_id="grant",
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn-first")
            assert turn is not None
            turn.status = "completed"
            db.add(Effect(
                id="pending-update", session_id="first", turn_id="turn-first", actor_id="actor",
                tool_name="gitlab_update_merge_request", arguments=self.security.seal("{}"),
                fingerprint="f" * 64, state="pending",
            ))
        with self.assertRaisesRegex(PermissionError, "unresolved effect"):
            await self.database.authorize_goal_tool(
                second, "gitlab_update_merge_request", update, grant_id="grant",
            )
        await self.database.authorize_goal_tool(
            second, "gitlab_update_merge_request", {**update, "iid": 3}, grant_id="grant",
        )

    async def test_first_commits_from_one_base_are_isolated_and_repeats_conflict(self):
        first = await self.scope("first", "turn-first")
        second = await self.scope("second", "turn-second")
        third = await self.scope("third", "turn-third")
        base = {
            "project_id": "1", "start_sha": "a" * 40, "commit_message": "feat: one",
            "actions": [{"action": "create", "file_path": "one.py", "content": "one"}],
        }
        other = {
            "project_id": "1", "start_sha": "a" * 40, "commit_message": "feat: two",
            "actions": [{"action": "create", "file_path": "two.py", "content": "two"}],
        }
        await self.database.authorize_goal_tool(first, "gitlab_create_commit", base, grant_id="grant")
        await self.database.authorize_goal_tool(second, "gitlab_create_commit", other, grant_id="grant")
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                third, "gitlab_create_commit", base, grant_id="grant",
            )
        rows = await self.claim_rows()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row.target.startswith("grant:grant:gitlab-commit-base:") for row in rows))

    async def test_gitlab_claim_still_requires_the_allowed_grant(self):
        scope = await self.scope(
            "first", "turn-first", targets=("workspace:first", "grant:other"),
        )
        with self.assertRaises(PermissionError):
            await self.database.authorize_goal_tool(
                scope, "gitlab_create_commit",
                {"project_id": "1", "branch": "taskonaut/one", "start_sha": "a" * 40, "actions": []},
                grant_id="grant",
            )
        self.assertEqual(await self.claim_rows(), [])

    def test_out_of_scope_gitlab_writes_keep_the_grant_fence(self):
        from taskonaut.integrations.targets import connector_claim_target

        for name, provider, args in (
            ("gitlab_create_release", "gitlab", {"project_id": "1", "tag_name": "v1"}),
            ("gitlab_play_review_job", "gitlab", {"project_id": "1", "job_id": 2}),
            ("gitlab_api_write", "gitlab", {"path": "/projects/1/repository/commits"}),
            ("youtrack_issue_update", "youtrack", {"issue_id": "TSK-1"}),
            ("youtrack_issue_claim", "youtrack", {"issue_id": "TSK-1"}),
            ("youtrack_issue_claim", "youtrack", {"issue_id": "03-1"}),
            ("youtrack_issue_find_or_create", "youtrack", {"project": "PRJ"}),
            ("youtrack_issue_find_or_create", "youtrack", {"issue_id": "03-1"}),
            ("youtrack_issue_find_or_create", "youtrack", {"issue_id": "ABC_1"}),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    connector_claim_target(name, args, grant_id="grant", provider=provider),
                    "grant:grant",
                )

    def test_youtrack_exact_selection_uses_the_issue_fence(self):
        from taskonaut.integrations.targets import connector_claim_target

        find = "youtrack_issue_find_or_create"
        for args in (
            {"project": "0-1", "issue_id": "3-1"},
            {"issue_id": "3-1"},
            {"project": "0-1", "issue_id": "PIP-912"},
            {"issue_id": "PIP-912"},
        ):
            with self.subTest(args=args):
                self.assertEqual(
                    connector_claim_target(find, args, grant_id="grant", provider="youtrack"),
                    f"grant:grant:youtrack-issue:{args['issue_id']}",
                )
        self.assertEqual(
            connector_claim_target(
                find, {"project": "0-1", "issue_id": "ABC-A-1"},
                grant_id="grant", provider="youtrack",
            ),
            "grant:grant:youtrack-issue:ABC-A-1",
        )
        self.assertEqual(
            connector_claim_target(
                find, {"project": "0-1", "query": "Needle"},
                grant_id="grant", provider="youtrack",
            ),
            "grant:grant:youtrack-project:0-1",
        )
        self.assertEqual(
            connector_claim_target(
                "youtrack_issue_claim", {"project": "0-1", "issue_id": "PIP-912"},
                grant_id="grant", provider="youtrack",
            ),
            "grant:grant",
        )

    def test_push_check_claims_bind_one_job_without_locking_other_projects(self):
        from taskonaut.integrations.targets import connector_claim_target

        def target(project, job):
            return connector_claim_target(
                "gitlab_play_push_job", {"project_id": project, "job_id": job}, grant_id="grant", provider="gitlab",
            )

        self.assertNotEqual(target("1", 2), target("1", 3))
        self.assertNotEqual(target("1", 2), target("2", 2))
        self.assertEqual(target("1", True), "grant:grant")

    def test_claim_target_uses_real_project_branch_and_iid_fields(self):
        from taskonaut.integrations.targets import connector_claim_target

        commit = connector_claim_target(
            "gitlab_create_commit", {"project_id": "1", "branch": "taskonaut/one"},
            grant_id="grant", provider="gitlab",
        )
        create = connector_claim_target(
            "gitlab_create_merge_request",
            {"project_id": "1", "source_branch": "taskonaut/one", "target_branch": "main"},
            grant_id="grant", provider="gitlab",
        )
        self.assertEqual(commit, create)
        self.assertNotEqual(
            connector_claim_target(
                "gitlab_update_merge_request", {"project_id": "1", "iid": 2},
                grant_id="grant", provider="gitlab",
            ),
            connector_claim_target(
                "gitlab_update_merge_request", {"project_id": "1", "iid": 3},
                grant_id="grant", provider="gitlab",
            ),
        )
        # A namespace path can alias the numeric project, so it keeps the
        # grant-wide fence instead of opening a second key for one project.
        self.assertEqual(
            connector_claim_target(
                "gitlab_update_merge_request", {"project_id": "group/project", "iid": 2},
                grant_id="grant", provider="gitlab",
            ),
            "grant:grant",
        )

    async def test_gitlab_branch_claim_fence_matches_the_admitted_target(self):
        from taskonaut.goals import Goals
        from taskonaut.target_claims import inputs_digest

        scope = await self.scope("first", "turn-first")
        args = {"project_id": "1", "branch": "taskonaut/one", "start_sha": "a" * 40, "actions": []}
        await self.database.authorize_goal_tool(scope, "gitlab_create_commit", args, grant_id="grant")
        admission = Goals.uncontracted_admission(scope, "gitlab_create_commit", args, grant_id="grant")
        assert admission is not None
        self.assertEqual(admission.target, "grant:grant")
        assert admission.claim_target is not None
        self.assertTrue(admission.claim_target.startswith("grant:grant:gitlab-branch:"))
        fingerprint = hashlib.sha256(
            f"gitlab_create_commit:{json.dumps(args, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        evidence = ConnectorEvidence(
            binding=ConnectorBinding(
                scope=scope, operation="gitlab_create_commit", grant_id="grant",
                run_id="run", call_id="call", input_id="turn-first",
            ),
            requester_auth_version=1, requester_role="admin",
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="branch-effect", session_id=scope.session_id, turn_id=scope.turn_id,
                actor_id=scope.actor_id, tool_name="gitlab_create_commit",
                arguments=self.security.seal(json.dumps(args)), fingerprint=fingerprint,
                resolution=self.security.seal(evidence.model_dump_json()), state="pending",
            ))

        async def authorize() -> None:
            return None

        effect = ConnectorEffect(
            self.database, "branch-effect", evidence.binding, "gitlab_create_commit", args, authorize,
        )
        effect.claim_fence = (
            admission.claim_target or admission.target, admission.effect,
            inputs_digest("gitlab_create_commit", args, grant_id="grant"),
        )
        await effect.prepare(None, {"ok": True})
        await effect.claim("POST", "/projects/1/repository/commits", {})
        async with self.database.sessions() as db:
            row = await db.get(Effect, "branch-effect")
            assert row is not None
            retained = ConnectorEvidence.model_validate_json(self.security.unseal(row.resolution or ""))
        self.assertEqual(retained.phase, "dispatch_claimed")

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

    async def test_remediation_reservation_is_one_shot_and_never_renews_or_expires(self):
        scope = await self.scope("reserve-session", "reserve-turn")
        target = "grant:gitlab/" + "a" * 64
        first = await self.database.target_claims.reserve_once(
            scope, target=target, effect="write", intent="gitlab_remediation_admit", digest="d" * 64,
        )
        self.assertEqual(first.status, "reserved")
        async with self.database.sessions.begin() as db:
            row = await db.get(TargetClaim, target)
            row.expires_at = int(time.time()) - 1
        second = await self.database.target_claims.reserve_once(
            scope, target=target, effect="write", intent="gitlab_remediation_admit", digest="e" * 64,
        )
        self.assertEqual((second.status, second.epoch), ("already_reserved", first.epoch))
        with self.assertRaises(TargetClaimRefused):
            await self.database.target_claims.claim(
                scope, target=target, effect="write", intent="ordinary", digest="f" * 64,
            )
        other_scope = await self.scope("reserve-session-b", "reserve-turn-b")
        repeated = await self.database.target_claims.reserve_once(
            other_scope, target=target, effect="write", intent="gitlab_remediation_admit",
            digest="g" * 64,
        )
        self.assertEqual((repeated.status, repeated.epoch), ("already_reserved", first.epoch))
        other = await self.database.target_claims.reserve_once(
            scope, target=target + "-other", effect="write", intent="gitlab_remediation_admit",
            digest="h" * 64,
        )
        self.assertEqual(other.status, "reserved")

    async def review_effect(self, scope, call_id):
        operation = "gitlab_play_review_job"
        binding = ConnectorBinding(scope=scope, operation=operation, grant_id="grant",
                                   run_id="run", call_id=call_id, input_id=scope.turn_id)
        arguments = {"job_id": 12}
        fingerprint = hashlib.sha256(
            f"{operation}:{json.dumps(arguments, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        evidence = ConnectorEvidence(binding=binding, requester_auth_version=1, requester_role="admin")
        identity = binding.effect_id()
        async with self.database.sessions.begin() as db:
            db.add(Effect(id=identity, session_id=scope.session_id, turn_id=scope.turn_id,
                          actor_id=scope.actor_id, tool_name=operation,
                          arguments=self.security.seal(json.dumps(arguments)), fingerprint=fingerprint,
                          resolution=self.security.seal(evidence.model_dump_json()), state="pending"))

        async def authorize():
            return None

        effect = ConnectorEffect(self.database, identity, binding, operation, arguments, authorize)
        config = gitlab_connection({"base_url": "https://git.example", "token": "fixture",
                                    "account_scope": "full"})
        effect.once_fence = (review_job_target(config, "7", 12), "write", operation, "d" * 64)
        await effect.prepare(None, {"job_id": 12})
        return effect

    async def test_one_time_job_fence_survives_unknown_across_effects(self):
        first = await self.scope("once-first", "once-turn-first")
        second = await self.scope("once-second", "once-turn-second")
        attempt = await self.review_effect(first, "visit_1")
        other_turn = await self.review_effect(second, "visit_1")
        await attempt.claim("POST", "/projects/7/jobs/12/play", {})
        await attempt.observe("unknown", "insufficient_evidence", None)
        for contender in (other_turn,):
            with self.assertRaises(ToolFailed):
                await contender.claim("POST", "/projects/7/jobs/12/play", {})
            state, evidence = await contender.retained_state()
            self.assertEqual((state, evidence.phase), ("pending", "reserved"))

    async def test_failed_effect_cas_rolls_back_one_time_fence(self):
        scope = await self.scope("once-rollback", "once-rollback-turn")
        attempt = await self.review_effect(scope, "visit_1")
        with patch.object(AsyncSession, "scalar", new=AsyncMock(return_value=None)), self.assertRaises(ToolFailed):
            await attempt.claim("POST", "/projects/7/jobs/12/play", {})
        self.assertIsNone(await self.claim_row(attempt.once_fence[0]))
        await attempt.claim("POST", "/projects/7/jobs/12/play", {})
        state, evidence = await attempt.retained_state()
        self.assertEqual((state, evidence.phase), ("pending", "dispatch_claimed"))

    async def test_one_time_insert_collision_refuses_before_claim(self):
        scope = await self.scope("once-collision", "once-collision-turn")
        attempt = await self.review_effect(scope, "visit_1")
        with (
            patch.object(AsyncSession, "flush", new=AsyncMock(side_effect=IntegrityError("insert", {}, Exception()))),
            self.assertRaises(TargetClaimRefused),
        ):
            await attempt.claim("POST", "/projects/7/jobs/12/play", {})
        self.assertIsNone(await self.claim_row(attempt.once_fence[0]))
        state, evidence = await attempt.retained_state()
        self.assertEqual((state, evidence.phase), ("pending", "reserved"))

    async def test_review_job_claim_requires_one_time_fence(self):
        scope = await self.scope("once-required", "once-required-turn")
        attempt = await self.review_effect(scope, "visit_1")
        attempt.once_fence = None
        with self.assertRaises(ToolFailed):
            await attempt.claim("POST", "/projects/7/jobs/12/play", {})
        state, evidence = await attempt.retained_state()
        self.assertEqual((state, evidence.phase), ("pending", "reserved"))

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

        calls: list[bool] = []

        class Backend:
            def __init__(self, *args, **kwargs) -> None:
                return None

            async def pinned(self, request, fingerprint=None, *, dispatch, authorize):
                calls.append(dispatch)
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
        self.assertEqual(calls, [False])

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

    async def test_stop_settles_the_pending_effect_of_the_stopped_turn(self):
        await self.scope("first", "turn-first")
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            assert actor is not None
            db.add(Effect(
                id="pending-effect", session_id="first", turn_id="turn-first", actor_id="actor",
                tool_name="gitlab_create_commit", arguments=self.security.seal("{}"),
                fingerprint="f" * 64, state="pending",
            ))
        await self.database.stop(actor, "first")
        async with self.database.sessions() as db:
            row = await db.get(Effect, "pending-effect")
            assert row is not None
            self.assertEqual(row.state, "failed")
            self.assertIsNotNone(row.settled_at)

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

    async def isolated_database(self) -> Database:
        directory = tempfile.TemporaryDirectory(prefix="target-claims-file-")
        self.addCleanup(directory.cleanup)
        settings = Settings(
            _env_file=None, data_dir=Path(directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(directory.name) / 'claims.sqlite'}",
            product_mode="standalone", database_schema="",
        )
        database = Database(settings, self.security)
        self.addAsyncCleanup(database.engine.dispose)
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Connection(id="grant", owner_id="actor", kind="gitlab", name="GitLab",
                              credential="sealed", read_only=False, revision=1, policy="{}"))
        return database

    async def test_general_and_scoped_writes_cannot_both_claim_one_account(self):
        await self.check_mixed_claims(await self.isolated_database())

    async def check_mixed_claims(self, database):
        from taskonaut.integrations.targets import connector_claim_target

        first = await self.scope("first", "turn-first", database=database)
        second = await self.scope("second", "turn-second", database=database)
        update = {"project_id": "1", "iid": 2}
        target = connector_claim_target("gitlab_update_merge_request", update, grant_id="grant", provider="gitlab")

        async def broad():
            return await database.target_claims.admit(
                first, target="grant:grant", effect="write", name="gitlab_api_write",
                args={"path": "/projects/1/merge_requests/2"}, grant_id="grant",
            )

        async def narrow():
            return await database.target_claims.admit(
                second, target=target, effect="write", name="gitlab_update_merge_request", args=update, grant_id="grant",
            )

        for calls in ((broad, narrow), (narrow, broad)):
            winner = await calls[0]()
            with self.assertRaises(TargetClaimBusy):
                await calls[1]()
            await database.target_claims.release(first if calls[0] is broad else second,
                                                  target=winner.target, epoch=winner.epoch)
        results = await asyncio.gather(broad(), narrow(), return_exceptions=True)
        self.assertEqual(sum(isinstance(item, TargetClaimRefused) for item in results), 1)
        self.assertEqual(sum(not isinstance(item, Exception) for item in results), 1)

    async def test_pending_general_write_keeps_the_whole_account_fenced(self):
        first = await self.scope("first", "turn-first")
        second = await self.scope("second", "turn-second")
        name = "gitlab_api_write"
        await self.database.target_claims.admit(
            first, target="grant:grant", effect="write", name=name, args={}, grant_id="grant",
        )
        binding = ConnectorBinding(scope=first, operation=name, grant_id="grant", run_id="run",
                                   call_id="general", input_id=first.turn_id)
        evidence = ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin", phase="dispatch_claimed",
            dispatch=ConnectorDispatch(method="PUT", path="/projects/1/merge_requests/2", claim_targets=("grant:grant",),
                                       payload={}, before=None, desired={}, claimed_at=now()),
        )
        async with self.database.sessions.begin() as db:
            await db.execute(update(Turn).where(Turn.id == first.turn_id).values(status="completed"))
            db.add(Effect(id=binding.effect_id(), session_id=first.session_id, turn_id=first.turn_id,
                          actor_id="actor", tool_name=name, arguments=self.security.seal("{}"), fingerprint="d" * 64,
                          resolution=self.security.seal(evidence.model_dump_json()), state="pending"))
        with self.assertRaisesRegex(TargetClaimBusy, "unresolved"):
            await self.database.authorize_goal_tool(
                second, "gitlab_create_commit", {"project_id": "1", "branch": "topic"}, grant_id="grant",
            )

    async def test_unknown_commit_blocks_only_its_branch_and_general_writes(self):
        from taskonaut.integrations.targets import connector_claim_target

        first = await self.scope("first", "turn-first")
        second = await self.scope("second", "turn-second")
        await self.database.target_claims.admit(
            first, target="grant:grant", effect="write", name="gitlab_api_write", args={}, grant_id="grant",
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(id="general", session_id=first.session_id, turn_id=first.turn_id, actor_id="actor",
                          tool_name="gitlab_api_write", arguments=self.security.seal("{}"), fingerprint="d" * 64,
                          state="confirmed", settled_at=now()))
        name = "gitlab_create_commit"
        for branch, state in (("confirmed", "confirmed"), ("unknown", "pending")):
            args = {"project_id": "1", "branch": branch, "start_sha": "a" * 40, "actions": []}
            await self.database.authorize_goal_tool(first, name, args, grant_id="grant")
            target = connector_claim_target(name, args, grant_id="grant", provider="gitlab")
            binding = ConnectorBinding(scope=first, operation=name, grant_id="grant", run_id="run",
                                       call_id=branch, input_id=first.turn_id)
            evidence = ConnectorEvidence(
                binding=binding, requester_auth_version=1, requester_role="admin", phase="dispatch_claimed",
                dispatch=ConnectorDispatch(method="POST", path="/projects/1/repository/commits", claim_targets=(target,),
                                           payload={"branch": branch}, before=None, desired=args, claimed_at=now()),
            )
            async with self.database.sessions.begin() as db:
                db.add(Effect(
                    id=binding.effect_id(), session_id=first.session_id, turn_id=first.turn_id, actor_id="actor",
                    tool_name=name, arguments=self.security.seal(json.dumps(args)), fingerprint="f" * 64,
                    resolution=self.security.seal(evidence.model_dump_json()), state=state,
                ))
        async with self.database.sessions.begin() as db:
            await db.execute(update(Turn).where(Turn.id == first.turn_id).values(status="completed"))
        with self.assertRaisesRegex(TargetClaimRefused, "unresolved"):
            await self.database.authorize_goal_tool(second, name, args, grant_id="grant")
        with self.assertRaisesRegex(TargetClaimRefused, "unresolved"):
            await self.database.target_claims.admit(
                second, target="grant:grant", effect="write", name="gitlab_api_write", args={}, grant_id="grant",
            )
        await self.database.authorize_goal_tool(second, name, {**args, "branch": "confirmed"}, grant_id="grant")
        await self.database.authorize_goal_tool(second, name, {**args, "branch": "independent"}, grant_id="grant")

    async def test_concurrent_distinct_branch_admissions_are_not_serialised_by_the_grant(self):
        database = await self.isolated_database()
        first = await self.scope("first", "turn-first", database=database)
        second = await self.scope("second", "turn-second", database=database)
        one = {"project_id": "1", "branch": "taskonaut/one", "start_sha": "a" * 40, "actions": []}
        two = {"project_id": "1", "branch": "taskonaut/two", "start_sha": "a" * 40, "actions": []}
        results = await asyncio.gather(
            database.authorize_goal_tool(first, "gitlab_create_commit", one, grant_id="grant"),
            database.authorize_goal_tool(second, "gitlab_create_commit", two, grant_id="grant"),
            return_exceptions=True,
        )
        self.assertEqual([isinstance(value, BaseException) for value in results], [False, False])
        rows = await self.claim_rows(database=database)
        self.assertEqual({row.session_id for row in rows}, {"first", "second"})
        self.assertEqual(len({row.target for row in rows}), 2)

    async def test_concurrent_same_branch_admissions_have_one_writer(self):
        database = await self.isolated_database()
        first = await self.scope("first", "turn-first", database=database)
        second = await self.scope("second", "turn-second", database=database)
        args = {"project_id": "1", "branch": "taskonaut/one", "start_sha": "a" * 40, "actions": []}
        results = await asyncio.gather(
            database.authorize_goal_tool(first, "gitlab_create_commit", args, grant_id="grant"),
            database.authorize_goal_tool(second, "gitlab_create_commit", args, grant_id="grant"),
            return_exceptions=True,
        )
        failures = [value for value in results if isinstance(value, BaseException)]
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], PermissionError)
        rows = await self.claim_rows(database=database)
        self.assertEqual(len(rows), 1)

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


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "isolated PostgreSQL fixture not configured")
class PostgresReviewJobFenceTests(unittest.IsolatedAsyncioTestCase):
    scope = TargetClaimTests.scope
    review_effect = TargetClaimTests.review_effect
    claim_row = TargetClaimTests.claim_row

    async def test_gitlab_general_and_scoped_race(self):
        await TargetClaimTests.check_mixed_claims(self, self.database)

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="review-job-fence-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.schema = "taskonaut_review_job_" + uuid4().hex
        self.settings = Settings(
            _env_file=None, data_dir=Path(directory.name),
            database_url=os.environ["TASKONAUT_TEST_POSTGRES"],
            product_mode="standalone", database_schema=self.schema,
        )
        self.database = Database(self.settings, self.security)
        async with self.database.engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Connection(id="grant", owner_id="actor", kind="gitlab", name="GitLab",
                              credential="sealed", read_only=False, revision=1, policy="{}"))

    async def asyncTearDown(self):
        async with self.database.engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        await self.database.engine.dispose()

    async def test_concurrent_distinct_effects_one_commit_and_unknown_barrier(self):
        first = await self.scope("pg-first", "pg-first-turn")
        second = await self.scope("pg-second", "pg-second-turn")
        third = await self.scope("pg-third", "pg-third-turn")
        attempts = [await self.review_effect(first, "visit_1"), await self.review_effect(second, "visit_2")]
        self.assertNotEqual(attempts[0].identity, attempts[1].identity)
        original_get = AsyncSession.get
        arrived = set()
        both_read = asyncio.Event()

        async def synchronized_get(db, entity, identity, **kwargs):
            result = await original_get(db, entity, identity, **kwargs)
            if entity is TargetClaim and identity == attempts[0].once_fence[0]:
                self.assertIsNone(result)
                arrived.add(await db.scalar(text("select pg_backend_pid()")))
                if len(arrived) == 2:
                    both_read.set()
                await asyncio.wait_for(both_read.wait(), timeout=10)
            return result

        with patch.object(AsyncSession, "get", new=synchronized_get):
            results = await asyncio.wait_for(asyncio.gather(
                *(attempt.claim("POST", "/projects/7/jobs/12/play", {}) for attempt in attempts),
                return_exceptions=True,
            ), timeout=20)
        self.assertEqual(len(arrived), 2)
        self.assertEqual(sum(result is None for result in results), 1)
        self.assertEqual(sum(isinstance(result, TargetClaimRefused) for result in results), 1)
        winner = attempts[results.index(None)]
        await winner.observe("unknown", "insufficient_evidence", None)
        third_attempt = await self.review_effect(third, "visit_3")
        with self.assertRaises(ToolFailed):
            await third_attempt.claim("POST", "/projects/7/jobs/12/play", {})
        self.assertEqual((await winner.retained_state())[1].phase, "dispatch_claimed")
        self.assertEqual((await third_attempt.retained_state())[1].phase, "reserved")

    test_failed_effect_cas_rolls_back_one_time_fence = TargetClaimTests.test_failed_effect_cas_rolls_back_one_time_fence


if __name__ == "__main__":
    unittest.main()
