"""Connector authorization for the one host-pinned review repair."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from native.tests.test_youtrack_tracker_chain import ISSUE, PROJECT, READABLE, TrackerFixture

from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEvidence,
    ConnectorObservation,
)
from taskonaut.contracts import Grant
from taskonaut.delegation_models import DelegatedSession
from taskonaut.integrations.delivery_review_return import repair_tools
from taskonaut.models import Effect, Session, Turn


class ReviewRepairMutations(TrackerFixture):
    def test_repair_authority_excludes_local_execution_and_unrelated_mutations(self):
        allowed = {"gitlab_prepare_repair", "gitlab_repository_file", "gitlab_create_commit",
                   "gitlab_refresh_merge_request",
                   "youtrack_issue_claim", "youtrack_issue_stop", "submit_acceptance_candidate"}
        self.assertEqual(repair_tools(allowed | {
            "shell", "browser_action", "browser_open", "write_file", "graph_write_file", "update_goal",
            "gitlab_create_merge_request", "gitlab_api_write", "unknown",
        }), allowed)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.gitlab = Grant("gitlab", "gitlab", 1, "", False)
        self.scope = replace(self.scope, grants=[self.grant, self.gitlab])
        self.pin = {
            "repair_turn_id": self.scope.turn_id, "grant_id": self.grant.id,
            "issue_id": ISSUE, "issue_key": READABLE, "project": PROJECT,
            "subject": {"grant_id": self.gitlab.id, "project_id": "42",
                        "source_branch": "taskonaut/repair", "sha": "a" * 40},
        }
        loader = patch("taskonaut.integrations.delivery_review_return.repair_pin",
                       new=AsyncMock(side_effect=lambda database, db, turn, **kwargs: self.pin))
        self.loader = loader.start()
        self.addCleanup(loader.stop)

    async def guard(self, grant, name, args):
        await self.service.execution._review_repair_mutation(self.scope, grant, name, args)

    async def seed_claim(self, issue=ISSUE):
        binding = ConnectorBinding(scope=self.scope, operation="youtrack_issue_claim", grant_id=self.grant.id,
                                   run_id="run", call_id="call", input_id="turn")
        value = {"issue_id": issue, "id_readable": READABLE, "project": {"id": PROJECT}, "state": "In Progress",
                 "claim_turn_id": "turn", "session_id": "session", "comment_id": "1-2"}
        evidence = ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin", phase="dispatch_claimed",
            dispatch=ConnectorDispatch(method="POST", path=f"/api/issues/{issue}/comments", payload={},
                                       before=None, desired={}, claimed_at=datetime.now(UTC).isoformat()),
            acknowledgement={"comment_id": "1-2"}, readbacks=[value],
            observations=[ConnectorObservation(outcome="confirmed", basis="current_state",
                                               observed_at=datetime.now(UTC).isoformat())],
            host_result={"value": value},
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(id="claim", session_id="session", turn_id="turn", actor_id="actor",
                          tool_name=scoped_operation_name("youtrack", self.grant.id, "youtrack_issue_claim"),
                          arguments=self.database.security.seal("{}"), fingerprint="claim", state="confirmed",
                          resolution=self.database.security.seal(evidence.model_dump_json())))

    def commit(self):
        return {"project_id": 42, "branch": "taskonaut/repair", "start_sha": "a" * 40}

    async def test_exact_tracker_and_valid_commit(self):
        await self.guard(self.grant, "youtrack_issue_find_or_create",
                         {"issue_id": READABLE, "query": READABLE, "create_if_missing": False})
        await self.guard(self.grant, "youtrack_issue_claim", {"issue_id": ISSUE})
        await self.seed_claim()
        await self.guard(self.gitlab, "gitlab_create_commit", self.commit())
        await self.guard(self.grant, "youtrack_issue_stop", {"issue_id": ISSUE})
        self.assertEqual(self.loader.await_args.args[2].id, self.scope.turn_id)

    async def test_changed_payload_cannot_reserve_a_second_commit_or_claim(self):
        await self.seed_claim()
        for grant, operation, args in (
            (self.grant, "youtrack_issue_claim", {"issue_id": ISSUE}),
            (self.gitlab, "gitlab_create_commit", self.commit()),
        ):
            for attempt, expected in enumerate(("reserved", "already_reserved")):
                effect = SimpleNamespace(once_fence=None)
                await self.service.execution._review_repair_mutation(
                    self.scope, grant, operation, {**args, "description": str(attempt)}, effect,
                )
                target, kind, intent, digest = effect.once_fence
                result = await self.database.target_claims.reserve_once(
                    self.scope, target=target, effect=kind, intent=intent, digest=digest,
                )
                self.assertEqual(result.status, expected)

    async def test_wrong_issue_and_other_mutations_denied_at_authorization(self):
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, self.scope.turn_id)).request_key = "review-repair:test"
        lookup = {"issue_id": READABLE, "query": READABLE, "create_if_missing": False}
        denied = [
            ("youtrack_issue_find_or_create", {**lookup, "query": "ABC-2"}),
            ("youtrack_issue_find_or_create", {**lookup, "issue_id": "ABC-2"}),
            ("youtrack_issue_find_or_create", {**lookup, "issue_id": None}),
            ("youtrack_issue_find_or_create", {**lookup, "create_if_missing": True}),
            ("youtrack_issue_claim", {"issue_id": "9-10"}),
            ("youtrack_issue_stop", {"issue_id": "9-10"}),
            ("youtrack_issue_comment", {"issue_id": ISSUE}),
        ]
        for name, args in denied:
            with self.subTest(name=name, args=args), self.assertRaises(PermissionError):
                await self.service.execution._authorize(self.scope, self.grant, name, args, "turn", None, None)
        self.assertEqual(self.loader.await_count, len(denied))

    async def test_commit_requires_exact_head_and_current_claim(self):
        with self.assertRaises(PermissionError):
            await self.guard(self.gitlab, "gitlab_create_commit", self.commit())
        await self.seed_claim()
        for change in ({"start_sha": "b" * 40}, {"branch": None}, {"project_id": 43}):
            with self.subTest(change=change), self.assertRaises(PermissionError):
                await self.guard(self.gitlab, "gitlab_create_commit", self.commit() | change)
        with self.assertRaises(PermissionError):
            await self.guard(self.gitlab, "gitlab_create_merge_request", {})

    async def test_wrong_claim_cannot_authorize_commit(self):
        await self.seed_claim("9-10")
        with self.assertRaises(PermissionError):
            await self.guard(self.gitlab, "gitlab_create_commit", self.commit())

    async def test_unrelated_root_is_unchanged(self):
        self.loader.side_effect = None
        self.loader.return_value = None
        await self.guard(self.grant, "youtrack_issue_comment", {"issue_id": "9-10"})

    async def test_delegated_child_cannot_escape(self):
        async with self.database.sessions.begin() as db:
            db.add(Session(id="child", owner_id="actor", model="test", visibility="private",
                           status="running", workspace_scope=self.scope.workspace_key))
            await db.flush()
            db.add(Turn(id="child-turn", session_id="child", actor_id="actor", model="test",
                        status="running", request_key="child", request_fingerprint="child",
                        prompt="child", workflow_id="child", connections="[]"))
            await db.flush()
            db.add(DelegatedSession(session_id="child", parent_session_id="session", parent_turn_id="turn",
                                    initial_turn_id="child-turn", actor_id="actor", tool_call_id="call",
                                    fingerprint="child", grants="[]", depth=1, name="child", avatar=0))
        self.loader.side_effect = lambda database, db, turn, **kwargs: self.pin if turn.id == "turn" else None
        self.scope = replace(self.scope, session_id="child", turn_id="child-turn")
        with self.assertRaises(PermissionError):
            await self.guard(self.grant, "youtrack_issue_comment", {"issue_id": ISSUE})
