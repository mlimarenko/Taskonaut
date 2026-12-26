"""Read-only proof of an already completed host review release."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.integrations.youtrack import STOP_OPERATION
from cryptography.fernet import Fernet

from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEvidence,
    ConnectorObservation,
    ConnectorStep,
)
from taskonaut.contracts import Grant, RunScope
from taskonaut.database import Database
from taskonaut.models import Base, Effect, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.target_claim_models import TargetClaim
from taskonaut.integrations.targets import connector_claim_target
from taskonaut.integrations.youtrack_claim import claim_fence, confirmed_review_release, stop_release_text
from taskonaut.integrations.youtrack_delivery import DirectSourceClaim

ISSUE = "9-9"
PROJECT = "0-1"
ISSUE_KEY = "TSK-9"
CLAIM_COMMENT = "7-10"
STOP_COMMENT = "7-11"
NOW = "2026-12-16T00:00:00Z"


class ReviewReleaseProofTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="review-release-proof-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(directory.name) / 'test.db'}",
            product_mode="standalone", database_schema="", default_model="test",
            public_url="https://taskonaut.example.test",
        )
        self.settings.installation_id = "qa-taskonaut"
        self.database = Database(self.settings, self.security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.policy = {
            "require_approval": False,
            "product": {
                "provider": "youtrack", "access": "account", "personal_owner": False,
                "account_scope": "full", "base_url": "https://youtrack.example.test",
                "claim": True, "write": True,
            },
        }
        self.grant = Grant(
            id="yt", kind="youtrack", revision=1, credential="yt-sealed",
            read_only=False, policy=self.policy,
        )
        self.scope = RunScope(
            "session", "release", "owner", "test", grants=[self.grant],
            visibility="private", surface="web",
        )
        async with self.database.sessions.begin() as db:
            db.add(User(
                id="owner", username="owner", display_name="Owner", password="unused",
                role="admin", enabled=True, auth_version=1,
            ))
            await db.flush()
            db.add(Session(
                id="session", owner_id="owner", model="test", visibility="private",
                surface="web", status="idle",
            ))
            await db.flush()
            common = {
                "session_id": "session", "actor_id": "owner", "model": "test",
                "status": "completed", "result_accepted": True,
                "prompt": self.security.seal("work"), "connections": json.dumps(["yt"]),
            }
            db.add(Turn(
                id="root", request_key="root", request_fingerprint="root",
                workflow_id="root", result_fingerprint="root-result", **common,
            ))
            db.add(Turn(
                id="release", request_key="review-release:submission",
                request_fingerprint="release", workflow_id="release",
                result_fingerprint="release-result", **common,
            ))
        async with self.database.sessions() as db:
            self.actor = await db.get(User, "owner")
            self.session = await db.get(Session, "session")
            self.root = await db.get(Turn, "root")
            self.release = await db.get(Turn, "release")

    def source(self, **changes):
        value = SimpleNamespace(scope=SimpleNamespace(grants_key=self.scope.grants_key))
        source = DirectSourceClaim(
            row=None, value=value, final=None, subject=None,
            actor=self.actor, session=self.session, root=self.root,
            goal=None, policy=None, grant=self.grant,
            issue_id=ISSUE, project=PROJECT, claim_comment_id=CLAIM_COMMENT, issue_key=ISSUE_KEY,
            current_grants=[self.grant],
        )
        return replace(source, **changes) if changes else source

    def target(self):
        return {
            "issue_id": ISSUE, "id_readable": ISSUE_KEY, "project": {"id": PROJECT},
            "state": "In Progress", "session_id": "session",
            "comment_id": CLAIM_COMMENT, "claim_turn_id": "root",
        }

    def receipt(self):
        return {
            "issue_id": ISSUE, "id_readable": ISSUE_KEY, "project": {"id": PROJECT},
            "state": "Open", "session_id": "session", "comment_id": STOP_COMMENT,
        }

    async def seed_stop(self, *, variant="direct"):
        fields = {
            "Agent": "taskonaut", "Agent Session": "session",
            "Agent Host": self.settings.installation_id,
        }
        target = self.target()
        arguments = {"issue_id": ISSUE, "project": PROJECT}
        payload = {"query": "State: Open", "issues": [{"id": ISSUE}]}
        desired = {**fields, "State": "Open"}
        binding = ConnectorBinding(
            scope=self.scope, operation=STOP_OPERATION, grant_id=self.grant.id,
            run_id="release:visit:1", call_id="visit_1", input_id="root",
        )
        effect_id = binding.effect_id()
        receipt = self.receipt()
        steps = []
        if variant in {"direct", "partial"}:
            steps.append(ConnectorStep(
                name="transition", method="POST", path="/api/commands",
                payload=payload, params=None, claimed_at=NOW,
            ))
        if variant == "direct":
            steps.append(ConnectorStep(
                name="stamp", method="POST", path=f"/api/issues/{ISSUE}",
                payload={"customFields": [
                    {"name": name, "$type": "SimpleIssueCustomField", "value": value}
                    for name, value in fields.items()
                ]},
                params=None, claimed_at=NOW,
            ))
        if variant in {"direct", "partial"}:
            steps.append(ConnectorStep(
                name="comment", method="POST", path=f"/api/issues/{ISSUE}/comments",
                payload={"text": stop_release_text("session", target)},
                params=None, claimed_at=NOW, acknowledgement={"comment_id": STOP_COMMENT},
            ))
        evidence = ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin",
            phase="dispatch_claimed",
            dispatch=ConnectorDispatch(
                claim_targets=(connector_claim_target(
                    STOP_OPERATION, arguments, grant_id=self.grant.id, provider="youtrack",
                ),),
                method="POST", path="/api/commands", payload=payload, params=None,
                before={"issue_id": ISSUE, "project_id": PROJECT}, desired=desired,
                claimed_at=NOW,
            ),
            acknowledgement={"comment_id": STOP_COMMENT},
            observations=[ConnectorObservation(
                outcome="confirmed", basis="current_state", observed_at=NOW,
            )],
            readbacks=[receipt],
            progress=steps,
            host_result={"value": receipt} if variant in {"direct", "legacy"} else None,
        )
        serialized = json.dumps(arguments, sort_keys=True)
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id=effect_id, session_id="session", turn_id="release", actor_id="owner",
                tool_name=scoped_operation_name("youtrack", self.grant.id, STOP_OPERATION),
                arguments=self.security.seal(serialized), fingerprint="f" * 64,
                state="confirmed",
                resolution=self.security.seal(evidence.model_dump_json()),
                created_at=NOW, settled_at=NOW,
            ))
        fence, digest = claim_fence(self.grant.id, ISSUE, CLAIM_COMMENT)
        await self.database.target_claims.reserve_once(
            self.scope, target=fence, effect="write", intent=STOP_OPERATION, digest=digest,
        )
        return effect_id, evidence, fence

    async def verify(self, source=None, release=None, *, issue_key=ISSUE_KEY):
        states = SimpleNamespace(OPEN="Open", IN_PROGRESS="In Progress")
        with patch("taskonaut.integrations.youtrack_claim.import_module", return_value=states):
            async with self.database.sessions() as db:
                return await confirmed_review_release(
                    self.database, db, replace(source or self.source(), issue_key=issue_key), release or self.release,
                )

    async def test_missing_work_client_cannot_authorize_repair(self):
        await self.seed_stop()
        with patch("taskonaut.integrations.youtrack_claim.import_module", side_effect=ImportError):
            async with self.database.sessions() as db:
                with self.assertRaisesRegex(PermissionError, "work client is not installed"):
                    await confirmed_review_release(self.database, db, self.source(), self.release)

    async def store_evidence(self, effect_id, evidence, *, state=None):
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            row.resolution = self.security.seal(evidence.model_dump_json())
            if state is not None:
                row.state = state

    async def test_direct_release_returns_confirmed_open_receipt_read_only(self):
        effect_id, _, fence = await self.seed_stop(variant="direct")
        async with self.database.sessions() as db:
            before_effect = await db.get(Effect, effect_id)
            before_claim = await db.get(TargetClaim, fence)
            before = (
                before_effect.state, before_effect.resolution, before_effect.settled_at,
                before_claim.state, before_claim.turn_id, before_claim.digests,
            )
        result = await self.verify()
        self.assertEqual(result, self.receipt())
        async with self.database.sessions() as db:
            after_effect = await db.get(Effect, effect_id)
            after_claim = await db.get(TargetClaim, fence)
            self.assertEqual((
                after_effect.state, after_effect.resolution, after_effect.settled_at,
                after_claim.state, after_claim.turn_id, after_claim.digests,
            ), before)

    async def test_partial_release_without_host_result_or_stamp_is_confirmed(self):
        await self.seed_stop(variant="partial")
        self.assertEqual(await self.verify(), self.receipt())

    async def test_fixed_project_supports_implicit_and_matching_explicit_project_only(self):
        product = self.grant.policy["product"]
        del product["account_scope"]
        product["project_id"] = PROJECT
        effect_id, _, _ = await self.seed_stop()
        self.assertEqual(await self.verify(), self.receipt())
        for extra in ({}, {"project": "9-999"}, {"other": True}):
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, effect_id)
                row.arguments = self.security.seal({"issue_id": ISSUE, **extra})
            if extra:
                with self.assertRaises(PermissionError):
                    await self.verify()
            else:
                self.assertEqual(await self.verify(), self.receipt())

    async def test_full_scope_cannot_omit_project(self):
        effect_id, _, _ = await self.seed_stop()
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, effect_id)).arguments = self.security.seal({"issue_id": ISSUE})
        with self.assertRaises(PermissionError):
            await self.verify()

    async def test_historical_unstamped_stop_without_progress_is_refused(self):
        await self.seed_stop(variant="legacy")
        with self.assertRaises(PermissionError):
            await self.verify()

    async def test_requires_completed_accepted_release(self):
        await self.seed_stop()
        base = {
            "id": self.release.id, "session_id": self.release.session_id,
            "actor_id": self.release.actor_id, "parent_turn": None,
            "status": self.release.status, "result_accepted": self.release.result_accepted,
        }
        for changes in (
            {"status": "failed"},
            {"status": "running"},
            {"result_accepted": False},
            {"result_accepted": None},
            {"parent_turn": "root"},
            {"session_id": "other"},
            {"actor_id": "other"},
            {"id": "root"},
        ):
            release = SimpleNamespace(**{**base, **changes})
            with self.subTest(changes=changes), self.assertRaises(PermissionError):
                await self.verify(release=release)

    async def test_requires_exact_original_claim_grant_issue_project_key_and_comment(self):
        await self.seed_stop()
        wrong_grant = replace(self.grant, revision=2)
        cases = (
            (self.source(grant=wrong_grant), ISSUE_KEY),
            (self.source(project="0-2"), ISSUE_KEY),
            (self.source(claim_comment_id="7-12"), ISSUE_KEY),
            (self.source(issue_id="9-8"), ISSUE_KEY),
            (self.source(), "TSK-8"),
        )
        for source, issue_key in cases:
            with self.subTest(issue_key=issue_key), self.assertRaises(PermissionError):
                await self.verify(source=source, issue_key=issue_key)

    async def test_requires_sole_confirmed_stop_effect(self):
        effect_id, _, _ = await self.seed_stop()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="other-stop", session_id="session", turn_id="release", actor_id="owner",
                tool_name=scoped_operation_name("youtrack", "other-grant", STOP_OPERATION),
                arguments=self.security.seal("{}"), fingerprint="o" * 64,
                state="confirmed", created_at=NOW, settled_at=NOW,
            ))
        with self.assertRaises(PermissionError):
            await self.verify()
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(Effect, "other-stop"))
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, effect_id)).state = "failed"
        with self.assertRaises(PermissionError):
            await self.verify()

    async def test_refuses_incomplete_or_conflicting_stop_proof(self):
        effect_id, evidence, _ = await self.seed_stop(variant="direct")
        original = evidence.model_dump()
        mutations = (
            {"progress": evidence.progress[:-1]},
            {"acknowledgement": None},
            {"observations": []},
            {"observations": [ConnectorObservation(
                outcome="unknown", basis="insufficient_evidence", observed_at=NOW,
            )]},
            {"host_result": {"value": {**self.receipt(), "state": "In Progress"}}},
            {"readbacks": [{**self.receipt(), "issue_id": "9-8"}]},
            {"manual": [{"decision": "confirmed"}]},
            {"requester_role": "member"},
            {"progress": [
                evidence.progress[0],
                ConnectorStep(
                    name="stamp", method="POST", path=f"/api/issues/{ISSUE}",
                    payload=evidence.progress[1].payload, params=None, claimed_at=NOW,
                ),
                ConnectorStep(
                    name="comment", method="POST", path=f"/api/issues/{ISSUE}/comments",
                    payload={"text": "release a different claim"}, params=None, claimed_at=NOW,
                    acknowledgement={"comment_id": STOP_COMMENT},
                ),
            ]},
        )
        for change in mutations:
            mutated = ConnectorEvidence.model_validate({**original, **change})
            await self.store_evidence(effect_id, mutated)
            with self.subTest(change=tuple(change)), self.assertRaises(PermissionError):
                await self.verify()
            await self.store_evidence(effect_id, evidence)

    async def test_requires_consumed_claim_fence_owned_by_release(self):
        await self.seed_stop()
        async with self.database.sessions.begin() as db:
            db.add(Session(
                id="other-session", owner_id="owner", model="test", visibility="private",
                surface="web", status="idle",
            ))
        fence, _ = claim_fence(self.grant.id, ISSUE, CLAIM_COMMENT)
        for field, altered in (
            ("state", "settled"),
            ("turn_id", "root"),
            ("session_id", "other-session"),
            ("intent", "youtrack_issue_claim"),
            ("effect", "publish"),
            ("digests", "[]"),
            ("policy_key", "0" * 64),
        ):
            async with self.database.sessions.begin() as db:
                claim = await db.get(TargetClaim, fence)
                original = getattr(claim, field)
                setattr(claim, field, altered)
            with self.subTest(field=field), self.assertRaises(PermissionError):
                await self.verify()
            async with self.database.sessions.begin() as db:
                setattr(await db.get(TargetClaim, fence), field, original)
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(TargetClaim, fence))
        with self.assertRaises(PermissionError):
            await self.verify()


if __name__ == "__main__":
    unittest.main()
